"""Build the modelling dataset from the collected history.

Rebuilds data/processed/dataset.parquet from scratch every time, using only what is in data/:
snapshots (and the older raw Taipei/New Taipei JSON), stations.csv and the raw weather files.
Deterministic: the same data/ always gives the same dataset.

One output row = one station at one 15-minute slot, with
  - what was known at that moment (features: current bikes, recent changes, neighbours, time,
    weather now and the weather *forecast* for the next hour), and
  - what happened one hour later (target: rent_t60).
Rows whose target slot was not collected keep rent_t60 = NaN: they are still the latest state
for live predictions, but the model must train only on rows where has_target is true.

Every cleaning rule records how many rows it removed in data/processed/build_report.json.

Usage: .venv/bin/python build_dataset.py
"""
import gzip
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

from collector import split_new_taipei, split_taipei

DATA = Path("data")
OUT_DIR = DATA / "processed"

SLOT_MIN = 15             # collection interval; every run is snapped to the nearest slot
HORIZON_MIN = 60          # predict this far ahead
LAGS_MIN = (15, 30, 60)   # past values used as features
MAX_SLOT_OFFSET_MIN = 5   # a run more than this far from its slot is too far off to pair in time
MAX_REPORT_AGE_MIN = 60   # station data older than this at fetch time = station not reporting
NEIGHBOR_RADIUS_M = 500   # stations within this distance count as neighbours

# Taiwan public holidays in and around the collection window. Weekends are handled separately.
# Constitution Day (12-25) is a day off again from 2025. Check against the DGPA calendar when
# the window grows.
HOLIDAYS = {"2026-12-25", "2027-01-01"}

TS_RE = re.compile(r"(\d{8}_\d{6})")
COUNT_COLS = ["total", "rent", "return", "yb2", "eyb"]


def run_time(path):
    """The run's start time, from the file name (Asia/Taipei, naive)."""
    return pd.to_datetime(TS_RE.search(path.name).group(1), format="%Y%m%d_%H%M%S")


# ---------------------------------------------------------------- load

def load_bikes():
    """All bike observations, one row per station per run, in the snapshot column layout."""
    frames = []
    for p in sorted(DATA.glob("snapshots/*/*_bikes.csv.gz")):
        df = pd.read_csv(p, dtype={"sno": str, "act": str})
        df["run_at"] = run_time(p)
        frames.append(df)

    # Before 2026-12-07 the collector kept the raw responses instead of snapshot CSVs.
    # Converting them with the collector's own functions keeps one definition of every column.
    for p in sorted(DATA.glob("raw/*/*.json.gz")):
        if p.name.endswith("_new_taipei.json.gz"):
            split = split_new_taipei
        elif p.name.endswith("_taipei.json.gz"):
            split = split_taipei
        else:
            continue
        with gzip.open(p, "rt", encoding="utf-8") as f:
            snap, _ = split(json.load(f)["data"])
        df = pd.DataFrame(snap).astype({"sno": str, "act": str})
        df["run_at"] = run_time(p)
        frames.append(df)

    df = pd.concat(frames, ignore_index=True)
    for c in COUNT_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["mday"] = pd.to_datetime(df["mday"], errors="coerce")
    df["station_id"] = df["city"] + ":" + df["sno"]
    return df


def load_stations():
    st = pd.read_csv(DATA / "stations.csv", dtype={"sno": str})
    st["station_id"] = st["city"] + ":" + st["sno"]
    return st[["station_id", "name", "area", "lat", "lng"]]


def load_weather():
    """-> (weather per run and point, grid coordinates per point)."""
    rows, grid = [], {}
    for p in sorted(DATA.glob("raw/*/*_weather.json.gz")):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            points = json.load(f)["data"]
        run_at = run_time(p)
        for point, w in points.items():
            grid.setdefault(point, (w["latitude"], w["longitude"]))
            cur, hourly = w.get("current", {}), w.get("hourly", {})
            row = {"run_at": run_at, "weather_point": point,
                   "temp_now": cur.get("temperature_2m"),
                   "humidity_now": cur.get("relative_humidity_2m"),
                   "precip_now": cur.get("precipitation"),
                   "weather_code_now": cur.get("weather_code"),
                   "wind_now": cur.get("wind_speed_10m")}
            # Hourly values are labelled by the end of their hour (precipitation = sum over the
            # preceding hour). Keep the forecast hours as columns; the right one is picked per slot.
            for i, t in enumerate(hourly.get("time", [])):
                row[f"fc_{t}"] = (hourly["precipitation"][i],
                                  hourly["precipitation_probability"][i],
                                  hourly["temperature_2m"][i])
            rows.append(row)
    return rows, grid


