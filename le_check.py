#!/usr/bin/env python3
"""
Nightly "le" check

For each new verb or phrase in Sheet1, asks Gemini whether it is better
learned with "le" attached and, if so, adds a display edit (the same kind
the app's ✎ button makes) so the card shows the le form.

- Only cards not yet in le_checked.json are checked. Cards that were already
  reviewed by hand were seeded into that file as "seeded".
- A card that already has a display edit is never changed.
- Edits can be undone in the app with Reset.

Cards that need no le get a second check, for their "full shape": a required
preposition, "(a alguien)" when the object is a person, or "(algo)" where the
English hides the object (shape_card below).

le_checked.json records every checked card and what was done to it.

Preview without writing anything:  python le_check.py --preview "anular;castigar"
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from analyze_vocab import (
    CARD_STYLE,
    BudgetExceeded,
    preflight,
    start_budget,
    EASTERN,
    RATE_LIMIT_DELAY,
    SPREADSHEET_ID,
    call_gemini,
    execute_with_retry,
    get_sheets_service,
    read_sheet,
)

CHECKED_FILE = Path(__file__).parent / "le_checked.json"
DISPLAY_SYNC_KEY = "__display__"
SRS_SHEET = "SRS"
KINDS = {"gustar", "set_phrase", "optional", "feelings", "none"}
GUSTAR_FLAG = " · like gustar"


def card_id(spanish, english):
    """Same id as index.html's cardId()."""
    return f"{spanish.strip()}: {english.strip()}".lower()


def is_candidate(pos):
    """Only verbs and phrases can take le; skip nouns, adjectives, etc."""
    pos = (pos or "").lower()
    return "verb" in pos or pos.startswith("phrase") or pos.startswith("conjunction")


