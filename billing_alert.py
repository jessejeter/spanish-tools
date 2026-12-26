"""Gemini billing alert: what happens when Google refuses a call with 402 Payment Required.

When a Gemini call gets a 402 (the API credit ran out, or the billing account has a problem):
- this run makes no more Gemini calls: a flag file (.gemini_402) blocks every later call,
  in this step and in the sync's later steps;
- an alert is saved in the app's sync store (the "__billing__" record of the Apps Script),
  with the time it happened and how many cards are still queued. The app shows it as a red
  banner with a link to the billing page;
- the next successful Gemini call, in any run, clears the alert.

The same record holds the learner's last credit top-up ({amount, t}), which the app uses
for its "credit running low" estimate, and the bookkeeping for the nightly sync:
- sync_done_on: the last day (ET) the sync finished, so later backup slots don't run it
  again when that run was marked failed;
- emailed_on: the last day (ET) a run was marked failed for a 402, so GitHub's
  failed-run email goes out at most once a day.

`python billing_alert.py finish` is the sync's last step: it records the finished sync
and, after a 402 (once a day), sets the step outputs email=true and queued=N. The workflow
then runs a job named "Gemini credit ran out, N cards queued ..." that fails, so GitHub's
failed-run email shows that message itself (an email lists the failed jobs by name).

For tests: GEMINI_SIMULATE_402=1 makes every Gemini call act as a 402 without calling
Google, and BILLING_RECORD_KEY points the record at a test key instead of "__billing__".
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

APPS_SCRIPT_URL = ("https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_"
                   "XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec")
RECORD_KEY = os.environ.get("BILLING_RECORD_KEY") or "__billing__"
FLAG_FILE = Path(os.environ.get("GEMINI_402_FLAG") or Path(__file__).parent / ".gemini_402")
QUEUE_FILE = Path(__file__).parent / "pro_rewrite_queue.json"
BILLING_URL = "https://aistudio.google.com/billing"
EASTERN = ZoneInfo("America/New_York")

_state = {"checked": False}


def simulate_402():
    return os.environ.get("GEMINI_SIMULATE_402", "").strip().lower() in ("1", "true", "yes")


def blocked():
    """True once this run got a 402: no more Gemini calls."""
    return FLAG_FILE.exists()


def today_et():
    return datetime.now(EASTERN).strftime("%Y-%m-%d")


def queued_cards():
    try:
        return len(json.loads(QUEUE_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return 0


def read_record():
    data = json.load(urllib.request.urlopen(APPS_SCRIPT_URL + "?t=" + str(int(time.time())), timeout=60))
    reviews = (data.get(RECORD_KEY) or {}).get("reviews") or []
    return reviews[0] if reviews and isinstance(reviews[0], dict) else {}


def write_record(rec):
    body = [{"word": RECORD_KEY, "reviews": [rec], "lastReview": today_et(), "retired": False}]
    req = urllib.request.Request(APPS_SCRIPT_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "text/plain"}, method="POST")
    urllib.request.urlopen(req, timeout=60).read()


def on_402(job=""):
    """A Gemini call got 402 Payment Required: block the rest of the run and save the alert."""
    first = not blocked()
    FLAG_FILE.write_text(datetime.now(EASTERN).isoformat() + "\n", encoding="utf-8")
    if not first:
        return
    print(f"  Gemini refused the call: 402 Payment Required. No more Gemini calls this run. "
          f"Add credit: {BILLING_URL}")
    try:
        rec = read_record()
        if not rec.get("alert"):
            rec["alert"] = {"t": int(time.time() * 1000), "queued": queued_cards(), "job": job}
            write_record(rec)
            print("  Billing alert saved for the app")
    except Exception as e:  # the flag still stops the run; the finish step tries again
        print(f"  Couldn't save the billing alert ({e})")


def on_success():
    """After a successful Gemini call: clear a saved billing alert (checked once per process)."""
    if _state["checked"]:
        return
    _state["checked"] = True
    try:
        rec = read_record()
        if rec.get("alert"):
            rec["alert"] = None
            rec["cleared_t"] = int(time.time() * 1000)
            write_record(rec)
            print("  Gemini is answering again: billing alert cleared")
    except Exception as e:
        _state["checked"] = False  # try again after the next call
        print(f"  Couldn't check the billing alert ({e})")


def set_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def finish():
    """Last step of the nightly sync. After a 402, at most once a day, sets the outputs
    that make the workflow fail the run (so GitHub emails). Returns the exit code (0)."""
    day = today_et()
    try:
        rec = read_record()
    except Exception as e:
        print(f"Couldn't read the billing record ({e})")
        rec = None
    if rec is not None:
        rec["sync_done_on"] = day
    if not blocked():
        if rec is not None:
            write_record(rec)
        print(f"Sync finished {day}; no billing problem")
        return 0
    n = queued_cards()
    msg = f"Gemini credit ran out, {n} cards queued. Add credit: {BILLING_URL}"
    already = rec is not None and rec.get("emailed_on") == day
    if rec is not None:
        alert = rec.get("alert") or {"t": int(time.time() * 1000)}
        alert["queued"] = n
        rec["alert"] = alert
        if not already:
            rec["emailed_on"] = day
        write_record(rec)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## ⚠️ Gemini credit ran out\n\n{n} cards are still queued; the rest of the "
                    f"run's work is saved. Add credit: {BILLING_URL}\n")
    if already:
        print(f"::warning title=Gemini credit ran out::{msg} (already emailed today)")
        return 0
    print(f"::error title=Gemini credit ran out::{msg}")
    set_output(email="true", queued=n)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["finish"]:
        sys.exit(finish())
    print("usage: python billing_alert.py finish")
    sys.exit(2)
