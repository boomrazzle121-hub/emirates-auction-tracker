"""Health snapshot and doctor checks used by people and OpenCode automations."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import (
    APP_VERSION,
    FAMILY_LABELS,
    SCHEMA_VERSION,
    Settings,
    family_for_type,
    label_for_type,
)
from .normalize import parse_iso_utc, utc_now_iso
from .store import Store


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def build_health(store: Store, settings: Settings) -> dict[str, Any]:
    last_run = store.last_run()
    conn = store.conn

    item_status = {
        r["status"]: int(r["n"]) for r in conn.execute("SELECT status, COUNT(*) AS n FROM items GROUP BY status")
    }
    detail_status = {
        r["detail_status"]: int(r["n"])
        for r in conn.execute("SELECT detail_status, COUNT(*) AS n FROM items GROUP BY detail_status")
    }
    observations = int(conn.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"])

    active_type_rows = conn.execute(
        """
        SELECT auction_type_id, COUNT(*) AS n FROM items
        WHERE status = 'active' GROUP BY auction_type_id ORDER BY n DESC, auction_type_id
        """
    ).fetchall()
    active_by_type = [
        {
            "auction_type_id": int(r["auction_type_id"]),
            "family": family_for_type(int(r["auction_type_id"])),
            "label": label_for_type(int(r["auction_type_id"])),
            "count": int(r["n"]),
        }
        for r in active_type_rows
    ]
    active_by_family: dict[str, int] = {}
    for row in active_by_type:
        active_by_family[row["family"]] = active_by_family.get(row["family"], 0) + row["count"]

    assets_by_kind_status = [
        {"kind": r["kind"], "status": r["status"], "count": int(r["n"]), "bytes": int(r["bytes"] or 0)}
        for r in conn.execute(
            """
            SELECT kind, status, COUNT(*) AS n, SUM(CASE WHEN status = 'downloaded' THEN bytes ELSE 0 END) AS bytes
            FROM assets GROUP BY kind, status ORDER BY kind, status
            """
        )
    ]
    downloaded = {k: 0 for k in ("image", "document")}
    pending = 0
    failed = 0
    for row in assets_by_kind_status:
        if row["status"] == "downloaded":
            downloaded[row["kind"]] = row["count"]
        elif row["status"] == "pending":
            pending += row["count"]
        elif row["status"] == "failed":
            failed += row["count"]
    asset_bytes = int(conn.execute("SELECT COALESCE(SUM(bytes), 0) AS n FROM assets WHERE status='downloaded'").fetchone()["n"])

    db_size = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    health = {
        "schema_version": SCHEMA_VERSION,
        "app_version": APP_VERSION,
        "generated_at": utc_now_iso(),
        "status": (last_run or {}).get("status") or "unknown",
        "database": {
            "bytes": db_size,
            "total_items": int(conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"]),
            "active_items": item_status.get("active", 0),
            "items_by_status": item_status,
            "details_by_status": detail_status,
            "observations": observations,
            "active_by_family": active_by_family,
            "active_by_type": active_by_type,
            "family_labels": FAMILY_LABELS,
        },
        "assets": {
            "downloaded_images": downloaded.get("image", 0),
            "downloaded_documents": downloaded.get("document", 0),
            "pending": pending,
            "failed": failed,
            "downloaded_bytes": asset_bytes,
            "by_kind_status": assets_by_kind_status,
        },
        "property_reopen": store.reopen_counts(),
        "last_run": last_run,
        "storage": {
            "data_dir": str(settings.data_dir),
            "media_public_url": settings.media_public_url or None,
            "media_retention_days": settings.media_retention_days,
            "image_format": settings.image_format if settings.optimize_images else "original",
            "image_quality": settings.image_quality if settings.optimize_images else None,
            "image_max_edge": settings.image_max_edge if settings.optimize_images else None,
            "skip_image_families": sorted(settings.skip_image_families),
        },
    }
    return health


def write_health(settings: Settings, health: dict[str, Any]) -> None:
    _write_json_atomic(settings.health_path, health)


def load_health(store: Store, settings: Settings) -> dict[str, Any]:
    path = settings.health_path
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "database" in data and "last_run" in data:
                return data
        except Exception:
            pass
    return build_health(store, settings)


def doctor_report(store: Store, settings: Settings, *, max_age_hours: float = 6.0) -> dict[str, Any]:
    return evaluate_health(load_health(store, settings), max_age_hours=max_age_hours)


def load_health_text(text: str, source: str = "health snapshot") -> dict[str, Any]:
    data = json.loads(text)
    if not isinstance(data, dict) or "database" not in data or "last_run" not in data:
        raise ValueError(f"{source} is not a tracker health snapshot")
    return data


def load_health_file(path: Path) -> dict[str, Any]:
    return load_health_text(Path(path).read_text(encoding="utf-8"), str(path))


def fetch_remote_health(
    repo: str,
    branch: str = "main",
    path: str = "data/health.json",
    *,
    token: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fetch data/health.json from a GitHub repository.

    Public repositories use raw.githubusercontent.com. When GITHUB_TOKEN is set
    (or token is passed), the Contents API is used instead so private
    repositories work too.
    """
    repo = repo.strip().strip("/")
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise ValueError(f"--repo must look like owner/name, got {repo!r}")
    if token is None:
        token = os.environ.get("GITHUB_TOKEN", "")
    user_agent = "EmiratesAuctionTracker/health-check"
    if token:
        url = f"https://api.github.com/repos/{repo}/contents/{quote(path)}?ref={quote(branch)}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.raw+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": user_agent,
        }
    else:
        url = f"https://raw.githubusercontent.com/{repo}/{quote(branch)}/{quote(path)}"
        headers = {"Accept": "application/json, text/plain, */*", "User-Agent": user_agent}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(2_000_000)
    return load_health_text(raw.decode("utf-8", errors="replace"), f"{repo}@{branch}:{path}")