def make_le_prompt(spanish, english, pos, sense):
    return f"""You are helping an English-speaking learner of (mostly Mexican) Spanish label flashcards.

Card:
- Spanish: {spanish}
- English: {english}
- Part of speech: {pos or "unknown"}
- Note: {sense or "none"}

Judge ONLY the meaning given by the English together with the note: the note
narrows the meaning, so read it carefully. If the word takes "le" in some
other meaning but not this one, answer "none". Examples:
- fastidiar "to spoil" is none, even though fastidiar "to annoy" is gustar-type.
- urgir "to urge" (note: to push for) is none: it means pushing someone to
  act, not "le urge" (it's urgent for someone).
- dar igual with the note "not mentioning a specific person" is none.
- hacer caso de "to pay attention to" (heeding something, like advice) is
  none: hacerle caso a alguien is a different expression.
Never turn the card into a different expression or a different meaning: if
the le version means something else or is built differently, answer none.
- No le when the object follows a preposition other than "a" (sobre, en, con,
  de): arrojar luz sobre algo is none, never "arrojarle luz".
- Keep everything already in the card's Spanish (brackets, parentheses,
  prepositions) and only add the le form to it:
    costar [a alguien] [infinitivo / sustantivo] -> "(a alguien) costarle [infinitivo / sustantivo]"
- Don't add "(someone)" to English whose subject is already the person:
  "to find difficult" stays as it is (leave english empty).

Classify into exactly one kind:
- "gustar": the thing is the subject and the person is an indirect object (le
  is required). Examples: tocar "to be someone's turn", hacer falta, costar
  "to be hard", antojarse, sobrar, servir "to be useful", quedar "to be left".
  Not gustar-type: verbs where something gives or brings a thing to a person
  (deparar "to bring": el futuro nos depara algo) are "optional".
- "set_phrase": a fixed expression normally said with le, where you do the
  action and le points to a person or thing. Examples: poner fin a, dar la
  vuelta, echar una mano, restar importancia, guiñar el ojo.
- "optional": the verb takes something and a person it goes to or is taken
  from; le is common but not required. Examples: quitar, agradecer, recordar
  "to remind", contagiar, deparar "to bring".
- "feelings": a verb causing a feeling (asustar, agobiar, deprimir), where
  both le and lo/la are correct.
- "none": anything else. Most verbs are none. When unsure, answer none.

Then give the card text in these exact formats:
- gustar: "(a alguien) " first (the person comes first, as in "a Juan le cuesta"),
  then the infinitive with le attached (accent added if needed); English adds
  "(someone)" where it fits.
    tocar / to be someone's turn -> "(a alguien) tocarle" / "to be (someone's) turn"
    antojarse / to have a craving for -> "(a alguien) antojársele (algo)" / "to have a craving for (something)"
    costar / to be hard -> "(a alguien) costarle" / "to be hard (for someone)"
    caerse / to drop -> "(a alguien) caérsele (algo)" / "to drop (something) by accident"
    dar ganas de / to feel like -> "(a alguien) darle ganas de (+ infinitivo)" / "to make (someone) feel like (doing something)"
- set_phrase: le attached to the verb, with "(a alguien)" or "(a algo)".
    poner fin a / put an end to -> "ponerle fin (a algo)" / "to put an end to (something)"
    echar una mano / to lend a hand -> "echarle una mano (a alguien)" / "to lend (someone) a hand"
- optional: "(le)" after the verb, then "algo (a alguien)".
    quitar / to take away -> "quitar(le) algo (a alguien)" / "to take something away (from someone)"
    recordar / to remind -> "recordar(le) algo (a alguien)" / "to remind (someone) of something"
- gustar: when the English makes the person the subject ("to need", "to have left",
  "to find funny"), show the thing too: "(algo)" in the Spanish (it is the Spanish
  subject: me hace falta dinero) and "(something)" in the English. When the English
  already makes the thing the subject ("to scare (someone)", "to be hard (for
  someone)"), add nothing. When the thing is an activity, use "(+ infinitivo)".
    hacer falta / to need -> "(a alguien) hacerle falta (algo)" / "to need (something)"
    hacer gracia / to find funny -> "(a alguien) hacerle gracia (algo)" / "to find (something) funny"
    dar flojera / to not feel like doing something -> "(a alguien) darle flojera (+ infinitivo)" / ""
    dar miedo / to scare -> "(a alguien) darle miedo" / "to scare (someone)"
- In every format, if the English ends in a preposition that needs an object ("for",
  "to", "with", "about", "in", "on"), add "(something)" or "(someone)" after it, and the
  matching "(algo)" or "(alguien)" in the Spanish.
- English is one meaning only: never two glosses joined by ";" (not "to find difficult;
  to struggle with"). If the card's English has two, keep the first.
- feelings and none: leave spanish and english empty.

The le forms above follow the learner's card style:

{CARD_STYLE}

Reply with JSON only:
{{"kind": "...", "spanish": "...", "english": "..."}}"""


def check_card(spanish, english, pos, sense, api_key):
    """Return (kind, spanish_display, english_display) or raise."""
    raw = call_gemini(make_le_prompt(spanish, english, pos, sense), api_key, json_output=True)
    data = json.loads(raw)
    if isinstance(data, list):
        data = data[0]
    kind = str(data.get("kind", "")).strip()
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    sp = str(data.get("spanish", "")).strip()
    en = str(data.get("english", "")).strip()
    if kind in ("gustar", "set_phrase", "optional"):
        if "le" not in sp.lower() or not sp:
            raise ValueError(f"{kind} answer without a le form: {sp!r}")
        if kind == "gustar" and not sp.endswith(GUSTAR_FLAG):
            sp += GUSTAR_FLAG
    else:
        sp, en = "", ""
    return kind, sp, en


