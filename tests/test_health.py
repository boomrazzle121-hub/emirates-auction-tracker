import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ea_tracker.cli import main
from ea_tracker.health import (
    evaluate_health,
    fetch_remote_health,
    git_remote_health,
    load_health_file,
)


def utc_ago(hours: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot(*, status="ok", exit_code=0, finished_hours_ago=0.5, active=1797, with_last_run=True):
    last_run = None
    if with_last_run:
        last_run = {
            "status": status,
            "exit_code": exit_code,
            "started_at": utc_ago(finished_hours_ago + 0.1),
            "finished_at": utc_ago(finished_hours_ago),
            "errors": [],
            "warnings": [],
        }
    return {
        "status": status if with_last_run else "unknown",
        "last_run": last_run,
        "database": {
            "active_items": active,
            "active_by_type": [{"auction_type_id": 4, "count": active}] if active else [],
        },
        "assets": {},
    }


class HealthEvaluationTests(unittest.TestCase):
    def test_healthy_snapshot(self):
        report = evaluate_health(snapshot())
        self.assertEqual(report["verdict"], "healthy")
        self.assertEqual(report["code"], 0)
        self.assertTrue(all(c["ok"] for c in report["checks"]))

    def test_degraded_run_is_exit_2(self):
        report = evaluate_health(snapshot(status="degraded", exit_code=2))
        self.assertEqual(report["verdict"], "degraded")
        self.assertEqual(report["code"], 2)

    def test_failed_run_is_exit_1(self):
        report = evaluate_health(snapshot(status="failed", exit_code=1))
        self.assertEqual(report["verdict"], "failed")
        self.assertEqual(report["code"], 1)

    def test_stale_run_is_degraded(self):
        report = evaluate_health(snapshot(finished_hours_ago=10), max_age_hours=6)
        self.assertEqual(report["code"], 2)
        failed = {c["name"] for c in report["checks"] if not c["ok"]}
        self.assertEqual(failed, {"freshness"})

    def test_missing_run_or_no_active_items(self):
        self.assertEqual(evaluate_health(snapshot(with_last_run=False))["code"], 2)
        self.assertEqual(evaluate_health(snapshot(active=0))["code"], 2)


class DoctorCliTests(unittest.TestCase):
    def test_doctor_reads_health_file_without_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "health.json"
            path.write_text(json.dumps(snapshot()), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--health-file", str(path), "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["verdict"], "healthy")
            self.assertEqual(report["health"]["database"]["active_items"], 1797)

    def test_doctor_rejects_invalid_health_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "health.json"
            path.write_text('{"hello": "world"}', encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--health-file", str(path), "--json"])
            self.assertEqual(code, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["verdict"], "failed")
            self.assertEqual(report["checks"][0]["name"], "health_file")
            with self.assertRaises(ValueError):
                load_health_file(path)

    def test_doctor_without_database_or_health_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--data-dir", tmp, "--json"])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out.getvalue())["checks"][0]["name"], "database")

    def test_doctor_repo_option_uses_remote_health(self):
        with mock.patch("ea_tracker.cli.fetch_remote_health", return_value=snapshot(status="degraded", exit_code=2)) as m:
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--repo", "owner/repo", "--branch", "develop", "--json"])
        self.assertEqual(code, 2)
        m.assert_called_once_with("owner/repo", "develop", "data/health.json")
        self.assertEqual(json.loads(out.getvalue())["verdict"], "degraded")

    def test_doctor_repo_option_reports_bad_repo_name(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": ""}):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["doctor", "--repo", "not-a-repo", "--json"])
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["checks"][0]["name"], "remote_health")


class _FakeResponse:
    def __init__(self, payload: bytes):
        self.payload = payload

    def read(self, _limit: int = -1) -> bytes:
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RemoteHealthTests(unittest.TestCase):
    def test_fetch_public_repo_uses_raw_url(self):
        payload = json.dumps(snapshot()).encode("utf-8")
        with mock.patch("ea_tracker.health.urllib.request.urlopen", return_value=_FakeResponse(payload)) as m:
            data = fetch_remote_health("owner/repo", "main", token="")
        request = m.call_args[0][0]
        self.assertEqual(request.full_url, "https://raw.githubusercontent.com/owner/repo/main/data/health.json")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(data["database"]["active_items"], 1797)

    def test_fetch_with_token_uses_contents_api(self):
        payload = json.dumps(snapshot()).encode("utf-8")
        with mock.patch("ea_tracker.health.urllib.request.urlopen", return_value=_FakeResponse(payload)) as m:
            fetch_remote_health("owner/repo", "develop", "data/health.json", token="secret")
        request = m.call_args[0][0]
        self.assertEqual(
            request.full_url,
            "https://api.github.com/repos/owner/repo/contents/data/health.json?ref=develop",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    def test_rejects_response_that_is_not_health_snapshot(self):
        with mock.patch("ea_tracker.health.urllib.request.urlopen", return_value=_FakeResponse(b'{"x": 1}')):
            with self.assertRaises(ValueError):
                fetch_remote_health("owner/repo", token="")

    def test_rejects_malformed_repo(self):
        with self.assertRaises(ValueError):
            fetch_remote_health("not-a-repo", token="")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitRemoteHealthTests(unittest.TestCase):
    def test_fetches_latest_health_from_origin_branch(self):
        def run(cwd, *args):
            return subprocess.run(
                ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, work, clone = root / "origin.git", root / "work", root / "clone"
            subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "init", "--initial-branch=main", str(work)], check=True, capture_output=True)
            (work / "data").mkdir()
            health_file = work / "data" / "health.json"
            health_file.write_text(json.dumps(snapshot(active=100)), encoding="utf-8")
            run(work, "add", "data/health.json")
            run(work, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "first")
            run(work, "remote", "add", "origin", str(origin))
            run(work, "push", "-u", "origin", "main")
            subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)

            # The clone's remote-tracking branch is stale until the function fetches.
            health_file.write_text(json.dumps(snapshot(active=200)), encoding="utf-8")
            run(work, "commit", "-am", "second")
            run(work, "push", "origin", "main")

            data = git_remote_health(clone, "main")
            self.assertEqual(data["database"]["active_items"], 200)
            self.assertEqual(git_remote_health(clone, "main", fetch=False)["database"]["active_items"], 200)

    def test_missing_path_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(Exception):
                git_remote_health(tmp, "main", "data/nope.json", fetch=False)


if __name__ == "__main__":
    unittest.main()
