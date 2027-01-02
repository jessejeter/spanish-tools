#!/usr/bin/env python3
"""
Write the subtext (the small English note under the English, "sense") for new cards.

SpanishDict's sense label is often too vague to tell a card from a similar one. For each
card added since the last run, Gemini writes a short subtext from:
  - the card itself,
  - the first entry of its Other Translations (where the learner used to copy phrases from),
  - the learner's other cards with the same or an overlapping meaning ("siblings").
The new card gets its subtext straight away (a display edit). If a sibling's subtext no
longer tells the two apart, a change to it is *suggested* in the app (the "__suggest__"
rows: purple banner, accept / edit / dismiss), never applied.

subtext_done.json lists the card ids already handled. The first run only records the
existing cards; older cards were reviewed by hand (Dec 2026).

  python subtext_writer.py [--dry-run]
  python subtext_writer.py --preview "trozo: piece;recaudar: to collect"   (dry run on given cards)
"""
import json
import os
import re
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

from noun_article import with_article, with_the
from analyze_vocab import (
    RATE_LIMIT_DELAY, BudgetExceeded, call_gemini, get_sheets_service, read_sheet, start_budget,
)
from apply_analysis_fixes import APPS_SCRIPT_URL, record_parts, split_parts
from le_check import SRS_SHEET, card_id, read_display_record, write_display_record

DONE_FILE = Path(__file__).parent / "subtext_done.json"
MAX_PER_RUN = 40


def head(en):
    en = re.sub(r"\(.*?\)|\[.*?\]", "", en.lower()).strip()
    return re.sub(r"^(to |a |an |the )", "", en).strip(" .!?¡¿")


def base(sp):
    sp = re.sub(r"\(.*?\)|·.*|[¡!¿?]", "", sp.lower())
    return re.sub(r"\s+", " ", sp).strip()


def other_words(text):
    return [base(m.group(1)) for m in re.finditer(r"★+☆*\s+([^:\n]+):", text or "")]


SPANISH_RE = re.compile(r"[áéíóúñ¿¡]|\b(con|de|del|el|la|los|las|que|algo|alguien|muy|para|por|una?|se)\b", re.I)


def english_only(text):
    """The subtext shows on the English side: one with Spanish in it is dropped."""
    if text and SPANISH_RE.search(text):
        print(f"      dropped (has Spanish): {text!r}")
        return ""
    return text


def make_prompt(card, first_other, sibs):
    sib_lines = "\n".join(f'- id {s["id"]!r}: {s["spanish"]} = {s["english"]} | subtext: {s["sense"] or "(none)"}'
                          for s in sibs) or "(none)"
    return f"""You write the subtext of a Spanish flashcard: a short English note shown under the
English prompt, so the learner knows which Spanish word is wanted.

New card: {card["spanish"]} = {card["english"]}
Dictionary's label (often too vague): {card["sense"] or "(none)"}
How a dictionary guide describes it: {first_other or "(none)"}

The learner's other cards with a similar meaning:
{sib_lines}

Write the new card's subtext in the learner's style:
- English only, lowercase, short (ideally under 10 words). No full sentences. Not a
  single Spanish word, not even in an example or a "(con alguien)": the subtext is on
  the English side of the card. Write "(to someone)", "as in thanks in advance", etc.
- Say what sets this word apart: its sense, what it applies to, or how it differs from the
  cards above. A short phrase from the guide's description often works well.
- Add a region or register tag in parentheses only when it matters, e.g. "(Spain)",
  "(Latin America)", "(Southern Cone)", "(formal)", "(informal)", "(vulgar)". Don't
  single out Mexico unless the word really is mainly Mexican.
- General vs specialized: when one of the similar words is the broad, catch-all one you
  can use almost anywhere, its subtext starts with "(general)"; a word with a narrower
  specialty starts with "esp." and says where it's the natural pick, e.g. acabarse
  "(general) run out, come to an end" vs agotarse "esp. stock, supplies: sell out, be
  depleted"; roto "(general)" vs quebrado "esp. bones, (Latin America)". At most one
  "(general)" per group. Never write "(default)". If a word is strictly limited to one
  use (not just especially), say so plainly instead of "esp.", e.g. dar de baja
  "only subscriptions, services, memberships".
- No literal meanings, etymology or explanations: only what helps pick the right word.
- One meaning only: it clarifies the card's meaning, never adds another. No "(also) ...",
  no second sense after ";" or "or".
- Narrower than the English? If this Spanish word is not the general, everyday translation
  of the English (it's narrower, regional, formal, informal or vulgar), the subtext must say
  so, or the learner will reach for it whenever they mean the English word: e.g. reclamo
  "a formal claim, to a company or an authority" (the general word for complaint is queja);
  carretera "between towns: a highway" (road in general is calle / camino).
- Empty string if the English is already unambiguous and there are no similar cards.
Examples of subtexts the learner liked: "cut into chunks, or an excerpt" vs "broken,
torn, or just a bit of"; "about how hard it hits: evidence, arguments, blows" vs "about
how absolute it is: refusals, denials"; "(formal) lack, deficiency, or shortage";
"(Southern Cone)"; "bathroom" vs "kitchen".

Then, for each similar card whose subtext would no longer tell it apart from the new card,
suggest a new subtext for it in the same style. Only when it's really needed.

Finally, if the new card's word is narrower than its English and the general everyday word
isn't among the similar cards above, name it as a card the learner could add, in the same
style (Spanish with its article for nouns, English, English-only subtext starting
"(general)"); otherwise null.

Return JSON: {{"subtext": "...", "sibling_changes": [{{"id": "...", "subtext": "...", "reason": "one short sentence"}}],
  "general_word": {{"spanish": "...", "english": "...", "subtext": "...", "why": "one short sentence"}} or null}}"""