def make_shape_prompt(spanish, english, pos, sense):
    return f"""You are helping an English-speaking learner of (mostly Mexican) Spanish label flashcards.
The goal: each verb card shows the verb's full shape, so the learner also learns which
preposition it needs and whether its object is a person.

Card:
- Spanish: {spanish}
- English: {english}
- Part of speech: {pos or "unknown"}
- Note: {sense or "none"}

Judge only the meaning given by the English together with the note.

Change the card only in these cases:
1. A preposition the verb needs for its object in this meaning is missing. Add it with its
   object in parentheses, and add the matching English. Put the whole preposition phrase in
   parentheses when the verb also works without it.
     aferrarse / to cling to -> "aferrarse a (algo)" / "to cling to (something)"
     enterarse / to find out -> "enterarse (de algo)" / "to find out (about something)"
     coquetear / to flirt -> "coquetear (con alguien)" / "to flirt (with someone)"
     atreverse / to dare -> "atreverse a (+ infinitivo)" / "to dare (to do something)"
     tardar / to take (time) -> "tardar (tiempo) en (+ infinitivo)" / "to take (time) to (do something)"
2. The object is normally a person, as a direct object (it becomes lo/la, never le). Add
   "(a alguien)", and "(someone)" in the English.
     castigar / to punish -> "castigar (a alguien)" / "to punish (someone)"
     atropellar / to run over -> "atropellar (a alguien)" / "to run (someone) over"
     obligar / to force -> "obligar (a alguien) a (+ infinitivo)" / "to force (someone) to (do something)"
     privar de / to deprive of -> "privar (a alguien) de (algo)" / "to deprive (someone) of (something)"
3. The card ends in a bare preposition (or "a" + infinitive): add what follows it, in both
   languages.
     salir impune de / to get away with -> "salir impune de (algo)" / "to get away with (something)"
     lidiar con / to deal with -> "lidiar con (algo/alguien)" / "to deal with (something/someone)"
     estar a punto de / to be about to -> "estar a punto de (+ infinitivo)" / "to be about to (do something)"
4. The English needs a preposition that the Spanish doesn't: show the Spanish object right
   after the verb, so it's clear no preposition goes there.
     pisar / to step on -> "pisar (algo)" / "to step on (something)"
     padecer / to suffer from -> "padecer (algo)" / "to suffer from (something)"
     sobrevolar / to fly over -> "sobrevolar (algo)" / "to fly over (something)"
   Not for English phrasal verbs whose particle needs no object (to give in, to log in,
   to carry on).
5. The English verb also works with nothing acted on ("to melt", "to spill", "to wear out"),
   but in that sense Spanish needs -se (se derrite, se derramó). On the non -se card,
   show the object so it reads as acting on something.
     derretir / to melt -> "derretir (algo)" / "to melt (something)"
     desgastar / to wear out -> "desgastar (algo)" / "to wear (something) out"
     mojar / to get wet -> "mojar (algo)" / "to get (something) wet"
6. The object's position is hidden by the English or by the expression's word order: put
   it where it goes in the sentence.
     pasar por alto / to overlook -> "pasar (algo) por alto" / "to overlook (something)"
     echar a perder / to spoil -> "echar (algo) a perder" / "to spoil (something)"
     dar por sentado / to take for granted -> "dar (algo) por sentado" / "to take (something) for granted"
     dejar en paz / to leave alone -> "dejar (a alguien) en paz" / "to leave (someone) alone"
     tomar en cuenta / to keep in mind -> "tomar (algo) en cuenta" / "to take (something) into account"

7. The card ends in "que", "si" or a conjunction with nothing after it: show the clause and
   its mood, "(algo pasa)" indicative, "(algo pase)" subjunctive, "(algo pasara)" imperfect
   subjunctive, with "(something happens)" in the English.
     sin que / without -> "sin que (algo pase)" / "without (something happening)"
     desde que / ever since -> "desde que (algo pasó)" / "ever since (something happened)"

Do NOT change the card (answer change false) when:
- It already shows its preposition and what follows it (hablar de (algo)), or its object.
- The object is as often a thing as a person (echar de menos, perjudicar, espantar).
- The verb is used without an object (bostezar, sangrar, fallecer), or it is a plain
  transitive verb whose object is a thing and whose English can't be read another way
  (barrer, planchar, sembrar).
- It is a complete expression or saying (a fin de cuentas, ya voy, pase lo que pase).
- The only change would be a personal "a" or le. Never add "le" or "(le)".
- You would have to change the meaning, the words already on the card, or swap in a
  different expression. Keep every word of the card in the same order and only add.
- You are unsure. Most cards need no change.

English is one meaning only: never two glosses joined by ";".

Any change you make must also follow the learner's card style:

{CARD_STYLE}

Reply with JSON only:
{{"change": true or false, "spanish": "...", "english": "..."}}
(spanish and english empty when change is false)"""


