# Emirates Auction Tracker

A small, dependency-free Python tracker for public Emirates Auction listings. It records the price history of every lot it sees, saves listing photos and documents, and produces a health snapshot you can watch from GitHub Actions, the command line, or an OpenCode automation.

Everything runs on the Python standard library and SQLite. There is no server to maintain: GitHub Actions runs the schedule and stores state in git plus an S3-compatible bucket (Cloudflare R2 or Backblaze B2).

> Use of the site's public endpoints is based on permission from an Emirates Auction representative. Keep request rates gentle (`EA_REQUEST_DELAY`, default 0.2s) and set `EA_CONTACT` so requests identify you.

## What it does

Each run:

1. Pulls the active-lot listing for every public auction type (vehicles, properties, general/surplus items, number plates, Etisalat plans, and others).
2. Records a `listing` observation only when a lot is new or its price, bid count, end time, or buy-now flag changes.
3. Finalizes lots that disappear from a *successful* source: expired lots become `ended` (final price = last seen price, confidence `last_seen`); unexpired lots become `removed` after missing two snapshots. Sources that fail or return "no auction running" never finalize anything.
4. Enriches a bounded number of lot detail pages per run (`__NEXT_DATA__` payload) for specs, description, full gallery, and document links.
5. Downloads a bounded number of images and documents, deduplicated by SHA-256 and stored under `media/<aa>/<sha256>.<ext>`. When Pillow is available, images are resized and re-encoded to compact WebP (or AVIF); otherwise the original file is kept.
6. Exports CSVs and writes `health.json`, then exits with a status an automation can act on.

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
- `observations` — price/bid/end-time history with `event` of `listing`, `ended`, or `removed`.
- `assets` — every image and document URL found for a lot, with download status, attempts, SHA-256, byte size, and stored path.
- `run_log` — one row per sync with counts, exit code, errors, and warnings.
- `meta` — app/schema/parser versions.

Detail pages move a lot's `detail_status` from `pending` to `ok`, `error` (retried up to 3 attempts), or `unavailable` (HTTP 404/410 or no lot payload; skipped until the lot disappears and comes back). Successfully fetched details are refreshed every 30 days by default.

Media downloads use soft caps per run (250 files / 250 MB by default). Pending assets get 3 attempts; failed assets are retried after a 7-day cooldown, up to 8 attempts. With `EA_IMAGE_MODE=cover`, only the first gallery image plus all documents are queued. Image URLs request `EA_IMAGE_WIDTH` x `EA_IMAGE_HEIGHT` (1280x960 by default) from the CDN.

With `EA_OPTIMIZE_IMAGES=true` (the default) and Pillow installed, JPEG/PNG/WebP images are EXIF-rotated, scaled down so the longest edge is at most `EA_IMAGE_MAX_EDGE` (960 by default), and saved as WebP at `EA_IMAGE_QUALITY` (78) or AVIF if `EA_IMAGE_FORMAT=avif` (use quality around 55). The optimized file replaces the downloaded one only if it is smaller; animated GIF/WebP, SVG, HEIC, and any image Pillow cannot decode are stored unchanged. The original CDN URL stays in `assets.source_url`. The GitHub workflow installs Pillow automatically; for local runs, `pip install pillow` enables the same behavior, and without it images are stored as downloaded.

Measured on live listings: a 1280x960 CDN JPEG averages roughly 70–150 KB, while the stored WebP at 960 px averaged about 30–37 KB per vehicle image (about 60% smaller) at visually equivalent quality; AVIF at quality 55 was about 25–30% smaller than WebP.

### Outputs

Under the data directory (default `data/`):

| Path | Description |
| --- | --- |
| `ea.sqlite` | Full database |
| `exports/items.csv` | All lots ever seen |
| `exports/active_items.csv` | Currently active lots |
| `exports/price_history.csv` | Every observation, joined with lot title/url fields |
| `exports/assets.csv` | Every image/document with status, SHA-256, `stored_path`, and `public_url` (when `EA_MEDIA_PUBLIC_URL` is set) |
| `health.json` | Last run, counts, media stats, errors/warnings — safe to read without the database |
| `media/<aa>/<sha256>.<ext>` | Content-addressed images (`.webp`/`.avif` when optimized, otherwise original) and documents |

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

Environment variables: `EA_DATA_DIR`, `EA_CONTACT`, `EA_REQUEST_DELAY`, `EA_TIMEOUT`, `EA_MAX_RETRIES`, `EA_IMAGE_WIDTH`, `EA_IMAGE_HEIGHT`, `EA_MEDIA_ENABLED`, `EA_IMAGE_MODE`, `EA_MEDIA_PUBLIC_URL`, `EA_OPTIMIZE_IMAGES`, `EA_IMAGE_FORMAT`, `EA_IMAGE_MAX_EDGE`, `EA_IMAGE_QUALITY`, plus `EA_LIMIT_DETAILS`, `EA_REFRESH_DETAILS_DAYS`, `EA_MAX_MEDIA_FILES`, `EA_MAX_MEDIA_MB`, and `EA_MAX_AGE_HOURS` as defaults for the matching options.

