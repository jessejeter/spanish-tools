#!/usr/bin/env python3
"""
Rewrite the AI analysis of edited cards

A card's AI analysis (Sheet2 col B) is written once, for the card as it was
added. When the card's text is later edited (the app's ✎ button, the nightly le
check, Claude), the analysis can stop matching what the card teaches: e.g.
recordar(le) algo (a alguien) with a grammar note and sample sentence that
never mention le.

For each card whose display edit is newer than the one its analysis was last
written for, the whole analysis is rewritten from the card as shown (edited
Spanish, English and note), with the same prompt as every other analysis.

examples_done.json records, per card id, the edit time last handled.

Preview without writing:  python refresh_examples.py --preview "recordar;quitar"
"""

import json
import os
import re
import sys
import time
from pathlib import Path

from analyze_vocab import (
    BudgetExceeded,
    budget_override,
    RATE_LIMIT_DELAY,
    SPREADSHEET_ID,
    call_gemini,
    clean_analysis,
    make_analysis_prompt,
    execute_with_retry,
    get_sheets_service,
    preflight,
    read_sheet,
    start_budget,
)
from le_check import card_id, read_display_record

DONE_FILE = Path(__file__).parent / "examples_done.json"
# A big backlog (e.g. after a batch of edits) spreads over several nights, unless
# budget_overrides.json raises it for one night
MAX_PER_RUN = int(budget_override().get("max_cards") or 60)
# The sentence follows its label on the same line or on the next one
SAMPLE_RE = re.compile(r"^(Sample sentence:[ \t]*(?:\n[ \t]*)?)(\S.*)$", re.MULTILINE)


def new_analysis(shown, api_key):
    """The full analysis for the card as shown."""
    text = clean_analysis(call_gemini(make_analysis_prompt(shown["spanish"], shown["english"], shown["sense"]), api_key))
    if "Definition:" not in text or "Sample sentence:" not in text:
        raise ValueError(f"analysis without its usual sections: {text[:120]!r}")
    return text


def last_real_edit(e):
    """Time of the card's last edit that changed it; format-only ("fmt") edits don't count.
    None when every edit was format-only, so the card's analysis is left alone."""
    times = [h[0] for h in e.get("h") or [] if isinstance(h, list) and h and (h[1:2] or ["app"])[0] != "fmt"]
    return max(times) if times else (None if e.get("h") else e.get("t"))


def main(preview=None):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable not set")
        sys.exit(1)
    done = json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}

    service = get_sheets_service()
    start_budget(service, "refresh examples" + (" (preview)" if preview is not None else ""))
    sheet1 = read_sheet(service, "Sheet1!A:G")
    sheet2 = read_sheet(service, "Sheet2!A:B")
    _, record = read_display_record(service)
    edits = {}
    for e in record["reviews"]:
        if e.get("id") and (e.get("t") or 0) >= (edits.get(e["id"], {}).get("t") or 0):
            edits[e["id"]] = e

    todo = []
    for i in range(1, len(sheet1)):
        row = sheet1[i] + [""] * (7 - len(sheet1[i]))
        spanish, english, sense = row[1].strip(), row[2].strip(), row[5].strip()
        if not spanish:
            continue
        cid = card_id(spanish, english)
        e = edits.get(cid)
        if preview is not None:
            if spanish.lower() not in preview:
                continue
        # Any change to what the card shows counts, the subtext alone included
        elif not e or not (e.get("spanish") or e.get("english") or e.get("sense")) or done.get(cid) in (e.get("t"), last_real_edit(e)):
            continue
        e = e or {}
        # Sheet2 row i+1 pairs with Sheet1 row i+1; its col A label starts with the word
        s2 = sheet2[i] + ["", ""] if i < len(sheet2) else ["", ""]
        if not s2[0].lower().startswith(spanish.lower()) or not s2[1].strip():
            print(f"  skip {cid}: no matching analysis in Sheet2 row {i + 1}")
            continue
        shown = {"spanish": e.get("spanish") or spanish, "english": e.get("english") or english,
                 "sense": e.get("sense") or sense}
        m = SAMPLE_RE.search(s2[1])
        todo.append({"row": i + 1, "id": cid, "t": e.get("t"), "card": {"spanish": spanish, "english": english},
                     "shown": shown, "analysis": s2[1], "sentence": m.group(2).strip() if m else ""})

    print(f"{len(todo)} edited cards to check")
    if preview is None and len(todo) > MAX_PER_RUN:
        print(f"  doing {MAX_PER_RUN} tonight; the rest on the next nights")
        todo = todo[:MAX_PER_RUN]
    if not todo or not preflight(len(todo), f"Rewriting {len(todo)} analyses"):
        return

    updates, changed = [], 0
    for n, c in enumerate(todo, 1):
        try:
            text = new_analysis(c["shown"], api_key)
        except BudgetExceeded as ex:
            print(f"  Stopping: {ex}")
            break
        except Exception as ex:  # tried again next night
            print(f"  [{n}/{len(todo)}] {c['id']}: failed ({ex})")
            continue
        m = SAMPLE_RE.search(text)
        print(f"  [{n}/{len(todo)}] {c['shown']['spanish']}  (sample sentence was: {c['sentence']})")
        if preview is not None:
            print("\n".join("      " + line for line in text.splitlines()))
        else:
            print(f"      now: {m.group(2).strip() if m else ''}")
        changed += 1
        updates.append({"range": f"Sheet2!B{c['row']}", "values": [[text]]})
        if c["t"]:
            done[c["id"]] = c["t"]
        time.sleep(RATE_LIMIT_DELAY)

    if preview is not None:
        print(f"Preview only: nothing written ({changed} analyses)")
        return
    if updates:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": updates}))
    DONE_FILE.write_text(json.dumps(done, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Done: {changed} analyses rewritten")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--preview":
        main(preview={w.strip().lower() for w in sys.argv[2].split(";") if w.strip()})
    else:
        main()
