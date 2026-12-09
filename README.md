# youbike-forecast

Predict how many bikes a YouBike station (Taipei + New Taipei) will have one hour from now, and explain what drives it.

## Collection (running since day 1)

`collector.py` runs every 15 minutes on GitHub Actions (`.github/workflows/collect.yml`) and commits:

- Main trigger: cron-job.org calls the `workflow_dispatch` API every 15 minutes, with a fine-grained token that has only Actions read/write on this repo. GitHub's own `schedule` is delayed or skipped too often to rely on (observed: one run every 5–9 hours).
- Backup: the workflow's own `schedule` stays on, so collection continues (slowly) if the external trigger stops, e.g. when the token expires.

| Path | Content |
|---|---|
| `data/snapshots/<date>/<ts>_bikes.csv.gz` | Both cities, one row per station: `city, sno, act, total, rent, return, yb2, eyb, mday` (~24 KB a run) |
| `data/stations.csv` | Station info (names, addresses, `lat`/`lng`, `first_seen`); rewritten only when a station is added or changes |
| `data/raw/<date>/<ts>_weather.json.gz` | Open-Meteo current + next-3h forecast at 10 points, raw (~1 KB) |
| `data/logs/<date>.jsonl` | One line per run: which sources succeeded, counts, errors, `fetched_at` per source |

Snapshot columns: `rent` = bikes available to rent, `return` = empty docks, `total` = dock count, `act` = 1 if the station is in service, `mday` = when the operator last updated the station (`YYYY-MM-DD HH:MM:SS`, Asia/Taipei). `yb2`/`eyb` (regular/electric split) exist only in New Taipei's feed and are empty for Taipei. Join snapshots to `stations.csv` on `(city, sno)`.

Until 2026-12-07 the full raw responses were stored instead, as `data/raw/<date>/<ts>_{taipei,new_taipei}.json.gz`; those files are kept.

Health check: `health_check.py` reads the last 6 hours of `data/logs/` and fails when the latest run is more than 45 min old, fewer than 70% of the expected runs happened, two runs are more than 60 min apart, a source succeeded in under 90% of runs, or a city's station count suddenly drops by 10%. `.github/workflows/health.yml` runs it every 3 hours (cron-job.org dispatch, GitHub `schedule` as backup); a failure turns the run red and GitHub emails the repo owner. It exists because a green collector run cannot show the runs that never happened: in the first week every run succeeded, but there were only 15 of them. Run it locally with `python3 health_check.py [--hours 6] [--interval 15]`.

Failure handling: 3 retries with backoff per request; one source failing does not stop the others; a partial New Taipei result is kept and flagged `"ok": false` in that run's log line; the run log is committed even when the collector fails; runs never overlap.

## Dataset

Rebuild it from `data/` at any time (about 5 seconds; output is not committed):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python build_dataset.py
```

Output: `data/processed/dataset.parquet`, plus `data/processed/build_report.json` with how many rows each cleaning rule removed.

**One row = one station at one 15-minute slot.** Every column except the targets is something that was known at that slot, so nothing from the future leaks into the features.

Cleaning rules, in order:

1. Drop stations not in service (`act != 1`).
2. Drop rows with missing counts or impossible ones: `total <= 0`, negatives, `rent > total`, or `rent + return > total`. (`rent + return < total` is kept: those are docks or bikes under repair.)
3. Drop stale readings: the station's own update time (`mday`) more than 60 min behind the fetch, or more than 5 min ahead of it.
4. Snap each run to the nearest 15-minute slot, and drop runs more than 5 min away from it. Where two runs land in one slot, keep the closer one.
5. Look up lags and the target by exact slot only. A missing slot gives NaN; a neighbouring slot is never borrowed.

Runs before 2026-12-07 are read from the old raw JSON with the collector's own conversion functions. They are kept for completeness, but they are too sparse to form training pairs.

| Column | Meaning |
|---|---|
| `slot` | 15-minute slot (Asia/Taipei); `run_at` = actual run start |
| `station_id` | `city:sno`; `name`, `area`, `lat`, `lng` come from `stations.csv` |
| `total`, `rent`, `return` | docks, bikes available, empty docks at the slot |
| `yb2`, `eyb` | regular / electric bikes (New Taipei only) |
| `fill` | `rent / total` |
| `report_age_min` | minutes between the station's last update and the fetch |
| `rent_lag15/30/60` | `rent` 15/30/60 min earlier; `delta60 = rent - rent_lag60` |
| `nb_count`, `nb_fill`, `nb_delta60` | stations within 500 m: how many, their combined fill, their mean 60-min change |
| `hour`, `time_of_day`, `weekday` (0 = Mon) | time features |
| `is_holiday`, `is_offday` | Taiwan public holiday; weekend or holiday |
| `weather_point` | nearest Open-Meteo grid point (about 7 km grid) |
| `temp_now`, `humidity_now`, `precip_now`, `weather_code_now`, `wind_now` | weather at fetch time |
| `precip_fc`, `precip_prob_fc`, `temp_fc` | forecast **made at fetch time** for the hour containing the target time |
| `rent_t60` | **target**: `rent` 60 min later; `return_t60` likewise |
| `empty_t60`, `full_t60` | target station empty (`rent_t60 = 0`) / full (`return_t60 = 0`) |
| `has_target` | train only on rows where this is true; the rest are still valid for live prediction |
