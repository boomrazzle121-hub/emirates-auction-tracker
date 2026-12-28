"""Closing-time watcher: poll listing APIs around auction end times.

Last-second bids can extend an Emirates Auction lot by minutes, and many lots
in a type share the same nominal end time (for example vehicles at 14:00 UTC /
6 PM Dubai). The regular sync every two hours is built for discovery, detail
enrichment and media, but it can miss those final price changes. The watcher
polls only the auction types that have active lots ending soon, records every
price/bid/end-time change (including ``extended`` events), and finalizes lots
as they disappear so the final price reflects the close as closely as GitHub
Actions scheduling allows.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import SOURCE_BY_TYPE, SOURCE_SPECS, Settings, label_for_type
from .net import HttpClient
from .normalize import to_utc_iso, utc_now
from .sources import FetchOutcome, fetch_source
from .store import Store

logger = logging.getLogger("ea_tracker.watch")

DEFAULT_LEAD_MINUTES = 30
DEFAULT_INTERVAL_SECONDS = 30
DEFAULT_MAX_MINUTES = 45


@dataclass
class WatchResult:
    watched: bool = False
    watched_types: list[int] = field(default_factory=list)
    polls: int = 0
    observations_added: int = 0
    extensions: int = 0
    reopened: int = 0
    ended: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None
    stop_reason: str | None = None
    changed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def closing_types(store: Store, now_dt: datetime, lead_minutes: int) -> set[int]:
    """Auction types with active lots ending within ``lead_minutes`` (or already overdue)."""
    cutoff = to_utc_iso(now_dt + timedelta(minutes=max(0, int(lead_minutes))))
    rows = store.conn.execute(
        """
        SELECT DISTINCT auction_type_id FROM items
        WHERE status = 'active' AND ends_at IS NOT NULL AND ends_at <= ?
        """,
        (cutoff,),
    ).fetchall()
    return {int(r["auction_type_id"]) for r in rows if int(r["auction_type_id"]) in SOURCE_BY_TYPE}


def _active_closers(store: Store, cutoff_iso: str) -> int:
    row = store.conn.execute(
        "SELECT COUNT(*) AS n FROM items WHERE status = 'active' AND ends_at IS NOT NULL AND ends_at <= ?",
        (cutoff_iso,),
    ).fetchone()
    return int(row["n"])


def _max_active_end(store: Store, auction_type_id: int) -> str | None:
    row = store.conn.execute(
        "SELECT MAX(ends_at) AS m FROM items WHERE status = 'active' AND auction_type_id = ?",
        (int(auction_type_id),),
    ).fetchone()
    return str(row["m"]) if row and row["m"] else None


def _write_status(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def run_watch(
    settings: Settings,
    *,
    lead_minutes: int = DEFAULT_LEAD_MINUTES,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    max_minutes: int = DEFAULT_MAX_MINUTES,
    max_polls: int = 0,
    http: Any | None = None,
    now_fn: Callable[[], datetime] = utc_now,
    sleep_fn: Callable[[float], None] | None = None,
    status_file: str | os.PathLike[str] | None = None,
) -> WatchResult:
    """Poll closing auction types until their lots have ended (bounded by ``max_minutes``).

    Only types with active lots ending inside the lead window are polled. A poll
    records changed listings and finalizes vanished expired lots; it never
    touches details, media, retention or exports. No database write happens when
    nothing is ending soon (``result.changed`` stays False).
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    status_path = Path(status_file) if status_file is not None else settings.data_dir / "watch.json"
    sleep = sleep_fn or time.sleep
    store = Store(settings.db_path)
    result = WatchResult()
    try:
        store.init_schema()
        started_dt = now_fn()
        result.started_at = to_utc_iso(started_dt)
        watch_types = closing_types(store, started_dt, lead_minutes)
        if not watch_types:
            result.stop_reason = "nothing ending soon"
            result.finished_at = to_utc_iso(now_fn())
            logger.info("closing watch: no active lots ending within %d minutes", lead_minutes)
            _write_status(status_path, result.as_dict())
            return result

        result.watched = True
        result.watched_types = sorted(watch_types)
        if http is None:
            http = HttpClient(
                settings.user_agent,
                timeout=settings.timeout,
                max_retries=settings.max_retries,
                delay=settings.request_delay,
            )
        deadline = started_dt + timedelta(minutes=max(1, int(max_minutes)))
        lead = max(0, int(lead_minutes))
        interval = max(1, int(interval_seconds))

        while True:
            now_dt = now_fn()
            now_iso = to_utc_iso(now_dt)
            watch_types |= closing_types(store, now_dt, lead)
            result.watched_types = sorted(watch_types)
            cutoff_iso = to_utc_iso(now_dt + timedelta(minutes=lead))

            outcomes: list[FetchOutcome] = []
            for spec in SOURCE_SPECS:
                if spec.auction_type_id in watch_types:
                    outcomes.append(fetch_source(http, spec))
            result.polls += 1

            seen_ids: set[int] = set()
            ok_types: set[int] = set()
            poll_obs = 0
            with store.conn:
                for out in outcomes:
                    type_id = out.spec.auction_type_id
                    if out.status == "ok":
                        ok_types.add(type_id)
                        for item in out.items:
                            res = store.upsert_listing(item, now_iso)
                            seen_ids.add(res.item_id)
                            poll_obs += int(res.changed)
                            result.extensions += int(res.extended)
                            result.reopened += int(res.reopened)
                    elif out.status == "inactive":
                        # Normally only safe to finalize when every active lot of
                        # this type is already past its end time; an unexpected
                        # "no auction running" before then is treated as a fault.
                        max_end = _max_active_end(store, type_id)
                        if max_end is None or max_end <= now_iso:
                            ok_types.add(type_id)
                        else:
                            msg = (
                                f"closing watch: {label_for_type(type_id)} returned no listings "
                                f"before expected end {max_end}; skipped finalization"
                            )
                            result.errors.append(msg)
                            logger.warning(msg)
                    else:
                        msg = (
                            f"closing watch: {label_for_type(type_id)} ({out.spec.endpoint}) "
                            f"{out.status}: {out.error or out.http_status}"
                        )
                        result.errors.append(msg)
                        logger.warning(msg)
                fin = store.finalize_missing(seen_ids, ok_types, now_iso)
            result.ended += fin["ended"]
            result.removed += fin["removed"]
            poll_obs += fin["ended"] + fin["removed"]
            result.observations_added += poll_obs
            result.changed = True
            logger.info(
                "closing watch poll=%d types=%s seen=%d obs=%d extended=%d ended=%d removed=%d errors=%d",
                result.polls,
                result.watched_types,
                len(seen_ids),
                poll_obs,
                result.extensions,
                result.ended,
                result.removed,
                len(result.errors),
            )

            after_dt = now_fn()
            after_iso = to_utc_iso(after_dt)
            after_cutoff = to_utc_iso(after_dt + timedelta(minutes=lead))
            remaining = _active_closers(store, after_cutoff)
            if remaining == 0:
                result.stop_reason = "all watched closings finished"
                break
            if max_polls and result.polls >= max_polls:
                result.stop_reason = "max_polls reached"
                break
            if after_dt >= deadline:
                result.stop_reason = "max_minutes reached"
                logger.warning(
                    "closing watch: %d lot(s) still ending within %d minutes when the %d-minute cap was reached",
                    remaining,
                    lead,
                    max_minutes,
                )
                break
            # Even if the sleep runs past the deadline, the loop makes one final
            # poll and then leaves via the deadline check above.
            sleep(float(interval))

        result.finished_at = to_utc_iso(now_fn())
        logger.info(
            "closing watch finished: polls=%d obs=%d extended=%d ended=%d removed=%d stop=%s",
            result.polls,
            result.observations_added,
            result.extensions,
            result.ended,
            result.removed,
            result.stop_reason,
        )
        _write_status(status_path, result.as_dict())
        return result
    finally:
        store.close()


def load_watch_status(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None
