# Emirates Auction Tracker

A small, dependency-free Python tracker for public Emirates Auction listings. It records the price history of every lot it sees, saves listing photos and documents, and produces a health snapshot you can watch from GitHub Actions, the command line, or an OpenCode automation.

Everything runs on the Python standard library and SQLite. There is no server to maintain: GitHub Actions runs the schedule and stores state in git plus an S3-compatible bucket (Cloudflare R2 or Backblaze B2).

> Use of the site's public endpoints is based on permission from an Emirates Auction representative. Keep request rates gentle (`EA_REQUEST_DELAY`, default 0.2s) and set `EA_CONTACT` so requests identify you.

## What it does

Each run:

1. Pulls the active-lot listing for every public auction type (vehicles, properties, general/surplus items, number plates, Etisalat plans, and others).
2. Records a `listing` observation only when a lot is new or its price, bid count, end time, or buy-now flag changes.
3. Finalizes lots that disappear from a *successful* source: expired lots become `ended` (final price = last seen price, confidence `last_seen`); unexpired lots become `removed` after missing two snapshots. Sources that fail or return "no auction running" never finalize anything.
4. Enriches a bounded number of active lot detail pages per run (`__NEXT_DATA__` payload) for specs, description, full gallery, and document links.
5. Downloads a bounded number of images and documents for active lots, deduplicated by SHA-256 and stored under `media/<aa>/<sha256>.<ext>`. When Pillow is available, images are resized and re-encoded to compact WebP (or AVIF); otherwise the original file is kept.
6. Applies media retention: once a lot has been ended or removed for `EA_MEDIA_RETENTION_DAYS` (default 5), its stored media is deleted from object storage and from the `assets` table. Price history, descriptions, specs, and each lot's image/document counts stay in SQLite forever. A file shared with an active or recently ended lot is never deleted.
7. Exports CSVs and writes `health.json`, then exits with a status an automation can act on.

History starts at first collection; the public site does not expose historical prices.

### Sources

| Family | Endpoint | Auction type IDs |
| --- | --- | --- |
| Vehicles & machinery | `/api/Vehicles` | 4, 33, 50, 53 |
| Properties | `/api/Properties` | 9 |
| General items & special auctions | `/api/Surpluses` | 5, 38, 39, 40, 41, 45, 48, 52, 59, 60, 61, 64, 65, 68 |
| Number plates (online) | `/api/Plates` | 1, 7, 12, 15, 21, 25, 46, 47, 58 |
| Number plates (buy now) | `/api/PlatesBuyNow` | 14, 16, 18, 23, 27 |
| Number plates (physical) | `/api/PlatesPhysical` | 2, 22, 28 |
| Etisalat plans & #Tags | `/api/Mobiles` | 10, 11, 17, 122, 123, 124 |
| Emirates Skywards | `/api/asset` | 63 |

A `204`, or HTTP 400 with code `212`, means no auction of that type is running; that is treated as "inactive", not as a failure. Types that have never had active lots are probed every run and their inactive/denied responses stay quiet. `ea_tracker/config.py` is the single place to adjust this catalog.

### Data model

SQLite (`ea.sqlite`) has five tables:

- `items` — one row per `(auction_type_id, lot_id)`; the API `Id` is the lot key.
- `observations` — price/bid/end-time history with `event` of `listing`, `detail`, `ended`, or `removed`.
- `assets` — image and document URLs for retained and queued media, with download status, attempts, SHA-256, byte size, and stored path. Rows whose media is removed by retention are deleted so the table stays bounded; `items.image_count` and `items.document_count` keep each lot's counts.
- `run_log` — one row per sync with counts, exit code, errors, and warnings (newest 500 rows kept).
- `meta` — app/schema/parser versions.

Detail pages move a lot's `detail_status` from `pending` to `ok`, `error` (retried up to 3 attempts), or `unavailable` (HTTP 404/410 or no lot payload; skipped until the lot disappears and comes back). Successfully fetched details are refreshed every 30 days by default. A lot that reappears after ending or removal is treated as a fresh listing and its details are fetched again.