def propose_general_words(general_words, cards):
    """A new card whose word is narrower than its English (reclamo for "complaint"): propose
    the general word as a card, as an item on the learner's to-do list (home page), unless
    the deck or the list already has it."""
    have = {base(c["spanish"]) for c in cards}
    try:
        remote = json.load(urllib.request.urlopen(APPS_SCRIPT_URL))
        items = (remote.get("__todo__") or {}).get("reviews") or []
        listed = " ".join((x.get("title") or x.get("text") or "").lower() for x in items)
        t = int(time.time() * 1000)
        added = 0
        for i, (card, gw) in enumerate(general_words):
            sp = gw["spanish"].strip()
            if base(sp) in have or sp.lower() in listed:
                continue
            note = f'{sp} = {gw["english"].strip()}. Note under the English: {(gw.get("subtext") or "").strip()}'
            items.append({"id": f"td{t + i:x}", "t": t + i, "done": False,
                          "title": f"Add the general word: {sp} = {gw['english'].strip()}",
                          "detail": f"Your new card {card['spanish']} = {card['english']} is a narrower word. "
                                    f"{(gw.get('why') or '').strip()}\n\nSuggested card (Inbox form): {note}"})
            added += 1
        if added:
            body = [{"word": "__todo__", "reviews": items, "lastReview": date.today().isoformat(), "retired": False}]
            req = urllib.request.Request(APPS_SCRIPT_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={"Content-Type": "text/plain"}, method="POST")
            urllib.request.urlopen(req).read()
        print(f"General words proposed on the to-do list: {added}")
    except Exception as e:  # never blocks the rest of the run
        print(f"  Couldn't add general-word proposals ({e})")


