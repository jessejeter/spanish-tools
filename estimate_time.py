"""
Estimate daily time in the app for days the timer didn't record.

The in-app timer started on 2026-05-15, and it also missed a few days later
(2026-06-18..22) when reviews were still logged. For every day with reviews
but no timer entry, this estimates the seconds spent and writes
time_estimate.json, which stats.html shows as estimated bars and adds to the
total time stat.

Method, per day:
  * Timestamped reviews: sum the gaps between consecutive reviews, each
    capped at 30 s so breaks don't count (active time), then scale by the
    timer/active ratio measured on days that have both. On timed days this
    predicts the timer to ~1.2 min/day RMSE vs ~2 min for a flat
    seconds-per-review rate, and it picks up that early reviews were slower.
  * Reviews logged without a time of day (most of early March): seconds per
    review, taken from the calibrated active time of the pre-timer days that
    do have timestamps.

Run:  python estimate_time.py            (fetches SRS from Apps Script)
      python estimate_time.py --srs FILE (uses a saved SRS JSON export)
"""
import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

TIMER_SYNC_KEY = "__timer_history__"
GAP_CAP_SEC = 30             # each gap counts at most this much (best fit to the timer)
MIN_SEC_PER_REVIEW = 4.0     # floor, so a day with one or two timestamps isn't ~0
OUTPUT_PATH = Path(__file__).resolve().parent / "time_estimate.json"


def active_seconds(times):
    t = sorted(times)
    return sum(min((b - a).total_seconds(), GAP_CAP_SEC) for a, b in zip(t, t[1:]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--srs", help="path to a saved SRS JSON export")
    args = ap.parse_args()

    if args.srs:
        srs = json.loads(Path(args.srs).read_text())
    else:
        from retrain import APPS_SCRIPT_URL, fetch_srs
        srs = fetch_srs(APPS_SCRIPT_URL)

    timer = defaultdict(float)
    for entry in (srs.get(TIMER_SYNC_KEY) or {}).get("reviews", []):
        if not entry.get("deviceId") or not entry.get("data"):
            continue
        for d, secs in entry["data"].items():
            timer[d] += secs

    stamped = defaultdict(list)   # date -> [datetime] for reviews with a time of day
    unstamped = defaultdict(int)  # date -> count of date-only reviews
    for word, data in srs.items():
        if word.startswith("__") or word.startswith("frame:"):
            continue
        for r in data.get("reviews", []):
            s = r.get("date") or ""
            if "T" in s:
                stamped[s[:10]].append(datetime.fromisoformat(s[:19]))
            elif s:
                unstamped[s[:10]] += 1

    timer_start = min(d for d, s in timer.items() if s > 0)

    # Calibrate: timer seconds vs active seconds on days with both (whole days only)
    cal_days = [d for d in timer if d > timer_start and timer[d] > 0 and len(stamped[d]) > 20]
    factor = sum(timer[d] for d in cal_days) / sum(active_seconds(stamped[d]) for d in cal_days)

    # Seconds per review for date-only reviews: calibrated active time of pre-timer stamped days
    pre = [d for d in stamped if d < timer_start and len(stamped[d]) > 20]
    sec_per_review = factor * sum(active_seconds(stamped[d]) for d in pre) / sum(len(stamped[d]) for d in pre)

    days = {}
    for d in sorted(set(stamped) | set(unstamped)):
        if timer.get(d, 0) > 0:
            continue
        n = len(stamped[d]) + unstamped[d]
        est = factor * active_seconds(stamped[d]) + sec_per_review * unstamped[d]
        est = max(est, MIN_SEC_PER_REVIEW * n)
        days[d] = round(est)

    total = sum(days.values())
    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "timer_start": timer_start,
        "method": "active time between timestamped reviews x timer calibration; "
                  "date-only reviews x seconds per review",
        "calibration": {
            "timer_over_active": round(factor, 3),
            "calibration_days": len(cal_days),
            "sec_per_dateonly_review": round(sec_per_review, 2),
        },
        "total_secs": total,
        "days": days,
    }
    OUTPUT_PATH.write_text(json.dumps(out, indent=1) + "\n")

    measured = sum(timer.values())
    print(f"Timer/active factor: {factor:.3f} over {len(cal_days)} days")
    print(f"Seconds per date-only review: {sec_per_review:.2f}")
    print(f"Estimated days: {len(days)}, {total / 3600:.1f} h "
          f"(avg {total / 60 / max(len(days), 1):.1f} min/day)")
    print(f"Measured: {measured / 3600:.1f} h; combined: {(measured + total) / 3600:.1f} h")
    by_month = defaultdict(lambda: [0, 0])
    for d, s in days.items():
        by_month[d[:7]][0] += 1
        by_month[d[:7]][1] += s
    for m, (n, s) in sorted(by_month.items()):
        print(f"  {m}: {n} days, {s / 3600:.1f} h, {s / 60 / n:.1f} min/day")
    print(f"Wrote {OUTPUT_PATH.name}")


if __name__ == "__main__":
    main()