Media downloads use soft caps per run (250 files / 250 MB by default; the workflow uses 600 files). Only active lots are queued: pending/failed downloads on a lot that ended are dropped rather than left in the queue. Downloaded media stays until the lot has been inactive for `EA_MEDIA_RETENTION_DAYS` (default 5); the retention pass then deletes the object from the bucket and removes the asset rows. Pending assets get 3 attempts; failed assets on active lots are retried after a 7-day cooldown, up to 8 attempts. With `EA_IMAGE_MODE=cover`, only the first gallery image plus all documents are queued. Image URLs request `EA_IMAGE_WIDTH` x `EA_IMAGE_HEIGHT` (1280x960 by default) from the CDN.

With `EA_OPTIMIZE_IMAGES=true` (the default) and Pillow installed, JPEG/PNG/WebP images are EXIF-rotated, scaled down so the longest edge is at most `EA_IMAGE_MAX_EDGE` (960 by default), and saved as WebP at `EA_IMAGE_QUALITY` (78) or AVIF if `EA_IMAGE_FORMAT=avif` (use quality around 55). The optimized file replaces the downloaded one only if it is smaller; animated GIF/WebP, SVG, HEIC, and any image Pillow cannot decode are stored unchanged. The original CDN URL stays in `assets.source_url`. The GitHub workflow installs Pillow automatically; for local runs, `pip install pillow` enables the same behavior, and without it images are stored as downloaded.

Measured on live listings: 1280x960 CDN JPEGs averaged 89–145 KB, while stored WebP at 960 px and quality 78 averaged about 41–44 KB for vehicle photos, 43–64 KB for property photos, and 54 KB for furniture/general-item photos (roughly 50–60% smaller) at visually equivalent quality; AVIF at quality 55 was about 25–30% smaller than WebP.

### Outputs

Under the data directory (default `data/`):

| Path | Description |
| --- | --- |
| `ea.sqlite` | Full database |
| `exports/items.csv` | All lots ever seen |
| `exports/active_items.csv` | Currently active lots |
| `exports/price_history.csv` | Every observation, joined with lot title/url fields |
| `exports/assets.csv` | Retained and queued images/documents with status, SHA-256, `stored_path`, and `public_url` (when `EA_MEDIA_PUBLIC_URL` is set) |
| `health.json` | Last run, counts, media stats, errors/warnings — safe to read without the database |
| `media/<aa>/<sha256>.<ext>` | Content-addressed images (`.webp`/`.avif` when optimized, otherwise original) and documents |

To keep the git repository small over years, the GitHub workflow commits only `health.json` (every run) and `active_items.csv` (once per UTC day). `items.csv`, `price_history.csv`, and `assets.csv` are generated in CI for inspection but are git-ignored and not committed; regenerate all four at any time from the database with `python -m ea_tracker export --data-dir <dir>`.

`python -m ea_tracker doctor` exits `0` when healthy, `2` when degraded (stale, last run degraded, no active items), and `1` when failed.

## Quick start (local)

Requires Python 3.11 or newer (CI uses 3.12). No packages are required. Installing `pillow` is optional and enables WebP/AVIF image optimization; the GitHub workflow installs it for you.

```bash
pip install pillow   # optional: shrink stored images to WebP/AVIF
python -m ea_tracker sync --data-dir data
python -m ea_tracker doctor --data-dir data
python -m ea_tracker export --data-dir data
python -m ea_tracker version
```

