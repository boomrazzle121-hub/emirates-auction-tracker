"""Local viewer for the private permanent Emirates Auction archive.

Renders a conventional item-centric website (categories, emirate filters,
sorting like Emirates Auction, lot pages that own their description, documents
and cover) from the authoritative `state/ea.sqlite` on Backblaze B2. Covers and
PDFs are served through short-lived signed B2 URLs; the bucket stays private
and the stored files stay forever.

Usage:
    python scripts/view_media.py                   # http://127.0.0.1:8765/
    python scripts/view_media.py --port 9000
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
import traceback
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
PAGE_SIZE = 24

# Official UAE emirate order, matching the labels Emirates Auction uses.
EMIRATES = (
    "Abu Dhabi",
    "Dubai",
    "Sharjah",
    "Ajman",
    "Umm Al Quwain",
    "Ras Al Khaimah",
    "Fujairah",
)

# Mirrors ea_tracker.config.AUCTION_TYPE_LABELS (viewer stays standalone).
TYPE_LABELS = {
    4: "Vehicles & Machinery",
    33: "Machinery (legacy)",
    50: "Vehicles - Physical",
    53: "Classic Cars",
    9: "Properties",
    5: "General Items",
    38: "Horses",
    39: "Spaces For Rent",
    40: "Jewellery & Watches",
    41: "General Items (Dubai Police)",
    45: "Expo 2020 Dubai",
    48: "DIFC",
    52: "Berth Leasing",
    59: "Dubai Customs",
    60: "Emirates Post",
    61: "Dubai Dates",
    64: "General Items (Abu Dhabi Police)",
    65: "Ships & Barges",
    68: "General Items (FJEO)",
    1: "Abu Dhabi Plates",
    2: "Abu Dhabi Plates (Physical)",
    7: "Umm Al Quwain Plates",
    12: "Fujairah Plates",
    14: "Fujairah Plates Buy Now",
    15: "Ras Al Khaimah Plates",
    16: "Ras Al Khaimah Plates Buy Now",
    18: "Umm Al Quwain Plates Buy Now",
    21: "Sharjah Plates",
    22: "Sharjah Plates (Physical)",
    23: "Sharjah Plates Buy Now",
    25: "Ajman Plates",
    27: "Ajman Plates Buy Now",
    28: "Ajman Plates (Physical)",
    46: "Dubai Plates",
    47: "Jet Ski Plates",
    58: "UAE Plates",
    10: "Etisalat Plans (Physical)",
    11: "Etisalat Premium Packages",
    17: "Etisalat Plans Buy Now",
    63: "Emirates Skywards Memberships",
    122: "Etisalat #Tag",
    123: "Etisalat #Tag (Physical)",
    124: "Etisalat #Tag Buy Now",
}
TYPE_GROUPS = (
    ("Properties", (9,)),
    ("Spaces For Rent", (39,)),
    ("Number Plates", (1, 2, 7, 12, 14, 15, 16, 18, 21, 22, 23, 25, 27, 28, 46, 47, 58)),
    ("Vehicles & Machinery", (4, 33, 50, 53)),
    ("General Items & Special Auctions", (5, 38, 40, 41, 45, 48, 52, 59, 60, 61, 64, 65, 68)),
    ("Other", (10, 11, 17, 63, 122, 123, 124)),
)

DOCS_EXISTS = (
    "EXISTS (SELECT 1 FROM assets a WHERE a.item_id = i.id AND a.kind = 'document' AND a.status = 'downloaded')"
)
SECTIONS = (
    ("all", "All items", None),
    ("properties", "Properties", "i.family = 'properties'"),
    ("rentals", "Spaces For Rent", "i.family = 'rentals'"),
    ("plates", "Number Plates", "i.family LIKE 'plates%'"),
    ("vehicles", "Vehicles & Machinery", "i.family = 'vehicles'"),
    ("surplus", "General Items", "i.family = 'surplus'"),
    ("documents", "With Documents", DOCS_EXISTS),
)
SECTION_BY_KEY = {key: (label, cond) for key, label, cond in SECTIONS}
SORT_LABELS = {
    "auction": "Emirates Auction order",
    "ending": "Ending soonest",
    "newest": "Newest first",
    "price_asc": "Price: low to high",
    "price_desc": "Price: high to low",
    "title": "Title A–Z",
}


# --------------------------------------------------------------------------- B2 access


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
    return (row[0] if row and row[0] else "unknown")


def time_age(path: Path) -> float:
    return max(0.0, time.time() - path.stat().st_mtime)


def _out(msg: str) -> None:
    if sys.stdout is not None:
        print(msg, flush=True)


def _err(msg: str) -> None:
    if sys.stderr is not None:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()


# --------------------------------------------------------------------------- helpers


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def fmt_dt(value, with_time: bool = True) -> str:
    """ISO UTC timestamp -> Dubai local time (UTC+4), e.g. '04 Jan 2027, 17:00'."""
    if not value:
        return "—"
    s = str(value)
    try:
        d = dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
        d = d.astimezone(dt.timezone(dt.timedelta(hours=4)))
        return d.strftime("%d %b %Y, %H:%M" if with_time else "%d %b %Y")
    except ValueError:
        return s


def fmt_size(n) -> str:
    if not n:
        return "—"
    n = int(n)
    if n >= 1048576:
        return f"{n / 1048576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def type_label(tid) -> str:
    try:
        tid = int(tid)
    except (TypeError, ValueError):
        return str(tid)
    return TYPE_LABELS.get(tid, f"Auction type {tid}")


def plate_text(it: dict) -> str:
    return " ".join(p for p in (it.get("plate_code"), it.get("plate_number")) if p)


def item_title(it: dict) -> str:
    fam = it.get("family") or ""
    if fam.startswith("plates") and plate_text(it):
        return f"Plate {plate_text(it)}"
    return (it.get("title") or "(untitled)").strip()


def item_section_key(it: dict) -> str:
    fam = it.get("family") or ""
    if fam == "properties":
        return "properties"
    if fam == "rentals":
        return "rentals"
    if fam.startswith("plates"):
        return "plates"
    if fam == "vehicles":
        return "vehicles"
    if fam == "surplus":
        return "surplus"
    return "all"


def price_value(it: dict) -> tuple[float | None, str]:
    if it.get("status") != "active" and it.get("final_price") is not None:
        try:
            return float(it["final_price"]), "Final price"
        except (TypeError, ValueError):
            pass
    if it.get("current_price") is not None:
        try:
            return float(it["current_price"]), ("Current price" if it.get("status") == "active" else "Last price")
        except (TypeError, ValueError):
            pass
    return None, ""


def price_display(it: dict) -> str:
    value, _ = price_value(it)
    if value is not None:
        return f"{value:,.0f}"
    return (it.get("price_str") or "").strip() or "—"


def price_line(it: dict) -> str:
    text = price_display(it)
    return f"AED {text}" if text != "—" else "Price not listed"


def status_badge(it: dict) -> str:
    st = (it.get("status") or "").lower()
    out = f'<span class="badge {esc(st)}">{esc(st.title() or "Unknown")}</span>'
    if it.get("is_buy_now"):
        out += ' <span class="badge buy">Buy Now</span>'
    return out


def item_date_line(it: dict) -> str:
    if it.get("status") == "active" and it.get("ends_at"):
        return "Ends " + fmt_dt(it["ends_at"], with_time=False)
    if it.get("ended_at"):
        return "Ended " + fmt_dt(it["ended_at"], with_time=False)
    if it.get("ends_at"):
        return "Ends " + fmt_dt(it["ends_at"], with_time=False)
    return ""


def item_meta(it: dict) -> str:
    parts: list[str] = []
    if (it.get("family") or "").startswith("plates"):
        if it.get("emirate"):
            parts.append(it["emirate"])
        parts.append(type_label(it.get("auction_type_id")))
    else:
        if it.get("emirate"):
            parts.append(it["emirate"])
        if it.get("subtitle"):
            parts.append(it["subtitle"])
        elif it.get("location"):
            parts.append(it["location"])
        else:
            parts.append(type_label(it.get("auction_type_id")))
    return " · ".join(dict.fromkeys(p for p in parts if p))


# --------------------------------------------------------------------------- queries

STATUS_RANK = "CASE i.status WHEN 'active' THEN 0 WHEN 'ended' THEN 1 ELSE 2 END"
CAT_RANK = (
    "CASE WHEN i.family = 'properties' THEN 1 WHEN i.family = 'rentals' THEN 2 "
    "WHEN i.family LIKE 'plates%' THEN 3 WHEN i.family = 'vehicles' THEN 4 "
    "WHEN i.family = 'surplus' THEN 5 ELSE 6 END"
)
EMIRATE_RANK = (
    "CASE i.emirate WHEN 'Abu Dhabi' THEN 1 WHEN 'Dubai' THEN 2 WHEN 'Sharjah' THEN 3 "
    "WHEN 'Ajman' THEN 4 WHEN 'Umm Al Quwain' THEN 5 WHEN 'Ras Al Khaimah' THEN 6 "
    "WHEN 'Fujairah' THEN 7 ELSE 8 END"
)


def order_clause(sort: str) -> str:
    if sort == "ending":
        return (
            f"{STATUS_RANK}, CASE WHEN i.status = 'active' THEN IFNULL(i.ends_at, '9999') ELSE '' END, "
            "CASE WHEN i.status <> 'active' THEN IFNULL(i.ended_at, '') ELSE '' END DESC, i.id DESC"
        )
    if sort == "newest":
        return "i.first_seen_at DESC, i.id DESC"
    if sort == "price_asc":
        return (
            "CASE WHEN COALESCE(i.current_price, i.final_price) IS NULL THEN 1 ELSE 0 END, "
            "COALESCE(i.current_price, i.final_price) ASC, i.id DESC"
        )
    if sort == "price_desc":
        return (
            "CASE WHEN COALESCE(i.current_price, i.final_price) IS NULL THEN 1 ELSE 0 END, "
            "COALESCE(i.current_price, i.final_price) DESC, i.id DESC"
        )
    if sort == "title":
        return "i.title COLLATE NOCASE ASC, i.id ASC"
    # Emirates Auction order: category, active before ended, plates by
    # emirate → code → number, then ending soonest; ended by most recent end.
    return (
        f"{CAT_RANK}, {STATUS_RANK}, "
        f"CASE WHEN i.family LIKE 'plates%' THEN {EMIRATE_RANK} ELSE 0 END, "
        "CASE WHEN i.family LIKE 'plates%' THEN IFNULL(i.plate_code, '') ELSE '' END, "
        "CASE WHEN i.family LIKE 'plates%' THEN CAST(i.plate_number AS INTEGER) ELSE 0 END, "
        "CASE WHEN i.family LIKE 'plates%' THEN IFNULL(i.plate_number, '') ELSE '' END, "
        "CASE WHEN i.status = 'active' THEN IFNULL(i.ends_at, '9999') ELSE '' END, "
        "CASE WHEN i.status <> 'active' THEN IFNULL(i.ended_at, '') ELSE '' END DESC, i.id DESC"
    )


def clean_params(params: dict) -> dict:
    q = (params.get("q") or [""])[0].strip()[:120]
    section = (params.get("section") or ["all"])[0]
    if section not in SECTION_BY_KEY:
        section = "all"
    emirate = (params.get("emirate") or [""])[0]
    if emirate not in EMIRATES:
        emirate = ""
    raw_type = (params.get("type") or [""])[0]
    type_id = int(raw_type) if raw_type.isdigit() else None
    status = (params.get("status") or ["all"])[0]
    if status not in ("all", "active", "ended", "removed"):
        status = "all"
    has_docs = (params.get("has_docs") or [""])[0] in ("1", "true", "on")
    sort = (params.get("sort") or ["auction"])[0]
    if sort not in SORT_LABELS:
        sort = "auction"
    raw_page = (params.get("page") or ["1"])[0]
    page = max(1, int(raw_page)) if raw_page.isdigit() else 1
    return {
        "q": q,
        "section": section,
        "emirate": emirate,
        "type_id": type_id,
        "status": status,
        "has_docs": has_docs,
        "sort": sort,
        "page": page,
    }


def make_url(p: dict, **overrides) -> str:
    d = {
        "q": p["q"],
        "section": p["section"],
        "emirate": p["emirate"],
        "type": str(p["type_id"]) if p["type_id"] is not None else "",
        "status": p["status"],
        "has_docs": "1" if p["has_docs"] else "",
        "sort": p["sort"],
        "page": str(p["page"]),
    }
    for k, v in overrides.items():
        d[k] = "" if v is None else str(v)
    if d.get("status") == "all":
        d.pop("status", None)
    if d.get("sort") == "auction":
        d.pop("sort", None)
    if d.get("section") == "all":
        d.pop("section", None)
    if d.get("page") in ("1", "", None):
        d.pop("page", None)
    clean = {k: v for k, v in d.items() if v not in ("", None)}
    qs = urllib.parse.urlencode(clean)
    return "/" + (("?" + qs) if qs else "")


def build_where(p: dict, include_section: bool = True) -> tuple[list[str], list]:
    conds: list[str] = []
    args: list = []
    if p["q"]:
        like = f"%{p['q']}%"
        conds.append(
            "(i.title LIKE ? OR IFNULL(i.subtitle,'') LIKE ? OR IFNULL(i.description,'') LIKE ? "
            "OR IFNULL(i.plate_number,'') LIKE ? OR IFNULL(i.plate_code,'') LIKE ? "
            "OR IFNULL(i.emirate,'') LIKE ? OR IFNULL(i.make,'') LIKE ? OR IFNULL(i.model,'') LIKE ? "
            "OR CAST(i.lot_id AS TEXT) LIKE ? "
            "OR EXISTS (SELECT 1 FROM assets a WHERE a.item_id = i.id AND a.title LIKE ?))"
        )
        args.extend([like] * 10)
    if p["emirate"]:
        conds.append("i.emirate = ?")
        args.append(p["emirate"])
    if p["type_id"] is not None:
        conds.append("i.auction_type_id = ?")
        args.append(p["type_id"])
    if p["status"] != "all":
        conds.append("i.status = ?")
        args.append(p["status"])
    if p["has_docs"]:
        conds.append(DOCS_EXISTS)
    if include_section:
        _, cond = SECTION_BY_KEY[p["section"]]
        if cond:
            conds.append(cond)
    return conds, args


def tab_counts(con: sqlite3.Connection, p: dict) -> dict[str, int]:
    conds, args = build_where(p, include_section=False)
    exprs = []
    for key, _label, cond in SECTIONS:
        exprs.append("COUNT(*)" if cond is None else f"COALESCE(SUM(CASE WHEN {cond} THEN 1 ELSE 0 END), 0)")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    row = con.execute(f"SELECT {', '.join(exprs)} FROM items i{where}", args).fetchone()
    return {key: int(v or 0) for (key, _label, _cond), v in zip(SECTIONS, row)}


def list_items(con: sqlite3.Connection, p: dict):
    conds, args = build_where(p)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    total = int(con.execute(f"SELECT COUNT(*) FROM items i{where}", args).fetchone()[0])
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(p["page"], pages)
    rows = con.execute(
        f"""SELECT i.*,
              (SELECT COUNT(*) FROM assets a WHERE a.item_id = i.id AND a.kind = 'document' AND a.status = 'downloaded') AS docs_downloaded,
              (SELECT a.id FROM assets a WHERE a.item_id = i.id AND a.kind = 'image' AND a.status = 'downloaded'
                ORDER BY a.position, a.id LIMIT 1) AS cover_asset_id
            FROM items i{where}
            ORDER BY {order_clause(p['sort'])}
            LIMIT ? OFFSET ?""",
        [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE],
    ).fetchall()
    return [dict(r) for r in rows], total, page, pages


def doc_titles_for(con: sqlite3.Connection, item_ids: list[int]) -> dict[int, list[str]]:
    if not item_ids:
        return {}
    qmarks = ",".join("?" for _ in item_ids)
    out: dict[int, list[str]] = {}
    for r in con.execute(
        f"""SELECT item_id, title FROM assets
            WHERE kind = 'document' AND status = 'downloaded' AND item_id IN ({qmarks})
            ORDER BY item_id, position, id""",
        item_ids,
    ):
        t = (r["title"] or "").strip()
        if t and t not in out.setdefault(int(r["item_id"]), []):
            out[int(r["item_id"])].append(t)
    return out


# --------------------------------------------------------------------------- rendering


def tabs_html(active_key: str, counts: dict[str, int] | None = None, p: dict | None = None) -> str:
    items = []
    for key, label, _cond in SECTIONS:
        n = f'<span class="count">{counts[key]}</span>' if counts is not None else ""
        if p is not None:
            href = make_url(p, section=key, page=1)
        else:
            href = "/" if key == "all" else f"/?section={key}"
        cls = "tab active" if key == active_key else "tab"
        items.append(f'<a class="{cls}" href="{esc(href)}">{esc(label)}{n}</a>')
    return f'<div class="tabs"><div class="wrap tabs-inner">{"".join(items)}</div></div>'


def hidden_inputs(p: dict | None) -> str:
    if not p:
        return ""
    out = []
    pairs = (
        ("section", p["section"] if p["section"] != "all" else ""),
        ("emirate", p["emirate"]),
        ("type", p["type_id"]),
        ("status", p["status"] if p["status"] != "all" else ""),
        ("has_docs", "1" if p["has_docs"] else ""),
        ("sort", p["sort"] if p["sort"] != "auction" else ""),
    )
    for name, val in pairs:
        if val not in ("", None):
            out.append(f'<input type="hidden" name="{name}" value="{esc(val)}">')
    return "".join(out)


BASE_CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; font-size: 15px; line-height: 1.5; color: #1f2937; background: #f3f4f6; }
a { color: #1d4ed8; text-decoration: none; }
a:hover { text-decoration: underline; }
.wrap { max-width: 1200px; margin: 0 auto; padding: 0 20px; }
.topbar { background: #fff; border-bottom: 1px solid #e5e7eb; }
.header-inner { display: flex; align-items: center; justify-content: space-between; gap: 20px; padding-top: 14px; padding-bottom: 14px; flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 10px; color: #111827; font-weight: 700; font-size: 19px; line-height: 1.2; }
.brand:hover { text-decoration: none; }
.brand-mark { display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px; border-radius: 6px; background: #1d4ed8; color: #fff; font-size: 15px; font-weight: 700; letter-spacing: .5px; }
.brand small { display: block; font-size: 12px; font-weight: 400; color: #6b7280; }
.search { display: flex; gap: 8px; flex: 1; max-width: 500px; min-width: 240px; }
.search input { flex: 1; padding: 9px 12px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 14px; background: #fff; color: #111827; }
.search button, .btn { padding: 9px 16px; border: 1px solid #1d4ed8; border-radius: 6px; background: #1d4ed8; color: #fff; font-size: 14px; cursor: pointer; }
.search button:hover, .btn:hover, a.btn:hover { background: #1e40af; text-decoration: none; color: #fff; }
a.btn { display: inline-block; color: #fff; }
.tabs { background: #fff; border-bottom: 1px solid #e5e7eb; }
.tabs-inner { display: flex; flex-wrap: wrap; gap: 0 2px; }
.tab { display: inline-flex; align-items: center; gap: 6px; padding: 12px 10px 10px; color: #4b5563; font-size: 14px; border-bottom: 2px solid transparent; white-space: nowrap; }
.tab:hover { color: #1d4ed8; text-decoration: none; }
.tab.active { color: #1d4ed8; border-bottom-color: #1d4ed8; font-weight: 600; }
.tab .count { font-size: 12px; color: #6b7280; background: #f3f4f6; border-radius: 10px; padding: 1px 7px; font-weight: 400; }
main { padding-top: 20px; padding-bottom: 40px; }
.panel { background: #fff; border: 1px solid #e5e7eb; border-radius: 8px; }
.filters { padding: 14px 16px; margin-bottom: 16px; }
.filter-grid { display: flex; flex-wrap: wrap; gap: 12px 16px; align-items: flex-end; }
.filter-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #6b7280; }
.filter-grid select { padding: 8px 10px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 14px; background: #fff; color: #111827; min-width: 140px; }
.filter-grid label.check { flex-direction: row; align-items: center; gap: 6px; font-size: 14px; color: #374151; padding-bottom: 8px; }
.filter-actions { display: flex; align-items: center; gap: 10px; padding-bottom: 1px; }
.reset-link { font-size: 14px; }
.results-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; margin-bottom: 12px; color: #4b5563; font-size: 14px; flex-wrap: wrap; }
.results-head strong { color: #111827; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(232px, 1fr)); gap: 16px; }
.card { display: flex; flex-direction: column; background: #fff; border: 1px solid #e5e7eb; border-radius: 8px; overflow: hidden; color: inherit; }
.card:hover { border-color: #bfdbfe; box-shadow: 0 2px 10px rgba(15, 23, 42, .08); text-decoration: none; }
.thumb { width: 100%; height: 150px; object-fit: cover; background: #e5e7eb; display: block; }
.thumb.placeholder { display: flex; align-items: center; justify-content: center; color: #6b7280; font-size: 13px; text-align: center; padding: 10px; background: #eef1f5; }
.card-body { padding: 12px 12px 14px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.card-title { font-size: 15px; font-weight: 600; color: #111827; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.card-sub { font-size: 13px; color: #6b7280; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.card-price { font-size: 16px; font-weight: 700; color: #1d4ed8; margin-top: auto; }
.card-foot { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 12px; color: #6b7280; flex-wrap: wrap; }
.badge { display: inline-block; font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 999px; text-transform: uppercase; letter-spacing: .3px; white-space: nowrap; }
.badge.active { background: #dcfce7; color: #166534; }
.badge.ended { background: #e5e7eb; color: #4b5563; }
.badge.removed { background: #fee2e2; color: #991b1b; }
.badge.buy { background: #ffedd5; color: #9a3412; }
.badge.docs { background: #dbeafe; color: #1e40af; }
.table-wrap { overflow-x: auto; background: #fff; border: 1px solid #e5e7eb; border-radius: 8px; }
table.data { width: 100%; border-collapse: collapse; font-size: 14px; }
table.data th { text-align: left; padding: 10px 12px; font-size: 12px; text-transform: uppercase; letter-spacing: .3px; color: #6b7280; background: #f9fafb; border-bottom: 1px solid #e5e7eb; white-space: nowrap; }
table.data td { padding: 10px 12px; border-bottom: 1px solid #f0f1f3; vertical-align: middle; }
table.data tr:last-child td { border-bottom: 0; }
table.data tbody tr:hover td { background: #f9fafb; }
.right { text-align: right; }
.muted { color: #6b7280; }
.small { font-size: 13px; }
.empty { background: #fff; border: 1px dashed #d1d5db; border-radius: 8px; padding: 36px 20px; text-align: center; color: #4b5563; }
.empty p { margin: 0 0 10px; }
.pager { display: flex; gap: 6px; justify-content: center; align-items: center; margin-top: 22px; flex-wrap: wrap; font-size: 14px; }
.pager a, .pager span { padding: 7px 11px; border: 1px solid #d1d5db; border-radius: 6px; background: #fff; color: #374151; }
.pager a:hover { background: #f3f4f6; text-decoration: none; }
.pager .current { background: #1d4ed8; border-color: #1d4ed8; color: #fff; font-weight: 600; }
.pager .disabled { color: #9ca3af; background: #f9fafb; }
.breadcrumb { font-size: 13px; color: #6b7280; margin-bottom: 14px; }
.breadcrumb a { color: #4b5563; }
.detail-grid { display: grid; grid-template-columns: minmax(0, 1fr) 340px; gap: 20px; align-items: start; }
@media (max-width: 860px) { .detail-grid { grid-template-columns: 1fr; } }
.detail-main { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.detail-side { display: flex; flex-direction: column; gap: 16px; }
.panel-body { padding: 16px 18px; }
.panel-head { padding: 18px 18px 14px; border-bottom: 1px solid #f0f1f3; }
h1 { margin: 0; font-size: 22px; line-height: 1.3; color: #111827; }
.subtitle { margin-top: 4px; color: #6b7280; font-size: 14px; }
.cover-box { padding: 16px 18px 0; }
.cover { display: block; width: 100%; max-width: 360px; height: auto; border: 1px solid #e5e7eb; border-radius: 6px; background: #eef1f5; }
.section-title { font-size: 16px; font-weight: 700; color: #111827; margin: 0 0 10px; }
.description { white-space: pre-wrap; font-size: 14px; line-height: 1.65; color: #374151; word-break: break-word; }
.big-price { font-size: 26px; font-weight: 700; color: #1d4ed8; margin: 2px 0 10px; }
.badges { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }
.facts { margin: 0 0 14px; display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; font-size: 14px; }
.facts dt { color: #6b7280; }
.facts dd { margin: 0; font-weight: 600; color: #111827; text-align: right; }
.btn-primary { display: block; text-align: center; padding: 10px 14px; background: #1d4ed8; color: #fff; border-radius: 6px; font-weight: 600; font-size: 14px; }
.btn-primary:hover { background: #1e40af; text-decoration: none; color: #fff; }
table.kv { width: 100%; border-collapse: collapse; font-size: 14px; }
table.kv th { text-align: left; font-weight: 400; color: #6b7280; padding: 6px 0; vertical-align: top; width: 42%; }
table.kv td { text-align: right; padding: 6px 0; color: #111827; word-break: break-word; }
.doc-open { display: inline-block; padding: 5px 12px; border: 1px solid #1d4ed8; border-radius: 6px; color: #1d4ed8; font-size: 13px; font-weight: 600; white-space: nowrap; }
.doc-open:hover { background: #eff6ff; text-decoration: none; }
.footer { border-top: 1px solid #e5e7eb; background: #fff; padding: 16px 0; color: #6b7280; font-size: 12px; margin-top: 20px; }
"""


