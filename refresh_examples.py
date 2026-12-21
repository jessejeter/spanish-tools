#!/usr/bin/env python3
"""
Refresh the sample sentence of edited cards

A card's AI analysis (Sheet2 col B) is written once, for the card as it was
added. When the card's text is later edited (the app's ✎ button, or the nightly
le check), its "Sample sentence:" may no longer show the form the card teaches,
e.g. contagiar(le) algo (a alguien) with a sentence that has no le.

For each card whose display edit is newer than the one its sentence was last
checked against, Gemini sees the card as shown and the current sentence, and
either keeps the sentence or writes a new one. Only the sample sentence line is
replaced; the rest of the analysis is left as it is.

examples_done.json records, per card id, the edit time last handled.

Preview without writing:  python refresh_examples.py --preview "contagiar;quitar"
"""

import json
import os
import re
import sys
import time
from pathlib import Path

from analyze_vocab import (
    BudgetExceeded,
    RATE_LIMIT_DELAY,
    SPREADSHEET_ID,
    call_gemini,
    execute_with_retry,
    get_sheets_service,
    preflight,
    read_sheet,
    start_budget,
)
from le_check import card_id, read_display_record

DONE_FILE = Path(__file__).parent / "examples_done.json"
MAX_PER_RUN = 60  # a big backlog (e.g. after a batch of edits) spreads over several nights
# The sentence follows its label on the same line or on the next one
SAMPLE_RE = re.compile(r"^(Sample sentence:[ \t]*(?:\n[ \t]*)?)(\S.*)$", re.MULTILINE)


def make_example_prompt(card, shown, sentence):
    return f"""You are helping an English-speaking learner of (mostly Mexican) Spanish.
A flashcard was edited so it shows the full pattern of the expression. Its analysis has
one sample sentence, written for the card before the edit.

Card as the learner now sees it:
- Spanish: {shown['spanish']}
- English: {shown['english']}
- Note: {shown['sense'] or 'none'}
Original card: {card['spanish']} / {card['english']}

Current sample sentence: {sentence or '(none)'}

Does the sentence show the pattern the card now teaches? Check what the card shows:
- "le" attached (darle pena, echarle la culpa) or "(le)" (quitar(le) algo (a alguien)):
  the sentence should use le (or me/te/nos/les), and for "(a alguien)" usually also name
  the person with "a": "Mi hijo le contagió la gripa a su abuela."
- "· like gustar": the thing is the subject and the person the indirect object, often
  first: "A Dan le cuesta madrugar." "Me hacen falta dos sillas."
- "(a alguien)" without le: the person is a direct object, with personal "a":
  "Castigaron al niño por mentir."
- A required preposition (atreverse a, quedar con, tardar en): the sentence uses it.
- "(algo)", "(+ infinitivo)": include that part.

If the current sentence already shows the pattern naturally and keeps the card's meaning
(read the English and the note), keep it. A sentence with me, te, nos or les in place of
le already shows the pattern ("Me cuesta madrugar" is fine for "(a alguien) costarle").
Most sentences that already have the pronoun or the preposition should be kept. Otherwise write one new sentence that does:
natural, everyday Spanish as spoken in Mexico, the same meaning as the card, about 8 to
16 words, Spanish only, no translation, no quotation marks.

Reply with JSON only:
{{"keep": true or false, "sentence": "..."}}  (sentence empty when keep is true)"""


def new_sentence(card, shown, sentence, api_key):
    """Return a replacement sentence, or "" to keep the current one."""
    data = json.loads(call_gemini(make_example_prompt(card, shown, sentence), api_key, json_output=True))
    if isinstance(data, list):
        data = data[0]
    if data.get("keep") and sentence:
        return ""
    out = str(data.get("sentence", "")).strip().strip('"“”')
    if not out or "\n" in out or len(out) > 220:
        raise ValueError(f"unusable sentence: {out!r}")
    return out


def replace_sample(analysis, sentence):
    if SAMPLE_RE.search(analysis):
        return SAMPLE_RE.sub(lambda m: m.group(1) + sentence, analysis, count=1)
    return analysis.rstrip() + f"\n\nSample sentence: {sentence}"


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
        elif not e or not (e.get("spanish") or e.get("english")) or done.get(cid) == e.get("t"):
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
    if not todo or not preflight(len(todo), f"Checking {len(todo)} sample sentences"):
        return

    updates, kept, changed = [], 0, 0
    for n, c in enumerate(todo, 1):
        try:
            s = new_sentence(c["card"], c["shown"], c["sentence"], api_key)
        except BudgetExceeded as ex:
            print(f"  Stopping: {ex}")
            break
        except Exception as ex:  # tried again next night
            print(f"  [{n}/{len(todo)}] {c['id']}: failed ({ex})")
            continue
        print(f"  [{n}/{len(todo)}] {c['shown']['spanish']}\n      was: {c['sentence']}\n      now: {s or '(kept)'}")
        if s:
            changed += 1
            updates.append({"range": f"Sheet2!B{c['row']}", "values": [[replace_sample(c["analysis"], s)]]})
        else:
            kept += 1
        if c["t"]:
            done[c["id"]] = c["t"]
        time.sleep(RATE_LIMIT_DELAY)

    if preview is not None:
        print(f"Preview only: nothing written ({changed} new, {kept} kept)")
        return
    if updates:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": updates}))
    DONE_FILE.write_text(json.dumps(done, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Done: {changed} sentences replaced, {kept} kept")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--preview":
        main(preview={w.strip().lower() for w in sys.argv[2].split(";") if w.strip()})
    else:
        main()
