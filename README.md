# youbike-forecast

Predict how many bikes a YouBike station (Taipei + New Taipei) will have one hour from now, and explain what drives it.

## Collection (running since day 1)

`collector.py` runs every 10 minutes on GitHub Actions (`.github/workflows/collect.yml`) and commits:

| Path | Content |
|---|---|
| `data/raw/<date>/<ts>_taipei.json.gz` | Taipei live availability, raw response |
| `data/raw/<date>/<ts>_new_taipei.json.gz` | New Taipei live availability, all pages, raw |
| `data/raw/<date>/<ts>_weather.json.gz` | Open-Meteo current + next-3h forecast at 10 points |
| `data/logs/<date>.jsonl` | One line per run: which sources succeeded, counts, errors |

Each raw file is `{"fetched_at", "complete", "data"}`. Timestamps are Asia/Taipei.

Failure handling: 3 retries with backoff per request; one source failing does not stop the others; a partial New Taipei result is kept and flagged `complete: false`; the run log is committed even when the collector fails; runs never overlap.