A first live run from a clean directory found about 1,800 active lots across 11 active auction types (1,324 vehicles, 104 general items, 287 buy-now plates, 52 properties, 30 online plates) in roughly 20 seconds of listing requests. Detail and media backlogs then drain at the per-run budgets.

## Deploy on GitHub Actions (no VPS)

The repository ships two workflows:

- `.github/workflows/sync.yml` — every 2 hours at :17 UTC (plus manual runs). Restores `state/ea.sqlite` from object storage, runs `sync`, uploads media then the database, commits `data/exports/` and `data/health.json` to git, and fails the job if the sync exits non-zero.
- `.github/workflows/backup.yml` — weekly on Sunday at 02:43 UTC. Copies the database to `state/backups/ea-YYYY-MM-DD.sqlite` after an integrity check and keeps the 12 newest copies.

### 1. Push the repository to GitHub

A **public** repository is recommended: GitHub Actions minutes are free and unlimited for public repos, and the CSV exports are committed anyway. On a private repo with the Free plan (2,000 minutes/month), a 2-hour schedule that downloads 250 details and 250 media files per run can approach the monthly limit; either lower the cadence in `sync.yml` (for example `17 */6 * * *`) or reduce the per-run budgets.

### 2. Create the object storage bucket

The workflow talks to any S3-compatible bucket through the AWS CLI that is preinstalled on GitHub runners.

**Cloudflare R2**

1. Create a bucket (for example `ea-tracker`).
2. Create an R2 API token with *Object Read & Write* access scoped to that bucket. Note the Access Key ID and Secret Access Key.
3. Endpoint: `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, region: `auto`.
4. Optional: enable public access (`r2.dev` subdomain or a custom domain) and set the repository variable `EA_MEDIA_PUBLIC_URL` to that base URL (for example `https://pub-xxxxxxxx.r2.dev`). `assets.csv` then gets a ready-to-open `public_url` column. The tracker's `stored_path` already starts with `media/`, so do not append `/media` to the base URL.
5. Enable bucket versioning (or a lifecycle rule for old versions) in the Cloudflare dashboard for extra protection against accidental overwrites.

**Backblaze B2**

1. Create a private bucket.
2. Create an Application Key with read/write access to the bucket.
3. Endpoint: `https://s3.<region>.backblazeb2.com` (for example `https://s3.us-west-004.backblazeb2.com`), region: `<region>` (for example `us-west-004`).
4. Optionally expose the bucket publicly (B2 + Cloudflare, or a public bucket) and set `EA_MEDIA_PUBLIC_URL`.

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

Manual runs from the Actions tab show a form with these knobs pre-filled at the built-in defaults; values entered in the form override repository variables for that run.

### 4. Run it once by hand

Open **Actions → Sync Emirates Auction → Run workflow**. The first run creates the database and uploads it to `state/ea.sqlite`; the first run's exports and `health.json` are committed back to the branch. Wait for a second run (or trigger another) to confirm the restore/upload round-trip works.

Notes:

- Expect the first day to be a catch-up: each run enriches up to 250 pending details and downloads up to 250 media files, so a ~1,800-lot backlog clears over several runs (roughly a day for details; images depend on `EA_IMAGE_MODE` and gallery sizes).
- The workflow needs **Read and write permissions** for `GITHUB_TOKEN` (default for repositories) and the branch must allow the bot commit. If the branch is protected, allow `github-actions[bot]` to push or run on an unprotected branch.
- GitHub cron is best effort and can be delayed at busy times. That is why the health check-in exists; the 2-hour cadence gives plenty of slack for a "stale after 8 hours" alert.
- A run that exits `2` (degraded) or `1` (failed) still uploads the database and commits outputs before the job is marked failed, so you keep whatever was collected and get the red X / email notification.

### Mode without object storage

If the `S3_*` secrets are absent, `sync.yml` still runs: it passes `--no-media` and commits `data/ea.sqlite`, `data/exports/`, and `data/health.json` to git on every run. This is a zero-setup fallback for trying the tracker, but the database commits grow the repository over time and no images/documents are saved.

When you later add the `S3_*` secrets, the first storage-enabled run seeds `state/ea.sqlite` from the git-tracked database automatically, so no history is lost. You can then remove the tracked database with `git rm --cached data/ea.sqlite` in a normal commit if you want to keep the repo smaller.

## Operations

### Where state lives

- **Object storage** (`state/ea.sqlite`, `media/...`, `state/backups/...`): the live database, media, and weekly backups.
- **Git** (`data/exports/`, `data/health.json`, plus `data/ea.sqlite` only in fallback mode): human-readable snapshots updated every run.

Because media is content-addressed and never deleted or overwritten by the tracker, the database and bucket stay consistent across runs: upload media first, then the database that references it (the workflow already does this).

