# pluvio-data

Published rainfall and radar datasets for the Pluviometrics products. The
deliverable of this repository is **data, not code** — the scripts here are the
means of producing it. `.project` declares `kind: analysis` for that reason.

## What is published, and where

Served by GitHub Pages from the `main` branch root, at the domain in `CNAME`:

    https://data.pluviometrics.com.au

Anything committed to the root of `main` is publicly readable at that host.
That includes directories added by accident — see *Working data* below.

| Path | Contents | Schema |
|---|---|---|
| `radar/nb/` | Northern Beaches rainfall accumulation from the Lizard "Precipitation Australia" raster | `pluviometrics.radar_accumulation.v1` |
| `radar/nb2/` | Northern Beaches accumulation from BoM Terrey Hills 64 km radar (IDR714), colour-class decoded, ~250 m native | `pluviometrics.radar_accumulation.v2_bom` |
| `pluviometrics_rainfall_stations.json` | Rainfall station catalogue consumed by Stormgauge and Atmos | — |
| `bom_current_readings.json` | BoM 15-minute rainfall for the last 7 days, for catalogue stations with no KiWIS series (keyed on the 6-digit BoM number found in `data_identifier`). Rebuilt hourly by `scripts/bom_hcs_hourly.ps1` from the HCS archive under `source/` via the scheduled task "Pluvio Stormgauge BoM HCS Hourly" | `bom_current_readings` |
| `index` | Landing page for the data host | — |

Both radar directories publish the same four files: `today.json`,
`index.json`, `metadata.json`, and `daily/<YYYY-MM-DD>.json`. Each
`metadata.json` records its upstream source and AOI bbox.

Per-site radar accumulation is **not** published here. It goes to the
Cloudflare R2 bucket `radar-data`, public host `radar-data.pluviometrics.com.au`.

## Which workflow produces what

| Workflow | Script | Produces | Cadence (UTC) |
|---|---|---|---|
| `radar_accumulation.yml` | `scripts/build_radar_accumulation.mjs` | `radar/nb/` | `25 0,3,6,9,12,15,18,21` — ~25 min after each 3-hourly Lizard frame |
| `radar_bom.yml` | `scripts/build_radar_bom.mjs` | `radar/nb2/` | `7,37 * * * *` — BoM FTP retains only ~2 h of 5-minute frames |
| `radar_sites.yml` | `scripts/build_radar_sites.mjs` | R2 bucket `radar-data` | `7,37 * * * *` |

`radar_sites.yml` needs the `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`
secrets and holds `contents: read` — it never commits. Its local mirror
directory `radar_sites/` is gitignored.

## MHL KiWIS history mirror (SKYNET scheduled tasks)

`scripts/mhl_mirror.py` mirrors the full record of every MHL gauge in
`pluviometrics_rainfall_stations.json` with `source: mhl` and `cls` A–E, keyed on
the catalogue `ts_id`, to the R2 bucket `gauge-data`. Its public host is
`https://gauge-data.pluviometrics.com.au`, with CORS GET from
`https://stormgauge.pluviometrics.com.au` only. Stormgauge reads history older
than 7 days from it and fetches the last 7 days from MHL directly.

| Key | Contents |
|---|---|
| `mhl/{ts_id}/{YYYY}.json` | One gauge-year in the KiWIS `getTimeseriesValues` JSON shape (`[{ts_id, rows, columns: "Timestamp,Value", data}]`), stored gzip with `Content-Encoding: gzip` |
| `mhl/manifest.json` | Per `ts_id`: `years`, `complete_years`, `first_year`, `coverage_from`/`coverage_to`, `last_timestamp`, `fully_mirrored` |

| Scheduled task (user Mark) | Command | Cadence |
|---|---|---|
| `Pluvio MHL Mirror Backfill` | `cmd.exe /c py scripts\mhl_mirror.py backfill` | at logon and hourly. It resumes from the manifest and exits at once when nothing is pending |
| `Pluvio MHL Mirror Daily` | `pythonw.exe scripts\mhl_mirror.py incremental` (`pythonw.exe` by its full path; Task Scheduler does not find it by name) | daily 04:15 |

