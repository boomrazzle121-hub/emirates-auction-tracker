"""Media retention: keep object storage bounded while preserving auction history.

Price history, descriptions, specs, and per-lot media counts stay in SQLite
forever. Stored images and documents are kept while a lot is active and for
``retention_days`` after it ends, then removed from object storage and from the
``assets`` table. Files shared (by SHA-256) with a still-retained asset are kept.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from .config import Settings
from .normalize import to_utc_iso, utc_now
from .objectstore import ObjectStoreError, S3DeleteClient
from .store import Store

logger = logging.getLogger("ea_tracker.retention")


@dataclass
class RetentionStats:
    retention_days: int = 0
    skipped_reason: str | None = None
    expired_items: int = 0
    dropped_unfinished_assets: int = 0
    deleted_objects: int = 0
    freed_bytes: int = 0
    kept_shared_objects: int = 0
    removed_downloaded_assets: int = 0
    failed_objects: int = 0
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _is_media_path(path: str) -> bool:
    return path.startswith("media/") and ".." not in path.split("/")


def prune_expired_media(
    store: Store,
    settings: Settings,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    delete_fn: Callable[[str], None] | None = None,
    workers: int = 8,
) -> RetentionStats:
    """Delete expired media objects and their asset rows.

    - Pending/failed asset rows on inactive lots are dropped immediately: they are
      never downloaded (the media queue only serves active lots) and have no object.
    - Downloaded asset rows on inactive lots that ended at/before the cutoff are
      removed after their object is deleted from storage. With the built-in
      S3 client, deletion means purging every version and delete marker of the
      key, which is required to actually free space in versioned Backblaze B2
      buckets.
    - A stored object still referenced by a downloaded asset on an active or
      recently ended lot is kept; only the expired asset rows are removed.

    If ``delete_fn`` is omitted, an S3-compatible client is built from the
    environment. Without storage configuration the whole step is skipped.
    """
    days = max(0, int(settings.media_retention_days if retention_days is None else retention_days))
    stats = RetentionStats(retention_days=days)
    if days <= 0:
        stats.skipped_reason = "disabled"
        return stats
    if delete_fn is None:
        client = S3DeleteClient.from_env()
        if client is None:
            stats.skipped_reason = "object storage is not configured"
            logger.info("media retention skipped: object storage is not configured")
            return stats
        delete_fn = client.purge

    cutoff = to_utc_iso((now or utc_now()) - timedelta(days=days))
    plan = store.media_retention_plan(cutoff)
    stats.expired_items = plan.expired_items

    if plan.unfinished_asset_ids:
        stats.dropped_unfinished_assets = store.delete_assets(plan.unfinished_asset_ids)

    by_path: dict[str, list[dict]] = {}
    orphan_ids: list[int] = []
    for row in plan.downloaded_assets:
        path = row.get("stored_path")
        if not path:
            orphan_ids.append(int(row["id"]))
        elif _is_media_path(str(path)):
            by_path.setdefault(str(path), []).append(row)
        else:
            stats.warnings.append(f"media retention skipped unexpected stored path: {path!r}")

    removable_ids = list(orphan_ids)
    for path in by_path:
        if path in plan.retained_paths:
            stats.kept_shared_objects += 1
            removable_ids.extend(int(r["id"]) for r in by_path[path])
    if removable_ids:
        stats.removed_downloaded_assets += store.delete_assets(removable_ids)

    to_delete = [path for path in by_path if path not in plan.retained_paths]
    if to_delete:

        def attempt(path: str) -> tuple[str, str | None]:
            try:
                delete_fn(path)
                return path, None
            except Exception as exc:  # keep going: one bad object must not block the rest
                if isinstance(exc, ObjectStoreError):
                    return path, str(exc)
                return path, f"{type(exc).__name__}: {exc}"

        max_workers = max(1, min(int(workers), len(to_delete)))
        if max_workers == 1:
            results = [attempt(path) for path in to_delete]
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                results = list(pool.map(attempt, to_delete))

        deleted_ids: list[int] = []
        for path, error in results:
            rows = by_path[path]
            if error is not None:
                stats.failed_objects += 1
                if stats.failed_objects <= 3:
                    stats.warnings.append(f"media retention could not delete {path}: {error}")
                continue
            stats.deleted_objects += 1
            stats.freed_bytes += max(int(r.get("bytes") or 0) for r in rows)
            deleted_ids.extend(int(r["id"]) for r in rows)
        if deleted_ids:
            stats.removed_downloaded_assets += store.delete_assets(deleted_ids)
        if stats.failed_objects:
            stats.warnings.append(
                f"media retention failed to delete {stats.failed_objects} expired object(s); "
                "they will be retried on the next run"
            )

    logger.info(
        "media retention: days=%d expired_items=%d dropped_unfinished=%d deleted_objects=%d "
        "freed=%.1fMB removed_rows=%d shared_kept=%d failed=%d",
        days,
        stats.expired_items,
        stats.dropped_unfinished_assets,
        stats.deleted_objects,
        stats.freed_bytes / (1024 * 1024),
        stats.removed_downloaded_assets,
        stats.kept_shared_objects,
        stats.failed_objects,
    )
    return stats