def git_remote_health(
    repo_dir: str | os.PathLike[str],
    branch: str = "main",
    path: str = "data/health.json",
    *,
    fetch: bool = True,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Read health.json from origin/<branch> using a local git clone."""
    git_dir = str(Path(repo_dir))
    git = ["git", "-c", "core.quotepath=false", "-C", git_dir]
    if fetch:
        subprocess.run(
            git + ["fetch", "--quiet", "origin", branch],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    shown = subprocess.run(
        git + ["show", f"origin/{branch}:{path}"],
        check=True,
        capture_output=True,
        timeout=timeout,
    )
    text = shown.stdout.decode("utf-8", errors="replace")
    return load_health_text(text, f"origin/{branch}:{path}")


def evaluate_health(health: dict[str, Any], *, max_age_hours: float = 6.0) -> dict[str, Any]:
    """Evaluate a health snapshot without touching the database.

    This is what `doctor` uses, and it also lets an automation check a
    committed `data/health.json` when the SQLite database is not available
    locally (for example when state lives in object storage).
    """
    checks: list[dict[str, Any]] = []
    code = 0

    def add(name: str, ok: bool, message: str) -> None:
        nonlocal code
        checks.append({"name": name, "ok": ok, "message": message})
        if not ok:
            code = max(code, 2)

    last = health.get("last_run")
    db = health.get("database", {})
    assets = health.get("assets", {})
    if not last:
        add("run_recorded", False, "No sync run has been recorded yet.")
    else:
        status = last.get("status")
        exit_code = last.get("exit_code")
        add(
            "last_run_status",
            status == "ok" and (exit_code in (0, None)),
            f"Last run status={status} exit_code={exit_code} finished_at={last.get('finished_at')}",
        )
        finished_at = parse_iso_utc(last.get("finished_at") or last.get("started_at"))
        if finished_at:
            finished_dt = datetime.strptime(finished_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age_h = (datetime.now(timezone.utc) - finished_dt).total_seconds() / 3600.0
            add(
                "freshness",
                age_h <= max_age_hours,
                f"Last run finished {age_h:.1f}h ago (limit {max_age_hours:g}h).",
            )
        else:
            add("freshness", False, "Last run has no parseable finish time.")
        if status == "failed" or exit_code == 1:
            code = 1

    active = db.get("active_items", 0)
    add("active_items", int(active) > 0, f"{active} active items tracked across {len(db.get('active_by_type', []))} auction types.")

    verdict = "healthy" if code == 0 else ("degraded" if code == 2 else "failed")
    return {
        "verdict": verdict,
        "code": code,
        "checked_at": utc_now_iso(),
        "checks": checks,
        "health": health,
    }


def format_doctor(report: dict[str, Any]) -> str:
    health = report["health"]
    db = health.get("database", {})
    assets = health.get("assets", {})
    last = health.get("last_run") or {}
    lines = [
        f"Status: {report['verdict'].upper()} (exit {report['code']})",
        f"Last run: {last.get('status', 'n/a')} finished {last.get('finished_at', 'n/a')} "
        f"(exit {last.get('exit_code', 'n/a')})",
        f"Active items: {db.get('active_items', 0)} / total {db.get('total_items', 0)} | "
        f"observations: {db.get('observations', 0)}",
        "Active by family: "
        + (", ".join(f"{k}={v}" for k, v in (db.get("active_by_family") or {}).items()) or "none"),
        f"Details: {json.dumps(db.get('details_by_status') or {}, sort_keys=True)}",
        f"Media: downloaded images={assets.get('downloaded_images', 0)} documents={assets.get('downloaded_documents', 0)} "
        f"({assets.get('downloaded_bytes', 0) / (1024 * 1024):.1f} MB), pending={assets.get('pending', 0)}, "
        f"failed={assets.get('failed', 0)}",
    ]
    storage = health.get("storage") or {}
    retention_days = storage.get("media_retention_days")
    if retention_days:
        lines.append(f"Media retention: {retention_days} day(s) after auction end")
    skip_families = storage.get("skip_image_families")
    if skip_families is not None or storage.get("image_format"):
        lines.append(
            "Media policy: "
            f"format={storage.get('image_format') or 'default'} quality={storage.get('image_quality')} "
            f"max_edge={storage.get('image_max_edge')} image_skip={','.join(skip_families or []) or 'none'}"
        )
    reopen = health.get("property_reopen") or {}
    if reopen:
        lines.append(
            f"Properties reopen list: open={reopen.get('open', 0)} episodes={reopen.get('episodes', 0)} "
            f"reopened={reopen.get('reopened', 0)}"
        )
    for check in report.get("checks", []):
        mark = "ok" if check["ok"] else "!!"
        lines.append(f"[{mark}] {check['name']}: {check['message']}")
    errors = last.get("errors") or []
    warnings = last.get("warnings") or []
    if errors:
        lines.append("Last errors:")
        lines.extend(f"  - {e}" for e in errors[:10])
    if warnings:
        lines.append("Last warnings:")
        lines.extend(f"  - {w}" for w in warnings[:10])
    return "\n".join(lines)