### Backups and restore

- `backup.yml` runs weekly, verifies `PRAGMA integrity_check` and a non-zero item count, writes `state/backups/ea-YYYY-MM-DD.sqlite`, and keeps the 12 newest copies. You can run it on demand from the Actions tab.
- Bucket versioning (R2/B2) protects against a bad overwrite of `state/ea.sqlite` between weekly backups.
- For a local copy, either copy `data/ea.sqlite` right after a run finishes, or use `sqlite3 ea.sqlite ".backup backup.sqlite"` / Python's `sqlite3.Connection.backup`.

To restore:

1. Disable both workflows (Actions → workflow → `...` → Disable workflow) so no sync overwrites your restore.
2. Download the chosen backup and verify it locally: `python -c "import sqlite3; print(sqlite3.connect('ea-YYYY-MM-DD.sqlite').execute('PRAGMA integrity_check').fetchone())"` and run `python -m ea_tracker doctor --data-dir <dir>` against a folder containing it as `ea.sqlite` (plus your latest `health.json` if you have one).
3. Upload it to `state/ea.sqlite` with your S3 tooling, re-enable the workflows, and trigger a manual run.

If a media object is ever lost from the bucket, set the matching `assets` rows back to `status='pending', attempts=0, last_error=NULL` (for example with any SQLite client); the next runs download them again into the same content-addressed path. Restoring the database from an older backup works with the current bucket because media files are never removed by the tracker.

### Storage growth and cost controls

Media is the only real cost driver. Galleries can be large: sampled vehicle lots carried 36–42 images each, so a full pass over ~1,300 vehicles is around 50,000 images before properties, surplus items, plates, and PDFs.

With the default WebP optimization (longest edge 960, quality 78), stored vehicle images measured 23–37 KB each in a live run. Rough budget for the ~1,800 lots active on a given day:

| Scope | Images | Documents | Typical first-pass total |
| --- | --- | --- | --- |
| All galleries + documents (WebP 960) | ~1.6–2 GB | ~0.5–1 GB | ~2–3 GB |
| Cover image only + documents | ~50–60 MB | ~0.5–1 GB | ~0.6–1 GB |

Every new lot adds to that, and nothing is deleted automatically; how fast it grows depends on how many lots turn over and how many PDFs each carries.

Knobs, roughly in order of impact:

1. `EA_IMAGE_MODE=cover` — only the cover image per lot plus all documents; the biggest saving if you do not need every gallery photo.
2. `EA_IMAGE_FORMAT=avif` (with `EA_IMAGE_QUALITY=55`) — roughly 25–30% smaller than WebP; supported by current browsers.
3. `EA_IMAGE_WIDTH` / `EA_IMAGE_HEIGHT` — smaller CDN renditions (e.g. `800` x `600`) feed a smaller image into the optimizer too; `EA_IMAGE_MAX_EDGE=800` also caps stored size.
4. `EA_IMAGE_QUALITY` — lower it (for example 70) if you want smaller files at some quality cost.
5. `EA_MAX_MEDIA_FILES` and `EA_MAX_MEDIA_MB` — slow the drain or cap per-run spend.
6. Sync cadence in `sync.yml` — fewer runs per day slows detail/media catch-up but keeps listing coverage as long as runs stay under a few hours.
7. Bucket lifecycle rules only if you deliberately want to discard old media; the tracker does not prune media on its own.

Cloudflare R2 and Backblaze B2 both have free tiers in the 10 GB range, and overflow is inexpensive (R2 is about $0.015/GB-month, B2 about $0.006/GB-month; R2 has no egress fees). GitHub Actions is free for public repositories. Documents (PDFs) are stored as-is and are not optimized, so in cover mode they become the main growth item.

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
- **Storage grows with new lots.** Each new lot adds its media; old media is never deleted, though identical images are deduplicated by SHA-256. Images are optimized to WebP by default (see [Storage growth and cost controls](#storage-growth-and-cost-controls)); if you want the smallest footprint, set `EA_IMAGE_MODE=cover` or `EA_IMAGE_FORMAT=avif`. Weekly backups, bucket versioning, and `backup.yml` protect the database; bucket lifecycle rules are the place to cap cost.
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

The suite covers normalization, real fixture pages for vehicle/property/surplus/online-plate/buy-now-plate details, listing sources and pagination, store history/finalization, media validation, image optimization, health evaluation, and remote health lookups. Image optimization tests run when Pillow is importable and are skipped otherwise. Fixtures live in `tests/fixtures/`; no network access is needed for tests.

## Project layout

```
ea_tracker/
  config.py     settings and auction source catalog
  net.py        stdlib HTTP client with retries and pacing
  sources.py    listing fetch, paging, normalization
  parsers.py    detail-page __NEXT_DATA__ parsing
  normalize.py  shared parsing/formatting helpers
  store.py      SQLite schema, upserts, history, finalization, asset queue
  media.py      bounded, validated, content-addressed downloads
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
