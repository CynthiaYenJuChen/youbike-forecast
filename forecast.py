"""Predict every station 60 minutes ahead and write site/forecast.json for the map in site/index.html.

Uses the newest snapshot in data/, so `git pull` first to get the latest one. The models are kept in
data/processed/app/ and retrained when they are more than a day old.

Usage: .venv/bin/python forecast.py [--retrain]
Then:  .venv/bin/python -m http.server 8000 -d site     and open http://localhost:8000
"""
import argparse
import json
import time
from pathlib import Path

import joblib
import pandas as pd

import build_dataset
from baseline import split_by_time
from model import FEATURES, ZERO, new_model, target, tune

APP_DIR = Path("data/processed/app")  # separate from dataset.parquet, which this must not replace
MODEL_PATH = APP_DIR / "model.joblib"
OUT = Path("site/forecast.json")
MAX_MODEL_AGE_H = 24

# 每天產出一個用最新資料訓練的模型給地圖用
def train(df):
    """Same split as model.py: choose settings on the older data, measure how often the warnings
    come true on the newest 30%, then train the models the map uses on all of it."""
    df = df[df["has_target"] & df["delta60"].notna()]
    older, test = split_by_time(df, 0.3)
    fit, val = split_by_time(older, 0.25)
    models, cuts, precision = {}, {}, {}
    for kind in ("count", *ZERO):
        trees, cuts[kind] = tune(fit, val, kind)
        if kind in ZERO:
            scored = new_model(kind, trees).fit(older[FEATURES], target(older, kind))
            warn = scored.predict_proba(test[FEATURES])[:, 1] >= cuts[kind]
            # Share of warnings that came true: what the map tells people about a warning.
            precision[kind] = float(target(test, kind)[warn].mean()) if warn.any() else None
        models[kind] = new_model(kind, trees).fit(df[FEATURES], target(df, kind))
    return {"features": FEATURES, "models": models, "cuts": cuts, "precision": precision,
            "last_slot": str(df["slot"].max())}

# 超過 24 小時就重新訓練
def get_models(df, retrain):
    if not retrain and MODEL_PATH.exists():
        saved = joblib.load(MODEL_PATH)
        fresh = time.time() - MODEL_PATH.stat().st_mtime < MAX_MODEL_AGE_H * 3600
        if fresh and saved["features"] == FEATURES and "precision" in saved:
            return saved
    print("Training (about half a minute)...")
    saved = train(df)
    joblib.dump(saved, MODEL_PATH)
    return saved


def english_names():
    """station_id -> (name, area) in English, for the map's English version."""
    st = pd.read_csv(build_dataset.DATA / "stations.csv", dtype=str, keep_default_na=False)
    # The feeds mix full-width and ASCII commas, and "Dist" / "Dist.".
    names = st["name_en"].str.removeprefix("YouBike2.0_").str.replace(r"\s*，\s*", ", ", regex=True).str.strip()
    areas = st["area_en"].str.replace(r"\s*Dist\.?$", " District", regex=True)
    areas = areas.str[:1].str.upper() + areas.str[1:]
    return dict(zip(st["city"] + ":" + st["sno"], zip(names, areas)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--retrain", action="store_true", help="train again even if the models are recent")
    args = ap.parse_args()

    APP_DIR.mkdir(parents=True, exist_ok=True)
    build_dataset.OUT_DIR = APP_DIR
    df = build_dataset.build()
    saved = get_models(df, args.retrain)
    m, cuts = saved["models"], saved["cuts"]
# 只取最新的那個時間點，也就是現在
# 沒有經緯度的站去掉，因為沒辦法畫在地圖上
# known：有一小時前資料的站才預測，跟訓練時的規則一致。例如剛恢復營運的站沒有 delta60，就不預測
    slot = df["slot"].max()
    now = df[(df["slot"] == slot) & df["lat"].notna() & df["lng"].notna()]
    # Same rule as in training: without the count an hour ago there is no forecast for the station.
    known = now["delta60"].notna()
    # 預測
    x = now.loc[known, FEATURES]
    out = now[["station_id", "name", "area", "lat", "lng", "total", "rent", "return"]].copy()
    if len(x):
        rent = out.loc[known, "rent"]
        later = (rent + m["count"].predict(x)).clip(0, out.loc[known, "total"]).round()
        out.loc[known, "rent60"] = later
        # A bike that leaves frees a dock, so the docks change by the opposite amount.
        out.loc[known, "return60"] = (out.loc[known, "return"] - (later - rent)).clip(0, out.loc[known, "total"])
        for kind in ZERO:
            out.loc[known, kind] = m[kind].predict_proba(x)[:, 1] >= cuts[kind]

    def whole(v):
        return None if v != v else int(v)  # NaN != NaN
# {"id": "taipei:500101001", "name": "捷運科技大樓站", "area": "大安區",
#  "name_en": "MRT Technology Bldg. Sta.", "area_en": "Daan District",
#  "lat": 25.02605, "lng": 121.5436,
#  "total": 28, "rent": 8, "dock": 20, "rent60": 5, "dock60": 23,
#  "empty": false, "full": false}
    english = english_names()
    stations = [{"id": r["station_id"], "name": r["name"].removeprefix("YouBike2.0_"),
                 "area": r["area"], "name_en": english[r["station_id"]][0] or r["name"],
                 "area_en": english[r["station_id"]][1] or r["area"], "lat": round(r["lat"], 5), "lng": round(r["lng"], 5),
                 "total": whole(r["total"]), "rent": whole(r["rent"]), "dock": whole(r["return"]),
                 "rent60": whole(r.get("rent60", float("nan"))),
                 "dock60": whole(r.get("return60", float("nan"))),
                 "empty": r.get("empty") is True, "full": r.get("full") is True}
                for r in out.to_dict("records")]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")  # rename at the end, so the page never reads half a file
    tmp.write_text(json.dumps({"slot": f"{slot:%Y-%m-%dT%H:%M}:00+08:00", "trained_to": saved["last_slot"],
                               "precision": saved["precision"],
                               "stations": stations}, ensure_ascii=False, separators=(",", ":"),
                              allow_nan=False), encoding="utf-8")
    tmp.replace(OUT)
    print(f"\n{slot:%m-%d %H:%M}: {len(stations):,} stations, {int(known.sum()):,} with a forecast, "
          f"{sum(s['empty'] for s in stations)} may be empty, {sum(s['full'] for s in stations)} may be full"
          f"\nSaved {OUT}")


if __name__ == "__main__":
    main()