# ---------------------------------------------------------------- helpers

def haversine_m(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = map(np.radians, (lat1, lng1, lat2, lng2))
    a = (np.sin((lat2 - lat1) / 2) ** 2
         + np.cos(lat1) * np.cos(lat2) * np.sin((lng2 - lng1) / 2) ** 2)
    return 6_371_000 * 2 * np.arcsin(np.sqrt(a))


def neighbor_pairs(stations):
    """(station_id, neighbor_id) for every pair closer than NEIGHBOR_RADIUS_M."""
    st = stations.dropna(subset=["lat", "lng"]).reset_index(drop=True)
    lat, lng, ids = st["lat"].to_numpy(), st["lng"].to_numpy(), st["station_id"].to_numpy()
    pairs = []
    for start in range(0, len(st), 500):  # chunked: the full matrix would be ~100 MB
        d = haversine_m(lat[start:start + 500, None], lng[start:start + 500, None], lat, lng)
        i, j = np.nonzero(d <= NEIGHBOR_RADIUS_M)
        keep = (i + start) != j
        pairs.append(pd.DataFrame({"station_id": ids[i[keep] + start], "neighbor_id": ids[j[keep]]}))
    return pd.concat(pairs, ignore_index=True)


def value_at(df, col, minutes, name):
    """For each (station, slot): df[col] at slot + minutes (negative = the past), as column `name`."""
    s = df[["station_id", "slot", col]].copy()
    s["slot"] = s["slot"] - pd.Timedelta(minutes=minutes)
    return s.rename(columns={col: name})


# ---------------------------------------------------------------- build

def build():
    report = {}
    df = load_bikes()
    report["rows_loaded"] = len(df)
    report["runs_loaded"] = int(df["run_at"].nunique())

    def drop(frame, mask, reason):
        report[f"dropped_{reason}"] = int(mask.sum())
        return frame[~mask]

    # --- clean
    df = drop(df, df["act"] != "1", "station_inactive")
    df = drop(df, df["rent"].isna() | df["total"].isna(), "missing_counts")
    # rent + return may be below total (bikes/docks under repair), but never above.
    bad = ((df["total"] <= 0) | (df["rent"] < 0) | (df["return"] < 0)
           | (df["rent"] > df["total"]) | (df["rent"] + df["return"] > df["total"]))
    df = drop(df, bad, "impossible_counts")
    # mday = when the operator last updated the station. Far behind the fetch time means the
    # station stopped reporting and the number is stale; ahead of it means a broken clock.
    df["report_age_min"] = (df["run_at"] - df["mday"]).dt.total_seconds() / 60
    df = drop(df, df["report_age_min"].isna() | (df["report_age_min"] > MAX_REPORT_AGE_MIN)
              | (df["report_age_min"] < -5), "stale_report")

    # --- snap runs to a regular grid, so "one hour later" is exactly 4 slots later
    df["slot"] = df["run_at"].dt.round(f"{SLOT_MIN}min")
    offset = (df["run_at"] - df["slot"]).abs().dt.total_seconds() / 60
    df = drop(df, offset > MAX_SLOT_OFFSET_MIN, "run_off_grid")
    # Two runs in one slot (external trigger + GitHub's own schedule): keep the one nearest the slot.
    df = df.assign(_off=offset).sort_values("_off")
    dup = df.duplicated(["station_id", "slot"], keep="first")
    df = drop(df, dup, "duplicate_slot").drop(columns="_off")

    # --- target and lags (exact slot matches only: a missing slot gives NaN, never a neighbour slot)
    df = df.merge(value_at(df, "rent", HORIZON_MIN, "rent_t60"), on=["station_id", "slot"], how="left")
    df = df.merge(value_at(df, "return", HORIZON_MIN, "return_t60"), on=["station_id", "slot"], how="left")
    for lag in LAGS_MIN:
        df = df.merge(value_at(df, "rent", -lag, f"rent_lag{lag}"), on=["station_id", "slot"], how="left")
    df["has_target"] = df["rent_t60"].notna()
    df["empty_t60"] = df["rent_t60"].eq(0).where(df["has_target"])
    df["full_t60"] = df["return_t60"].eq(0).where(df["has_target"])
    df["fill"] = df["rent"] / df["total"]
    df["delta60"] = df["rent"] - df["rent_lag60"]

    # --- time
    df["hour"] = df["slot"].dt.hour
    df["time_of_day"] = df["hour"] + df["slot"].dt.minute / 60
    df["weekday"] = df["slot"].dt.day_of_week  # 0 = Monday
    df["is_holiday"] = df["slot"].dt.strftime("%Y-%m-%d").isin(HOLIDAYS)
    df["is_offday"] = (df["weekday"] >= 5) | df["is_holiday"]

    # --- station info
    stations = load_stations()
    df = df.merge(stations[["station_id", "name", "area", "lat", "lng"]], on="station_id", how="left")

    # --- neighbours: how full the stations around this one are, and how fast they are changing
    pairs = neighbor_pairs(stations)
    nb = pairs.merge(df[["station_id", "slot", "rent", "total", "delta60"]]
                     .rename(columns={"station_id": "neighbor_id"}), on="neighbor_id")
    nb = nb.groupby(["station_id", "slot"]).agg(
        nb_count=("rent", "size"), nb_rent=("rent", "sum"), nb_total=("total", "sum"),
        nb_delta60=("delta60", "mean")).reset_index()
    nb["nb_fill"] = nb["nb_rent"] / nb["nb_total"]
    df = df.merge(nb[["station_id", "slot", "nb_count", "nb_fill", "nb_delta60"]],
                  on=["station_id", "slot"], how="left")
    df["nb_count"] = df["nb_count"].fillna(0).astype(int)

    # --- weather: the station's nearest weather grid point, from the same run
    wrows, grid = load_weather()
    names = list(grid)
    glat = np.array([grid[n][0] for n in names])
    glng = np.array([grid[n][1] for n in names])
    has_xy = stations.dropna(subset=["lat", "lng"])
    d = haversine_m(has_xy["lat"].to_numpy()[:, None], has_xy["lng"].to_numpy()[:, None], glat, glng)
    point_of = dict(zip(has_xy["station_id"], np.array(names)[d.argmin(axis=1)]))
    df["weather_point"] = df["station_id"].map(point_of)

    w = pd.DataFrame(wrows)
    now_cols = ["temp_now", "humidity_now", "precip_now", "weather_code_now", "wind_now"]
    df = df.merge(w[["run_at", "weather_point", *now_cols]], on=["run_at", "weather_point"], how="left")
    # Forecast for the hour the target falls in: only what was forecast *at fetch time*, never
    # the weather that actually happened, so training sees what a live prediction would see.
    fc_cols = [c for c in w.columns if c.startswith("fc_")]
    fc = w.melt(id_vars=["run_at", "weather_point"], value_vars=fc_cols, var_name="fc_hour",
                value_name="fc").dropna(subset=["fc"])
    fc["fc_hour"] = pd.to_datetime(fc["fc_hour"].str[3:])
    fc[["precip_fc", "precip_prob_fc", "temp_fc"]] = pd.DataFrame(fc["fc"].tolist(), index=fc.index)
    df["fc_hour"] = (df["slot"] + pd.Timedelta(minutes=HORIZON_MIN)).dt.ceil("h")
    df = df.merge(fc.drop(columns="fc"), on=["run_at", "weather_point", "fc_hour"], how="left")

    # --- tidy and save
    cols = ["slot", "run_at", "station_id", "city", "sno", "name", "area", "lat", "lng",
            "total", "rent", "return", "yb2", "eyb", "fill", "report_age_min",
            "rent_lag15", "rent_lag30", "rent_lag60", "delta60",
            "nb_count", "nb_fill", "nb_delta60",
            "hour", "time_of_day", "weekday", "is_holiday", "is_offday",
            "weather_point", *now_cols, "precip_fc", "precip_prob_fc", "temp_fc",
            "rent_t60", "return_t60", "empty_t60", "full_t60", "has_target"]
    df = df[cols].sort_values(["slot", "station_id"]).reset_index(drop=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUT_DIR / "dataset.parquet", index=False)

    report.update({
        "rows_final": len(df),
        "rows_with_target": int(df["has_target"].sum()),
        "stations": int(df["station_id"].nunique()),
        "slots": int(df["slot"].nunique()),
        "first_slot": str(df["slot"].min()),
        "last_slot": str(df["slot"].max()),
        "neighbor_pairs": len(pairs),
        "weather_coverage": round(float(df["temp_now"].notna().mean()), 3),
        "forecast_coverage": round(float(df["precip_fc"].notna().mean()), 3),
    })
    (OUT_DIR / "build_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return df


if __name__ == "__main__":
    build()