Useful sync options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--limit-details N` | 250 | Max detail pages per run; `0` = unlimited |
| `--refresh-details-days N` | 30 | Refresh already-fetched details older than N days; `0` = never |
| `--max-media-files N` | 250 | Max media downloads (attempts) per run; `0` = unlimited |
| `--max-media-mb N` | 250 | Soft byte budget for media per run; `0` = unlimited |
| `--media-retention-days N` | 5 | Keep stored media for N days after a lot ends; `0` = keep forever (needs S3 env; skipped without object storage) |
| `--image-mode all\|cover` | all | Gallery images or cover image + documents |
| `--no-media` | off | Skip media downloads |
| `--no-export` | off | Skip CSV export |
| `--delay`, `--timeout`, `--max-retries` | 0.2, 30, 4 | Network pacing |
| `--contact`, `--data-dir`, `-v` | | Common options |

`doctor` options: `--json` for machine output, `--max-age-hours` (default 6), and remote modes:

```bash
# Committed health snapshot from a public GitHub repo (set GITHUB_TOKEN for private repos)
python -m ea_tracker doctor --repo owner/repo --branch main --max-age-hours 8

# Or from a local clone's origin/<branch>, without touching the working tree
python -m ea_tracker doctor --git-dir C:\path\to\repo --branch main --max-age-hours 8
```

Environment variables: `EA_DATA_DIR`, `EA_CONTACT`, `EA_REQUEST_DELAY`, `EA_TIMEOUT`, `EA_MAX_RETRIES`, `EA_IMAGE_WIDTH`, `EA_IMAGE_HEIGHT`, `EA_MEDIA_ENABLED`, `EA_IMAGE_MODE`, `EA_MEDIA_PUBLIC_URL`, `EA_OPTIMIZE_IMAGES`, `EA_IMAGE_FORMAT`, `EA_IMAGE_MAX_EDGE`, `EA_IMAGE_QUALITY`, `EA_MEDIA_RETENTION_DAYS`, plus `EA_LIMIT_DETAILS`, `EA_REFRESH_DETAILS_DAYS`, `EA_MAX_MEDIA_FILES`, `EA_MAX_MEDIA_MB`, and `EA_MAX_AGE_HOURS` as defaults for the matching options.

A first live run from a clean directory found about 1,800 active lots across 11 active auction types (1,324 vehicles, 104 general items, 287 buy-now plates, 52 properties, 30 online plates) in roughly 20 seconds of listing requests. Detail and media backlogs then drain at the per-run budgets.

## Deploy on GitHub Actions (no VPS)

The repository ships two workflows:

- `.github/workflows/sync.yml` — every 2 hours at :17 UTC (plus manual runs). Restores `state/ea.sqlite` from object storage, runs `sync` (details, media retention, media downloads, exports), uploads new media then the database, commits `data/health.json` every run and `data/exports/active_items.csv` once per UTC day, and fails the job if the sync exits non-zero.
- `.github/workflows/backup.yml` — weekly on Sunday at 02:43 UTC. Verifies the database, uploads a gzipped `state/backups/ea-YYYY-MM-DD.sqlite.gz`, keeps the 4 newest weekly copies, and permanently removes older keys and noncurrent versions (needed because Backblaze B2 keeps file versions).

### 1. Push the repository to GitHub

A **public** repository is recommended: GitHub Actions minutes are free and unlimited for public repos, and the CSV exports are committed anyway. On a private repo with the Free plan (2,000 minutes/month), a 2-hour schedule that downloads 250 details and 250 media files per run can approach the monthly limit; either lower the cadence in `sync.yml` (for example `17 */6 * * *`) or reduce the per-run budgets.

### 2. Create the object storage bucket

The workflow talks to any S3-compatible bucket through the AWS CLI that is preinstalled on GitHub runners.

**Cloudflare R2**

1. Create a bucket (for example `ea-tracker`).
2. Create an R2 API token with *Object Read & Write* access scoped to that bucket. Note the Access Key ID and Secret Access Key.
3. Endpoint: `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, region: `auto`.
4. Optional: enable public access (`r2.dev` subdomain or a custom domain) and set the repository variable `EA_MEDIA_PUBLIC_URL` to that base URL (for example `https://pub-xxxxxxxx.r2.dev`). `assets.csv` then gets a ready-to-open `public_url` column. The tracker's `stored_path` already starts with `media/`, so do not append `/media` to the base URL.
5. Bucket versioning is optional and safe with the tracker: media retention and backup pruning permanently delete every version of removed keys, and each sync removes old versions of `state/ea.sqlite`.

