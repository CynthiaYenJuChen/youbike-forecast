"""Snapshot collector: YouBike Taipei + New Taipei + Open-Meteo weather.

One run = one snapshot. Raw responses are stored untouched (gzip) so the clean dataset can always be
rebuilt from them. Every run also appends one line to data/logs/<date>.jsonl saying what succeeded,
so a missing file can be told apart from "the collector never ran".

Standard library only: nothing to install, fewer ways for the scheduled job to break.
"""
import gzip
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TW_TZ = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "youbike-forecast-collector/1.0"}

TAIPEI_URL = "https://tcgbusfs.blob.core.windows.net/dotapp/youbike/v2/youbike_immediate.json"
NTPC_URL = ("https://data.ntpc.gov.tw/api/datasets/010e5b15-3823-4b20-b401-b1cf000550c5/json"
            "?page={page}&size=1000")

# Weather at several points instead of one: rain is local, and the two cities span ~40 km.
WEATHER_POINTS = {
    "taipei_main_station": (25.0478, 121.5170),
    "xinyi": (25.0330, 121.5654),
    "shilin": (25.0950, 121.5246),
    "neihu": (25.0800, 121.5800),
    "banqiao": (25.0143, 121.4672),
    "xinzhuang": (25.0360, 121.4500),
    "sanchong": (25.0615, 121.4870),
    "xindian": (24.9676, 121.5418),
    "tamsui": (25.1677, 121.4450),
    "xizhi": (25.0632, 121.6580),
}
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lats}&longitude={lons}"
    "&current=temperature_2m,relative_humidity_2m,precipitation,rain,weather_code,wind_speed_10m"
    # forecast_hours (not forecast_days=1): at 23:50 "today" has no next hour left.
    # We keep the forecast that was available at fetch time, so the model can be trained on
    # what it would really know when predicting, not on the weather that actually happened.
    "&hourly=temperature_2m,precipitation_probability,precipitation,weather_code"
    "&forecast_hours=3&timezone=Asia%2FTaipei"
)


def fetch_json(url, retries=3, delay=5):
    """GET + parse JSON with retries. Returns (data, error_message)."""
    err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8")), None
        except Exception as e:  # network error, HTTP error, bad JSON: all retried the same way
            err = f"{type(e).__name__}: {e}"
            print(f"[{attempt}/{retries}] {url[:80]} -> {err}", file=sys.stderr)
            if attempt < retries:
                time.sleep(delay * attempt)
    return None, err


def fetch_taipei():
    return fetch_json(TAIPEI_URL)


def fetch_new_taipei():
    """Page through until an empty page. A failed page keeps what was already fetched,
    marked incomplete, instead of throwing the whole city away."""
    records = []
    for page in range(20):  # ~1,600 stations today = 2 pages; 20 is a safety cap
        batch, err = fetch_json(NTPC_URL.format(page=page))
        if batch is None:
            return (records or None), f"page {page}: {err}"
        if not batch:
            return records, None
        records.extend(batch)
    return records, "stopped at page cap (20)"


def fetch_weather():
    names = list(WEATHER_POINTS)
    lats = ",".join(str(WEATHER_POINTS[n][0]) for n in names)
    lons = ",".join(str(WEATHER_POINTS[n][1]) for n in names)
    data, err = fetch_json(WEATHER_URL.format(lats=lats, lons=lons))
    if data is not None:
        data = dict(zip(names, data))  # API returns a list in request order
    return data, err


def save_gz(obj, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def main():
    run_at = datetime.now(TW_TZ)
    day = run_at.strftime("%Y-%m-%d")
    ts = run_at.strftime("%Y%m%d_%H%M%S")
    raw_dir = Path("data/raw") / day
    status = {"run_at": run_at.isoformat(), "sources": {}}

    for name, fn in (("taipei", fetch_taipei), ("new_taipei", fetch_new_taipei), ("weather", fetch_weather)):
        t0 = time.time()
        data, err = fn()
        fetched_at = datetime.now(TW_TZ).isoformat()  # per source: the three calls are seconds apart
        n = len(data) if data is not None else 0
        status["sources"][name] = {"ok": data is not None and err is None, "n": n, "error": err,
                                   "seconds": round(time.time() - t0, 1)}
        if data is not None:
            save_gz({"fetched_at": fetched_at, "complete": err is None, "data": data},
                    raw_dir / f"{ts}_{name}.json.gz")

    log = Path("data/logs") / f"{day}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(status, ensure_ascii=False) + "\n")
    print(json.dumps(status, ensure_ascii=False))

    # Red X in GitHub Actions (and an email) only when no bike data came back at all.
    s = status["sources"]
    if not s["taipei"]["n"] and not s["new_taipei"]["n"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