def _words(text):
    return re.findall(r"[\wáéíóúüñ]+", text.lower())


def _keeps_order(old, new):
    """Every word of old appears in new, in the same order (new only adds words)."""
    it = iter(_words(new))
    return all(w in it for w in _words(old))


def shape_card(spanish, english, pos, sense, api_key):
    """Return (spanish_display, english_display), both "" when the card should stay as is."""
    raw = call_gemini(make_shape_prompt(spanish, english, pos, sense), api_key, json_output=True)
    data = json.loads(raw)
    if isinstance(data, list):
        data = data[0]
    if not data.get("change"):
        return "", ""
    sp = str(data.get("spanish", "")).strip()
    en = str(data.get("english", "")).strip() or english
    if not sp or sp == spanish:
        return "", ""
    if not _keeps_order(spanish, sp) or not _keeps_order(english, en):
        raise ValueError(f"shape answer changes the card's words: {sp!r} / {en!r}")
    if "le" in set(_words(sp)) - set(_words(spanish)) or "(le)" in sp:
        raise ValueError(f"shape answer adds le: {sp!r}")
    return sp, en


DISPLAY_PART_CHARS = 40000  # one sheet cell holds at most 50,000 characters


def is_display_key(key):
    return key == DISPLAY_SYNC_KEY or str(key).startswith(DISPLAY_SYNC_KEY + ":")


def read_display_record(service):
    """Return (sheet_rows, record) for the edit record. It may be split over several SRS
    rows ("__display__", "__display__:2", ...); record["reviews"] holds all of them."""
    rows = read_sheet(service, f"{SRS_SHEET}!A:B")
    sheet_rows, reviews = [], []
    for i, row in enumerate(rows):
        if row and is_display_key(row[0]):
            try:
                part = json.loads(row[1]) if len(row) > 1 and row[1] else {}
            except json.JSONDecodeError:
                raise SystemExit(f"The {row[0]} record is not valid JSON; not touching it")
            if isinstance(part, list):  # very old format: a bare reviews list
                part = {"reviews": part}
            sheet_rows.append((row[0], i + 1))
            reviews += part.get("reviews") or []
    # Part order: "__display__", then ":2", ":3", ...
    sheet_rows.sort(key=lambda kr: 1 if kr[0] == DISPLAY_SYNC_KEY else int(kr[0].rsplit(":", 1)[1] or 0))
    return [r for _, r in sheet_rows], {"reviews": reviews, "right": 0, "wrong": 0, "firstReview": ""}


def write_display_record(service, sheet_rows, record):
    """Write the record back, split into parts that each fit in a sheet cell."""
    parts, cur, size = [], [], 0
    for r in record["reviews"]:
        n = len(json.dumps(r, ensure_ascii=False, separators=(",", ":"))) + 1
        if cur and size + n > DISPLAY_PART_CHARS:
            parts.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    parts.append(cur)
    while len(parts) < len(sheet_rows):  # empty any parts no longer needed
        parts.append([])
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    for i, part in enumerate(parts):
        key = DISPLAY_SYNC_KEY if i == 0 else f"{DISPLAY_SYNC_KEY}:{i + 1}"
        value = json.dumps({"reviews": part, "right": 0, "wrong": 0, "firstReview": ""},
                           ensure_ascii=False, separators=(",", ":"))
        if i < len(sheet_rows):
            execute_with_retry(service.spreadsheets().values().update(
                spreadsheetId=SPREADSHEET_ID, range=f"{SRS_SHEET}!A{sheet_rows[i]}:C{sheet_rows[i]}",
                valueInputOption="RAW", body={"values": [[key, value, today]]}))
        else:
            execute_with_retry(service.spreadsheets().values().append(
                spreadsheetId=SPREADSHEET_ID, range=f"{SRS_SHEET}!A1", valueInputOption="RAW",
                insertDataOption="INSERT_ROWS", body={"values": [[key, value, today, False]]}))


