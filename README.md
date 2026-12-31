# Emirates Auction Tracker

A small, dependency-free Python tracker for public Emirates Auction listings. It records the price history of every lot it sees, saves listing photos and documents, and produces a health snapshot you can watch from GitHub Actions, the command line, or an OpenCode automation.

Everything runs on the Python standard library and SQLite. There is no server to maintain: GitHub Actions runs the schedule and stores state in git plus an S3-compatible bucket (Cloudflare R2 or Backblaze B2).

> Use of the site's public endpoints is based on permission from an Emirates Auction representative. Keep request rates gentle (`EA_REQUEST_DELAY`, default 0.2s) and set `EA_CONTACT` so requests identify you.

## What it does

Each run:

1. Pulls the active-lot listing for every public auction type (vehicles, properties, general/surplus items, number plates, Etisalat plans, and others) plus the reopened-property listing ("Properties available for Re Open", `/api/Properties` with `IsPrevious: true`).
2. Records a `listing` observation only when a lot is new or its price, bid count, end time, or buy-now flag changes. Buy-Now lots are not auctions, but their prices are recorded the same way (and are exact, not last-seen). When an active lot's end time moves later because a last-second bid extended it, the change is logged as an `extended` observation; a lot that comes back after ending is a `reopened` observation.
3. Finalizes lots that disappear from a *successful* source: expired lots become `ended` (final price = last seen price, confidence `last_seen`); unexpired lots become `removed` after missing two snapshots. Sources that fail or return "no auction running" never finalize anything.
4. Enriches a bounded number of active lot detail pages per run (`__NEXT_DATA__` payload) for specs, description, full gallery (or cover image), and document links. Number-plate lots skip detail pages entirely (`detail_status='skipped'`): the listing API already has the plate number, code, pattern, price and bid count.
5. Downloads a bounded number of images and documents for active lots, deduplicated by SHA-256 and stored under `media/<aa>/<sha256>.<ext>`. Only one cover image is stored per property (`properties`) and per rental (`rentals`, "Spaces For Rent"), at AVIF quality 20 / max edge 360 px (~2.1–2.2 KB) when Pillow is available; images of all other families are skipped (`EA_SKIP_IMAGE_FAMILIES`), and `EA_IMAGE_MODE=cover` keeps only the first gallery image. Documents (PDFs) are always kept as-is for every family.
6. Keeps collected data permanently: `EA_MEDIA_RETENTION_DAYS` defaults to `0`, so no stored media, asset rows, descriptions, specs, or price history are ever deleted. To stay inside the B2 free tier, `EA_MEDIA_ARCHIVE_CAP_GB` (default 8.5) pauses new media downloads when stored media reaches the cap; nothing already stored is deleted, and text, price, and document-URL collection continues forever.
7. Tracks re-opened properties: the previous-auctions listing is fetched every sync and each re-open episode is recorded in `reopen_listings` with its reopen price, bids, deadline, and close reason (`reopened` when it goes back to auction, `expired` when the deadline passes, `gone` when it vanishes).
8. Exports CSVs and writes `health.json`, then exits with a status an automation can act on.

A separate lightweight workflow (`.github/workflows/watch.yml`, command `python -m ea_tracker watch`) polls only the auction types that have lots ending soon around their closing times, so last-second bids, extended end times, and final prices are captured even though the full sync only runs every two hours.

History starts at first collection; the public site does not expose historical prices.

### Sources

| Family | Endpoint | Auction type IDs |
| --- | --- | --- |
| Vehicles & machinery | `/api/Vehicles` | 4, 33, 50, 53 |
| Properties | `/api/Properties` | 9 |
| Properties (re-open listings) | `/api/Properties` with `IsPrevious: true` | 9 |
| General items & special auctions | `/api/Surpluses` | 5, 38, 39, 40, 41, 45, 48, 52, 59, 60, 61, 64, 65, 68 |
| Number plates (online) | `/api/Plates` | 1, 7, 12, 15, 21, 25, 46, 47, 58 |
| Number plates (buy now) | `/api/PlatesBuyNow` | 14, 16, 18, 23, 27 |
| Number plates (physical) | `/api/PlatesPhysical` | 2, 22, 28 |
| Etisalat plans & #Tags | `/api/Mobiles` | 10, 11, 17, 122, 123, 124 |
| Emirates Skywards | `/api/asset` | 63 |

