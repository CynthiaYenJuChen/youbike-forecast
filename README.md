# youbike-forecast

Predict how many bikes a YouBike station (Taipei + New Taipei) will have one hour from now, and explain what drives it.

## Collection (running since day 1)

`collector.py` runs every 10 minutes on GitHub Actions (`.github/workflows/collect.yml`) and commits:

| Path | Content |
|---|---|
| `data/snapshots/<date>/<ts>_bikes.csv.gz` | Both cities, one row per station: `city, sno, act, total, rent, return, yb2, eyb, mday` (~24 KB a run) |
| `data/stations.csv` | Station info (names, addresses, `lat`/`lng`, `first_seen`); rewritten only when a station is added or changes |
| `data/raw/<date>/<ts>_weather.json.gz` | Open-Meteo current + next-3h forecast at 10 points, raw (~1 KB) |
| `data/logs/<date>.jsonl` | One line per run: which sources succeeded, counts, errors, `fetched_at` per source |

Snapshot columns: `rent` = bikes available to rent, `return` = empty docks, `total` = dock count, `act` = 1 if the station is in service, `mday` = when the operator last updated the station (`YYYY-MM-DD HH:MM:SS`, Asia/Taipei). `yb2`/`eyb` (regular/electric split) exist only in New Taipei's feed and are empty for Taipei. Join snapshots to `stations.csv` on `(city, sno)`.

Until 2026-12-07 the full raw responses were stored instead, as `data/raw/<date>/<ts>_{taipei,new_taipei}.json.gz`; those files are kept.

Failure handling: 3 retries with backoff per request; one source failing does not stop the others; a partial New Taipei result is kept and flagged `"ok": false` in that run's log line; the run log is committed even when the collector fails; runs never overlap.