def main(preview=None):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable not set")
        sys.exit(1)

    checked = json.loads(CHECKED_FILE.read_text(encoding="utf-8")) if CHECKED_FILE.exists() else {}

    service = get_sheets_service()
    start_budget(service, "le check")
    rows = read_sheet(service, "Sheet1!A:G")[1:]  # skip header

    todo = []
    for row in rows:
        row = row + [""] * (7 - len(row))
        _, spanish, english, pos, _, sense, trans_ctx = row[:7]
        if not spanish.strip() or not english.strip() or not is_candidate(pos):
            continue
        cid = card_id(spanish, english)
        if preview is not None:
            if spanish.strip().lower() not in preview or any(t["id"] == cid for t in todo):
                continue
        elif cid in checked or any(t["id"] == cid for t in todo):
            continue
        todo.append({"id": cid, "spanish": spanish.strip(), "english": english.strip(),
                     "pos": pos, "sense": sense, "trans_ctx": trans_ctx})

    print(f"{len(todo)} new verbs/phrases to check for le")
    if not todo:
        return
    if not preflight(2 * len(todo), f"The le check of {len(todo)} words"):
        return

    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    results = {}
    for i, card in enumerate(todo):
        try:
            kind, sp, en = check_card(card["spanish"], card["english"], card["pos"], card["sense"], api_key)
        except BudgetExceeded as e:  # the rest waits for tomorrow
            print(f"  Stopping: {e}")
            break
        except Exception as e:  # leave it unchecked so tomorrow's run tries again
            print(f"  [{i + 1}/{len(todo)}] {card['id']}: check failed ({e})")
            time.sleep(RATE_LIMIT_DELAY)
            continue
        if kind == "none":
            try:
                sp, en = shape_card(card["spanish"], card["english"], card["pos"], card["sense"], api_key)
                if sp:
                    kind = "shape"
            except BudgetExceeded as e:
                print(f"  Stopping: {e}")
                break
            except Exception as e:  # not recorded, so tomorrow's run checks this card again
                print(f"  [{i + 1}/{len(todo)}] {card['id']}: shape check failed ({e})")
                time.sleep(RATE_LIMIT_DELAY)
                continue
        results[card["id"]] = (card, kind, sp, en)
        print(f"  [{i + 1}/{len(todo)}] {card['id']}: {kind}" + (f" -> {sp} / {en}" if sp else ""))
        time.sleep(RATE_LIMIT_DELAY)

    if preview is not None:
        print("Preview only: nothing written")
        return

    # Read the display record as late as possible, then add only to cards with no edit
    sheet_row, record = read_display_record(service)
    edited = {r.get("id") for r in record["reviews"]}
    now_ms = int(time.time() * 1000)
    added = 0
    for cid, (card, kind, sp, en) in results.items():
        entry = {"kind": kind, "date": today}
        # Feelings verbs (asustar, agobiar) take le or lo/la; by choice they get no note
        if kind not in ("none", "feelings"):
            if cid in edited:
                entry["result"] = "skipped: card already had an edit"
            else:
                if en == card["english"]:
                    en = ""
                sense = ""
                record["reviews"].append({"id": cid, "spanish": sp, "english": en, "sense": sense,
                                          "t": now_ms, "h": [[now_ms, "auto"]]})
                added += 1
                entry.update({k: v for k, v in (("spanish", sp), ("english", en), ("sense", sense)) if v})
        checked[cid] = entry

    if added:
        write_display_record(service, sheet_row, record)
    CHECKED_FILE.write_text(json.dumps(checked, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Checked {len(results)} cards; added {added} le edits")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--preview":
        main(preview={w.strip().lower() for w in sys.argv[2].split(";") if w.strip()})
    else:
        main()
