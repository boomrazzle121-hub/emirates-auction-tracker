#!/usr/bin/env python3
"""One-off maintenance: keep only one AVIF 360px q20 cover image per property/rental.

Deletes every other stored image from the object store (and marks those asset
rows 'skipped'), while leaving all documents, prices, descriptions, observations,
and plate text untouched. Requires S3_* / AWS_* credentials in the environment.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ea_tracker.images import optimize_image  # noqa: E402
from ea_tracker.net import HttpClient  # noqa: E402
from ea_tracker.objectstore import S3DeleteClient  # noqa: E402

KEEP_FAMILIES = ("properties", "rentals")
MAX_EDGE = 360
QUALITY = 20
WORKERS = 16


def _to_avif_cover(body: bytes, content_type: str, http: HttpClient, source_url: str) -> bytes | None:
    """Encode the best available source pixels to AVIF 360px q20."""
    from PIL import Image, ImageOps

    raw = body
    ctype = content_type
    if not raw and source_url:
        resp = http.get(source_url, max_bytes=12 * 1024 * 1024)
        if resp.status == 200 and resp.body:
            raw, ctype = resp.body, resp.headers.get("content-type", "image/jpeg")
    if not raw:
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im).convert("RGB")
        png = io.BytesIO()
        im.save(png, "PNG")
        out = optimize_image(png.getvalue(), "image/png", fmt="avif", max_edge=MAX_EDGE, quality=QUALITY)
        return out.body if out else None
    except Exception:
        return None


def _delete_version(client: S3DeleteClient, version) -> int:
    try:
        client._delete_entry(version)
        return 1
    except Exception as exc:  # pragma: no cover - maintenance script
        print(f"  delete failed {version.key}: {exc}", flush=True)
        return 0


def _get_object(client: S3DeleteClient, key: str) -> tuple[int, dict[str, str], bytes]:
    return client._request("GET", key)


def _put_object(client: S3DeleteClient, key: str, body: bytes, content_type: str) -> int:
    url, canonical_uri, canonical_query, host = client._target(key)
    import datetime as dt
    import hashlib as _hashlib
    import urllib.request

    payload_hash = _hashlib.sha256(body).hexdigest()
    headers = client._headers(
        "PUT", canonical_uri, canonical_query, host, payload_hash, dt.datetime.now(dt.timezone.utc)
    )
    headers["Content-Type"] = content_type
    req = urllib.request.Request(url, method="PUT", data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=client.timeout) as resp:
        return resp.status


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="Local copy of state/ea.sqlite (otherwise downloaded from B2)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    client = S3DeleteClient.from_env()
    if client is None:
        raise SystemExit("S3_* / AWS_* credentials required")
    http = HttpClient("ea-prune/1.0", timeout=30, max_retries=2, delay=0.1)

    with tempfile.TemporaryDirectory(prefix="ea-prune-") as td:
        db_path = Path(args.db) if args.db else Path(td) / "ea.sqlite"
        if not args.db:
            st, _, body = _get_object(client, "state/ea.sqlite")
            if st != 200:
                raise SystemExit(f"could not download state/ea.sqlite: HTTP {st}")
            db_path.write_bytes(body)
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        if con.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise SystemExit("database integrity check failed")
        with con:
            backfilled = con.execute(
                "UPDATE items SET family='rentals', updated_at=updated_at WHERE auction_type_id=39 AND family<>'rentals'"
            ).rowcount
        print(f"backfilled rental family rows: {backfilled}", flush=True)

        families = ",".join("?" for _ in KEEP_FAMILIES)
        # One cover image per property/rental: prefer position 0, else promote the smallest downloaded one.
        rows = con.execute(
            f"""SELECT a.*, i.family FROM assets a JOIN items i ON i.id=a.item_id
                WHERE i.family IN ({families}) AND a.kind='image' AND a.status='downloaded'
                ORDER BY a.item_id, CASE WHEN a.position=0 THEN 0 ELSE 1 END, a.bytes ASC, a.id ASC""",
            KEEP_FAMILIES,
        ).fetchall()
        keepers: dict[int, sqlite3.Row] = {}
        for r in rows:
            keepers.setdefault(r["item_id"], r)
        print(
            f"properties/rentals with a downloaded image: {len(keepers)} "
            f"(of {con.execute(f'SELECT COUNT(*) FROM items WHERE family IN ({families})', KEEP_FAMILIES).fetchone()[0]} lots)",
            flush=True,
        )

        # Re-encode each kept cover to AVIF 360px q20 from its original CDN source.
        new_paths: dict[int, tuple[str, str, int, str]] = {}
        for item_id, r in keepers.items():
            old_path = r["stored_path"]
            if old_path and old_path.endswith(".avif") and r["bytes"] and r["bytes"] < 6000:
                # Already tiny AVIF; still verify dimensions are <= 360 on the long edge.
                st, _, existing = _get_object(client, old_path)
                if st == 200 and existing:
                    try:
                        from PIL import Image

                        im = Image.open(io.BytesIO(existing))
                        if max(im.size) <= MAX_EDGE:
                            continue
                    except Exception:
                        pass
            avif = _to_avif_cover(b"", r["content_type"] or "", http, r["source_url"])
            if avif is None and old_path:
                st, _, existing = _get_object(client, old_path)
                if st == 200:
                    avif = _to_avif_cover(existing, r["content_type"] or "", http, "")
            if avif is None:
                print(f"  could not re-encode item {item_id}; keeping existing {old_path}", flush=True)
                continue
            digest = hashlib.sha256(avif).hexdigest()
            new_path = f"media/{digest[:2]}/{digest}.avif"
            if not args.dry_run and new_path != old_path:
                st = _put_object(client, new_path, avif, "image/avif")
                if st not in (200, 201):
                    raise SystemExit(f"upload failed for {new_path}: HTTP {st}")
            new_paths[item_id] = (new_path, digest, len(avif), "image/avif")
        print(f"cover images re-encoded to AVIF {MAX_EDGE}px q{QUALITY}: {len(new_paths)}", flush=True)

        # Mark all other image assets skipped (keeps their URLs as history, clears file pointers).
        other_images = con.execute(
            f"""SELECT COUNT(*) FROM assets a JOIN items i ON i.id=a.item_id
                WHERE a.kind='image' AND (i.family NOT IN ({families}) OR a.position <> 0)""",
            KEEP_FAMILIES,
        ).fetchone()[0]
        print(f"image assets to retire: {other_images}", flush=True)
        if not args.dry_run:
            with con:
                for item_id, (path, digest, size, ctype) in new_paths.items():
                    r = keepers[item_id]
                    con.execute(
                        """UPDATE assets SET stored_path=?, sha256=?, bytes=?, content_type=?,
                           status='downloaded', downloaded_at=COALESCE(downloaded_at, ?), updated_at=?
                           WHERE id=?""",
                        (path, digest, size, ctype, "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z", r["id"]),
                    )
                kept_asset_ids = [r["id"] for r in keepers.values()]
                con.execute(
                    f"""UPDATE assets SET status='skipped', stored_path=NULL, bytes=NULL,
                        content_type=NULL, downloaded_at=NULL
                        WHERE kind='image' AND id NOT IN ({','.join('?' for _ in kept_asset_ids) or '-1'})""",
                    tuple(kept_asset_ids),
                )
                con.execute(
                    """UPDATE items SET image_count =
                       (SELECT COUNT(*) FROM assets WHERE item_id=items.id AND kind='image' AND status='downloaded')"""
                )
        keep_paths = {
            r[0]
            for r in con.execute("SELECT stored_path FROM assets WHERE status='downloaded' AND stored_path IS NOT NULL")
        }
        print(f"referenceable stored paths: {len(keep_paths)}", flush=True)

        versions = client.list_versions(prefix="media/")
        doomed = [v for v in versions if v.key not in keep_paths]
        doomed_bytes = sum(v.size for v in doomed if v.is_latest and not v.is_delete_marker)
        print(f"B2 media versions: {len(versions)}; to delete: {len(doomed)} ({doomed_bytes / 1e6:.1f} MB)", flush=True)
        if not args.dry_run and doomed:
            with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as ex:
                deleted = sum(ex.map(lambda v: _delete_version(client, v), doomed))
            print(f"deleted versions: {deleted}", flush=True)

        if not args.dry_run:
            db_bytes = db_path.read_bytes()
            st = _put_object(client, "state/ea.sqlite", db_bytes, "application/octet-stream")
            if st not in (200, 201):
                raise SystemExit(f"DB upload failed: HTTP {st}")
            pruned = client.prune_noncurrent("state/ea.sqlite")
            print(f"uploaded state/ea.sqlite ({len(db_bytes)} B), pruned old versions: {pruned}", flush=True)
        con.close()
    print("done", flush=True)


if __name__ == "__main__":
    main()
