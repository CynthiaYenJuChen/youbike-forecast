# youbike-forecast

**English** | [中文](README.zh-TW.md)

Predict how many bikes a YouBike station (Taipei + New Taipei) will have one hour from now, and explain what drives it.

**Live map: [English](https://cynthiayenjuchen.github.io/youbike-forecast/?lang=en) | [中文](https://cynthiayenjuchen.github.io/youbike-forecast/?lang=zh)**, updated every 15 minutes.

```
YouBike + weather APIs  ->  collector.py      every 15 min on GitHub Actions, committed to data/
                        ->  build_dataset.py  cleaning, features and the 60-min target (Parquet)
                        ->  baseline.py       the score to beat, no machine learning
                        ->  model.py          gradient-boosted trees, scored on the same test
                        ->  forecast.py       latest snapshot -> forecast -> map on GitHub Pages
```

**Status (2026-12-13 20:37 run):** the whole pipeline runs unattended: about 3,400 stations are collected every 15 minutes, then forecast and published to the map. Data is continuous since the evening of 2026-12-09. The model beats the baseline by about 3% (MAE 2.72 vs 2.80 bikes) and catches 24% of the stations about to run out of bikes, with under five days of data; see [Results](#results).

## Quick start

```bash
git pull                                                  # latest collected data
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python build_dataset.py                         # data/ -> data/processed/dataset.parquet
.venv/bin/python baseline.py
.venv/bin/python model.py
```

`git pull` does not update the dataset; run `build_dataset.py` again after it. That **replaces** `dataset.parquet` and `build_report.json`, so copy them first to compare versions. Nothing in `data/processed/` is committed.

`baseline.py` and `model.py` accept `--data <parquet>` and `--test-frac` (default 0.3), and save each run's scores to a new `baseline_<time>.json` / `model_<time>.json` next to the dataset.

## Collection

`collector.py` runs every 15 minutes on GitHub Actions (`.github/workflows/collect.yml`) and commits:

- Main trigger: cron-job.org calls the `workflow_dispatch` API every 15 minutes, with a fine-grained token that has only Actions read/write on this repo. GitHub's own `schedule` is delayed or skipped too often to rely on (observed: one run every 5–9 hours).
- No GitHub `schedule` on the collector: its rare runs landed off the 15-minute grid and were dropped in cleaning anyway. If the external trigger stops (e.g. the token expires), the health check below catches it.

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

## Map

`.github/workflows/deploy.yml` runs after every successful collection (and on any push that changes the code or the page):

1. `forecast.py` rebuilds the dataset and predicts every station 60 minutes ahead. The models are retrained once a day and cached in between.
2. It writes `site/forecast.json` (not committed).
3. `site/`, a static page using Leaflet, is deployed to GitHub Pages. No server to run.

On the map: switch between now and in one hour, and between borrowing and returning; search stations in Chinese or English; click a station for its numbers, a warning if it may run out, and better stations nearby. Every station is coloured by its count, and the header turns red when the data is more than 40 minutes old.

The forecast for empty docks is derived from the bike forecast: a bike that leaves frees a dock.

Run it locally:

```bash
.venv/bin/python forecast.py
.venv/bin/python -m http.server 8000 -d site     # http://localhost:8000
```

## Dataset

`build_dataset.py` rebuilds it from `data/` at any time. Output: `data/processed/dataset.parquet`, plus `data/processed/build_report.json` with how many rows each cleaning rule removed.

**One row = one station at one 15-minute slot.** Every column except the targets is something that was known at that slot, so nothing from the future leaks into the features.

Cleaning rules, in order:

1. Drop stations not in service (`act != 1`).
2. Drop rows with missing counts or impossible ones: `total <= 0`, negatives, `rent > total`, or `rent + return > total`. (`rent + return < total` is kept: those are docks or bikes under repair.)
3. Drop stale readings: the station's own update time (`mday`) more than 60 min behind the fetch, or more than 5 min ahead of it.
4. Snap each run to the nearest 15-minute slot, and drop runs more than 5 min away from it. Where two runs land in one slot, keep the closer one.
5. Look up lags and the target by exact slot only. A missing slot gives NaN; a neighbouring slot is never borrowed.

The old raw JSON from before 2026-12-07 is not read: those runs are 5–15 hours apart, so none has a value 60 minutes earlier or later to pair with.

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
| `weather_point` | nearest Open-Meteo grid point (see [Limitations](#limitations)) |
| `temp_now`, `humidity_now`, `precip_now`, `weather_code_now`, `wind_now` | weather at fetch time |
| `precip_fc`, `precip_prob_fc`, `temp_fc` | forecast **made at fetch time** for the hour containing the target time |
| `rent_t60` | **target**: `rent` 60 min later; `return_t60` likewise |
| `empty_t60`, `full_t60` | target station empty (`rent_t60 = 0`) / full (`return_t60 = 0`) |
| `has_target` | train only on rows where this is true; the rest are still valid for live prediction |

## Results

Split by time, never at random: the newest 30% of slots are the test, and the last 60 minutes before it are left out of training because their targets fall inside it. The number of trees and the warning thresholds are chosen on the last quarter of the training period, not on the test.

Run of 2026-12-13 20:37: trained on 12-09 20:00 – 12-12 13:45 (settings chosen on its last quarter, 12-11 21:30 – 12-12 13:45), tested on the weekend, 12-12 15:00 – 12-13 19:30 (393,645 rows). Chosen settings: 400 trees for the count model (the cap), 263 for empty and 102 for full; warn when the probability is at least 18% (empty) or 17% (full).

**How many bikes in 60 minutes**

| | MAE | RMSE | Within 2 bikes |
|---|---|---|---|
| Persistence (same as now) | 2.80 | 4.62 | 63.2% |
| Trend (repeat the last hour's change) | 3.65 | 5.80 | 54.0% |
| Station mean | 5.81 | 8.25 | 30.9% |
| **Model** | **2.72** | **4.48** | **64.3%** |

**Will it be empty / full in 60 minutes**

| | Precision | Recall | Recall, new cases only |
|---|---|---|---|
| Empty: persistence | 38.6% | 38.3% | 0% |
| Empty: trend | 20.4% | 59.3% | 34.1% |
| Empty: **model** | 32.3% | 52.0% | 24.2% |
| Full: persistence | 45.6% | 44.9% | 0% |
| Full: trend | 20.4% | 58.3% | 32.1% |
| Full: **model** | 46.0% | 51.6% | 17.8% |

"New" cases are stations that are fine now and run out within the hour, which are the useful ones to warn about. The trend baseline catches more of them, but only by raising far more false alarms. The model's empty warnings are right about 1 time in 3, less often than persistence's, because the F1-chosen threshold leans toward catching more; it still misses most new cases, so the map shows the warnings as hints, with how often they come true. By hour, the model matches persistence at night and gains only from 06:00 to 20:00, when bikes actually move.

The model is scikit-learn's `HistGradientBoosting`: one regressor for the change in bikes over the next hour, plus one classifier each for empty and full. What drives the bike count most, by permutation importance: the time of day, followed by the bikes there now, how full the station is and the bikes 15 minutes ago.

## Limitations

- **Under five days of data, and the model has seen only one weekend morning in training.** Training is mostly weekdays and the test is a weekend, so the scores will move as data accumulates and are not comparable between runs with different test periods.
- **Weather and weekday are in the dataset but not in the model.** Over so few days they mostly identify which day it is; adding weather made the validation error worse (2.14 vs 2.11 bikes, run of 12-11).
- **Weather is coarser than it looks.** Open-Meteo maps the 10 requested points to only 5 distinct grid cells.
- **Some text on the English map stays Chinese**: the street names in the background map, and a few stations whose feed has no English name.

## Next steps

1. Retrain once there are about three weeks of data (around 12-30), with several weekends and the New Year holiday.
2. Add the change at the same time yesterday, the most promising feature so far (correlation 0.30 with the actual change, against -0.08 for the last hour's change).
3. Try weather and weekday again, and keep them only if the test scores improve.