A `204`, or HTTP 400 with code `212`, means no auction of that type is running; that is treated as "inactive", not as a failure. Types that have never had active lots are probed every run and their inactive/denied responses stay quiet. `ea_tracker/config.py` is the single place to adjust this catalog.

### Data model

SQLite (`ea.sqlite`) has six tables:

- `items` — one row per `(auction_type_id, lot_id)`; the API `Id` is the lot key. A property first encountered in the re-open listing starts as an `ended` item with `final_price_confidence='reopen_listing'` and the description that listing provides; if it later reopens, the regular active listing updates it and logs a `reopened` observation.
- `observations` — price/bid/end-time history with `event` of `listing`, `detail`, `ended`, `removed`, `extended` (end time pushed later by a last-second bid), or `reopened` (lot came back after ending).
- `assets` — image and document URLs for retained and queued media, with download status, attempts, SHA-256, byte size, and stored path. Rows whose media is removed by retention are deleted so the table stays bounded; `items.image_count` and `items.document_count` keep each lot's counts.
- `reopen_listings` — one row per re-open episode of an ended property: first listed, last seen, last listed price/bids, the required reopen price, remove-at deadline, `closed_at`, and `close_reason` (`reopened`, `expired`, or `gone`).
- `run_log` — one row per sync with counts, exit code, errors, and warnings (newest 500 rows kept).
- `meta` — app/schema/parser versions.

Detail pages move a lot's `detail_status` from `pending` to `ok`, `error` (retried up to 3 attempts), or `unavailable` (HTTP 404/410 or no lot payload; skipped until the lot disappears and comes back). Number-plate families are never fetched and stay `skipped`. Successfully fetched details are refreshed every 30 days by default. A lot that reappears after ending or removal is treated as a fresh listing and its details are fetched again.

Media downloads use soft caps per run (250 files / 250 MB by default; the workflow uses 800 files / 250 MB). GitHub runners pull images from the CDN at roughly 1.5–2 s each (latency, not image encoding), so 800 keeps a catch-up run around 25–35 minutes including upload, safely inside the 60-minute job limit. Only active lots are queued: pending/failed downloads on a lot that ended are dropped rather than left in the queue. Downloaded media is kept permanently (`EA_MEDIA_RETENTION_DAYS=0` by default); setting a positive value enables deletion after a lot has been inactive for that many days. `EA_MEDIA_ARCHIVE_CAP_GB` (default 8.5) pauses new media downloads at the cap without deleting anything. Pending assets get 3 attempts; failed assets on active lots are retried after a 7-day cooldown, up to 8 attempts. With `EA_IMAGE_MODE=cover`, only the first gallery image plus all documents are queued. Image URLs request `EA_IMAGE_WIDTH` x `EA_IMAGE_HEIGHT` (1280x960 by default) from the CDN.

`EA_SKIP_IMAGE_FAMILIES` excludes whole families from image downloads (their `assets` rows are marked skipped and nothing is uploaded). The default skips every family except `properties` and `rentals`; set `EA_SKIP_IMAGE_FAMILIES=none` and `EA_IMAGE_MODE=all` to archive all gallery images again. Documents are never skipped by this setting.

With `EA_OPTIMIZE_IMAGES=true` (the default) and Pillow installed, JPEG/PNG/WebP images are EXIF-rotated, scaled down so the longest edge is at most `EA_IMAGE_MAX_EDGE` (360 by default, ~270p on 4:3 photos), and saved as AVIF at `EA_IMAGE_QUALITY` (20) — the user-selected compact setting for the permanent archive. If Pillow has no AVIF encoder the tracker falls back to WebP quality 78 automatically (`EA_IMAGE_FORMAT=webp` forces WebP). The optimized file replaces the downloaded one only if it is smaller; animated GIF/WebP, SVG, HEIC, and any image Pillow cannot decode are stored unchanged. The original CDN URL stays in `assets.source_url`. The GitHub workflow installs Pillow automatically and logs whether AVIF is available; for local runs, `pip install pillow` enables the same behavior, and without it images are stored as downloaded.

