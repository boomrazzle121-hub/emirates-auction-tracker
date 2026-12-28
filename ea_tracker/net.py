"""Polite, stdlib-only HTTP client with throttling and retries."""

from __future__ import annotations

import gzip
import http.client
import json
import logging
import random
import socket
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from typing import Any, Mapping

from .config import DEFAULT_MAX_RETRIES, DEFAULT_REQUEST_DELAY, DEFAULT_TIMEOUT

logger = logging.getLogger("ea_tracker.net")

RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


@dataclass
class HttpResponse:
    status: int
    url: str
    headers: dict[str, str]
    body: bytes = b""
    error: str | None = None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8-sig"))


class HttpClient:
    def __init__(
        self,
        user_agent: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        delay: float = DEFAULT_REQUEST_DELAY,
        backoff_base: float = 1.0,
        max_backoff: float = 25.0,
    ) -> None:
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.delay = max(0.0, float(delay))
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self._last_request = 0.0
        self.request_count = 0

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------
    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        return self.request("GET", url, headers=headers, max_bytes=max_bytes)

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        merged = {"Content-Type": "application/json"}
        if headers:
            merged.update(headers)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.request("POST", url, body=body, headers=merged, max_bytes=max_bytes)

    # ------------------------------------------------------------------
    # Core request loop
    # ------------------------------------------------------------------
    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        wait = self._last_request + self.delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _sleep_backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay: float | None = None
        if retry_after:
            try:
                delay = float(retry_after.strip())
            except ValueError:
                delay = None
        if delay is None:
            delay = self.backoff_base * (2 ** (attempt - 1)) + random.uniform(0, 0.35)
        time.sleep(max(0.0, min(self.max_backoff, delay)))

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        base_headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "en",
            "Accept-Encoding": "gzip, deflate",
        }
        if headers:
            base_headers.update(headers)
        last_error = "request failed"
        last_status = 0
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            self.request_count += 1
            req = urllib.request.Request(url, data=body, headers=base_headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = int(getattr(resp, "status", resp.getcode()))
                    raw = self._read_body(resp, max_bytes)
                    payload = self._decode_body(raw, resp.headers.get("Content-Encoding"))
                    return HttpResponse(
                        status=status,
                        url=resp.geturl() or url,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=payload,
                    )
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                last_status = status
                try:
                    raw = exc.read()
                except Exception:
                    raw = b""
                payload = self._decode_body(raw, exc.headers.get("Content-Encoding") if exc.headers else None)
                error = f"HTTP {status}"
                if status in RETRYABLE_STATUSES and attempt < self.max_retries:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    logger.warning("%s %s -> HTTP %s, retry %d/%d", method, url, status, attempt, self.max_retries)
                    self._sleep_backoff(attempt, retry_after)
                    last_error = error
                    continue
                return HttpResponse(
                    status=status,
                    url=url,
                    headers={k.lower(): v for k, v in exc.headers.items()} if exc.headers else {},
                    body=payload,
                    error=error if status >= 400 else None,
                )
            except _BodyTooLarge as exc:
                return HttpResponse(status=413, url=url, headers={}, body=b"", error=str(exc))
            except (
                urllib.error.URLError,
                socket.timeout,
                TimeoutError,
                ConnectionError,
                http.client.HTTPException,
                OSError,
            ) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                last_status = 0
                if attempt < self.max_retries:
                    logger.warning("%s %s -> %s, retry %d/%d", method, url, last_error, attempt, self.max_retries)
                    self._sleep_backoff(attempt)
                    continue
            except ValueError as exc:
                return HttpResponse(status=0, url=url, headers={}, body=b"", error=f"Invalid URL: {exc}")
        return HttpResponse(status=last_status, url=url, headers={}, body=b"", error=last_error)

    @staticmethod
    def _read_body(resp, max_bytes: int | None) -> bytes:
        if max_bytes is None:
            return resp.read()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _BodyTooLarge(f"response exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _decode_body(raw: bytes, content_encoding: str | None) -> bytes:
        if not raw or not content_encoding:
            return raw
        enc = content_encoding.strip().lower()
        try:
            if enc == "gzip":
                return gzip.decompress(raw)
            if enc == "deflate":
                try:
                    return zlib.decompress(raw)
                except zlib.error:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
        except (OSError, zlib.error):
            return raw
        return raw


class _BodyTooLarge(Exception):
    pass