def page_layout(title: str, body: str, latest: str, tabs: str = "", header_q: str = "", header_hidden: str = "") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} · Emirates Auction Archive</title>
<style>{BASE_CSS}</style>
</head>
<body>
<header class="topbar"><div class="wrap header-inner">
  <a class="brand" href="/"><span class="brand-mark">EA</span><span>Emirates Auction Archive<small>Private local archive</small></span></a>
  <form class="search" method="get" action="/">{header_hidden}<input type="search" name="q" value="{esc(header_q)}" placeholder="Search lots, plates, descriptions, documents"><button type="submit">Search</button></form>
</div></header>
{tabs}
<main class="wrap">{body}</main>
<footer class="footer"><div class="wrap">Private Backblaze B2 archive · covers and PDFs open through short-lived signed links (bucket stays private) · latest archived observation {esc(latest)}</div></footer>
</body>
</html>"""


def status_counts_text(it: dict) -> str:
    return "active" if it.get("status") == "active" else (it.get("status") or "")


def render_card(it: dict, docs_titles: list[str] | None = None) -> str:
    title = item_title(it)
    if it.get("cover_asset_id"):
        cover = f'<img class="thumb" loading="lazy" src="/asset/{int(it["cover_asset_id"])}" alt="">'
    else:
        cover = f'<div class="thumb placeholder">{esc(type_label(it.get("auction_type_id")))}</div>'
    badges = status_badge(it)
    n_docs = int(it.get("docs_downloaded") or 0)
    if n_docs:
        badges += f' <span class="badge docs">{n_docs} doc{"" if n_docs == 1 else "s"}</span>'
    docs_line = ""
    if docs_titles:
        joined = ", ".join(docs_titles)
        docs_line = f'<div class="card-sub" title="{esc(joined)}">Documents: {esc(joined)}</div>'
    return (
        f'<a class="card" href="/item/{int(it["id"])}">'
        f"{cover}"
        f'<div class="card-body">'
        f'<div class="card-title">{esc(title)}</div>'
        f'<div class="card-sub">{esc(item_meta(it))}</div>'
        f"{docs_line}"
        f'<div class="card-price">{esc(price_line(it))}</div>'
        f'<div class="card-foot"><span>{badges}</span><span>{esc(item_date_line(it))}</span></div>'
        f"</div></a>"
    )


def render_plates_table(rows: list[dict]) -> str:
    head = (
        "<tr><th>Plate</th><th>Emirate</th><th>Auction type</th><th class='right'>Price (AED)</th>"
        "<th class='right'>Bids</th><th>Status</th><th>Ends / Ended</th><th></th></tr>"
    )
    body = []
    for it in rows:
        plate = plate_text(it) or it.get("title") or "—"
        bids = "—" if it.get("bids") is None else str(it["bids"])
        body.append(
            f'<tr><td><a href="/item/{int(it["id"])}"><strong>{esc(plate)}</strong></a></td>'
            f"<td>{esc(it.get('emirate') or '—')}</td>"
            f"<td>{esc(type_label(it.get('auction_type_id')))}</td>"
            f"<td class='right'>{esc(price_display(it))}</td>"
            f"<td class='right'>{esc(bids)}</td>"
            f"<td>{status_badge(it)}</td>"
            f"<td>{esc(item_date_line(it))}</td>"
            f'<td class="right"><a class="doc-open" href="/item/{int(it["id"])}">Details</a></td></tr>'
        )
    return f"<div class='table-wrap'><table class='data'><thead>{head}</thead><tbody>{''.join(body)}</tbody></table></div>"


def filters_form_html(con: sqlite3.Connection, p: dict, counts: dict[str, int]) -> str:
    sec_opts = "".join(
        f'<option value="{esc(k)}"{" selected" if k == p["section"] else ""}>{esc(label)} ({counts[k]})</option>'
        for k, label, _cond in SECTIONS
    )
    em_opts = '<option value="">All emirates</option>' + "".join(
        f'<option value="{esc(e)}"{" selected" if e == p["emirate"] else ""}>{esc(e)}</option>' for e in EMIRATES
    )
    type_ids = sorted(set(TYPE_LABELS) | {int(r[0]) for r in con.execute("SELECT DISTINCT auction_type_id FROM items")})
    grouped: dict[str, list[str]] = {}
    used: set[int] = set()
    for glabel, ids in TYPE_GROUPS:
        opts = [
            f'<option value="{tid}"{" selected" if p["type_id"] == tid else ""}>{esc(type_label(tid))}</option>'
            for tid in ids
            if tid in type_ids
        ]
        if opts:
            grouped[glabel] = opts
            used.update(ids)
    extra = [tid for tid in type_ids if tid not in used]
    if extra:
        grouped["Other"] = [
            f'<option value="{tid}"{" selected" if p["type_id"] == tid else ""}>{esc(type_label(tid))}</option>'
            for tid in extra
        ]
    type_opts = '<option value="">All types</option>' + "".join(
        f'<optgroup label="{esc(g)}">{"".join(o)}</optgroup>' for g, o in grouped.items()
    )
    st_opts = "".join(
        f'<option value="{v}"{" selected" if p["status"] == v else ""}>{lbl}</option>'
        for v, lbl in (("all", "All statuses"), ("active", "Active"), ("ended", "Ended"), ("removed", "Removed"))
    )
    sort_opts = "".join(
        f'<option value="{k}"{" selected" if p["sort"] == k else ""}>{esc(lbl)}</option>' for k, lbl in SORT_LABELS.items()
    )
    checked = " checked" if p["has_docs"] else ""
    return (
        '<div class="panel filters"><form method="get" action="/">'
        f'<input type="hidden" name="q" value="{esc(p["q"])}">'
        '<div class="filter-grid">'
        f'<label>Section<select name="section" onchange="this.form.submit()">{sec_opts}</select></label>'
        f'<label>Emirate<select name="emirate" onchange="this.form.submit()">{em_opts}</select></label>'
        f'<label>Auction type<select name="type" onchange="this.form.submit()">{type_opts}</select></label>'
        f'<label>Status<select name="status" onchange="this.form.submit()">{st_opts}</select></label>'
        f'<label>Sort<select name="sort" onchange="this.form.submit()">{sort_opts}</select></label>'
        f'<label class="check"><input type="checkbox" name="has_docs" value="1"{checked} onchange="this.form.submit()"> With documents only</label>'
        '<div class="filter-actions"><button type="submit" class="btn">Apply</button><a class="reset-link" href="/">Reset</a></div>'
        "</div></form></div>"
    )


def pager_html(p: dict, page: int, pages: int) -> str:
    if pages <= 1:
        return ""

    def link(label: str, target: int) -> str:
        return f'<a href="{esc(make_url(p, page=target))}">{label}</a>'

    parts = []
    parts.append(link("« Previous", page - 1) if page > 1 else '<span class="disabled">« Previous</span>')
    nums = sorted({1, 2, page - 1, page, page + 1, pages - 1, pages})
    nums = [n for n in nums if 1 <= n <= pages]
    prev = 0
    for n in nums:
        if prev and n - prev > 1:
            parts.append('<span class="disabled">…</span>')
        if n == page:
            parts.append(f'<span class="current">{n}</span>')
        else:
            parts.append(link(str(n), n))
        prev = n
    parts.append(link("Next »", page + 1) if page < pages else '<span class="disabled">Next »</span>')
    return f'<div class="pager">{"".join(parts)}</div>'


def render_list_page(con: sqlite3.Connection, p: dict, latest: str) -> str:
    counts = tab_counts(con, p)
    rows, total, page, pages = list_items(con, p)
    slabel = SECTION_BY_KEY[p["section"]][0]
    tabs = tabs_html(p["section"], counts, p)

    parts = [filters_form_html(con, p, counts)]
    if total:
        start = (page - 1) * PAGE_SIZE + 1
        end = min(total, page * PAGE_SIZE)
        note_bits = []
        if p["q"]:
            note_bits.append(f'search "{esc(p["q"])}"')
        if p["emirate"]:
            note_bits.append(esc(p["emirate"]))
        if p["type_id"] is not None:
            note_bits.append(esc(type_label(p["type_id"])))
        if p["status"] != "all":
            note_bits.append(p["status"])
        if p["has_docs"]:
            note_bits.append("with documents")
        note = (" · " + " · ".join(note_bits)) if note_bits else ""
        page_note = f"Page {page} of {pages}" if pages > 1 else ""
        parts.append(
            f'<div class="results-head"><div>Showing <strong>{start}–{end}</strong> of <strong>{total}</strong> '
            f"in <strong>{esc(slabel)}</strong>{note}</div><div class='muted'>{page_note}</div></div>"
        )
        if p["section"] == "plates":
            parts.append(render_plates_table(rows))
        else:
            doc_titles = doc_titles_for(con, [int(r["id"]) for r in rows]) if p["section"] == "documents" else None
            cards = "".join(
                render_card(it, doc_titles.get(int(it["id"])) if doc_titles is not None else None) for it in rows
            )
            parts.append(f'<div class="grid">{cards}</div>')
        parts.append(pager_html(p, page, pages))
    else:
        parts.append(
            '<div class="empty"><p><strong>No items match these filters.</strong></p>'
            '<p class="small">Try a different search term, emirate, or status.</p>'
            '<a class="btn" href="/">Reset filters</a></div>'
        )

    header_hidden = hidden_inputs(p)
    return page_layout(slabel, "".join(parts), latest, tabs=tabs, header_q=p["q"], header_hidden=header_hidden)


def render_item_page(con: sqlite3.Connection, item_id: int, latest: str) -> str | None:
    row = con.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return None
    it = dict(row)
    docs = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM assets WHERE item_id = ? AND kind = 'document' AND status = 'downloaded' ORDER BY position, id",
            (item_id,),
        )
    ]
    imgs = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM assets WHERE item_id = ? AND kind = 'image' AND status = 'downloaded' ORDER BY position, id",
            (item_id,),
        )
    ]
    skey = item_section_key(it)
    slabel = SECTION_BY_KEY[skey][0]
    title = item_title(it)
    e_title = esc(title)

    crumb = [f'<a href="/">All items</a>']
    if skey != "all":
        crumb.append(f'<a href="{esc("/?section=" + skey)}">{esc(slabel)}</a>')
    if it.get("emirate"):
        em_link = "/?" + urllib.parse.urlencode({"section": "plates" if skey == "plates" else skey, "emirate": it["emirate"]})
        crumb.append(f'<a href="{esc(em_link)}">{esc(it["emirate"])}</a>')
    crumb.append(f"<span>{e_title}</span>")
    breadcrumb = f'<div class="breadcrumb">{" / ".join(crumb)}</div>'

    subtitle_bits = [b for b in (it.get("subtitle"), it.get("location") if not it.get("subtitle") else None) if b]
    if (it.get("family") or "").startswith("plates"):
        sub_parts = []
        if it.get("emirate"):
            sub_parts.append(it["emirate"])
        sub_parts.append(type_label(it.get("auction_type_id")))
        if plate_text(it):
            sub_parts.append(plate_text(it))
        subtitle = " · ".join(dict.fromkeys(sub_parts))
    else:
        subtitle = " · ".join(subtitle_bits) if subtitle_bits else type_label(it.get("auction_type_id"))

    cover_html = ""
    if imgs:
        cover_html = f'<div class="cover-box"><img class="cover" src="/asset/{int(imgs[0]["id"])}" alt="{e_title}"></div>'

    description = (it.get("description") or "").strip()
    desc_html = (
        f'<div class="description">{esc(description)}</div>'
        if description
        else '<p class="muted small" style="margin:0">No description archived for this lot.</p>'
    )

    if docs:
        doc_rows = []
        for d in docs:
            dtitle = (d.get("title") or "").strip() or "Document"
            fname = (d.get("filename") or "").strip()
            extra = f'<div class="muted small">{esc(fname)}</div>' if fname and fname != dtitle else ""
            doc_rows.append(
                f"<tr><td><strong>{esc(dtitle)}</strong>{extra}</td>"
                f"<td class='right muted small'>{esc(fmt_size(d.get('bytes')))}</td>"
                f'<td class="right"><a class="doc-open" href="/asset/{int(d["id"])}" target="_blank" rel="noopener">Open</a></td></tr>'
            )
        docs_html = (
            "<div class='table-wrap'><table class='data'><thead><tr><th>Document</th>"
            "<th class='right'>Size</th><th></th></tr></thead>"
            f"<tbody>{''.join(doc_rows)}</tbody></table></div>"
        )
    else:
        docs_html = '<p class="muted small" style="margin:0">No documents archived for this lot.</p>'

    price_val, price_label = price_value(it)
    price_html = f"AED {esc(price_display(it))}" if price_val is not None or it.get("price_str") else "Price not listed"
    badges = status_badge(it)
    n_docs = len(docs)
    if n_docs:
        badges += f' <span class="badge docs">{n_docs} doc{"" if n_docs == 1 else "s"}</span>'

    facts = []
    facts.append(("Current price" if it.get("status") == "active" else "Last price", f"AED {esc(price_display(it))}" if it.get("price_str") or it.get("current_price") is not None else "—"))
    if it.get("status") != "active" and it.get("final_price") is not None:
        facts.append(("Final price", f"AED {price_display(it)}"))
    facts.append(("Bids", "—" if it.get("bids") is None else str(it["bids"])))
    if it.get("is_buy_now"):
        facts.append(("Sale type", "Buy Now"))
    if it.get("ends_at"):
        facts.append(("Ends", fmt_dt(it["ends_at"])))
    if it.get("status") != "active" and it.get("ended_at"):
        facts.append(("Ended", fmt_dt(it["ended_at"])))
    facts_html = "".join(f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in facts)
    source_html = (
        f'<a class="btn-primary" href="{esc(it["url"])}" target="_blank" rel="noopener">View original listing ↗</a>'
        if it.get("url")
        else ""
    )

    kv: list[tuple[str, str]] = [("Category", slabel), ("Auction type", f"{type_label(it.get('auction_type_id'))} (type {it.get('auction_type_id')})")]
    if (it.get("title") or "").strip() and it["title"].strip() != title:
        kv.append(("Listing title", it["title"].strip()))
    if it.get("subtitle"):
        kv.append(("Subtitle", it["subtitle"]))
    if it.get("emirate"):
        kv.append(("Emirate", it["emirate"]))
    if it.get("location"):
        kv.append(("Location", it["location"]))
    if it.get("plate_code"):
        kv.append(("Plate code", it["plate_code"]))
    if it.get("plate_number"):
        kv.append(("Plate number", it["plate_number"]))
    if it.get("plate_pattern"):
        kv.append(("Plate pattern", it["plate_pattern"]))
    if it.get("area_sqft"):
        try:
            kv.append(("Area", f"{float(it['area_sqft']):,.2f} sq ft"))
        except (TypeError, ValueError):
            pass
    if it.get("year"):
        kv.append(("Year", str(it["year"])))
    if it.get("make"):
        kv.append(("Make", str(it["make"])))
    if it.get("model"):
        kv.append(("Model", str(it["model"])))
    if it.get("odometer_raw"):
        kv.append(("Odometer", str(it["odometer_raw"])))
    kv.append(("Lot ID", str(it.get("lot_id"))))
    if it.get("first_seen_at"):
        kv.append(("First seen", fmt_dt(it["first_seen_at"])))
    if it.get("last_seen_at"):
        kv.append(("Last seen", fmt_dt(it["last_seen_at"])))
    if it.get("detail_status"):
        kv.append(("Detail status", str(it["detail_status"])))
    kv.append(("Archive ID", str(it["id"])))
    kv_html = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in kv)

    body = f"""
{breadcrumb}
<div class="detail-grid">
  <div class="detail-main">
    <div class="panel">
      <div class="panel-head"><h1>{e_title}</h1><div class="subtitle">{esc(subtitle)}</div></div>
      {cover_html}
      <div class="panel-body">
        <div class="section-title">Description</div>
        {desc_html}
      </div>
    </div>
    <div class="panel">
      <div class="panel-body">
        <div class="section-title">Documents <span class="muted small">({n_docs})</span></div>
        {docs_html}
      </div>
    </div>
  </div>
  <aside class="detail-side">
    <div class="panel">
      <div class="panel-body">
        <div class="muted small">{esc(price_label or "Price")}</div>
        <div class="big-price">{price_html}</div>
        <div class="badges">{badges}</div>
        <dl class="facts">{facts_html}</dl>
        {source_html}
      </div>
    </div>
    <div class="panel">
      <div class="panel-body">
        <div class="section-title">Details</div>
        <table class="kv">{kv_html}</table>
      </div>
    </div>
  </aside>
