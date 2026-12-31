"""One complete sync run: listing snapshots, finalization, details, media, exports."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from .config import (
    APP_VERSION,
    CORE_FAMILIES,
    DETAIL_SKIP_FAMILIES,
    PARSER_VERSION,
    SOURCE_SPECS,
    WEB_BASE,
    Settings,
    label_for_type,
)
from .exports import export_all
from .health import build_health, write_health
from .media import apply_image_policy, download_pending
from .models import MediaStats
from .net import HttpClient
from .normalize import fallback_detail_url, utc_now, utc_now_iso
from .objectstore import S3DeleteClient
from .parsers import DetailParseError, parse_detail_html
from .retention import prune_expired_media
from .sources import FetchOutcome, fetch_previous_properties, pull_all_sources
from .store import Store

logger = logging.getLogger("ea_tracker.sync")


def _source_error_scope(outcome: FetchOutcome, prior_active: int) -> tuple[bool, str | None]:
    """Decide whether a source problem is an alert (degraded) or just a debug warning.

    Optional auction types that have never been active in this database are probed
    on every run and commonly return 204/401/404; those are not failures. A real
    failure is a network/5xx/parse problem on a core family, or on any type that
    currently has active lots in our database.
    """
    spec = outcome.spec
    relevant = prior_active > 0 or spec.family in CORE_FAMILIES
    if outcome.status == "failed":
        msg = f"{spec.family}:{spec.auction_type_id} ({spec.label}) failed: {outcome.error or 'unknown error'}"
        if relevant or outcome.http_status == 200:
            return True, msg
        return False, msg
    if outcome.status == "auth_denied":
        if prior_active > 0:
            return True, (
                f"{spec.family}:{spec.auction_type_id} ({spec.label}) returned HTTP {outcome.http_status} "
                f"while {prior_active} lots are active in the database"
            )
        return False, None
    return False, None


def run_sync(
    settings: Settings,
    *,
    limit_details: int = 250,
    refresh_details_days: int = 30,
    max_media_files: int = 250,
    max_media_mb: int = 250,
    export: bool = True,
) -> int:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(settings.db_path)
    run_id: int | None = None
    started_at = utc_now_iso()
    errors: list[str] = []
    warnings: list[str] = []
    summary: dict[str, Any] = {}
    run_state: dict[str, Any] = {
        "prev_active": 0,
        "active_seen": 0,
        "new_items": 0,
        "observations_added": 0,
        "ended_count": 0,
        "removed_count": 0,
        "details_ok": 0,
        "details_unavailable": 0,
        "details_errors": 0,
        "assets_downloaded": 0,
        "assets_failed": 0,
        "bytes_downloaded": 0,
    }
    fatal = False
    exit_code = 1

    try:
        store.init_schema()
        run_id = store.start_run(started_at, mode="sync")
        logger.info("sync started (data_dir=%s)", settings.data_dir)

        prior_counts = store.active_counts_by_type()
        prev_active = sum(prior_counts.values())
        run_state["prev_active"] = prev_active
        summary["prev_active"] = prev_active

        http = HttpClient(
            settings.user_agent,
            timeout=settings.timeout,
            max_retries=settings.max_retries,
            delay=settings.request_delay,
        )

        # ------------------------------------------------------------------
        # 1. Listing snapshots
        # ------------------------------------------------------------------
        outcomes = pull_all_sources(http)
        seen_ids: set[int] = set()
        ok_types: set[int] = set()
        active_sources: list[dict[str, Any]] = []
        problem_sources: list[dict[str, Any]] = []
        new_items = 0
        obs_added = 0
        extended_events = 0
        reopened_events = 0
        images_skipped_policy = 0
        now_iso = utc_now_iso()

        with store.conn:
            for out in outcomes:
                spec = out.spec
                type_id = spec.auction_type_id
                prior_n = int(prior_counts.get(type_id, 0))
                alert, err_msg = _source_error_scope(out, prior_n)
                if out.status == "ok":
                    ok_types.add(type_id)
                elif out.status == "inactive":
                    ok_types.add(type_id)
                    if prior_n >= 3:
                        warnings.append(
                            f"{spec.family}:{type_id} ({spec.label}) returned no listings; "
                            f"{prior_n} previously active lots will be reconciled."
                        )
                elif out.status == "auth_denied":
                    if alert:
                        errors.append(err_msg or f"{spec.family}:{type_id} authorization failed")
                        problem_sources.append(
                            {
                                "family": spec.family,
                                "auction_type_id": type_id,
                                "label": spec.label,
                                "status": out.status,
                                "http_status": out.http_status,
                                "error": err_msg,
                                "severity": "error",
                            }
                        )
                    else:
                        ok_types.add(type_id)
                else:  # failed
                    if err_msg:
                        if alert:
                            errors.append(err_msg)
                            problem_sources.append(
                                {
                                    "family": spec.family,
                                    "auction_type_id": type_id,
                                    "label": spec.label,
                                    "status": out.status,
                                    "http_status": out.http_status,
                                    "error": out.error,
                                    "severity": "error",
                                }
                            )
                        else:
                            warnings.append(err_msg)
                            problem_sources.append(
                                {
                                    "family": spec.family,
                                    "auction_type_id": type_id,
                                    "label": spec.label,
                                    "status": out.status,
                                    "http_status": out.http_status,
                                    "error": out.error,
                                    "severity": "warning",
                                }
                            )
                    continue

                if out.items:
                    active_sources.append(
                        {
                            "family": spec.family,
                            "auction_type_id": type_id,
                            "label": spec.label,
                            "seen": len(out.items),
                            "total_count": out.total_count,
                        }
                    )
                for item in out.items:
                    res = store.upsert_listing(item, now_iso)
                    seen_ids.add(res.item_id)
                    new_items += int(res.is_new)
                    obs_added += int(res.changed)
                    extended_events += int(res.extended)
                    reopened_events += int(res.reopened)

            fin = store.finalize_missing(seen_ids, ok_types, now_iso)
            # Plate lots are fully described by the listing API; mark their
            # pending detail pages as skipped so they neither consume detail
            # fetches nor queue generated plate images.
            store.skip_details_for_families(DETAIL_SKIP_FAMILIES, now_iso)
            store.backfill_plate_emirates()

        active_seen = len(seen_ids)
        obs_added += fin["ended"] + fin["removed"]
        run_state.update(
            {
                "active_seen": active_seen,
                "new_items": new_items,
                "observations_added": obs_added,
                "ended_count": fin["ended"],
                "removed_count": fin["removed"],
            }
        )
        summary["active_sources"] = active_sources
        summary["problem_sources"] = problem_sources
        summary["counts_at_snapshot"] = {
            "seen": active_seen,
            "new_items": new_items,
            "observations_added": obs_added,
            "ended": fin["ended"],
            "removed": fin["removed"],
            "extended": extended_events,
            "reopened": reopened_events,
        }
        logger.info(
            "listing snapshot: seen=%d prev_active=%d new=%d obs_added=%d ended=%d removed=%d extended=%d reopened=%d",
            active_seen,
            prev_active,
            new_items,
            obs_added,
            fin["ended"],
            fin["removed"],
            extended_events,
            reopened_events,
        )

        # ------------------------------------------------------------------
        # 1b. Properties available for reopen (separate previous-auctions list)
        # ------------------------------------------------------------------
        # When a property auction ends it can be restarted by bidding at least
        # the listed ReOpenPrice. Those lots are not in the active properties
        # listing; they live under /previousauctions, backed by /api/Properties
        # with IsPrevious=true. Track each reopen episode there; if the lot is
        # reopened later it reappears in the active listing and is recorded as
        # a `reopened` observation by upsert_listing above.
        reopen_summary: dict[str, Any] = {"status": "not_checked"}
        try:
            prev_out = fetch_previous_properties(http)
            if prev_out.status in ("ok", "inactive"):
                prev_items = prev_out.items if prev_out.status == "ok" else []
                prev_now = utc_now_iso()
                new_episodes = 0
                seen_reopen: set[int] = set()
                with store.conn:
                    for pitem in prev_items:
                        iid, is_new_episode = store.upsert_reopen_listing(pitem, prev_now)
                        seen_reopen.add(iid)
                        new_episodes += int(is_new_episode)
                    closed = store.close_missing_reopen(seen_reopen, prev_now)
                    reopen_counts = store.reopen_counts()
                reopen_summary = {
                    "status": prev_out.status,
                    "listed": len(prev_items),
                    "new_episodes": new_episodes,
                    "closed": closed,
                    "episodes_total": reopen_counts["episodes"],
                    "episodes_open": reopen_counts["open"],
                    "reopened_total": reopen_counts["reopened"],
                }
                logger.info(
                    "reopen listing: listed=%d new_episodes=%d closed=%s open_episodes=%d",
                    len(prev_items),
                    new_episodes,
                    closed,
                    reopen_counts["open"],
                )
            else:
                msg = (
                    "Property reopen listing failed: "
                    f"{prev_out.error or prev_out.http_status}. Open reopen episodes were left unchanged."
                )
                warnings.append(msg)
                reopen_summary = {
                    "status": prev_out.status,
                    "http_status": prev_out.http_status,
                    "error": prev_out.error,
                }
                logger.warning(msg)
        except Exception as exc:
            msg = f"Property reopen listing crashed: {type(exc).__name__}: {exc}"
            warnings.append(msg)
            reopen_summary = {"status": "error", "error": msg}
            logger.warning(msg)
        summary["property_reopen"] = reopen_summary

        # ------------------------------------------------------------------
        # 2. Detail enrichment (new lots, retries, periodic refresh)
        # ------------------------------------------------------------------
        now_dt = utc_now()
        candidates = store.enrich_candidates(now_dt, refresh_details_days, limit_details)
        details_ok = details_unavailable = details_errors = 0
        if candidates:
            logger.info("detail enrichment: %d candidate(s)", len(candidates))
        for row in candidates:
            item_id = int(row["id"])
            url = row["url"] or fallback_detail_url(
                int(row["auction_type_id"]), row["lot_id"], row["family"]
            )
            resp = http.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml", "Referer": WEB_BASE + "/"},
            )
            now_detail = utc_now_iso()
            if resp.status != 200:
                if resp.status in (404, 410):
                    details_unavailable += 1
                    with store.conn:
                        store.mark_detail_unavailable(item_id, f"HTTP {resp.status}", now_detail)
                else:
                    details_errors += 1
                    with store.conn:
                        store.mark_detail_error(item_id, resp.error or f"HTTP {resp.status}", now_detail)
                continue
            try:
                parsed = parse_detail_html(
                    resp.text,
                    resp.url or url,
                    image_width=settings.image_width,
                    image_height=settings.image_height,
                )
            except DetailParseError as exc:
                details_errors += 1
                with store.conn:
                    store.mark_detail_error(item_id, f"parse error: {exc}", now_detail)
                logger.warning("detail parse failed item=%s url=%s: %s", item_id, url, exc)
                continue
            except Exception as exc:  # defensive: one weird page must not kill the run
                details_errors += 1
                with store.conn:
                    store.mark_detail_error(item_id, f"parser exception: {type(exc).__name__}: {exc}", now_detail)
                logger.warning("detail parse exception item=%s url=%s: %s", item_id, url, exc)
                continue
            if parsed is None:
                details_unavailable += 1
                with store.conn:
                    store.mark_detail_unavailable(item_id, "detail page no longer exposes lot data", now_detail)
                continue
            try:
                with store.conn:
                    images_skipped_policy += apply_image_policy(
                        parsed, settings.skip_image_families, settings.image_mode
                    )
                    store.save_detail(parsed, url, now_detail)
                details_ok += 1
            except Exception as exc:
                details_errors += 1
                try:
                    with store.conn:
                        store.mark_detail_error(item_id, f"save error: {type(exc).__name__}: {exc}", now_detail)
                except Exception:
                    logger.exception("could not record detail failure for item=%s", item_id)
                logger.warning("detail save failed item=%s url=%s: %s", item_id, url, exc)

        run_state.update(
            {
                "details_ok": details_ok,
                "details_unavailable": details_unavailable,
                "details_errors": details_errors,
            }
        )
        summary["details"] = {
            "candidates": len(candidates),
            "ok": details_ok,
            "unavailable": details_unavailable,
            "errors": details_errors,
            "limit": limit_details,
            "refresh_days": refresh_details_days,
        }
        logger.info(
            "detail enrichment done: ok=%d unavailable=%d errors=%d",
            details_ok,
            details_unavailable,
            details_errors,
        )
        if len(candidates) >= 3 and details_ok == 0 and details_errors >= 3:
            errors.append(
                f"Detail enrichment failed for all {details_errors} attempted lot pages; parsing may be broken."
            )

        # ------------------------------------------------------------------
        # 3. Media retention (keeps object storage bounded over years)
        # ------------------------------------------------------------------
        if settings.media_enabled:
            retention_stats = prune_expired_media(store, settings)
            summary["retention"] = retention_stats.as_dict()
            if retention_stats.warnings:
                warnings.extend(retention_stats.warnings)
        else:
            summary["retention"] = {
                "retention_days": settings.media_retention_days,
                "skipped_reason": "media disabled",
            }

        # Storage hygiene: versioned buckets (Backblaze B2 versions every upload)
        # keep old copies of state/ea.sqlite on each overwrite; keep only the
        # current version so old databases do not pile up at 12 copies/day.
        s3_client = S3DeleteClient.from_env()
        if s3_client is not None:
            try:
                removed_versions = s3_client.prune_noncurrent("state/ea.sqlite")
                summary["storage_hygiene"] = {"state_versions_deleted": removed_versions}
            except Exception as exc:
                message = f"storage hygiene: could not prune old state/ea.sqlite versions: {exc}"
                warnings.append(message)
                logger.warning(message)

        # ------------------------------------------------------------------
        # 4. Media downloads
        # ------------------------------------------------------------------
        if settings.media_enabled:
            media_stats: MediaStats = download_pending(
                store,
                http,
                settings,
                max_files=max_media_files,
                max_mb=max_media_mb,
                image_mode=settings.image_mode,
            )
            run_state.update(
                {
                    "assets_downloaded": media_stats.downloaded,
                    "assets_failed": media_stats.failed,
                    "bytes_downloaded": media_stats.bytes_downloaded,
                }
            )
            summary["media"] = {
                "enabled": True,
                "image_mode": settings.image_mode,
                "image_format": settings.image_format if settings.optimize_images else "original",
                "image_quality": settings.image_quality if settings.optimize_images else None,
                "image_max_edge": settings.image_max_edge if settings.optimize_images else None,
                "skip_image_families": sorted(settings.skip_image_families),
                "images_skipped_by_policy": images_skipped_policy,
                "attempted": media_stats.attempted,
                "downloaded": media_stats.downloaded,
                "failed": media_stats.failed,
                "bytes_downloaded": media_stats.bytes_downloaded,
                "budget_reached": media_stats.reached_budget,
                "max_files": max_media_files,
                "max_mb": max_media_mb,
                "archive_cap_gb": settings.media_archive_cap_gb,
                "stored_media_bytes": store.conn.execute(
                    "SELECT COALESCE(SUM(bytes), 0) FROM assets WHERE status = 'downloaded'"
                ).fetchone()[0],
            }
        else:
            summary["media"] = {"enabled": False, "reason": "disabled by configuration"}

        # ------------------------------------------------------------------
        # 5. Anomaly checks and status
        # ------------------------------------------------------------------
        if active_seen == 0:
            fatal = True
            errors.append("No active lots were seen from any source. The listing API or network may be broken.")
        elif prev_active >= 100 and active_seen < 0.25 * prev_active:
            fatal = True
            errors.append(
                f"Active lots collapsed from {prev_active} to {active_seen} ({active_seen / prev_active:.0%} of previous run)."
            )
        elif prev_active >= 100 and active_seen < 0.6 * prev_active:
            warnings.append(
                f"Active lots dropped from {prev_active} to {active_seen} ({active_seen / prev_active:.0%} of previous run)."
            )

        exit_code = 1 if fatal else (2 if errors else 0)
        status = "failed" if fatal else ("degraded" if errors else "ok")
        summary["http_requests"] = http.request_count
        summary["app_version"] = APP_VERSION
        summary["parser_version"] = PARSER_VERSION
        summary["active_by_type_after"] = store.active_counts_by_type()

        if export:
            summary["exports"] = export_all(store, settings)

        finished_at = utc_now_iso()
        store.finish_run(
            run_id,
            finished_at=finished_at,
            status=status,
            exit_code=exit_code,
            prev_active=run_state["prev_active"],
            active_seen=run_state["active_seen"],
            new_items=run_state["new_items"],
            observations_added=run_state["observations_added"],
            ended_count=run_state["ended_count"],
            removed_count=run_state["removed_count"],
            details_ok=run_state["details_ok"],
            details_unavailable=run_state["details_unavailable"],
            details_errors=run_state["details_errors"],
            assets_downloaded=run_state["assets_downloaded"],
            assets_failed=run_state["assets_failed"],
            bytes_downloaded=run_state["bytes_downloaded"],
            errors_json=json.dumps(errors, ensure_ascii=False),
            warnings_json=json.dumps(warnings, ensure_ascii=False),
            summary_json=json.dumps(summary, ensure_ascii=False),
        )
        try:
            store.prune_run_log(keep=500)
        except Exception:
            logger.exception("could not prune old run_log rows")
        health = build_health(store, settings)
        write_health(settings, health)
        logger.info(
            "sync finished status=%s exit_code=%d requests=%d observations=%d details_ok=%d media=%d",
            status,
            exit_code,
            http.request_count,
            run_state["observations_added"],
            run_state["details_ok"],
            run_state["assets_downloaded"],
        )
        return exit_code

    except Exception as exc:
        logger.exception("sync crashed: %s", exc)
        errors.append(f"unhandled error: {type(exc).__name__}: {exc}")
        summary["app_version"] = APP_VERSION
        summary["parser_version"] = PARSER_VERSION
        try:
            if run_id is not None:
                store.finish_run(
                    run_id,
                    finished_at=utc_now_iso(),
                    status="failed",
                    exit_code=1,
                    prev_active=run_state["prev_active"],
                    active_seen=run_state["active_seen"],
                    new_items=run_state["new_items"],
                    observations_added=run_state["observations_added"],
                    ended_count=run_state["ended_count"],
                    removed_count=run_state["removed_count"],
                    details_ok=run_state["details_ok"],
                    details_unavailable=run_state["details_unavailable"],
                    details_errors=run_state["details_errors"],
                    assets_downloaded=run_state["assets_downloaded"],
                    assets_failed=run_state["assets_failed"],
                    bytes_downloaded=run_state["bytes_downloaded"],
                    errors_json=json.dumps(errors, ensure_ascii=False),
                    warnings_json=json.dumps(warnings, ensure_ascii=False),
                    summary_json=json.dumps(summary, ensure_ascii=False),
                )
        except Exception:
            logger.exception("Could not write failed run_log entry")
        try:
            health = build_health(store, settings)
            write_health(settings, health)
        except Exception:
            logger.exception("Could not write health snapshot after failure")
        return 1
    finally:
        store.close()
