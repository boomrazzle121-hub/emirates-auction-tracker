"""Zero-dependency S3-compatible object operations (AWS Signature V4) for retention.

Used by media retention and storage housekeeping to list versions and permanently
delete objects in Backblaze B2, Cloudflare R2, or any S3-compatible bucket
configured through the same S3_* / AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
environment variables the workflow already uses for the AWS CLI.

Backblaze B2 buckets are versioned by default: a plain DELETE only adds a delete
marker and the old bytes stay stored (and billed). ``purge`` therefore removes
every version and delete marker of a key. Uploads and database transfers stay
with the AWS CLI in the workflow.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Mapping, Sequence
from urllib.parse import quote, urlsplit

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class ObjectStoreError(RuntimeError):
    """Raised when an object operation failed after retries."""


@dataclass(frozen=True)
class ObjectVersion:
    key: str
    version_id: str
    is_latest: bool
    is_delete_marker: bool
    last_modified: str
    size: int


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if child.tag.rsplit("}", 1)[-1] == name:
            return child.text or ""
    return ""


def _xml_error(body: bytes) -> str:
    try:
        root = ET.fromstring(body)
    except Exception:
        return body[:200].decode("utf-8", "replace")
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] in ("Message", "Code") and element.text:
            return element.text[:200]
    return body[:200].decode("utf-8", "replace")


@dataclass(frozen=True)
class S3DeleteClient:
    bucket: str
    endpoint: str
    region: str
    access_key: str
    secret_key: str
    timeout: float = 30.0
    retries: int = 3

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "S3DeleteClient | None":
        """Build a client from S3_* / AWS_* variables, or return None when not configured."""
        env = os.environ if env is None else env
        bucket = (env.get("S3_BUCKET") or "").strip()
        endpoint = (env.get("S3_ENDPOINT") or "").strip()
        region = (
            env.get("S3_REGION") or env.get("AWS_DEFAULT_REGION") or env.get("AWS_REGION") or "us-east-1"
        ).strip()
        access_key = (env.get("AWS_ACCESS_KEY_ID") or env.get("S3_ACCESS_KEY_ID") or "").strip()
        secret_key = (env.get("AWS_SECRET_ACCESS_KEY") or env.get("S3_SECRET_ACCESS_KEY") or "").strip()
        if not bucket or not endpoint or not access_key or not secret_key:
            return None
        return cls(
            bucket=bucket,
            endpoint=endpoint,
            region=region,
            access_key=access_key,
            secret_key=secret_key,
        )

    # ------------------------------------------------------------------
    # Signing / transport
    # ------------------------------------------------------------------
    def _target(
        self, key: str = "", query: Sequence[tuple[str, str]] | None = None
    ) -> tuple[str, str, str, str]:
        key = (key or "").lstrip("/")
        if ".." in key.split("/"):
            raise ValueError(f"invalid object key: {key!r}")
        parts = urlsplit(self.endpoint)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"invalid S3 endpoint: {self.endpoint!r}")
        # Path-style URL: <endpoint>/<bucket>[/<key>]. Everything is encoded once
        # here, and the same canonical URI/query is used for signing.
        raw_path = f"{parts.path.rstrip('/')}/{self.bucket}" + (f"/{key}" if key else "")
        canonical_uri = quote(raw_path, safe="/-_.~")
        pairs = sorted((str(k), str(v)) for k, v in (query or []))
        canonical_query = "&".join(
            f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in pairs
        )
        url = f"{parts.scheme}://{parts.netloc}{canonical_uri}"
        if canonical_query:
            url += f"?{canonical_query}"
        return url, canonical_uri, canonical_query, parts.netloc

    def _headers(
        self,
        method: str,
        canonical_uri: str,
        canonical_query: str,
        host: str,
        payload_hash: str,
        now: dt.datetime,
    ) -> dict[str, str]:
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        canonical_headers = (
            f"host:{host}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\n".join(
            [method, canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _hmac(("AWS4" + self.secret_key).encode("utf-8"), date_stamp)
        signing_key = _hmac(signing_key, self.region)
        signing_key = _hmac(signing_key, "s3")
        signing_key = _hmac(signing_key, "aws4_request")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return {
            "Host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }

    def _request(
        self,
        method: str,
        key: str = "",
        query: Sequence[tuple[str, str]] | None = None,
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        """Send a signed request; retries network errors and 5xx responses.

        HTTP 4xx responses are returned to the caller (not raised) so each
        operation can decide which statuses are acceptable (404, 403, ...).
        """
        url, canonical_uri, canonical_query, host = self._target(key, query)
        payload_hash = hashlib.sha256(body).hexdigest()
        attempts = max(1, int(self.retries))
        last_error = "unknown error"
        for attempt in range(1, attempts + 1):
            headers = self._headers(
                method, canonical_uri, canonical_query, host, payload_hash, dt.datetime.now(dt.timezone.utc)
            )
            request = urllib.request.Request(url, method=method, data=body or None, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = response.read()
                    return response.status, {k.lower(): v for k, v in response.headers.items()}, data
            except urllib.error.HTTPError as exc:
                data = b""
                try:
                    data = exc.read()
                except Exception:
                    pass
                headers_in = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                if exc.code < 500 and exc.code not in (408, 429):
                    return exc.code, headers_in, data
                last_error = f"HTTP {exc.code}: {_xml_error(data)}"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            if attempt < attempts:
                time.sleep(min(2.0, 0.4 * attempt))
        raise ObjectStoreError(f"{method} {key or '/'} failed after {attempts} attempt(s): {last_error}")

    # ------------------------------------------------------------------
    # Single-key operations
    # ------------------------------------------------------------------
    @staticmethod
    def _valid_key(key: str) -> str:
        cleaned = (key or "").lstrip("/")
        if not cleaned or ".." in cleaned.split("/"):
            raise ValueError(f"invalid object key: {key!r}")
        return cleaned

    def delete(self, key: str) -> None:
        """Plain DELETE without a version id. On versioned buckets this only hides the object.

        Used for unversioned/legacy providers and as an idempotent final step.
        """
        key = self._valid_key(key)
        status, _, body = self._request("DELETE", key)
        if status in (200, 204, 404):
            return
        raise ObjectStoreError(f"could not delete {key!r}: HTTP {status}: {_xml_error(body)}")

    def delete_version(self, key: str, version_id: str) -> None:
        """Permanently delete one version (or delete marker) by id."""
        key = self._valid_key(key)
        query = [("versionId", version_id)] if version_id else None
        status, _, body = self._request("DELETE", key, query)
        if status in (200, 204, 404):
            return
        raise ObjectStoreError(f"could not delete {key!r} version {version_id!r}: HTTP {status}: {_xml_error(body)}")

    def list_versions(self, prefix: str = "") -> list[ObjectVersion]:
        """List every version and delete marker under ``prefix`` (paginated)."""
        out: list[ObjectVersion] = []
        key_marker: str | None = None
        version_marker: str | None = None
        for _ in range(10000):
            query: list[tuple[str, str]] = [("versions", ""), ("max-keys", "1000")]
            if prefix:
                query.append(("prefix", prefix))
            if key_marker:
                query.append(("key-marker", key_marker))
            if version_marker:
                query.append(("version-id-marker", version_marker))
            status, _, body = self._request("GET", "", query)
            if status != 200:
                raise ObjectStoreError(f"could not list versions for {prefix!r}: HTTP {status}: {_xml_error(body)}")
            root = ET.fromstring(body)
            for element in root:
                tag = element.tag.rsplit("}", 1)[-1]
                if tag not in ("Version", "DeleteMarker"):
                    continue
                size_raw = _child_text(element, "Size")
                out.append(
                    ObjectVersion(
                        key=_child_text(element, "Key"),
                        version_id=_child_text(element, "VersionId"),
                        is_latest=_child_text(element, "IsLatest").strip().lower() == "true",
                        is_delete_marker=tag == "DeleteMarker",
                        last_modified=_child_text(element, "LastModified"),
                        size=int(size_raw) if size_raw.isdigit() else 0,
                    )
                )
            if _child_text(root, "IsTruncated").strip().lower() != "true":
                break
            next_key = _child_text(root, "NextKeyMarker")
            if not next_key:
                break
            key_marker = next_key
            version_marker = _child_text(root, "NextVersionIdMarker") or None
        return out

    def _delete_entry(self, version: ObjectVersion) -> None:
        if version.version_id and version.version_id != "null":
            self.delete_version(version.key, version.version_id)
        else:
            self.delete(version.key)

    def purge(self, key: str) -> int:
        """Permanently remove a key and every version/delete marker of it.

        Returns the number of versions/markers removed. Safe to call when the key
        is already absent (nothing to do, and no stray delete marker is created on
        versioned buckets). Unversioned buckets expose a single ``null`` version
        and fall back to a plain DELETE.
        """
        key = self._valid_key(key)
        entries = [v for v in self.list_versions(prefix=key) if v.key == key]
        for version in entries:
            self._delete_entry(version)
        return len(entries)

    # ------------------------------------------------------------------
    # Housekeeping for versioned buckets
    # ------------------------------------------------------------------
    def prune_noncurrent(self, key: str) -> int:
        """Delete older versions of ``key``, keeping only the current visible version.

        Returns the number of noncurrent versions/delete markers removed. If the
        key's latest version is a delete marker, nothing is removed (the next
        upload will restore a visible version, and the following run cleans up).
        """
        key = self._valid_key(key)
        entries = [v for v in self.list_versions(prefix=key) if v.key == key]
        if not entries:
            return 0
        latest = next((v for v in entries if v.is_latest), None)
        if latest is None or latest.is_delete_marker:
            return 0
        removed = 0
        for version in entries:
            if version.is_latest:
                continue
            self._delete_entry(version)
            removed += 1
        return removed

    def prune_backup_versions(self, prefix: str = "state/backups/", keep: int = 4) -> dict:
        """Keep the newest ``keep`` dated gzipped backups, one version each; purge everything older.

        Managed keys are ``<prefix>ea-YYYY-MM-DD.sqlite.gz`` (the newest ``keep``
        are retained with a single version) and legacy uncompressed
        ``<prefix>ea-YYYY-MM-DD.sqlite`` backups (always purged, all versions,
        because backups have been compressed since the retention change).
        Unrelated objects under the prefix are left alone.
        """
        current_pattern = re.compile(r"^" + re.escape(prefix) + r"ea-\d{4}-\d{2}-\d{2}\.sqlite\.gz$")
        legacy_pattern = re.compile(r"^" + re.escape(prefix) + r"ea-\d{4}-\d{2}-\d{2}\.sqlite$")
        by_key: dict[str, list[ObjectVersion]] = {}
        legacy_keys: set[str] = set()
        for version in self.list_versions(prefix=prefix):
            if current_pattern.match(version.key):
                by_key.setdefault(version.key, []).append(version)
            elif legacy_pattern.match(version.key):
                legacy_keys.add(version.key)
                by_key.setdefault(version.key, []).append(version)
        dated = sorted(key for key in by_key if key not in legacy_keys)
        keep_count = max(0, int(keep))
        keep_keys = set(dated[-keep_count:]) if keep_count else set()
        purged_keys: list[str] = []
        versions_deleted = 0
        for key, versions in sorted(by_key.items()):
            if key in keep_keys:
                current = next((v for v in versions if v.is_latest and not v.is_delete_marker), None)
                if current is None:
                    continue
                for version in versions:
                    if version is current:
                        continue
                    self._delete_entry(version)
                    versions_deleted += 1
            else:
                for version in versions:
                    self._delete_entry(version)
                    versions_deleted += 1
                purged_keys.append(key)
        return {
            "versions_deleted": versions_deleted,
            "purged_keys": purged_keys,
            "kept_keys": sorted(keep_keys),
        }