Measured on live listings: 1280x960 CDN JPEGs averaged 89–145 KB; AVIF at 960 px q50 measured ~38–40 KB, 800 px q40 ~17–19 KB, 480 px q25 ~3.3–3.8 KB, and the selected 360 px q20 measures ~2.1–2.2 KB per image (16:9 vehicle / 4:3 property, 2.6% / 1.4% of original). Documents (PDFs) are stored as-is and average about 0.4 MB for vehicles and about 1 MB for properties.

### Outputs

Under the data directory (default `data/`):

| Path | Description |
| --- | --- |
| `ea.sqlite` | Full database |
| `exports/items.csv` | All lots ever seen |
| `exports/active_items.csv` | Currently active lots |
| `exports/price_history.csv` | Every observation, joined with lot title/url fields |
| `exports/assets.csv` | Retained and queued images/documents with status, SHA-256, `stored_path`, and `public_url` (when `EA_MEDIA_PUBLIC_URL` is set) |
| `exports/reopen_properties.csv` | Re-open listing episodes for ended properties (listed/reopen price, bids, deadline, close reason) |
| `health.json` | Last run, counts, media stats, property re-open stats, errors/warnings — safe to read without the database |
| `watch.json` | Written by `watch`: polls, extensions, finalizations, errors (in the data dir, not uploaded) |
| `media/<aa>/<sha256>.<ext>` | Content-addressed images (`.avif`/`.webp` when optimized, otherwise original) and documents |

To keep the git repository small over years, the GitHub workflow commits only `health.json` (every run) and `active_items.csv` (once per UTC day). `items.csv`, `price_history.csv`, `assets.csv`, and `reopen_properties.csv` are generated in CI for inspection but are git-ignored and not committed; regenerate them all at any time from the database with `python -m ea_tracker export --data-dir <dir>`.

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
| `--skip-image-families LIST` | plate families | Families whose images are never downloaded (documents always kept); `none` clears the list, add `vehicles` to also skip car/machinery photos |
| `--no-media` | off | Skip media downloads |
| `--no-export` | off | Skip CSV export |
| `--delay`, `--timeout`, `--max-retries` | 0.2, 30, 4 | Network pacing |
| `--contact`, `--data-dir`, `-v` | | Common options |

Closing watch (polls only types with active lots ending soon; exits in seconds when nothing is closing):

```bash
python -m ea_tracker watch --data-dir data --lead-minutes 30 --interval 30 --max-minutes 45
```

It records price/bid changes and `extended` end times while lots close, finalizes lots that disappear from a successful poll, and writes `watch.json` with `changed: true` only when it wrote observations or finalizations.

`doctor` options: `--json` for machine output, `--max-age-hours` (default 6), and remote modes:

```bash
# Committed health snapshot from a public GitHub repo (set GITHUB_TOKEN for private repos)
python -m ea_tracker doctor --repo owner/repo --branch main --max-age-hours 8

# Or from a local clone's origin/<branch>, without touching the working tree
python -m ea_tracker doctor --git-dir C:\path\to\repo --branch main --max-age-hours 8
```

Environment variables: `EA_DATA_DIR`, `EA_CONTACT`, `EA_REQUEST_DELAY`, `EA_TIMEOUT`, `EA_MAX_RETRIES`, `EA_IMAGE_WIDTH`, `EA_IMAGE_HEIGHT`, `EA_MEDIA_ENABLED`, `EA_IMAGE_MODE`, `EA_MEDIA_PUBLIC_URL`, `EA_OPTIMIZE_IMAGES`, `EA_IMAGE_FORMAT`, `EA_IMAGE_MAX_EDGE`, `EA_IMAGE_QUALITY`, `EA_MEDIA_RETENTION_DAYS`, `EA_SKIP_IMAGE_FAMILIES`, plus `EA_LIMIT_DETAILS`, `EA_REFRESH_DETAILS_DAYS`, `EA_MAX_MEDIA_FILES`, `EA_MAX_MEDIA_MB`, and `EA_MAX_AGE_HOURS` as defaults for the matching options.

