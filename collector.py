"""Snapshot collector: YouBike Taipei + New Taipei + Open-Meteo weather.

One run = one snapshot, stored compactly so a run every 10 minutes fits in a git repo for years:
  - data/snapshots/<date>/<ts>_bikes.csv.gz  only what changes: counts per station (~25 KB a run)
  - data/stations.csv                        names, addresses, coordinates: rewritten only when
                                             a station is added or changed, so git stores it rarely
  - data/raw/<date>/<ts>_weather.json.gz     weather stays raw: it is tiny (~1 KB a run)
Every run also appends one line to data/logs/<date>.jsonl saying what succeeded,
so a missing file can be told apart from "the collector never ran".

Standard library only: nothing to install, fewer ways for the scheduled job to break.
"""
import csv
import gzip
import io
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
        if len(batch) < 1000:   # 不滿一頁 = 最後一頁
            return records, None
    return records, "stopped at page cap (20)"


def fetch_weather():
    names = list(WEATHER_POINTS)
    lats = ",".join(str(WEATHER_POINTS[n][0]) for n in names)
    lons = ",".join(str(WEATHER_POINTS[n][1]) for n in names)
    data, err = fetch_json(WEATHER_URL.format(lats=lats, lons=lons))
    if data is not None:
        data = dict(zip(names, data))  # API returns a list in request order
    return data, err


# One row per station per run. The two cities name the same things differently; this maps both to
# one set of columns. yb2/eyb (regular / electric bikes) exist only in New Taipei's feed.
SNAPSHOT_COLUMNS = ["city", "sno", "act", "total", "rent", "return", "yb2", "eyb", "mday"]
STATION_COLUMNS = ["city", "sno", "name", "name_en", "area", "area_en", "address", "address_en",
                   "lat", "lng", "first_seen"]
STATIONS_PATH = Path("data/stations.csv")


def to_int(v):
    """New Taipei sends numbers as strings; a blank or odd value becomes empty, not a crash."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return ""


def ntpc_time(v):
    """New Taipei's '20261206T025402' -> '2026-12-06 02:54:02', the format Taipei uses."""
    try:
        return datetime.strptime(v, "%Y%m%dT%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return v or ""


def split_taipei(records):
    """-> (snapshot rows, station-info rows)"""
    snap, info = [], []
    for r in records:
        snap.append({"city": "taipei", "sno": r.get("sno"), "act": r.get("act"),
                     "total": r.get("Quantity", ""), "rent": r.get("available_rent_bikes", ""),
                     "return": r.get("available_return_bikes", ""), "yb2": "", "eyb": "",
                     "mday": r.get("mday", "")})
        info.append({"city": "taipei", "sno": r.get("sno"), "name": r.get("sna", ""),
                     "name_en": r.get("snaen", ""), "area": r.get("sarea", ""),
                     "area_en": r.get("sareaen", ""), "address": r.get("ar", ""),
                     "address_en": r.get("aren", ""), "lat": r.get("latitude", ""),
                     "lng": r.get("longitude", "")})
    return snap, info


def split_new_taipei(records):
    """-> (snapshot rows, station-info rows)"""
    snap, info = [], []
    for r in records:
        snap.append({"city": "new_taipei", "sno": r.get("sno"), "act": r.get("act"),
                     "total": to_int(r.get("tot_quantity")), "rent": to_int(r.get("sbi_quantity")),
                     "return": to_int(r.get("bemp")), "yb2": to_int(r.get("yb2_quantity")),
                     "eyb": to_int(r.get("eyb_quantity")), "mday": ntpc_time(r.get("mday"))})
        info.append({"city": "new_taipei", "sno": r.get("sno"), "name": r.get("sna", ""),
                     "name_en": r.get("snaen", ""), "area": r.get("sarea", ""),
                     "area_en": r.get("sareaen", ""), "address": r.get("ar", ""),
                     "address_en": r.get("aren", ""), "lat": r.get("lat", ""),
                     "lng": r.get("lng", "")})
    return snap, info


def save_csv_gz(rows, columns, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)


def update_stations(info_rows, seen_at):
    """Merge this run's station info into data/stations.csv.

    New stations are added with first_seen; a changed name/address/coordinate is overwritten with
    the latest value. Stations missing from this run are kept (a failed page must not delete them).
    The file is rewritten only when something actually changed, so most runs leave git untouched.
    Returns how many stations were added or changed."""
    old = {}
    if STATIONS_PATH.exists():
        with STATIONS_PATH.open(encoding="utf-8", newline="") as f:
            old = {(r["city"], r["sno"]): r for r in csv.DictReader(f)}

    merged = dict(old)
    changed = 0
    for r in info_rows:
        key = (r["city"], str(r["sno"]))
        row = {k: str(v) for k, v in r.items()}
        row["first_seen"] = old[key]["first_seen"] if key in old else seen_at
        if old.get(key) != row:
            merged[key] = row
            changed += 1

    if changed:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=STATION_COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(merged[k] for k in sorted(merged))
        STATIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATIONS_PATH.write_text(buf.getvalue(), encoding="utf-8")
    return changed


def save_gz(obj, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def main():
    run_at = datetime.now(TW_TZ)
    day = run_at.strftime("%Y-%m-%d")
    ts = run_at.strftime("%Y%m%d_%H%M%S")
    raw_dir = Path("data/raw") / day
    snap_dir = Path("data/snapshots") / day
    status = {"run_at": run_at.isoformat(), "sources": {}}

    snapshot_rows, station_rows = [], []
    for name, fn, split in (("taipei", fetch_taipei, split_taipei),
                            ("new_taipei", fetch_new_taipei, split_new_taipei),
                            ("weather", fetch_weather, None)):
        t0 = time.time()
        data, err = fn()
        fetched_at = datetime.now(TW_TZ).isoformat()  # per source: the three calls are seconds apart
        n = len(data) if data is not None else 0
        status["sources"][name] = {"ok": data is not None and err is None, "n": n, "error": err,
                                   "seconds": round(time.time() - t0, 1), "fetched_at": fetched_at}
        if data is None:
            continue
        if split is None:  # weather: small enough to keep raw
            save_gz({"fetched_at": fetched_at, "complete": err is None, "data": data},
                    raw_dir / f"{ts}_{name}.json.gz")
        else:
            snap, info = split(data)
            snapshot_rows += snap
            station_rows += info

    if snapshot_rows:
        save_csv_gz(snapshot_rows, SNAPSHOT_COLUMNS, snap_dir / f"{ts}_bikes.csv.gz")
        status["stations_changed"] = update_stations(station_rows, run_at.isoformat())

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