- Every MHL request goes through `curl.exe` with its default User-Agent and no
  added headers. Requests run one at a time, at least 2 s apart, and a values request
  covers at most one calendar year of one ts_id. KiWIS refuses longer ranges by their
  length (HTTP 500 `TooManyResults`, limit 950000 values), even when they hold no data.
- The daily run first asks MHL where each gauge's record ends (50 gauges per request)
  and skips gauges with nothing newer than the mirror.
- A gauge that fails is skipped and the run carries on. Five failures in a row end the
  run. The log ends with a count of all gauges and a `NOT UPDATED` line for each one
  that failed, was not reached, or has no data at MHL.
- Exit codes: 0 no errors (or another run holds the lock), 1 at least one error, 2 stopped on a
  challenge, 3 `HALTED` present. The daily task runs `pythonw.exe` directly so that Task
  Scheduler shows the code; `conhost.exe --headless` always reports 0.
- A 403, a 429 or a Cloudflare challenge stops the run and writes
  `outputs\mhl_mirror\HALTED`. Both tasks then refuse to start until that file
  is deleted by hand. Nothing retries around a challenge.
- State and logs live under `outputs\mhl_mirror\` (gitignored): `manifest.json`
  (the progress record, published to R2), `live\` (each gauge's latest year file),
  and `logs\{mode}_{yyyyMMdd_HHmmss}.log`.
- Uploads use `wrangler r2 object put --remote`, the same as `build_radar_sites.mjs`.
  They use `CLOUDFLARE_API_TOKEN`/`CLOUDFLARE_ACCOUNT_ID` when set, otherwise
  wrangler's own login.
- Tests: `py -m unittest discover -s scripts -p "test_mhl_mirror.py"`.
- To stop it: `Disable-ScheduledTask -TaskName 'Pluvio MHL Mirror Backfill'` (and `... Daily`).

The station catalogue is built out-of-band, not by any workflow:
`scripts/build_stations_catalogue.py`, `scripts/build_stations_wdo.py`, and
`scripts/validate_bom_high_resolution_inventory.py`.

## Constraints on the committing workflows — do not reintroduce this bug

`radar_accumulation.yml` and `radar_bom.yml` both commit and push from inside
the job:

    git add <output dir>
    git commit -m "..."
    git pull --rebase --autostash origin main
    git push origin main

Two rules keep that working. Both are load-bearing.

**1. `npm ci`, never `npm install`.** The runner resolves node 22.23.2, which
ships npm 10. npm 10 strips the `"libc": ["glibc"|"musl"]` fields that npm 11
writes into `package-lock.json`, so `npm install` rewrites the lockfile on
every run. `git add <output dir>` never stages that change, so the rebase
aborts — and it aborts *after* the commit succeeds, meaning the job exits 128
having committed locally and pushed nothing. `npm ci` never writes the
lockfile.

**2. `git pull --rebase --autostash`, not bare `git pull --rebase`.** Second
line of defence: autostash means any unstaged file, from any future cause,
cannot abort the rebase the way the lockfile did.

**Why this matters more than a normal CI failure:** the only symptom is that
the published data silently stops advancing. The workflow keeps running on
schedule, keeps ingesting, keeps committing locally, and keeps throwing the
commit away. `radar/nb2` was stale from 2026-09-07 to 2026-09-10 this way,
and consumers fell back to the coarse Lizard surface without any signal.
If a dataset looks stale, check whether the push step is failing before
suspecting the upstream feed.

Note that `radar_accumulation.yml` carries the same commit-and-push pattern
but has no install step, so it was never dirtied. That is luck, not design —
do not add an install step to it without `npm ci`.

## Working data

`source/` (upstream inventories and audits) and `outputs/` (derived
intermediates) hold the inputs and outputs of the station-catalogue work.
Neither is currently in `.gitignore`, so a careless `git add -A` would commit
them — and publish them at `data.pluviometrics.com.au`. Stage explicit paths.