A first live run from a clean directory found about 1,800 active lots across 11 active auction types (1,324 vehicles, 104 general items, 287 buy-now plates, 52 properties, 30 online plates) in roughly 20 seconds of listing requests. Detail and media backlogs then drain at the per-run budgets.

## Deploy on GitHub Actions (no VPS)

The repository ships three workflows:

- `.github/workflows/sync.yml` — every 2 hours at :17 UTC (plus manual runs). Restores `state/ea.sqlite` from object storage, runs `sync` (listings, re-open properties, details, media retention, media downloads with AVIF optimization, exports), uploads new media then the database, prunes old versions of `state/ea.sqlite`, commits `data/health.json` every run and `data/exports/active_items.csv` once per UTC day, and fails the job if the sync exits non-zero.
- `.github/workflows/watch.yml` — three lightweight runs a day at the usual closing times (12:45 UTC for properties at 13:00, 13:45 UTC for vehicles/general items at 14:00, 16:15 UTC for online plates at 16:30; Dubai is UTC+4). Restores the database, runs `watch` (polls only types with lots ending within 30 minutes, every 30 seconds, for up to 45 minutes), uploads the database only if it recorded something, and prunes old `state/ea.sqlite` versions. It shares the `ea-tracker-sync` concurrency group with `sync.yml` so the two never overwrite each other's state.
- `.github/workflows/backup.yml` — weekly on Sunday at 02:43 UTC. Verifies the database, uploads a gzipped `state/backups/ea-YYYY-MM-DD.sqlite.gz`, keeps the 4 newest weekly copies, and permanently removes older keys (including legacy uncompressed `ea-YYYY-MM-DD.sqlite` backups) and noncurrent versions (needed because Backblaze B2 keeps file versions).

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
| `EA_IMAGE_FORMAT` | `avif` | `avif` (smallest; falls back to WebP if Pillow lacks AVIF) or `webp` to force WebP |
| `EA_IMAGE_MAX_EDGE` | `360` | Longest stored edge in pixels; `0` keeps dimensions |
| `EA_IMAGE_QUALITY` | `20` | Encoder quality 1–100 (default 20 for AVIF, 78 for WebP) |
| `EA_SKIP_IMAGE_FAMILIES` | all except `properties`,`rentals` | Families whose images are skipped; `none` clears the list (with `EA_IMAGE_MODE=all` restores full galleries) |
| `EA_LIMIT_DETAILS` | `250` | Detail pages per scheduled run |
| `EA_REFRESH_DETAILS_DAYS` | `30` | Detail refresh age |
| `EA_MAX_MEDIA_FILES` | `800` | Media files per scheduled run (workflow default; CLI default 250) |
| `EA_MAX_MEDIA_MB` | `250` | Media MB budget per scheduled run |
| `EA_IMAGE_MODE` | `cover` | `cover` (first image per property/rental) or `all` for scheduled runs |
| `EA_MEDIA_RETENTION_DAYS` | `0` | Days to keep stored media after a lot ends/removes; `0` keeps media forever |
| `EA_MEDIA_ARCHIVE_CAP_GB` | `8.5` | GB of stored media at which new downloads pause without deleting anything; `0` = no cap |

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

### Local viewer (private bucket)

The bucket stays private and no PDF is publicly reachable. To browse covers and documents anytime on this machine:

```
python scripts/view_media.py        # or double-click view-archive.bat on Windows
```

then open http://127.0.0.1:8765/ (if the viewer is already running, `view-archive.bat` just opens the tab). The viewer downloads `state/ea.sqlite` from B2 on start and refreshes it hourly.

