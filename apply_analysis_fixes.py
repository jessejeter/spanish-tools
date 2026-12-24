"""Apply hand-written corrections to cards' AI analysis (Sheet2 col B) and other
translations (Sheet2 col E), from analysis_fixes.json.

Each fix carries a hash of the text it was written against: a cell that has changed
since (e.g. rewritten by the nightly job) is skipped, not overwritten.

For each fix with a summary, the app is told about the change: an entry in the
"__analysis__" sync rows (the card gets a blue outline until its next review, with the
summary on its back) and a dated note on the card ("Analysis updated: ...").

  python apply_analysis_fixes.py [--dry-run]
"""
import datetime
import hashlib
import json
import sys
import time
import urllib.request

from analyze_vocab import SPREADSHEET_ID, execute_with_retry, get_sheets_service, read_sheet

APPS_SCRIPT_URL = ("https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_"
                   "XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec")
PART_CHARS = 40000  # one sheet cell holds at most 50,000 characters


def sha(text):
    return hashlib.sha1((text or "").strip().encode()).hexdigest()


def split_parts(key, entries, old_count, today):
    parts, cur, size = [], [], 0
    for e in entries:
        n = len(json.dumps(e, ensure_ascii=False, separators=(",", ":"))) + 1
        if cur and size + n > PART_CHARS:
            parts.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    parts.append(cur)
    while len(parts) < old_count:
        parts.append([])  # empty any part no longer needed
    return [{"word": key if i == 0 else f"{key}:{i + 1}", "reviews": p, "lastReview": today, "retired": False}
            for i, p in enumerate(parts)]


def record_parts(remote, key):
    keys = sorted((k for k in remote if k == key or k.startswith(key + ":")),
                  key=lambda k: 0 if k == key else int(k.split(":")[1]))
    return keys, [e for k in keys for e in remote[k].get("reviews") or []]


def tell_app(updates, dry_run):
    """updates: [(card id, summary)] -> __analysis__ entries + card notes, via the Apps Script."""
    if not updates:
        return
    now = int(time.time() * 1000)
    today = datetime.date.today().isoformat()
    remote = json.load(urllib.request.urlopen(APPS_SCRIPT_URL))
    a_keys, a_entries = record_parts(remote, "__analysis__")
    n_keys, n_entries = record_parts(remote, "__notes__")
    a_entries = [e for e in a_entries if e.get("id") not in {cid for cid, _ in updates}]
    a_entries += [{"id": cid, "t": now, "summary": s} for cid, s in updates]
    n_entries += [{"id": cid, "t": now, "text": f"Analysis updated: {s}"} for cid, s in updates]
    body = split_parts("__analysis__", a_entries, len(a_keys), today) + \
        split_parts("__notes__", n_entries, len(n_keys), today)
    if dry_run:
        print(f"Would tell the app about {len(updates)} updates ({len(body)} sync rows)")
        return
    req = urllib.request.Request(APPS_SCRIPT_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "text/plain"}, method="POST")
    print("Apps Script:", urllib.request.urlopen(req).read()[:200])


def main():
    dry_run = "--dry-run" in sys.argv
    fixes = json.load(open("analysis_fixes.json", encoding="utf-8"))
    service = get_sheets_service()
    rows = read_sheet(service, "Sheet2!A:E")
    data, updates, skipped = [], [], []
    for f in fixes:
        r = f["row"]
        row = (rows[r - 1] if r - 1 < len(rows) else []) + [""] * 5
        if not row[0].lower().startswith(f["spanish"].lower()):
            # the row moved: find it by its label
            hits = [i + 1 for i, x in enumerate(rows) if x and x[0].lower().startswith(f["id"].split(": ")[0].lower() + ":")]
            if len(hits) != 1:
                skipped.append(f"{f['spanish']}: row not found")
                continue
            r = hits[0]
            row = rows[r - 1] + [""] * 5
        changed = False
        for field, col, idx in (("analysis", "B", 1), ("other", "E", 4)):
            if f.get(field) is None:
                continue
            if sha(row[idx]) != f[f"before_{field}"]:
                skipped.append(f"{f['spanish']}: {field} changed since the fix was written")
                continue
            data.append({"range": f"Sheet2!{col}{r}", "values": [[f[field]]]})
            changed = True
        if changed and f.get("summary"):
            updates.append((f["id"], f["summary"]))
        print(f"{'FIX ' if changed else 'skip'} row {r}: {f['spanish']}")
    print(f"\n{len(data)} cells to write, {len(updates)} app notes; skipped: {skipped or 'none'}")
    if data and not dry_run:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": data}))
        print("Sheet2 updated")
    tell_app(updates, dry_run)


if __name__ == "__main__":
    main()
