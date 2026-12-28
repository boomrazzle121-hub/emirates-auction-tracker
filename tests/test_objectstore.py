import hashlib
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from unittest.mock import call

from ea_tracker.objectstore import ObjectStoreError, ObjectVersion, S3DeleteClient


def _versions_xml(items, *, truncated=False, next_key="", next_vid=""):
    parts = ['<?xml version="1.0" encoding="UTF-8"?><ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">']
    for it in items:
        tag = "DeleteMarker" if it.get("marker") else "Version"
        parts.append(
            f"<{tag}><Key>{it['key']}</Key><VersionId>{it['vid']}</VersionId>"
            f"<IsLatest>{'true' if it.get('latest') else 'false'}</IsLatest>"
            f"<LastModified>{it.get('lm', '2026-12-29T00:00:00.000Z')}</LastModified>"
            + ("" if it.get("marker") else f"<Size>{it.get('size', 100)}</Size>")
            + f"</{tag}>"
        )
    parts.append(
        f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>"
        + (f"<NextKeyMarker>{next_key}</NextKeyMarker><NextVersionIdMarker>{next_vid}</NextVersionIdMarker>" if truncated else "")
        + "</ListVersionsResult>"
    )
    return "".join(parts).encode("utf-8")


def _v(key, vid, *, latest=False, marker=False, size=100):
    return ObjectVersion(key=key, version_id=vid, is_latest=latest, is_delete_marker=marker, last_modified="", size=size)


class _Handler(BaseHTTPRequestHandler):
    codes = []
    requests = []

    def do_DELETE(self):  # noqa: N802 - http.server API
        type(self).requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "payload_hash": self.headers.get("x-amz-content-sha256"),
            }
        )
        status = type(self).codes.pop(0) if type(self).codes else 204
        self.send_response(status)
        if status >= 400:
            body = b"<Error><Code>InternalError</Code></Error>"
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass


class ObjectStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.endpoint = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.codes = []
        _Handler.requests = []

    def client(self, **kwargs):
        defaults = dict(
            bucket="bkt",
            endpoint=self.endpoint,
            region="eu-central-003",
            access_key="AKTEST",
            secret_key="secret",
            retries=2,
        )
        defaults.update(kwargs)
        return S3DeleteClient(**defaults)

    def test_delete_signs_request_and_accepts_204_and_404(self):
        _Handler.codes = [204, 404]
        client = self.client()
        client.delete("media/ab/abc.webp")
        client.delete("media/cd/missing.pdf")
        self.assertEqual([r["path"] for r in _Handler.requests], ["/bkt/media/ab/abc.webp", "/bkt/media/cd/missing.pdf"])
        auth = _Handler.requests[0]["authorization"]
        self.assertTrue(auth.startswith("AWS4-HMAC-SHA256 Credential=AKTEST/"))
        self.assertIn("/eu-central-003/s3/aws4_request", auth)
        self.assertIn("SignedHeaders=host;x-amz-content-sha256;x-amz-date", auth)
        self.assertEqual(_Handler.requests[0]["payload_hash"], hashlib.sha256(b"").hexdigest())

    def test_retries_server_errors_then_succeeds(self):
        _Handler.codes = [500, 503, 204]
        with mock.patch("ea_tracker.objectstore.time.sleep"):
            self.client(retries=3).delete("media/ab/retry.webp")
        self.assertEqual(len(_Handler.requests), 3)

    def test_client_error_fails_without_retry(self):
        _Handler.codes = [403]
        with self.assertRaises(ObjectStoreError) as ctx:
            self.client(retries=3).delete("media/ab/forbidden.webp")
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertEqual(len(_Handler.requests), 1)

    def test_persistent_server_error_raises(self):
        _Handler.codes = [500, 500]
        with mock.patch("ea_tracker.objectstore.time.sleep"):
            with self.assertRaises(ObjectStoreError):
                self.client(retries=2).delete("media/ab/fail.webp")
        self.assertEqual(len(_Handler.requests), 2)

    def test_invalid_keys_are_rejected_before_any_request(self):
        client = self.client()
        for bad in ("", "/", "../state/ea.sqlite", "media/../../etc/passwd"):
            with self.assertRaises(ValueError):
                client.delete(bad)
        self.assertEqual(_Handler.requests, [])

    def test_from_env_requires_complete_configuration(self):
        self.assertIsNone(S3DeleteClient.from_env({}))
        env = {
            "S3_BUCKET": "bkt",
            "S3_ENDPOINT": "https://s3.example.test",
            "S3_REGION": "eu-test-1",
            "AWS_ACCESS_KEY_ID": "AK",
            "AWS_SECRET_ACCESS_KEY": "SK",
        }
        client = S3DeleteClient.from_env(env)
        self.assertIsNotNone(client)
        self.assertEqual((client.bucket, client.region, client.access_key), ("bkt", "eu-test-1", "AK"))
        partial = dict(env)
        partial.pop("AWS_SECRET_ACCESS_KEY")
        self.assertIsNone(S3DeleteClient.from_env(partial))

    def test_purge_deletes_every_version_and_marker_of_the_key(self):
        key = "media/ab/abc.webp"
        versions = [
            _v(key, "v2", latest=False),
            _v(key, "v1"),
            _v(key, "marker1", marker=True),
            _v("media/ab/abcdef.webp", "other"),
        ]
        with mock.patch.object(S3DeleteClient, "list_versions", return_value=versions), mock.patch.object(
            S3DeleteClient, "delete_version"
        ) as delete_version, mock.patch.object(S3DeleteClient, "delete") as plain_delete:
            removed = self.client().purge(key)
        self.assertEqual(removed, 3)
        self.assertEqual(
            delete_version.call_args_list,
            [call(key, "v2"), call(key, "v1"), call(key, "marker1")],
        )
        plain_delete.assert_not_called()

    def test_purge_falls_back_to_plain_delete_for_unversioned_or_missing_keys(self):
        key = "media/ab/abc.webp"
        with mock.patch.object(
            S3DeleteClient, "list_versions", return_value=[_v(key, "null", latest=True)]
        ), mock.patch.object(S3DeleteClient, "delete_version") as delete_version, mock.patch.object(
            S3DeleteClient, "delete"
        ) as plain_delete:
            self.assertEqual(self.client().purge(key), 1)
        plain_delete.assert_called_once_with(key)
        delete_version.assert_not_called()

        with mock.patch.object(S3DeleteClient, "list_versions", return_value=[]), mock.patch.object(
            S3DeleteClient, "delete"
        ) as plain_delete, mock.patch.object(S3DeleteClient, "delete_version") as delete_version:
            self.assertEqual(self.client().purge(key), 0)
        plain_delete.assert_not_called()
        delete_version.assert_not_called()

    def test_prune_noncurrent_keeps_only_the_visible_latest_version(self):
        key = "state/ea.sqlite"
        versions = [
            _v(key, "v3", latest=True),
            _v(key, "v2"),
            _v(key, "marker", marker=True),
            _v("state/ea.sqlite.bak", "other"),
        ]
        with mock.patch.object(S3DeleteClient, "list_versions", return_value=versions), mock.patch.object(
            S3DeleteClient, "delete_version"
        ) as delete_version:
            removed = self.client().prune_noncurrent(key)
        self.assertEqual(removed, 2)
        self.assertEqual(delete_version.call_args_list, [call(key, "v2"), call(key, "marker")])

        hidden = [_v(key, "marker2", latest=True, marker=True), _v(key, "v1")]
        with mock.patch.object(S3DeleteClient, "list_versions", return_value=hidden), mock.patch.object(
            S3DeleteClient, "delete_version"
        ) as delete_version:
            self.assertEqual(self.client().prune_noncurrent(key), 0)
        delete_version.assert_not_called()

    def test_prune_backup_versions_purges_old_keys_and_keeps_newest(self):
        p = "state/backups/"
        versions = [
            _v(p + "ea-2026-12-01.sqlite.gz", "d1v2", latest=True),
            _v(p + "ea-2026-12-01.sqlite.gz", "d1v1"),
            _v(p + "ea-2026-12-08.sqlite.gz", "d2v1", latest=True),
            _v(p + "ea-2026-12-15.sqlite.gz", "d3v2", latest=True),
            _v(p + "ea-2026-12-15.sqlite.gz", "d3v1"),
            _v(p + "ea-2026-12-22.sqlite.gz", "d4v1", latest=True),
            _v(p + "ea-2026-11-01.sqlite", "legacy", latest=True),
            _v(p + "notes.txt", "other", latest=True),
        ]
        with mock.patch.object(S3DeleteClient, "list_versions", return_value=versions), mock.patch.object(
            S3DeleteClient, "delete_version"
        ) as delete_version:
            result = self.client().prune_backup_versions(p, keep=2)
        self.assertEqual(
            result["purged_keys"],
            [p + "ea-2026-11-01.sqlite", p + "ea-2026-12-01.sqlite.gz", p + "ea-2026-12-08.sqlite.gz"],
        )
        self.assertEqual(result["kept_keys"], [p + "ea-2026-12-15.sqlite.gz", p + "ea-2026-12-22.sqlite.gz"])
        self.assertEqual(result["versions_deleted"], 5)
        self.assertEqual(
            delete_version.call_args_list,
            [
                call(p + "ea-2026-11-01.sqlite", "legacy"),
                call(p + "ea-2026-12-01.sqlite.gz", "d1v2"),
                call(p + "ea-2026-12-01.sqlite.gz", "d1v1"),
                call(p + "ea-2026-12-08.sqlite.gz", "d2v1"),
                call(p + "ea-2026-12-15.sqlite.gz", "d3v1"),
            ],
        )

    def test_list_versions_parses_xml_and_paginates(self):
        page1 = _versions_xml(
            [
                {"key": "state/ea.sqlite", "vid": "v2", "latest": True, "size": 500},
                {"key": "state/old", "vid": "m1", "marker": True},
            ],
            truncated=True,
            next_key="state/old",
            next_vid="m1",
        )
        page2 = _versions_xml([{"key": "state/zzz", "vid": "v9", "size": 7}])
        with mock.patch.object(
            S3DeleteClient,
            "_request",
            side_effect=[(200, {}, page1), (200, {}, page2)],
        ) as request:
            entries = self.client().list_versions("state/")
        self.assertEqual(
            [(e.key, e.version_id, e.is_latest, e.is_delete_marker, e.size) for e in entries],
            [
                ("state/ea.sqlite", "v2", True, False, 500),
                ("state/old", "m1", False, True, 0),
                ("state/zzz", "v9", False, False, 7),
            ],
        )
        self.assertEqual(len(request.call_args_list), 2)
        self.assertIn(("prefix", "state/"), request.call_args_list[0].args[2])
        self.assertIn(("key-marker", "state/old"), request.call_args_list[1].args[2])
        self.assertIn(("version-id-marker", "m1"), request.call_args_list[1].args[2])

    def test_list_versions_raises_on_error_status(self):
        with mock.patch.object(S3DeleteClient, "_request", return_value=(403, {}, b"<Error><Message>AccessDenied</Message></Error>")):
            with self.assertRaises(ObjectStoreError) as ctx:
                self.client().list_versions("state/")
        self.assertIn("403", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
