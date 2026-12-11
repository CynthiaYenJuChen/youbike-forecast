"""Baselines for the 60-minute forecast: the score a real model has to beat.

Three predictions that need no machine learning:
  - persistence   in 60 minutes = now
  - trend         in 60 minutes = now + the change over the last 60 minutes
  - station_mean  in 60 minutes = the station's average over the training period

Scored on the last part of the history only (split by time, never at random): a random split would
put 19:00 in training and 19:15 in the test, so the test would be nearly seen already. The last
60 minutes before the test are left out of training too, because their targets fall inside it.

Usage: .venv/bin/python baseline.py [--data data/processed/dataset.parquet] [--test-frac 0.3]
Each run writes a new data/processed/baseline_<time>.json; earlier results are never overwritten.
"""
import argparse
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

HORIZON = pd.Timedelta(minutes=60)

# 測試集：start 當下和之後的所有時間點
# 訓練集：時間點加 60 分鐘後，還是早於 start 的資料列
def split_by_time(df, test_frac):
    """-> (train, test). The newest test_frac of the slots are the test."""
    slots = np.sort(df["slot"].unique())
    start = pd.Timestamp(slots[int(len(slots) * (1 - test_frac))])
    # A training row's target is 60 min later, so it must still land before the test starts.
    return df[df["slot"] + HORIZON < start], df[df["slot"] >= start]


def predict(train, df):
    """-> {baseline: (predicted bikes, predicted empty docks)}, aligned with df."""
    total = df["total"]
    mean = train.groupby("station_id")[["rent", "return"]].mean()
    return {
        # 一小時後跟現在一樣
        "persistence": (df["rent"], df["return"]),
        # A station that gained bikes lost about as many empty docks, hence the minus.
        # 過去一小時變多少，就假設接下來一小時也變那麼多
        "trend": ((df["rent"] + df["delta60"]).clip(0, total),
                  (df["return"] - df["delta60"]).clip(0, total)),
        # Stations absent from training fall back to their current value. 平均
        "station_mean": (df["station_id"].map(mean["rent"]).fillna(df["rent"]).round(),
                         df["station_id"].map(mean["return"]).fillna(df["return"]).round()),
    }


def count_scores(actual, pred):
    err = (pred - actual).abs()
    return {"mae": float(err.mean()), "rmse": float(np.sqrt((err ** 2).mean())),
            "within_2": float((err <= 2).mean())}


def zero_scores(now, actual, pred):
    """How well `pred == 0` finds `actual == 0` (station empty, or full when given docks)."""
    real, said = actual == 0, pred == 0
    # 預測沒車，而且真的沒車
    hit = int((real & said).sum())
    # The useful warnings: stations that are fine now and will run out within the hour.
    # 現在還有車，但一小時後沒車的站
    new = real & (now > 0)
    return {"precision": hit / int(said.sum()) if said.any() else None,
            "recall": hit / int(real.sum()) if real.any() else None,
            "recall_new": int((new & said).sum()) / int(new.sum()) if new.any() else None,
            "real": int(real.sum()), "real_new": int(new.sum()), "predicted": int(said.sum())}


def fmt(v, pct=False):
    return "-" if v is None else f"{v:.1%}" if pct else f"{v:.2f}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, default=Path("data/processed/dataset.parquet"))
    ap.add_argument("--test-frac", type=float, default=0.3, help="newest share of slots to test on")
    args = ap.parse_args()
    if not 0 < args.test_frac < 1:
        ap.error("--test-frac must be between 0 and 1")

    df = pd.read_parquet(args.data)
    # Every baseline is scored on the same rows, so the trend's input must exist for all of them.
    df = df[df["has_target"] & df["delta60"].notna()]
    if df["slot"].nunique() < 10:
        raise SystemExit(f"Only {df['slot'].nunique()} usable slots in {args.data}: too few to split")
    train, test = split_by_time(df, args.test_frac)
    if train.empty:
        raise SystemExit("No training rows left before the test period; lower --test-frac")

    result = {"data": str(args.data), "test_frac": args.test_frac, "baselines": {}}
    for name, part in (("train", train), ("test", test)):
        result[name] = {"rows": len(part), "slots": int(part["slot"].nunique()),
                        "first": str(part["slot"].min()), "last": str(part["slot"].max())}
        print(f"{name:5s} {part['slot'].min():%m-%d %H:%M} ~ {part['slot'].max():%m-%d %H:%M}"
              f"  {part['slot'].nunique()} slots, {len(part):,} rows")

    for name, (rent, docks) in predict(train, test).items():
        result["baselines"][name] = {
            "bikes": count_scores(test["rent_t60"], rent),
            "docks": count_scores(test["return_t60"], docks),
            "empty": zero_scores(test["rent"], test["rent_t60"], rent),
            "full": zero_scores(test["return"], test["return_t60"], docks)}

    print(f"\nBikes in 60 min      {'MAE':>7}{'RMSE':>7}{'within 2':>10}")
    for name, r in result["baselines"].items():
        b = r["bikes"]
        print(f"  {name:18s} {fmt(b['mae']):>7}{fmt(b['rmse']):>7}{fmt(b['within_2'], True):>10}")
    for what in ("empty", "full"):
        first = next(iter(result["baselines"].values()))[what]
        print(f"\nWill it be {what}?  {first['real']:,} cases, {first['real_new']:,} of them new"
              f"\n{'':20s} {'precision':>10}{'recall':>9}{'recall (new)':>14}")
        for name, r in result["baselines"].items():
            z = r[what]
            print(f"  {name:18s} {fmt(z['precision'], True):>10}{fmt(z['recall'], True):>9}"
                  f"{fmt(z['recall_new'], True):>14}")

    # Persistence learns nothing, so every usable hour is a fair test of how hard that hour is.
    by_hour = (df["rent_t60"] - df["rent"]).abs().groupby(df["hour"]).mean()
    result["persistence_mae_by_hour"] = {int(h): float(v) for h, v in by_hour.items()}
    print("\nPersistence MAE by hour (all usable data)")
    for h, v in by_hour.items():
        print(f"  {h:02d}:00  {v:.2f}  {'#' * round(v * 10)}")

    out = args.data.parent / f"baseline_{datetime.now():%Y%m%d_%H%M%S}.json"
    with open(out, "x", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(f"\nSaved {out}")


if __name__ == "__main__":
    main()
