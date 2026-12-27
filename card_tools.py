"""Edit how cards show in the app, and suggest subtext changes, through the sync store.

The app reads card text from Sheet1, then applies display edits from the Apps Script sync
store's "__display__" record (split into parts "__display__", "__display__:2", ... of at
most ~40,000 characters each). Every edit keeps a history h = [[time ms, source], ...]:
  "fmt"  format-only (adding "(algo)", rewording, region tag): no effect on the model,
         no analysis rewrite, no timeline mark
  "auto" a real change made outside the app (by Claude or a nightly job): the model treats
         the card as changed (it comes up for review); the analysis gets rewritten
  "app"  a change the learner made with the edit button
  "sugg" an accepted subtext suggestion (the app writes these)

Usage from Python:
    from card_tools import load_cards, edit_card, suggest
    cards = load_cards()                      # card id -> Sheet1 row values
    edit_card("al borde de: on the verge of", spanish="al borde de (algo)",
              english="on the verge of (something)", kind="fmt")
    suggest("fila: line", "an arranged row you can number or be in",
            reason="...", siblings=["hilera: row"], counts=True)

A card id is "<Spanish>: <English>" from the raw Sheet1 row, lowercased (not the edited
text). Read the current state with show(id) before changing anything.
"""

import csv
import io
import json
import sys
import time
import urllib.request
from datetime import date

APPS_SCRIPT_URL = ("https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_"
                   "XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec")
SHEET_ID = "14oqOzF2MXMDvhp8XbZo1fa3yFHTW3anVgfFrHvK4tNc"
PART_CHARS = 40000


def fetch_store():
    return json.load(urllib.request.urlopen(APPS_SCRIPT_URL + "?t=" + str(int(time.time())), timeout=90))


def sheet_csv(sheet):
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&sheet={sheet}"
    return list(csv.reader(io.StringIO(urllib.request.urlopen(url, timeout=90).read().decode("utf-8"))))


def card_id(spanish, english):
    return f"{spanish}: {english}".lower()


def load_cards():
    """{card id: [date, spanish, english, pos, pop, sense, trans_ctx]} from Sheet1."""
    return {card_id(r[1], r[2]): r for r in sheet_csv("Sheet1")[1:] if len(r) > 2 and r[1]}


def record_parts(store, key):
    keys = sorted([k for k in store if k == key or k.startswith(key + ":")],
                  key=lambda k: 0 if k == key else int(k.split(":")[1]))
    return keys, [e for k in keys for e in (store[k] or {}).get("reviews") or []]


def write_record(key, entries, n_old_parts):
    parts, cur, size = [], [], 0
    for e in entries:
        n = len(json.dumps(e, ensure_ascii=False, separators=(",", ":"))) + 1
        if cur and size + n > PART_CHARS:
            parts.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    parts.append(cur)
    while len(parts) < n_old_parts:  # empty parts no longer needed
        parts.append([])
    body = [{"word": key if i == 0 else f"{key}:{i + 1}", "reviews": p,
             "lastReview": date.today().isoformat(), "retired": False} for i, p in enumerate(parts)]
    req = urllib.request.Request(APPS_SCRIPT_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "text/plain"}, method="POST")
    out = urllib.request.urlopen(req, timeout=90).read()
    if b'"ok":true' not in out.replace(b" ", b""):
        raise RuntimeError(f"sync store refused the write: {out[:200]!r}")


def edit_card(cid, spanish=None, english=None, sense=None, kind="fmt"):
    """Set what card `cid` shows. None leaves a field as it is. kind: "fmt" or "auto"."""
    assert kind in ("fmt", "auto"), kind
    store = fetch_store()
    keys, entries = record_parts(store, "__display__")
    now = int(time.time() * 1000)
    e = next((x for x in entries if x.get("id") == cid), None)
    if e is None:
        e = {"id": cid, "spanish": "", "english": "", "sense": ""}
        entries.append(e)
    for k, v in (("spanish", spanish), ("english", english), ("sense", sense)):
        if v is not None:
            e[k] = v
    e["t"] = now
    e["h"] = (e.get("h") or []) + [[now, kind]]
    write_record("__display__", entries, len(keys))
    return now


def suggest(cid, sense, reason, siblings=(), counts=True):
    """Queue a subtext suggestion for the learner to accept or dismiss in the app.
    siblings: ids of the similar cards it's told apart from (shown next to it, in order).
    counts=False for a pure rewording or region tag (format-only when accepted)."""
    store = fetch_store()
    keys, entries = record_parts(store, "__suggest__")
    entries.append({"id": cid, "t": int(time.time() * 1000), "sense": sense, "reason": reason,
                    "siblings": list(siblings), "counts": counts})
    write_record("__suggest__", entries, len(keys))


def withdraw_suggestions(cid):
    """Withdraw any undecided suggestion for `cid`."""
    store = fetch_store()
    keys, entries = record_parts(store, "__suggest__")
    now, n = int(time.time() * 1000), 0
    for e in entries:
        if e.get("id") == cid and not e.get("decided"):
            e.update(decided="withdrawn", dt=now)
            n += 1
    if n:
        write_record("__suggest__", entries, len(keys))
    return n


def show(cid):
    """Print a card's Sheet1 row, display edit and suggestions."""
    row = load_cards().get(cid)
    print("sheet1:", row)
    store = fetch_store()
    for key in ("__display__", "__suggest__", "__analysis__"):
        for e in record_parts(store, key)[1]:
            if e.get("id") == cid:
                print(key + ":", e)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "show":
        show(sys.argv[2])
    else:
        print('usage: python card_tools.py show "<card id>"')
