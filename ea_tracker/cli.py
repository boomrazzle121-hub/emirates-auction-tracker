"""Command line entry point for the Emirates Auction tracker."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from .config import APP_VERSION, DEFAULT_MEDIA_RETENTION_DAYS, PARSER_VERSION, SCHEMA_VERSION, Settings
from .exports import export_all
from .health import (
    build_health,
    doctor_report,
    evaluate_health,
    fetch_remote_health,
    format_doctor,
    git_remote_health,
    load_health_file,
    write_health,
)
from .store import Store
from .sync import run_sync
from .watch import (
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_LEAD_MINUTES,
    DEFAULT_MAX_MINUTES,
    load_watch_status,
    run_watch,
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw is not None and raw.strip() != "" else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw is not None and raw.strip() != "" else default
    except ValueError:
        return default


def _common_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--data-dir", default=None, help="Data directory (default: data, or EA_DATA_DIR)")
    p.add_argument("--contact", default=None, help="Contact string embedded in the User-Agent")
    p.add_argument("--delay", type=float, default=None, help="Minimum seconds between HTTP requests (default 0.2)")
    p.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default 30)")
    p.add_argument("--max-retries", type=int, default=None, help="Max attempts per HTTP request (default 4)")
    p.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return p


def _settings_from_args(args: argparse.Namespace, *, sync: bool = False) -> Settings:
    overrides: dict = {
        "data_dir": args.data_dir,
        "contact": args.contact,
        "request_delay": args.delay,
        "timeout": args.timeout,
        "max_retries": args.max_retries,
    }
    if sync:
        if getattr(args, "no_media", False):
            overrides["media_enabled"] = False
        if getattr(args, "image_mode", None):
            overrides["image_mode"] = args.image_mode
        if getattr(args, "media_retention_days", None) is not None:
            overrides["media_retention_days"] = max(0, int(args.media_retention_days))
        if getattr(args, "skip_image_families", None) is not None:
            overrides["skip_image_families"] = args.skip_image_families
    base = Settings.from_env(data_dir=args.data_dir)
    return base.with_overrides(**overrides)


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    if not verbose:
        logging.getLogger("ea_tracker.media").setLevel(logging.INFO)


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="python -m ea_tracker",
        description="Lightweight Emirates Auction price/media tracker (SQLite + stdlib).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sync = sub.add_parser("sync", parents=[common], help="Pull listings, enrich details, download media, export")
    sync.add_argument(
        "--limit-details",
        type=int,
        default=_env_int("EA_LIMIT_DETAILS", 250),
        help="Max detail pages to fetch this run; 0 = unlimited (default 250, env EA_LIMIT_DETAILS)",
    )
    sync.add_argument(
        "--refresh-details-days",
        type=int,
        default=_env_int("EA_REFRESH_DETAILS_DAYS", 30),
        help="Re-fetch active lot details older than this many days; 0 disables refresh (default 30)",
    )
    sync.add_argument(
        "--max-media-files",
        type=int,
        default=_env_int("EA_MAX_MEDIA_FILES", 250),
        help="Max media files downloaded this run; 0 = unlimited (default 250, env EA_MAX_MEDIA_FILES)",
    )
    sync.add_argument(
        "--max-media-mb",
        type=int,
        default=_env_int("EA_MAX_MEDIA_MB", 250),
        help="Soft media byte budget in MB per run; 0 = unlimited (default 250, env EA_MAX_MEDIA_MB)",
    )
    sync.add_argument("--no-media", action="store_true", help="Skip image/document downloads for this run")
    sync.add_argument(
        "--media-retention-days",
        type=int,
        default=_env_int("EA_MEDIA_RETENTION_DAYS", DEFAULT_MEDIA_RETENTION_DAYS),
        help="Days to keep stored media after a lot ends; 0 = keep forever (default 5, env EA_MEDIA_RETENTION_DAYS)",
    )
    sync.add_argument(
        "--image-mode",
        choices=("all", "cover"),
        default=None,
        help="Download all gallery images or only each lot's cover image plus documents (default all, env EA_IMAGE_MODE)",
    )
    sync.add_argument(
        "--skip-image-families",
        default=None,
        help=(
            "Comma-separated families whose gallery images are never downloaded, e.g. "
            "'plates_online,plates_buy_now,plates_physical' (default) or add 'vehicles' to skip "
            "car/machinery photos too; documents are always kept (env EA_SKIP_IMAGE_FAMILIES)"
        ),
    )
    sync.add_argument("--no-export", action="store_true", help="Do not regenerate CSV exports")

    watch = sub.add_parser(
        parents=[common],
        name="watch",
        help="Poll closing auctions around their end time to capture last-second bids and extensions",
    )
    watch.add_argument(
        "--lead-minutes",
        type=int,
        default=DEFAULT_LEAD_MINUTES,
        help=f"Poll types with active lots ending within this many minutes (default {DEFAULT_LEAD_MINUTES})",
    )
    watch.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Seconds between listing polls (default {DEFAULT_INTERVAL_SECONDS})",
    )
    watch.add_argument(
        "--max-minutes",
        type=int,
        default=DEFAULT_MAX_MINUTES,
        help=f"Hard stop after this many minutes (default {DEFAULT_MAX_MINUTES})",
    )
    watch.add_argument(
        "--status-file",
        default=None,
        help="Where to write watch status JSON (default <data-dir>/watch.json)",
    )

    doctor = sub.add_parser("doctor", parents=[common], help="Check freshness, last run status, and counts")
    doctor.add_argument("--json", action="store_true", help="Print machine-readable JSON for automations")
    doctor.add_argument(
        "--health-file",
        default=None,
        help="Evaluate a health.json snapshot instead of the local database (for CI/remote check-ins)",
    )
    doctor.add_argument(
        "--repo",
        default=None,
        help="Evaluate data/health.json from a GitHub repo (owner/name; public, or set GITHUB_TOKEN for private)",
    )
    doctor.add_argument(
        "--git-dir",
        default=None,
        help="Evaluate data/health.json from origin/<branch> of a local git clone (runs git fetch first)",
    )
    doctor.add_argument(
        "--branch",
        default="main",
        help="Branch to read with --repo or --git-dir (default main)",
    )
    doctor.add_argument(
        "--health-path",
        default="data/health.json",
        help="Path of health.json inside the repo (default data/health.json)",
    )
    doctor.add_argument(
        "--max-age-hours",
        type=float,
        default=_env_float("EA_MAX_AGE_HOURS", 6.0),
        help="Warn when the last run is older than this (default 6, env EA_MAX_AGE_HOURS)",
    )

    sub.add_parser("export", parents=[common], help="Regenerate CSV exports and health.json from the database")
    sub.add_parser("version", help="Print versions")
    return parser


def cmd_sync(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args, sync=True)
    _configure_logging(args.verbose)
    return run_sync(
        settings,
        limit_details=args.limit_details,
        refresh_details_days=args.refresh_details_days,
        max_media_files=args.max_media_files,
        max_media_mb=args.max_media_mb,
        export=not args.no_export,
    )


def cmd_watch(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    _configure_logging(args.verbose)
    try:
        result = run_watch(
            settings,
            lead_minutes=args.lead_minutes,
            interval_seconds=args.interval,
            max_minutes=args.max_minutes,
            status_file=args.status_file,
        )
    except Exception as exc:
        _configure_logging(True)
        import logging

        logging.getLogger("ea_tracker.watch").exception("closing watch crashed: %s", exc)
        return 1
    print(
        "closing watch: watched={watched} polls={polls} observations={observations_added} "
        "extended={extensions} ended={ended} removed={removed} stop={stop_reason}".format(**result.as_dict())
    )
    return 0


def _failed_report(name: str, message: str) -> dict:
    return {
        "verdict": "failed",
        "code": 1,
        "checked_at": None,
        "checks": [{"name": name, "ok": False, "message": message}],
        "health": {},
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    _configure_logging(args.verbose)
    settings = _settings_from_args(args)
    if args.health_file:
        try:
            health = load_health_file(Path(args.health_file))
            report = evaluate_health(health, max_age_hours=args.max_age_hours)
        except Exception as exc:
            report = _failed_report("health_file", f"{args.health_file}: {type(exc).__name__}: {exc}")
    elif args.repo:
        try:
            health = fetch_remote_health(args.repo, args.branch, args.health_path)
            report = evaluate_health(health, max_age_hours=args.max_age_hours)
        except Exception as exc:
            report = _failed_report("remote_health", f"{args.repo}@{args.branch}: {type(exc).__name__}: {exc}")
    elif args.git_dir:
        try:
            health = git_remote_health(args.git_dir, args.branch, args.health_path)
            report = evaluate_health(health, max_age_hours=args.max_age_hours)
        except Exception as exc:
            detail = getattr(exc, "stderr", "") or ""
            detail = detail.strip() if isinstance(detail, str) else ""
            suffix = f" ({detail.splitlines()[-1]})" if detail else ""
            report = _failed_report(
                "git_health",
                f"{args.git_dir} origin/{args.branch}:{args.health_path}: {type(exc).__name__}: {exc}{suffix}",
            )
    elif not settings.db_path.exists():
        report = _failed_report("database", f"No database at {settings.db_path}. Run sync first.")
    else:
        store = Store(settings.db_path)
        try:
            # Do not run migrations here: doctor should be safe to run alongside a sync.
            try:
                report = doctor_report(store, settings, max_age_hours=args.max_age_hours)
            except Exception as exc:
                report = _failed_report("doctor", f"{type(exc).__name__}: {exc}")
        finally:
            store.close()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report.get("health"):
            print(format_doctor(report))
        else:
            print(f"Status: FAILED (exit {report['code']})")
            for check in report.get("checks", []):
                print(f"[!!] {check['name']}: {check['message']}")
    return int(report["code"])


def cmd_export(args: argparse.Namespace) -> int:
    _configure_logging(args.verbose)
    settings = _settings_from_args(args)
    if not settings.db_path.exists():
        print(f"No database at {settings.db_path}. Run sync first.", file=sys.stderr)
        return 1
    store = Store(settings.db_path)
    try:
        store.init_schema()
        counts = export_all(store, settings)
        write_health(settings, build_health(store, settings))
        print(json.dumps(counts, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "sync":
        return cmd_sync(args)
    if args.command == "watch":
        return cmd_watch(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "export":
        return cmd_export(args)
    if args.command == "version":
        print(f"emirates-auction-tracker {APP_VERSION} (schema {SCHEMA_VERSION}, parser {PARSER_VERSION})")
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
