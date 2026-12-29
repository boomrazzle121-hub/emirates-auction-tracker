# OpenCode health-check automation

GitHub Actions runs are best effort: cron triggers can be delayed, a job can fail, or a workflow can be disabled after a repository setting changes. An OpenCode automation closes that gap by checking the committed `data/health.json` on a schedule and telling you when something looks wrong.

It does not need your storage credentials, and it does not need the SQLite database. It reads `health.json` from GitHub directly (or from a local clone's `origin/main`) and applies the same checks as `python -m ea_tracker doctor`:

| Check | Fails when |
| --- | --- |
| `last_run_status` | Last recorded run is not `ok` (degraded or failed) |
| `freshness` | Last finished run is older than `--max-age-hours` |
| `active_items` | No active lots are in the database |

Exit codes: `0` healthy, `2` degraded, `1` failed. Exit `1` also covers GitHub being unreachable or the file being missing/unreadable.

## 1. Test the check by hand

After the repository is on GitHub and the first sync has committed `data/health.json`:

```powershell
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --repo <owner>/<repo> --branch main --max-age-hours 8
```

Add `--json` for machine-readable output. For a private repository, set a `GITHUB_TOKEN` environment variable with read access to the repo (the CLI then uses the GitHub Contents API instead of the raw URL).

If the repository is only local for now, the same check works against a clone's remote-tracking branch without touching the working tree:

```powershell
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --git-dir C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker --branch main --max-age-hours 8
```

## 2. Create the automation

OpenCode automations are created from a session with the automation tools. You can ask OpenCode to create one, or create it directly with these settings.

### Option A — shell automation (cheap, no model tokens)

- **Name**: `Emirates Auction health check`
- **Trigger**: every 4 hours (or cron `0 */4 * * *`), no expiry
- **Action**: shell command

```powershell
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --repo <owner>/<repo> --branch main --max-age-hours 8
```

- **Timeout**: 2 minutes

Every run exits `0` when fine and `2`/`1` when something needs attention. Check the automation's recent runs in OpenCode (or ask OpenCode to list automation runs) when you want an at-a-glance status; a non-zero exit is the signal to investigate.

### Option B — prompt automation (actionable summary)

- **Name**: `Emirates Auction health check`
- **Trigger**: every 6 hours, no expiry
- **Action**: prompt to a new subagent or the session, for example:

```text
Run this command and report the result:

python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --repo <owner>/<repo> --branch main --max-age-hours 8 --json

If the exit code is 0, reply with one short line: the last run time, active lot count, and pending media count from the JSON.

If the exit code is 2 (degraded), list the failed checks and the last_run errors and warnings from the JSON, then explain the most likely cause and the next step. Do not change any files or secrets.

If the exit code is 1, say whether the command failed to reach GitHub or whether the tracker's last run failed, quote the error messages, and check whether the GitHub Actions "Sync Emirates Auction" workflow has recent failed runs or has been disabled (for example by GitHub's 60-day inactivity rule). If it is disabled, tell me to click "Enable workflow" in the Actions tab or run `gh workflow enable sync.yml`. Do not change any files or secrets.

Keep the reply under 8 lines unless something is broken.
```

The prompt version costs a small amount of model usage per run but gives you a readable diagnosis instead of an exit code. The shell version is free and is a good fit if you look at the automations list regularly or have GitHub's own failed-workflow emails enabled as a backstop.

## 3. Choosing the freshness limit

`sync.yml` is scheduled every 2 hours. A limit of 8 hours tolerates three consecutive missed or delayed runs before flagging the tracker as stale. If you change the cron cadence, adjust `--max-age-hours` to roughly four times the interval (for example, a 6-hour schedule with a 24-hour limit).

## 4. What the automation can and cannot see

- It sees the last run recorded in `data/health.json` as committed by the sync workflow. Upload of the database and media happens before that commit, so a healthy snapshot means the state was stored.
- It does not verify that media files are still retrievable from the bucket. The run summary's `retention` block reports retention activity and any delete failures (also surfaced in `last_run.warnings` and `doctor` output).
- `assets.pending` counts queue items for active lots only. Media is kept permanently (`EA_MEDIA_RETENTION_DAYS=0` by default), so `assets.downloaded_bytes` only grows; when `EA_MEDIA_ARCHIVE_CAP_GB` (8.5 GB) is reached, new downloads pause while text, price, and URL collection continues.
- In git-backed mode without object storage, `health.json` is still committed on every sync, so the same automation works; `pending` media counts will simply stay at zero because media downloading and retention are skipped.
- A workflow that is disabled or fails before running Python will stop updating `health.json`, which the freshness check catches. GitHub can auto-disable schedules in public repos after 60 days without repository activity; the sync bot's commits normally prevent that, but if it happens, re-enable the workflow from the Actions tab.

## 5. Manual commands for follow-up

```powershell
# Full text report from the committed snapshot
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --repo <owner>/<repo> --max-age-hours 8

# Local database report (after a local sync or a manual download of ea.sqlite into data\)
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py doctor --data-dir C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\data

# Regenerate CSVs and health.json from a local database (full-history CSVs are not kept in git)
python C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\scripts\ea.py export --data-dir C:\Users\USER\ALL_PROJECTS\emirates-auction-tracker\data
```
