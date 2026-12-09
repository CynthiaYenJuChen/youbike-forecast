"""Health check for the collector: reads data/logs/*.jsonl and fails (exit 1) when collection looks broken.

A successful collector run only proves that one run worked. It cannot notice the runs that never
happened, which is how the first week was lost (one run every 5-9 hours, every one of them green).
This script looks at the whole recent history instead:

  - the latest run is recent             (the trigger has not stopped)
  - enough runs happened in the window   (runs are not being silently dropped)
  - no long gap between two runs         (no hole in the series the model needs)
  - each source mostly succeeded         (an API is not failing run after run)
  - station counts look normal           (a source did not return a truncated list)

Usage: python3 health_check.py [--hours 6] [--interval 15]
Standard library only, like the collector.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TW_TZ = timezone(timedelta(hours=8))
LOG_DIR = Path("data/logs")
BIKE_SOURCES = ("taipei", "new_taipei")
ALL_SOURCES = BIKE_SOURCES + ("weather",)


def load_runs(since):
    """All run records with run_at >= since, oldest first."""
    runs = []
    # One file per day: read every day the window touches (it can span midnight).
    day, today = since.date(), datetime.now(TW_TZ).date()
    days = []
    while day <= today:
        days.append(day)
        day += timedelta(days=1)
    for day in days:
        path = LOG_DIR / f"{day:%Y-%m-%d}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                rec["_at"] = datetime.fromisoformat(rec["run_at"])
            except (ValueError, KeyError):
                continue  # a corrupt line must not hide the rest
            if rec["_at"] >= since:
                runs.append(rec)
    return sorted(runs, key=lambda r: r["_at"])


def check(runs, since, now, hours, interval):
    """-> (problems, report lines). A problem is anything that should turn the check red."""
    problems, report = [], []
    expected = int(hours * 60 / interval)
    report.append(f"Window: last {hours:g} h, expected ~{expected} runs (one every {interval:g} min)")

    if not runs:
        problems.append(f"no runs at all in the last {hours:g} h")
        return problems, report

    # 1. Latest run is recent: more than 3 intervals late means the trigger has stopped.
    age = (now - runs[-1]["_at"]).total_seconds() / 60
    report.append(f"Latest run: {runs[-1]['run_at'][:16]} ({age:.0f} min ago)")
    if age > 3 * interval:
        problems.append(f"latest run is {age:.0f} min old (limit {3 * interval:g})")

    # 2. Enough runs: below 70% means runs are being dropped.
    report.append(f"Runs in window: {len(runs)} / ~{expected}")
    if len(runs) < 0.7 * expected:
        problems.append(f"only {len(runs)} runs, expected ~{expected}")

    # 3. Longest gap: one missed run is fine, a hole longer than an hour is not
    #    (the model's target is 60 min ahead, so a 60+ min hole loses whole training pairs).
    # Window edges count too: a window that starts with hours of nothing is a hole.
    times = [since] + [r["_at"] for r in runs] + [now]
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]
    max_gap = max(gaps)
    report.append(f"Longest gap: {max_gap:.0f} min")
    if max_gap > 4 * interval:
        problems.append(f"gap of {max_gap:.0f} min between runs (limit {4 * interval:g})")

    # 4. Per-source success rate, and 5. station counts.
    for src in ALL_SOURCES:
        recs = [r["sources"].get(src, {}) for r in runs]
        ok = sum(1 for s in recs if s.get("ok"))
        report.append(f"{src}: {ok}/{len(recs)} ok")
        if ok < 0.9 * len(recs):
            problems.append(f"{src} succeeded in only {ok} of {len(recs)} runs")
        if src in BIKE_SOURCES:
            counts = [s.get("n", 0) for s in recs if s.get("n")]
            latest = recs[-1].get("n", 0)
            # Stations are added a few at a time; losing a tenth at once means a truncated response.
            if counts and latest < 0.9 * max(counts):
                problems.append(f"{src}: latest run has {latest} stations, window max {max(counts)}")

    return problems, report


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hours", type=float, default=6, help="how far back to look (default 6)")
    ap.add_argument("--interval", type=float, default=15, help="expected minutes between runs (default 15)")
    args = ap.parse_args()

    now = datetime.now(TW_TZ)
    since = now - timedelta(hours=args.hours)
    runs = load_runs(since)
    problems, report = check(runs, since, now, args.hours, args.interval)

    verdict = "FAIL" if problems else "OK"
    lines = [f"Collector health: {verdict}", *report]
    if problems:
        lines += ["", "Problems:", *(f"- {p}" for p in problems)]
    print("\n".join(lines))

    # On GitHub Actions, also show the report on the run's summary page.
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")

    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