- **Tabs**: All items, Properties, Spaces For Rent, Number Plates, Vehicles & Machinery, General Items, With Documents, each with a live count.
- **Filters**: section, emirate (Abu Dhabi, Dubai, Sharjah, Ajman, Umm Al Quwain, Ras Al Khaimah, Fujairah), auction type grouped like Emirates Auction, status (active / ended / removed), sort, and "with documents only". The search box covers title, description, plate code/number, emirate, make/model, lot ID and document names.
- **Sort**: default "Emirates Auction order" (category, active before ended, plates by emirate then code then number then ending soonest, ended by most recent end); other options are ending soonest, newest, price low→high, price high→low, title A–Z. Lots are laid out as cards (number plates as a plate/emirate/price/bids/status table), 24 per page.
- **Lot pages** (`/item/<id>`) own the lot's cover, full description, documents table (name, size, Open), price/bids/status facts, all stored details, and a link to the original listing.
- **Signed links**: every cover and document opens through a 1-hour signed B2 URL (`/asset/<id>` redirects), so PDFs open directly in the browser while the bucket stays private. Only downloaded assets are served; skipped images return 404.

Credentials come from `SECRETS.local.md` (gitignored) or `S3_*` environment variables. Options: `--port 9000`, `--cache-minutes 10`, `--db <path>`. The viewer is read-only and never modifies the bucket or the database.

### Backups and restore

- `backup.yml` runs weekly, verifies `PRAGMA integrity_check` and a non-zero item count, writes gzipped `state/backups/ea-YYYY-MM-DD.sqlite.gz`, and keeps the 4 newest copies (about a month). It also permanently deletes older backup keys and noncurrent versions, so hidden versions cannot accumulate. You can run it on demand from the Actions tab.
- **Backblaze B2 keeps file versions by default.** A plain delete (including `aws s3 rm`) only adds a delete marker; the bytes and their versions remain stored and billed. The tracker handles this: media retention purges every version and delete marker of an expired object, each sync removes old versions of `state/ea.sqlite` (otherwise 12 uploads/day would pile up), and the backup workflow purges old backup versions. On Cloudflare R2 the same code works with or without bucket versioning. If you add extra bucket lifecycle rules, make sure they do not keep deleted media versions alive.
- For a local copy, either copy `data/ea.sqlite` right after a run finishes, or use `sqlite3 ea.sqlite ".backup backup.sqlite"` / Python's `sqlite3.Connection.backup`.

To restore:

1. Disable all three workflows (Actions → workflow → `...` → Disable workflow) so no sync or closing watch overwrites your restore.
2. Download the chosen backup and verify it locally: `gzip -dc ea-YYYY-MM-DD.sqlite.gz > ea.sqlite`, then `python -c "import sqlite3; print(sqlite3.connect('ea.sqlite').execute('PRAGMA integrity_check').fetchone())"` and run `python -m ea_tracker doctor --data-dir <dir>` against a folder containing it as `ea.sqlite` (plus your latest `health.json` if you have one).
3. Upload it to `state/ea.sqlite` with your S3 tooling, re-enable the workflows, and trigger a manual run.

If a media object is ever lost from the bucket while its asset row is still present, set the row back to `status='pending', attempts=0, last_error=NULL` with any SQLite client; the next runs download it again into the same content-addressed path. Restoring a database from before a retention run can bring back asset rows whose media has already been deleted; the next sync's retention pass removes those rows again (and a lot that reappears is re-fetched). Old backups recover the database, not media that retention has already removed.

### Storage growth and cost controls

Media is the only large cost driver. Live samples across families (before retention):

- Vehicles: 36–51 gallery photos (about 41 on average) plus usually one PDF (0.3–0.6 MB). About 1,100 vehicles turn over per week.
- Properties: 9–100 photos (about 43) plus 0–5 documents per lot.
- General/surplus items: 16–224 photos, some with a PDF; plates: one photo, no documents.

