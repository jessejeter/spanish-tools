#!/usr/bin/env python3
"""
Rewrite flagged cards' AI sections with Gemini Pro, a few hundred a night.

pro_rewrite_queue.json lists cards whose AI analysis (Sheet2 col B) and/or other
translations (col E) were found wrong in the Dec 2026 audit (analysis_audit_full.md):
[{id, spanish, row, parts: ["analysis"|"other"], summary}]. Each night, after the
nightly jobs, this rewrites as many as today's Gemini budget allows, from the card as
the app shows it, and tells the app (blue outline + an "Analysis updated" note).
Done cards leave the queue; an empty queue does nothing.

  python pro_rewrite.py [--dry-run] [--limit N]
"""
import json
import os
import sys
import time
from pathlib import Path

from analyze_vocab import (
    RATE_LIMIT_DELAY, SPREADSHEET_ID, BudgetExceeded, budget_override, call_gemini, clean_analysis,
    execute_with_retry, get_sheets_service, make_analysis_prompt, make_other_translations_prompt,
    read_sheet, spent_today, start_budget,
)
import analyze_vocab
from apply_analysis_fixes import tell_app
from le_check import card_id, read_display_record
from refresh_examples import DONE_FILE, last_real_edit

QUEUE_FILE = Path(__file__).parent / "pro_rewrite_queue.json"
MAX_PER_RUN = int(budget_override().get("pro_max_cards") or 200)


def main():
    dry_run = "--dry-run" in sys.argv
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else MAX_PER_RUN
    queue = json.loads(QUEUE_FILE.read_text(encoding="utf-8")) if QUEUE_FILE.exists() else []
    if not queue:
        print("Pro rewrite queue is empty")
        return
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Error: GEMINI_API_KEY environment variable not set")
    done = json.loads(DONE_FILE.read_text(encoding="utf-8")) if DONE_FILE.exists() else {}
    service = get_sheets_service()
    start_budget(service, "Pro rewrite of flagged cards" + (" (dry run)" if dry_run else ""))
    sheet1 = read_sheet(service, "Sheet1!A:G")
    sheet2 = read_sheet(service, "Sheet2!A:E")
    _, record = read_display_record(service)
    edits = {}
    for e in record["reviews"]:
        if e.get("id") and (e.get("t") or 0) >= (edits.get(e["id"], {}).get("t") or 0):
            edits[e["id"]] = e
    rows = {}
    for i in range(1, len(sheet1)):
        r = sheet1[i] + [""] * 7
        if r[1].strip():
            rows[card_id(r[1].strip(), r[2].strip())] = (i, r)

    # Use only what's left of today's budget after the other nightly jobs, so the queue
    # never blocks them or asks for approval: it simply carries on tomorrow
    left = analyze_vocab.DAILY_BUDGET_USD - spent_today()
    # Pro thinks more than the generic estimate assumes (~1,850 output tokens a call, Dec 2026)
    per_card = analyze_vocab.estimate_calls(1) * 1.25
    batch, cost = [], 0.0
    for c in queue[:limit]:
        need = per_card * len(c["parts"])
        if cost + need > left:
            break
        batch.append(c)
        cost += need
    print(f"{len(queue)} cards queued; ${left:.2f} of today's budget left, enough for {len(batch)}")
    if not batch:
        return

    data, told, finished = [], [], set()
    for n, c in enumerate(batch, 1):
        hit = rows.get(c["id"])
        if not hit:
            print(f"  [{n}] {c['id']}: card not found in Sheet1; dropping it")
            finished.add(c["id"])
            continue
        i, r = hit
        s2 = (sheet2[i] if i < len(sheet2) else []) + [""] * 5
        if not s2[0].lower().startswith(r[1].strip().lower()):
            print(f"  [{n}] {c['id']}: Sheet2 row {i + 1} is {s2[0][:40]!r}; skipping tonight")
            continue
        e = edits.get(c["id"], {})
        sp, en = e.get("spanish") or r[1].strip(), e.get("english") or r[2].strip()
        sense = e.get("sense") if e.get("sense") is not None else r[5].strip()
        try:
            for part in c["parts"]:
                if part == "analysis":
                    text = clean_analysis(call_gemini(make_analysis_prompt(sp, en, sense), api_key))
                    if "Definition:" not in text or "Sample sentence:" not in text:
                        raise ValueError(f"analysis without its usual sections: {text[:80]!r}")
                    data.append({"range": f"Sheet2!B{i + 1}", "values": [[text]]})
                else:
                    text = call_gemini(make_other_translations_prompt(sp, en, sense, r[6].strip()), api_key).strip()
                    data.append({"range": f"Sheet2!E{i + 1}", "values": [[text]]})
                time.sleep(RATE_LIMIT_DELAY)
        except BudgetExceeded as ex:
            print(f"  Stopping: {ex}")
            break
        except Exception as ex:  # stays queued for tomorrow
            print(f"  [{n}] {c['id']}: failed ({ex})")
            continue
        print(f"  [{n}/{len(batch)}] {sp}: {', '.join(c['parts'])}")
        told.append((c["id"], c["summary"]))
        finished.add(c["id"])
        if e and "analysis" in c["parts"]:  # its analysis now matches the card as shown
            done[c["id"]] = last_real_edit(e) or e.get("t")

    if dry_run:
        print(f"Dry run: would write {len(data)} cells for {len(told)} cards")
        return
    if data:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": data}))
    tell_app(told, False)
    QUEUE_FILE.write_text(json.dumps([c for c in queue if c["id"] not in finished], ensure_ascii=False,
                                     indent=1) + "\n", encoding="utf-8")
    DONE_FILE.write_text(json.dumps(done, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Done: {len(told)} cards rewritten; {len(queue) - len(finished)} left in the queue")


if __name__ == "__main__":
    main()