def main():
    dry_run = "--dry-run" in sys.argv or "--preview" in sys.argv
    preview = {x.strip().lower() for x in sys.argv[sys.argv.index("--preview") + 1].split(";")} if "--preview" in sys.argv else None
    service = get_sheets_service()
    sheet1 = read_sheet(service, "Sheet1!A:G")
    sheet2 = read_sheet(service, "Sheet2!A:E")
    sheet_rows, record = read_display_record(service)
    edits = {}
    for e in record["reviews"]:
        if e.get("id") and (e.get("t") or 0) >= (edits.get(e["id"], {}).get("t") or 0):
            edits[e["id"]] = e

    cards = []
    for i in range(1, len(sheet1)):
        r = sheet1[i] + [""] * 7
        if not r[1].strip():
            continue
        cid = card_id(r[1].strip(), r[2].strip())
        e = edits.get(cid, {})
        s2 = (sheet2[i] if i < len(sheet2) else []) + [""] * 5
        other = s2[4] if s2[0].lower().startswith(r[1].strip().lower()) else ""
        cards.append({"id": cid, "spanish": e.get("spanish") or r[1].strip(), "english": e.get("english") or r[2].strip(),
                      "sense": e.get("sense") or r[5].strip(), "other": other, "edited": bool(e.get("sense")),
                      "pos": r[3].strip(),
                      # Inbox cards have no SpanishDict popularity (col E): their sense is the learner's own
                      "own_sense": not r[4].strip() and bool(r[5].strip())})

    # Retired cards aren't similar cards: the learner no longer studies them. A card's
    # review record is keyed by its Spanish when it owns that key (srs_keys.json), else by id
    owners_file = Path(__file__).parent / "srs_keys.json"
    owners = json.loads(owners_file.read_text(encoding="utf-8")) if owners_file.exists() else {}
    retired_keys = set()
    for row in read_sheet(service, f"{SRS_SHEET}!A:B"):
        if len(row) > 1 and row[0] and not row[0].startswith("__"):
            try:
                if json.loads(row[1]).get("retired"):
                    retired_keys.add(row[0])
            except (ValueError, AttributeError):
                pass
    for i in range(1, len(sheet1)):
        r = sheet1[i] + [""] * 7
        if r[1].strip():
            cid = card_id(r[1].strip(), r[2].strip())
            key = r[1].strip() if owners.get(r[1].strip()) == cid else cid
            if key in retired_keys:
                for c in cards:
                    if c["id"] == cid:
                        c["retired"] = True
    live = [c for c in cards if not c.get("retired")]

    if not DONE_FILE.exists():
        DONE_FILE.write_text(json.dumps(sorted(c["id"] for c in cards), ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
        print(f"First run: recorded {len(cards)} existing cards; new cards get subtext from now on")
        return
    done = set(json.loads(DONE_FILE.read_text(encoding="utf-8")))
    todo = [c for c in cards if (c["id"] in preview if preview else c["id"] not in done)][:MAX_PER_RUN]
    print(f"{len(todo)} new cards")
    if not todo:
        return
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Error: GEMINI_API_KEY environment variable not set")
    start_budget(service, "subtext writer" + (" (dry run)" if dry_run else ""))

    by_head, by_base = defaultdict(list), defaultdict(list)
    for c in live:
        by_head[head(c["english"])].append(c)
        by_base[base(c["spanish"])].append(c)
    ids = {c["id"]: c for c in cards}

    now = int(time.time() * 1000)
    new_subtexts, suggestions, general_words = {}, [], []
    # Every noun shows its article in both languages (el umbral / the threshold)
    new_articles = {}
    for c in todo:
        sp, en = with_article(c["spanish"], c["pos"]), with_the(c["english"], c["pos"])
        if (sp, en) != (c["spanish"], c["english"]):
            new_articles[c["id"]] = (sp, en)
            print(f"  article: {sp} = {en}")
    for n, c in enumerate(todo):
        sibs = {s["id"]: s for s in by_head.get(head(c["english"]), []) if s["id"] != c["id"]}
        for w in other_words(c["other"])[1:]:
            for s in by_base.get(w, []):
                if s["id"] != c["id"] and s["id"] not in sibs:
                    sibs[s["id"]] = s
        # Other cards whose own guide lists this word
        for s in live:
            if s["id"] != c["id"] and s["id"] not in sibs and base(c["spanish"]) in other_words(s["other"])[1:]:
                sibs[s["id"]] = s
        sibs = list(sibs.values())[:8]
        first = (c["other"].split("\n")[0] if c["other"] else "").lstrip("- ")
        try:
            out = json.loads(call_gemini(make_prompt(c, first, sibs), api_key, json_output=True))
        except BudgetExceeded as ex:
            print(f"  Stopping: {ex}")
            break
        except Exception as ex:  # tried again next night
            print(f"  {c['id']}: failed ({ex})")
            continue
        sub = english_only((out.get("subtext") or "").strip())
        if c["own_sense"]:
            sub = ""  # written by the learner in their Inbox note: keep it (siblings still get suggestions)
        print(f"  {c['spanish']} = {c['english']}: {c['sense']!r} -> {sub!r}  ({len(sibs)} similar)")
        if sub and sub.lower() != (c["sense"] or "").lower():
            new_subtexts[c["id"]] = sub
        for ch in out.get("sibling_changes") or []:
            sid, st = ch.get("id"), english_only((ch.get("subtext") or "").strip())
            if sid in ids and st and st.lower() != (ids[sid]["sense"] or "").lower():
                print(f"      suggest {ids[sid]['spanish']}: {ids[sid]['sense']!r} -> {st!r}")
                suggestions.append({"id": sid, "t": now + n, "sense": st, "counts": True, "siblings": [c["id"]],
                                    "reason": (ch.get("reason") or f"New similar card: {c['spanish']}.").strip()})
        gw = out.get("general_word")
        if isinstance(gw, dict) and gw.get("spanish") and gw.get("english"):
            general_words.append((c, gw))
            print(f"      general word to add: {gw['spanish']} = {gw['english']}")
        done.add(c["id"])
        time.sleep(RATE_LIMIT_DELAY)

    if dry_run:
        print(f"Dry run: {len(new_subtexts)} subtexts, {len(suggestions)} suggestions, "
              f"{len(general_words)} general words; nothing written")
        return
    if general_words:
        propose_general_words(general_words, cards)
    if new_articles:
        for cid, (sp, en) in new_articles.items():
            e = edits.get(cid)
            if e:
                e.update(spanish=sp, english=en, t=now, h=(e.get("h") or []) + [[now, "fmt"]])
            else:
                e = {"id": cid, "spanish": sp, "english": en, "sense": "", "t": now, "h": [[now, "fmt"]]}
                record["reviews"].append(e)
                edits[cid] = e
        if not new_subtexts:
            write_display_record(service, sheet_rows, record)
    if new_subtexts:
        for cid, sub in new_subtexts.items():
            e = edits.get(cid)
            if e:
                e.update(sense=sub, t=now, h=(e.get("h") or []) + [[now, "auto"]])
            else:
                record["reviews"].append({"id": cid, "spanish": "", "english": "", "sense": sub, "t": now, "h": [[now, "auto"]]})
        write_display_record(service, sheet_rows, record)
        # The analysis was written for this same card: a new subtext needs no rewrite
        from refresh_examples import DONE_FILE as EXAMPLES_DONE
        ex = json.loads(EXAMPLES_DONE.read_text(encoding="utf-8")) if EXAMPLES_DONE.exists() else {}
        ex.update({cid: now for cid in new_subtexts})
        EXAMPLES_DONE.write_text(json.dumps(ex, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if suggestions:
        remote = json.load(urllib.request.urlopen(APPS_SCRIPT_URL))
        keys, entries = record_parts(remote, "__suggest__")
        # Skip a card that already has a suggestion waiting, or one decided in the last week
        # (e.g. written by hand the same day): two in a row for one card only confuse
        week = 7 * 86400000
        busy = {e.get("id") for e in entries if not e.get("decided") or now - (e.get("dt") or 0) < week}
        skipped = [s["id"] for s in suggestions if s["id"] in busy]
        suggestions = [s for s in suggestions if s["id"] not in busy]
        if skipped:
            print(f"  Skipped (already has a recent suggestion): {', '.join(skipped)}")
        body = split_parts("__suggest__", entries + suggestions, len(keys), date.today().isoformat())
        req = urllib.request.Request(APPS_SCRIPT_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={"Content-Type": "text/plain"}, method="POST")
        print("Apps Script:", urllib.request.urlopen(req).read()[:100])
    DONE_FILE.write_text(json.dumps(sorted(done), ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print(f"Done: {len(new_subtexts)} subtexts written, {len(suggestions)} sibling changes suggested")


if __name__ == "__main__":
    main()
