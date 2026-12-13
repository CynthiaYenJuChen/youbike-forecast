"""First real model for the 60-minute forecast, scored on the same test as baseline.py.

Three gradient-boosted tree models (the same kind of model as LightGBM):
  - how many bikes the station gains or loses in the next 60 minutes
  - will it be empty (no bikes)
  - will it be full (no empty docks)

Every choice (number of trees, warning threshold) is made on the last part of the training period.
The test period is only used once, for the final score.

Usage: .venv/bin/python model.py [--data data/processed/dataset.parquet] [--test-frac 0.3]
Each run writes a new model_<time>.json next to the data; earlier results are never overwritten.
"""
import argparse
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
from sklearn.inspection import permutation_importance
from sklearn.metrics import average_precision_score, precision_recall_curve

from baseline import count_scores, fmt, predict, split_by_time, zero_scores

# Only things known at the moment of predicting. Never the *_t60 columns: those are the answers.
# Left out for now: weekday / is_offday and the weather. With only two days collected they mostly tell
# the model which day it is: adding the weather made the validation error worse (2.14 vs 2.11 bikes).
# Try them again once there are a few weeks of data.
FEATURES = [
    "total", "rent", "return", "fill", "report_age_min",
    "rent_lag15", "rent_lag30", "rent_lag60", "delta60",
    "nb_count", "nb_fill", "nb_delta60", "lat", "lng", "time_of_day",
]
PARAMS = dict(learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=100, l2_regularization=1.0,
              early_stopping=False, random_state=0)
MAX_TREES = 400
# zero target -> (column now, column in 60 min)
ZERO = {"empty": ("rent", "rent_t60"), "full": ("return", "return_t60")}


def new_model(kind, trees=MAX_TREES):
    if kind == "count":  # absolute error, because MAE is the score
        return HistGradientBoostingRegressor(loss="absolute_error", max_iter=trees, **PARAMS)
    return HistGradientBoostingClassifier(max_iter=trees, **PARAMS)


def target(df, kind):
    # Predict the change, not the count: "no change" is then the starting point to improve on.
    return df["rent_t60"] - df["rent"] if kind == "count" else df[ZERO[kind][1]] == 0


def tune(fit, val, kind):
    """-> (number of trees, warning threshold or None), chosen on val."""
    m = new_model(kind).fit(fit[FEATURES], target(fit, kind))
    y = target(val, kind)
    if kind == "count":
        # (a) 選要用幾棵樹
        errors = [np.abs(p - y).mean() for p in m.staged_predict(val[FEATURES])]
        return int(np.argmin(errors)) + 1, None
    probs = [p[:, 1] for p in m.staged_predict_proba(val[FEATURES])]
    # 打分數
    best = int(np.argmax([average_precision_score(y, p) for p in probs]))
    precision, recall, cuts = precision_recall_curve(y, probs[best])
    # (b) 選預警門檻（只有 empty / full 模型需要）
    f1 = 2 * precision * recall / np.maximum(precision + recall, 1e-9)
    return best + 1, float(cuts[np.argmax(f1[:-1])])


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, default=Path("data/processed/dataset.parquet"))
    ap.add_argument("--test-frac", type=float, default=0.3, help="newest share of slots to test on")
    args = ap.parse_args()

    df = pd.read_parquet(args.data)
    df = df[df["has_target"] & df["delta60"].notna()]  # same rows as baseline.py
    train, test = split_by_time(df, args.test_frac)
    fit, val = split_by_time(train, 0.25)
    result = {"data": str(args.data), "features": FEATURES, "periods": {}, "trees": {},
              "thresholds": {}}
    for name, part in (("fit", fit), ("val", val), ("test", test)):
        first, last = part["slot"].min(), part["slot"].max()
        result["periods"][name] = {"rows": len(part), "first": str(first), "last": str(last)}
        print(f"{name:5s} {first:%m-%d %H:%M} ~ {last:%m-%d %H:%M}  {len(part):,} rows")
    # 正式訓練
    models = {}
    for kind in ("count", "empty", "full"):
        trees, cut = tune(fit, val, kind)
        result["trees"][kind], result["thresholds"][kind] = trees, cut
        models[kind] = new_model(kind, trees).fit(train[FEATURES], target(train, kind))

    # --- bikes in 60 minutes
    base = predict(train, test)
    bikes = (test["rent"] + models["count"].predict(test[FEATURES])).clip(0, test["total"]).round()
    counts = {n: count_scores(test["rent_t60"], p[0]) for n, p in base.items()}
    counts["model"] = count_scores(test["rent_t60"], bikes)
    result["bikes"] = counts
    print(f"\nBikes in 60 min      {'MAE':>7}{'RMSE':>7}{'within 2':>10}")
    for n, s in counts.items():
        print(f"  {n:18s} {fmt(s['mae']):>7}{fmt(s['rmse']):>7}{fmt(s['within_2'], True):>10}")

    # --- empty / full warnings
    for i, (kind, (now, later)) in enumerate(ZERO.items()):
        prob = models[kind].predict_proba(test[FEATURES])[:, 1]
        # zero_scores reads "predicted 0" as a warning, so a warning becomes 0.
        warn = pd.Series(np.where(prob >= result["thresholds"][kind], 0, 1), index=test.index)
        rows = {n: zero_scores(test[now], test[later], p[i]) for n, p in base.items()}
        rows["model"] = zero_scores(test[now], test[later], warn)
        rows["model"]["average_precision"] = float(average_precision_score(test[later] == 0, prob))
        result[kind] = rows
        m = rows["model"]
        print(f"\nWill it be {kind}?  {m['real']:,} cases, {m['real_new']:,} of them new"
              f"\n{'':20s} {'precision':>10}{'recall':>9}{'recall (new)':>14}{'warnings':>10}")
        for n, z in rows.items():
            print(f"  {n:18s} {fmt(z['precision'], True):>10}{fmt(z['recall'], True):>9}"
                  f"{fmt(z['recall_new'], True):>14}{z['predicted']:>10,}")

    # --- where it wins and loses against "same as now"
    err = pd.DataFrame({"hour": test["hour"], "model": (bikes - test["rent_t60"]).abs(),
                        "now": (test["rent"] - test["rent_t60"]).abs()})
    hours = err.groupby("hour")[["now", "model"]].mean()
    result["mae_by_hour"] = {int(h): {k: float(v) for k, v in r.items()}
                             for h, r in hours.iterrows()}
    print("\nMAE by hour    same as now    model")
    for h, r in hours.iterrows():
        print(f"  {h:02d}:00        {r['now']:>8.2f}{r['model']:>11.2f}")

    # --- which inputs matter: how much worse the score gets when one column is shuffled
    sample = test.sample(min(20_000, len(test)), random_state=0)
    imp = permutation_importance(models["count"], sample[FEATURES], target(sample, "count"),
                                 scoring="neg_mean_absolute_error", n_repeats=3, random_state=0)
    ranked = sorted(zip(FEATURES, imp.importances_mean), key=lambda x: -x[1])
    result["importance"] = {n: float(v) for n, v in ranked}
    print("\nMost useful inputs (how many bikes worse without it)")
    for n, v in ranked[:8]:
        print(f"  {n:18s} {v:.3f}")

    out = args.data.parent / f"model_{datetime.now():%Y%m%d_%H%M%S}.json"
    with open(out, "x", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(f"\ntrees {result['trees']}  thresholds {result['thresholds']}\nSaved {out}")


if __name__ == "__main__":
    main()