At WebP 960 px q78 (~45–55 KB/image), full galleries + documents cost ~2.5–3 GB/week. AVIF 960 px q50 (~33–40 KB/image) cut that to ~1.5–2 GB/week; AVIF 800 px q40 (~17–19 KB/image) cut it again to ~0.9–1.3 GB/week. The selected permanent-archive default stores only AVIF 360 px q20 covers for properties and rentals (~1.5–4 KB each; ~0.2 MB/day total), so **documents (PDFs) are effectively the only growth driver**. Measured after the first cleanup: 1,100 unique PDFs = 442 MB logical / 391 MB on B2 (1,042 media objects), 833 vehicle inspection reports at ~357 KB average (68% of bytes), 205 property documents at ~520 KB average, 61 general-item attachments (one 8 MB). Active lots then held 108 MB of PDFs over ~100 lots; auctions run ~3–6 days, so steady-state document inflow is roughly **15–25 MB/day (~0.5–0.75 GB/month)** — measured one bootstrap day was 55 MB.

Permanent archive (default: `EA_MEDIA_RETENTION_DAYS=0`, `EA_MEDIA_ARCHIVE_CAP_GB=8.5`): nothing collected is ever deleted. The whole bucket was 0.43 GB after the initial catch-up (media + 41 MB database + one backup). At ~15–25 MB/day, 12 months of document inflow adds ~5.5–9 GB, so the archive should stay inside the free 10 GB tier for **roughly a year** (landing near 6–8 GB, close to the 8.5 GB pause cap); heavier property weeks with 6 MB sale agreements or a larger vehicle batch could reach the cap sooner. At the cap the tracker pauses new media downloads but keeps every lot, description, price, bid, observation, and document link forever inside the 10 GB free bucket — nothing is deleted. When stored media reaches the cap, the scheduled 6-hourly check-in reports it in chat so the owner can move the archive to a computer or pay for more; the check-in only tells them and never moves, deletes, prunes, compresses, or changes anything. To re-enable full galleries, set `EA_SKIP_IMAGE_FAMILIES=none` and `EA_IMAGE_MODE=all`.

The `assets.downloaded_bytes` field in `health.json` reports retained media bytes. The rest of the state is deliberately small: `items` and `observations` grow with each lot and bid change (roughly tens of MB per year), `run_log` is capped at 500 rows, only `health.json` + daily active CSVs are committed to git, old `state/ea.sqlite` and backup versions are purged, and backups are 4 gzipped weekly copies. Expect the database and backups together to reach only a few hundred MB after several years.

Knobs, roughly in order of impact:

1. `EA_MEDIA_RETENTION_DAYS` — default `0` (keep everything forever). A positive value enables deletion of media after a lot ends; leave at `0` for a permanent archive.
2. `EA_SKIP_IMAGE_FAMILIES` — default skips every family except `properties` and `rentals`; every PDF is still saved for all families. `none` re-enables all image families.
3. `EA_IMAGE_MODE=cover` — only the first image per property/rental plus all documents for live lots; set to `all` if you want every gallery photo.
4. `EA_IMAGE_MAX_EDGE=360` (and/or `EA_IMAGE_WIDTH`/`EA_IMAGE_HEIGHT` around `360` x `270`) — smaller stored images; raise it if you want sharper detail.
5. `EA_IMAGE_QUALITY` — default 20 for AVIF (roughly WebP 78 looks); raise it for sharper images at some storage cost.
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
- **Nothing collected is deleted.** Media is kept forever (`EA_MEDIA_RETENTION_DAYS=0`); when stored media reaches `EA_MEDIA_ARCHIVE_CAP_GB` (8.5 GB), new media downloads pause instead of deleting anything, while text, price history, descriptions, specs, and document links keep accumulating. Git holds only `health.json` and the daily active CSVs, backups are 4 compressed weekly copies, and old `state/ea.sqlite` versions are purged. Check `assets.downloaded_bytes` in `health.json` occasionally (see [Storage growth and cost controls](#storage-growth-and-cost-controls)).
- **Keep the code boring.** The tracker itself still has no required pip packages (Pillow is used only when present, and the workflow pins it to `13.x`), Python is pinned to 3.12 in CI, and the SQLite schema has a version number for future migrations. Bumping the action versions in the three workflows is the only routine maintenance; they currently use `actions/checkout@v7` and `actions/setup-python@v7`.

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
