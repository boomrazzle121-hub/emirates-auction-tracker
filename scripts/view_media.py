"""Local viewer for the private permanent Emirates Auction archive.

Serves an HTML index of archived covers and documents from the authoritative
`state/ea.sqlite` on Backblaze B2, and redirects each click to a freshly signed
(short-lived) B2 URL. The bucket stays private; the stored files stay forever.

Usage:
    python scripts/view_media.py                 # http://127.0.0.1:8765/
    python scripts/view_media.py --port 9000

Credentials come from SECRETS.local.md (gitignored) or S3_* environment
variables. Nothing in the repository or the bucket is modified.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS_FILE = ROOT / "SECRETS.local.md"
S3_KEYS = (
    "S3_BUCKET",
    "S3_ENDPOINT",
    "S3_REGION",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
)
DB_KEY = "state/ea.sqlite"


def load_config() -> dict[str, str]:
    cfg = {k: os.environ.get(k, "") for k in S3_KEYS}
    if SECRETS_FILE.is_file():
        for line in SECRETS_FILE.read_text(encoding="utf-8-sig").splitlines():
            m = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(\S+)\s*$", line)
            if m and m.group(1) in cfg and not cfg[m.group(1)]:
                cfg[m.group(1)] = m.group(2)
    missing = [k for k, v in cfg.items() if not v]
    if missing:
        raise SystemExit(f"Missing B2 configuration: {', '.join(missing)}")
    return cfg


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signed_url(cfg: dict[str, str], key: str, expires: int = 3600) -> str:
    """S3 SigV4 query-authenticated GET URL for a private B2 object."""
    base = cfg["S3_ENDPOINT"].rstrip("/")
    url = f"{base}/{cfg['S3_BUCKET']}/{urllib.parse.quote(key, safe='/')}"
    parts = urllib.parse.urlsplit(url)
    now = dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    scope = f"{date_stamp}/{cfg['S3_REGION']}/s3/aws4_request"
    query = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{cfg['S3_ACCESS_KEY_ID']}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in sorted(query.items())
    )
    canonical_request = "\n".join(
        [
            "GET",
            urllib.parse.quote(parts.path or "/", safe="/-_.~"),
            canonical_query,
            f"host:{parts.netloc}\n",
            "host",
            "UNSIGNED-PAYLOAD",
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    k_date = _sign(("AWS4" + cfg["S3_SECRET_ACCESS_KEY"]).encode(), date_stamp)
    k_region = _sign(k_date, cfg["S3_REGION"])
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{url}?{canonical_query}&X-Amz-Signature={signature}"


def _sigv4_get(cfg: dict[str, str], key: str) -> bytes:
    url = signed_url(cfg, key, expires=120)
    with urllib.request.urlopen(url, timeout=120) as resp:
        return resp.read()


def download_db(cfg: dict[str, str], dest: Path) -> str:
    """Fetch a fresh copy of state/ea.sqlite, verify it, return latest observation time."""
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(_sigv4_get(cfg, DB_KEY))
    con = sqlite3.connect(str(tmp))
    try:
        if con.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("database integrity check failed")
        row = con.execute("select max(observed_at) from observations").fetchone()
    finally:
        con.close()
    tmp.replace(dest)
    return row[0] or "unknown"


def time_age(path: Path) -> float:
    return max(0.0, time.time() - path.stat().st_mtime)


def query_rows(db: Path, q: str = "", family: str = "", status: str = "", limit: int = 400) -> list[dict]:
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    where = ["a.status='downloaded'", "a.stored_path IS NOT NULL"]
    args: list = []
    if q:
        where.append("(i.title LIKE ? OR i.description LIKE ? OR a.title LIKE ? OR i.plate_number LIKE ? OR i.emirate LIKE ?)")
        needle = f"%{q.strip()}%"
        args.extend([needle] * 5)
    if family:
        where.append("i.family = ?")
        args.append(family)
    if status and status != "all":
        where.append("i.status = ?")
        args.append(status)
    sql = f"""
        SELECT a.id AS asset_id, a.kind, a.position, a.title AS asset_title,
               a.bytes, a.stored_path, i.id AS item_id, i.family, i.status,
               i.title, i.price_str, i.emirate, i.plate_code, i.plate_number,
               i.url, i.description
        FROM assets a JOIN items i ON i.id = a.item_id
        WHERE {' AND '.join(where)}
        ORDER BY CASE i.status WHEN 'active' THEN 0 ELSE 1 END,
                 CASE i.family WHEN 'properties' THEN 0 WHEN 'rentals' THEN 1 ELSE 2 END,
                 i.id DESC, a.kind, a.position
        LIMIT ?
    """
    args.append(limit)
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def render_page(rows: list[dict], q: str, family: str, status: str, latest: str, limit: int) -> str:
    e = html.escape
    options = "".join(
        f'<option value="{v}"{" selected" if v == family else ""}>{label}</option>'
        for v, label in [
            ("", "all families"),
            ("properties", "properties"),
            ("rentals", "rentals"),
            ("plates_online", "plates_online"),
            ("plates_buy_now", "plates_buy_now"),
            ("vehicles", "vehicles"),
            ("surplus", "surplus"),
        ]
    )
    statuses = "".join(
        f'<option value="{v}"{" selected" if v == status else ""}>{label}</option>'
        for v, label in [("active", "active"), ("all", "all"), ("ended", "ended")]
    )
    cards = []
    for r in rows:
        title = r["title"] or "(untitled)"
        ident = " ".join(x for x in [r["emirate"], r["plate_code"], r["plate_number"]] if x)
        tag = f'<span class="tag">{e(ident)}</span>' if ident else ""
        price = f'<span class="price">AED {e(r["price_str"])}</span>' if r["price_str"] else ""
        desc = (r["description"] or "").replace("\n", " ").strip()
        link = f'<a href="{e(r["url"])}" target="_blank" rel="noopener">source ↗</a>' if r["url"] else ""
        if r["kind"] == "image":
            body = (
                f'<a href="/asset/{r["asset_id"]}" target="_blank" rel="noopener">'
                f'<img src="/asset/{r["asset_id"]}" alt="cover"></a>'
            )
        else:
            size = f'{r["bytes"] / 1024:.0f} KB' if r["bytes"] else ""
            body = (
                f'<a class="doc" href="/asset/{r["asset_id"]}" target="_blank" rel="noopener">'
                f'📄 {e(r["asset_title"] or "document")} <small>{size}</small></a>'
            )
        cards.append(
            f'<div class="card">{body}<div class="meta">{e(r["family"])} · {e(r["status"])} {tag} {price}</div>'
            f'<b>{e(title)}</b> {link}'
            + (f'<p>{e(desc[:240])}</p>' if desc else "")
            + "</div>"
        )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Emirates Auction archive (local viewer)</title>
<style>
body{{font:15px system-ui,sans-serif;background:#111418;color:#e8edf2;margin:0;padding:20px}}
h1{{font-size:20px;margin:0 0 6px}} .sub{{color:#9aa6b2;font-size:13px;margin-bottom:16px}}
form{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}}
input,select,button{{font:inherit;padding:8px 10px;border:1px solid #3a4654;border-radius:6px;background:#1b2027;color:#e8edf2}}
input{{min-width:240px}} button{{background:#2563eb;border-color:#2563eb;cursor:pointer}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}}
.card{{background:#1b2027;border:1px solid #2d3743;border-radius:8px;padding:12px}}
.card img{{width:100%;height:150px;object-fit:cover;border-radius:5px;background:#0c0f13}}
.doc{{display:block;padding:14px 8px;background:#222b35;border-radius:5px;text-decoration:none;color:#93c5fd;font-weight:600}}
.meta{{color:#9aa6b2;font-size:12px;margin:8px 0 4px}} .tag{{color:#fbbf24}} .price{{color:#4ade80}}
p{{color:#c7d0da;font-size:12px;line-height:1.4;margin:6px 0 0}} a{{color:#93c5fd}}
</style></head><body>
<h1>Emirates Auction permanent archive</h1>
<div class="sub">Private B2 bucket · files kept forever · signed links are temporary · latest observation: {e(latest)} · {len(rows)} shown (limit {limit})</div>
<form method="get"><input name="q" value="{e(q)}" placeholder="search title, description, plate, emirate, document">
<select name="family">{options}</select><select name="status">{statuses}</select>
<button type="submit">Filter</button></form>
<div class="grid">{''.join(cards) or '<p>No archived assets match.</p>'}</div>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    cfg: dict[str, str]
    db: Path
    latest: str
    cache_minutes: int = 60
    db_lock = threading.Lock()

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[viewer] " + (fmt % args) + "\n")

    def _maybe_refresh(self) -> None:
        if time_age(self.db) < self.cache_minutes * 60:
            return
        if not self.db_lock.acquire(blocking=False):
            return
        try:
            if time_age(self.db) < self.cache_minutes * 60:
                return
            new_path = self.db.with_name(f"ea-{int(time.time())}.sqlite")
            latest = download_db(self.cfg, new_path)
            old, Handler.db, Handler.latest = self.db, new_path, latest
            try:
                Path(old).unlink()
            except OSError:
                pass
            sys.stderr.write(f"[viewer] refreshed archive DB, latest observation {latest}\n")
        except Exception as exc:  # keep serving the cached copy on failure
            sys.stderr.write(f"[viewer] refresh failed, serving cached DB: {exc}\n")
        finally:
            self.db_lock.release()

    def do_GET(self) -> None:
        self._maybe_refresh()
        parts = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parts.query)
        if parts.path.startswith("/asset/"):
            raw = parts.path[len("/asset/") :]
            if not raw.isdigit():
                self.send_error(400, "bad asset id")
                return
            con = sqlite3.connect(str(self.db))
            try:
                row = con.execute(
                    "SELECT stored_path FROM assets WHERE id=? AND status='downloaded' AND stored_path IS NOT NULL",
                    (int(raw),),
                ).fetchone()
            finally:
                con.close()
            if not row:
                self.send_error(404, "asset not archived")
                return
            self.send_response(302)
            self.send_header("Location", signed_url(self.cfg, row[0]))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if parts.path == "/health":
            payload = json.dumps({"ok": True, "latest_observation": self.latest}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        q = (params.get("q") or [""])[0]
        family = (params.get("family") or [""])[0]
        status = (params.get("status") or ["active"])[0]
        limit = min(1000, max(1, int((params.get("limit") or ["400"])[0])))
        rows = query_rows(self.db, q, family, status, limit)
        page = render_page(rows, q, family, status, self.latest, limit).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--cache-minutes", type=int, default=60)
    ap.add_argument("--db", type=Path, default=Path(tempfile.gettempdir()) / "ea-viewer" / "ea.sqlite")
    args = ap.parse_args()
    cfg = load_config()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    if args.db.is_file() and time_age(args.db) < args.cache_minutes * 60:
        con = sqlite3.connect(str(args.db))
        try:
            row = con.execute("select max(observed_at) from observations").fetchone()
            latest = row[0] if row and row[0] else "unknown"
            cached = True
        finally:
            con.close()
    else:
        latest = download_db(cfg, args.db)
        cached = False
    print(f"archive DB ready ({'cached' if cached else 'downloaded'}), latest observation {latest}", flush=True)
    Handler.cfg, Handler.db, Handler.latest = cfg, args.db, latest
    Handler.cache_minutes = args.cache_minutes
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Open http://{args.host}:{args.port}/  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
