"""Copy subtexts fixed in the app (display edits) back into the sheet, so the sheet shows
what the app shows while the learner reviews new cards in Sheet2.

For each card id given, Sheet1's Sense column (F) gets the display edit's sense, and the
matching Sheet2 row's first line ("spanish: english (sense)") is rebuilt. Spanish and
English stay as they are in the sheet (they are the card's identity; the app keeps
showing their edited form).

    python sync_sheet_senses.py "poco a poco: little by little;agente: agent"
"""

import sys

from analyze_vocab import SPREADSHEET_ID, execute_with_retry, get_sheets_service, read_sheet
from card_tools import card_id, fetch_store, record_parts


def main(ids):
    service = get_sheets_service()
    edits = {e["id"]: e for e in record_parts(fetch_store(), "__display__")[1]}
    s1 = read_sheet(service, "Sheet1!A:G")
    s2 = read_sheet(service, "Sheet2!A:A")
    updates = []
    for cid in ids:
        sense = (edits.get(cid) or {}).get("sense")
        if not sense:
            print(f"  {cid}: no subtext edit in the app; skipped")
            continue
        rows = [i for i, r in enumerate(s1) if i and len(r) > 2 and card_id(r[1], r[2]) == cid]
        if not rows:
            print(f"  {cid}: not in Sheet1; skipped")
            continue
        i = rows[0]
        r = s1[i] + [""] * (7 - len(s1[i]))
        updates.append({"range": f"Sheet1!F{i + 1}", "values": [[sense]]})
        head = f"{r[1]}: {r[2]}"
        for j, a in enumerate(s2):
            first = (a[0] if a else "").split("\n", 1)
            if j and (first[0] == head or first[0].startswith(head + " (")):
                line1 = f"{head} ({sense})" + (f" [{r[6]}]" if r[6] else "")
                updates.append({"range": f"Sheet2!A{j + 1}", "values": [[line1 + ("\n" + first[1] if len(first) > 1 else "")]]})
                break
        print(f"  {cid}: {r[5]!r} -> {sense!r}")
    if updates:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": updates}))
    print(f"Done: {len(updates)} cells updated")


if __name__ == "__main__":
    main([x.strip().lower() for x in " ".join(sys.argv[1:]).split(";") if x.strip()])