</div>
<p class="muted small" style="margin-top:16px">Times are shown in Dubai time (UTC+4). Documents and cover images are stored permanently in the private archive.</p>
"""
    tabs = tabs_html(skey)
    return page_layout(title, body, latest, tabs=tabs)


# --------------------------------------------------------------------------- server


class Handler(BaseHTTPRequestHandler):
    cfg: dict[str, str]
    db: Path
    latest: str
    cache_minutes: int = 60
    db_lock = threading.Lock()

    def log_message(self, fmt: str, *args) -> None:
        _err("[viewer] " + (fmt % args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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
            _err(f"[viewer] refreshed archive DB, latest observation {latest}")
        except Exception as exc:  # keep serving the cached copy on failure
            _err(f"[viewer] refresh failed, serving cached DB: {exc}")
        finally:
            self.db_lock.release()

    def do_GET(self) -> None:
        self._maybe_refresh()
        parts = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parts.query)
        try:
            if parts.path.startswith("/asset/"):
                raw = parts.path[len("/asset/"):]
                if not raw.isdigit():
                    self.send_error(400, "bad asset id")
                    return
                con = sqlite3.connect(str(self.db))
                try:
                    row = con.execute(
                        "SELECT stored_path FROM assets WHERE id = ? AND status = 'downloaded' AND stored_path IS NOT NULL",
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
                payload = json.dumps({"ok": True, "latest_observation": self.latest}).encode("utf-8")
                self._send(200, payload, "application/json")
                return
            con = sqlite3.connect(str(self.db))
            con.row_factory = sqlite3.Row
            try:
                if parts.path.startswith("/item/"):
                    raw = parts.path[len("/item/"):]
                    if not raw.isdigit():
                        self.send_error(400, "bad item id")
                        return
                    page = render_item_page(con, int(raw), self.latest)
                    if page is None:
                        self.send_error(404, "item not found")
                        return
                    self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if parts.path in ("/", "/index.html"):
                    p = clean_params(params)
                    page = render_list_page(con, p, self.latest)
                    self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                    return
                self.send_error(404, "not found")
            finally:
                con.close()
        except Exception:
            traceback.print_exc()
            try:
                self.send_error(500, "viewer error")
            except Exception:
                pass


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
    _out(f"archive DB ready ({'cached' if cached else 'downloaded'}), latest observation {latest}")
    Handler.cfg, Handler.db, Handler.latest = cfg, args.db, latest
    Handler.cache_minutes = args.cache_minutes
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        _out(f"Viewer already running or port {args.port} in use ({exc}). Open http://{args.host}:{args.port}/")
        return
    _out(f"Open http://{args.host}:{args.port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