**Backblaze B2**

1. Create a private bucket.
2. Create an Application Key with read/write access to the bucket.
3. Endpoint: `https://s3.<region>.backblazeb2.com` (for example `https://s3.us-west-004.backblazeb2.com`), region: `<region>` (for example `us-west-004`).
4. Optionally expose the bucket publicly (B2 + Cloudflare, or a public bucket) and set `EA_MEDIA_PUBLIC_URL`.
5. No lifecycle rule or versioning change is needed: Backblaze B2 keeps file versions by default, and the tracker permanently deletes all versions of expired media, old state databases, and old backups itself (see [Backups and restore](#backups-and-restore)).

### 3. Add secrets and variables

In GitHub: **Settings → Secrets and variables → Actions**.

Secrets:

| Secret | Example |
| --- | --- |
| `S3_BUCKET` | `ea-tracker` |
| `S3_ENDPOINT` | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `S3_REGION` | `auto` (R2) or `us-west-004` (B2) |
| `S3_ACCESS_KEY_ID` | Access key / key ID |
| `S3_SECRET_ACCESS_KEY` | Secret key / application key |

Variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `EA_CONTACT` | empty | Contact string in the User-Agent (recommended) |
| `EA_MEDIA_PUBLIC_URL` | empty | Public bucket base URL for `public_url` in exports |
| `EA_REQUEST_DELAY` | `0.2` | Seconds between HTTP requests |
| `EA_IMAGE_WIDTH`, `EA_IMAGE_HEIGHT` | `1280`, `960` | Requested CDN image size |
| `EA_OPTIMIZE_IMAGES` | `true` | Re-encode images with Pillow (workflow installs it) |
| `EA_IMAGE_FORMAT` | `webp` | `webp` (widely supported) or `avif` (smaller) |
| `EA_IMAGE_MAX_EDGE` | `960` | Longest stored edge in pixels; `0` keeps dimensions |
| `EA_IMAGE_QUALITY` | `78` | Encoder quality 1–100 (try `55` with AVIF) |
| `EA_LIMIT_DETAILS` | `250` | Detail pages per scheduled run |
| `EA_REFRESH_DETAILS_DAYS` | `30` | Detail refresh age |
| `EA_MAX_MEDIA_FILES` | `250` | Media files per scheduled run |
| `EA_MAX_MEDIA_MB` | `250` | Media MB budget per scheduled run |
| `EA_IMAGE_MODE` | `all` | `all` or `cover` for scheduled runs |
| `EA_MEDIA_RETENTION_DAYS` | `5` | Days to keep stored media after a lot ends/removes; `0` keeps media forever |

Manual runs from the Actions tab show a form with these knobs pre-filled at the built-in defaults; values entered in the form override repository variables for that run.

### 4. Run it once by hand

Open **Actions → Sync Emirates Auction → Run workflow**. The first run creates the database and uploads it to `state/ea.sqlite`; the first run's exports and `health.json` are committed back to the branch. Wait for a second run (or trigger another) to confirm the restore/upload round-trip works.

Notes:

- Expect the first day to be a catch-up: each run enriches a bounded number of pending detail pages and downloads a bounded number of media files, so a ~1,800-lot backlog clears over several runs (roughly a day for details; media depends on the per-run budgets, gallery sizes, and how long lots stay active). Media for lots that end before the queue reaches them is dropped.
- The workflow needs **Read and write permissions** for `GITHUB_TOKEN` (default for repositories) and the branch must allow the bot commit. If the branch is protected, allow `github-actions[bot]` to push or run on an unprotected branch.
- GitHub cron is best effort and can be delayed at busy times. That is why the health check-in exists; the 2-hour cadence gives plenty of slack for a "stale after 8 hours" alert.
- A run that exits `2` (degraded) or `1` (failed) still uploads the database and commits outputs before the job is marked failed, so you keep whatever was collected and get the red X / email notification.

### Mode without object storage

If the `S3_*` secrets are absent, `sync.yml` still runs: it passes `--no-media` and commits `data/ea.sqlite` and `data/health.json` on every run (plus `active_items.csv` once a day). This is a zero-setup fallback for trying the tracker, but the database commits grow the repository over time, no images/documents are saved, and media retention is skipped.

When you later add the `S3_*` secrets, the first storage-enabled run seeds `state/ea.sqlite` from the git-tracked database automatically, so no history is lost. You can then remove the tracked database with `git rm --cached data/ea.sqlite` in a normal commit if you want to keep the repo smaller.

## Operations

### Where state lives

- **Object storage** (`state/ea.sqlite`, `media/...`, `state/backups/...`): the live database (only its current version is kept), retained media (active lots plus the retention window), and compressed weekly backups.
- **Git** (`data/health.json` every run, `data/exports/active_items.csv` once per UTC day, plus `data/ea.sqlite` only in fallback mode): small human-readable snapshots. Full-history CSVs are not tracked.

The database and bucket stay consistent across runs: new media is uploaded before the database that references it, and retention deletes an object only after confirming no active or recently ended lot still references the same content-addressed path, then removes the asset rows. A failed delete leaves the rows in place and is retried on the next run.

### Backups and restore

- `backup.yml` runs weekly, verifies `PRAGMA integrity_check` and a non-zero item count, writes gzipped `state/backups/ea-YYYY-MM-DD.sqlite.gz`, and keeps the 4 newest copies (about a month). It also permanently deletes older backup keys and noncurrent versions, so hidden versions cannot accumulate. You can run it on demand from the Actions tab.
- **Backblaze B2 keeps file versions by default.** A plain delete (including `aws s3 rm`) only adds a delete marker; the bytes and their versions remain stored and billed. The tracker handles this: media retention purges every version and delete marker of an expired object, each sync removes old versions of `state/ea.sqlite` (otherwise 12 uploads/day would pile up), and the backup workflow purges old backup versions. On Cloudflare R2 the same code works with or without bucket versioning. If you add extra bucket lifecycle rules, make sure they do not keep deleted media versions alive.
- For a local copy, either copy `data/ea.sqlite` right after a run finishes, or use `sqlite3 ea.sqlite ".backup backup.sqlite"` / Python's `sqlite3.Connection.backup`.

To restore:

1. Disable both workflows (Actions → workflow → `...` → Disable workflow) so no sync overwrites your restore.
2. Download the chosen backup and verify it locally: `gzip -dc ea-YYYY-MM-DD.sqlite.gz > ea.sqlite`, then `python -c "import sqlite3; print(sqlite3.connect('ea.sqlite').execute('PRAGMA integrity_check').fetchone())"` and run `python -m ea_tracker doctor --data-dir <dir>` against a folder containing it as `ea.sqlite` (plus your latest `health.json` if you have one).
3. Upload it to `state/ea.sqlite` with your S3 tooling, re-enable the workflows, and trigger a manual run.

If a media object is ever lost from the bucket while its asset row is still present, set the row back to `status='pending', attempts=0, last_error=NULL` with any SQLite client; the next runs download it again into the same content-addressed path. Restoring a database from before a retention run can bring back asset rows whose media has already been deleted; the next sync's retention pass removes those rows again (and a lot that reappears is re-fetched). Old backups recover the database, not media that retention has already removed.

### Storage growth and cost controls

Media is the only large cost driver. Live samples across families (before retention):

- Vehicles: 36–51 gallery photos (about 41 on average) plus usually one PDF (0.3–0.6 MB). About 1,100 vehicles turn over per week.
- Properties: 9–100 photos (about 43) plus 0–5 documents per lot.
- General/surplus items: 16–224 photos, some with a PDF; plates: one photo, no documents.

At WebP 960 px quality 78 (about 45–55 KB per image), full galleries and documents cost roughly **2.5–3 GB per week** (about 0.4 GB/day, 140–150 GB/year) in new lots. The active catalogue on its own (live lots only) is around **3.5–4 GB** once fully downloaded. Keeping every gallery forever would fill the 10 GB free tier in about three weeks.

Media retention keeps the steady state bounded:

| Policy | Approximate steady-state storage |
| --- | --- |
| Full galleries + documents, live lots + 5-day retention (default) | ~5.5–6.5 GB |
| Same with 7-day retention | ~6.5–7.5 GB |
| Same with 3-day retention | ~5–5.5 GB |
| Retention disabled (`EA_MEDIA_RETENTION_DAYS=0`) | grows ~2.5–3 GB/week |

The `assets.downloaded_bytes` field in `health.json` reports retained media bytes, so you can watch actual usage. The rest of the state is deliberately small: `items` and `observations` grow with each lot and bid change (roughly tens of MB per year), rows for removed media are deleted, `run_log` is capped at 500 rows, only `health.json` + daily `active_items.csv` are committed to git, old bucket versions are purged (media retention, `state/ea.sqlite`, and backups), and backups are 4 gzipped weekly copies. Expect the database and backups together to reach only a few hundred MB after several years.

Knobs, roughly in order of impact:

1. `EA_MEDIA_RETENTION_DAYS` — default 5; lower it to 3 for more headroom, or raise it to 7 for a week-long grace window after an auction ends. `0` keeps everything forever and will exceed the free tier quickly.
2. `EA_IMAGE_MODE=cover` — only the cover image per lot plus all documents for live lots; cuts the media footprint sharply if you do not need every gallery photo.
3. `EA_IMAGE_FORMAT=avif` (with `EA_IMAGE_QUALITY=55`) — roughly 25–30% smaller than WebP; supported by current browsers.
4. `EA_IMAGE_MAX_EDGE=800` (and/or `EA_IMAGE_WIDTH`/`EA_IMAGE_HEIGHT` around `800` x `600`) — smaller stored images.
5. `EA_IMAGE_QUALITY` — lower it (for example 70) for smaller files at some quality cost.
6. `EA_MAX_MEDIA_FILES` and `EA_MAX_MEDIA_MB` — cap how much is downloaded per run.
7. Sync cadence in `sync.yml` — fewer runs per day slows detail/media catch-up but keeps listing coverage as long as runs stay under a few hours.

Backblaze B2's free tier includes 10 GB of storage and does not require a payment method; overflow is about $6.95/TB-month (a payment method would be needed to go past the free tier, and note Backblaze requires one for paid usage). Cloudflare R2 requires a card on file even for its free tier. GitHub Actions is free for public repositories. Documents (PDFs) are stored as-is and are not optimized; if you switch to `cover` mode they become the main media cost.

### Anomaly protection

A run is marked **failed** (exit 1) when no active lots are seen at all, or when active lots drop below 25% of the previous run (when the previous run had at least 100). A drop below 60% is recorded as a **degraded** warning. Source failures on core families (vehicles, properties) or on any type that currently has active lots in the database also mark the run degraded. This is what stops a partial API outage from silently finalizing lots.

If a run fails:

1. Read `Last errors` from `python -m ea_tracker doctor` or the `errors`/`summary.problem_sources` fields in `health.json`.
2. If a core source failed, wait for the next run before touching the database; failed sources do not finalize their lots.
3. If the API response shape changed, update the relevant normalizer/parser (`sources.py` / `parsers.py`, covered by fixture tests in `tests/`).
4. If a source keeps returning 401/403 while it has active lots, check whether its public endpoint moved; adjust `SOURCE_SPECS` in `config.py`.

Detail pages that fail to parse land in `detail_status='error'` (up to 3 attempts) and do not block listing history. `unavailable` lots are not retried until the lot disappears and reappears.

### Keeping it running for years

No setup like this is "set and forget", but this one is built so failures are visible instead of silent. What to expect over a long run:

- **Emirates Auction changes are the main risk.** The API endpoints, `__NEXT_DATA__` page payload, CDN URL templates, or access rules can change at any time, and permission to access the site is not something this project controls. Listing breakage shows up as a failed/degraded run within hours; a detail-page format change shows up as detail errors while listing history keeps flowing. Fixes are normally localized to `sources.py` or `parsers.py` and covered by the fixture tests.
- **GitHub may pause the schedule.** In public repositories, GitHub can disable scheduled workflows after 60 days without repository activity. This workflow pushes a commit every run, which normally keeps the repository active, but the rule is applied automatically and not fully documented. If a check-in reports that the tracker is stale, open the Actions tab: a "workflow was disabled" banner has a one-click **Enable workflow** button (or `gh workflow enable sync.yml`). Running the workflow manually also clears it.
- **GitHub cron is best effort.** Runs can be delayed at busy times, which the 8-hour freshness check tolerates. If runs stop entirely, the OpenCode automation (or GitHub's failed-workflow email) is your alert; nothing in the database is lost by a missed run.
- **Storage is bounded by design.** Full media is kept for live lots plus a short grace window after they end (default 5 days, `EA_MEDIA_RETENTION_DAYS`), then removed from the bucket; price history, descriptions, specs, and per-lot media counts stay forever. Git holds only `health.json` and the daily active snapshot, backups are 4 compressed weekly copies, and old asset rows are deleted. Check `assets.downloaded_bytes` in `health.json` occasionally and lower the retention days or switch to `cover`/`avif` if the bucket approaches 8–9 GB (see [Storage growth and cost controls](#storage-growth-and-cost-controls)).
- **Keep the code boring.** The tracker itself still has no required pip packages (Pillow is used only when present, and the workflow pins it to `13.x`), Python is pinned to 3.12 in CI, and the SQLite schema has a version number for future migrations. Updating the two GitHub action versions in the workflows is the only routine maintenance.

## Monitoring with OpenCode

`health.json` is committed on every run and `doctor` can evaluate it remotely, so an OpenCode automation does not need the database or your storage credentials. See [docs/OPENCODE_AUTOMATION.md](docs/OPENCODE_AUTOMATION.md) for a ready-to-use setup:

- Shell automation (cheap): runs `python -m ea_tracker doctor --repo owner/repo --max-age-hours 8` every few hours.
- Prompt automation (actionable): wakes an agent that runs the same check, reads `last_run.errors`/`warnings`, and investigates or reports.

`scripts/ea.py` is a thin wrapper around the same CLI that works from any working directory, which is handy for scheduled automations:

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite covers normalization, real fixture pages for vehicle/property/surplus/online-plate/buy-now-plate details, listing sources and pagination, store history/finalization, media validation, image optimization, media retention, S3 delete signing (against a local stub server), health evaluation, and remote health lookups. Image optimization tests run when Pillow is importable and are skipped otherwise. Fixtures live in `tests/fixtures/`; no network access is needed for tests.

## Project layout

```
ea_tracker/
  config.py     settings and auction source catalog
  net.py        stdlib HTTP client with retries and pacing
  sources.py    listing fetch, paging, normalization
  parsers.py    detail-page __NEXT_DATA__ parsing
  normalize.py  shared parsing/formatting helpers
  store.py      SQLite schema, upserts, history, finalization, asset queue, retention plan
  media.py      bounded, validated, content-addressed downloads
  retention.py  media retention: prunes expired objects and asset rows
  objectstore.py  zero-dependency S3 DeleteObject client (SigV4) for retention
  images.py     optional WebP/AVIF optimization with Pillow (falls back cleanly)
  exports.py    CSV exports
  health.py     health snapshot, doctor evaluation, remote health lookup
  sync.py       one complete run
  cli.py        sync / doctor / export / version
.github/workflows/
  sync.yml      scheduled sync, storage, commits
  backup.yml    weekly database backup
docs/
  OPENCODE_AUTOMATION.md
scripts/
  ea.py         run the CLI from any working directory
tests/
```
