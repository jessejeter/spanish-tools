# Spanish flashcards: working notes for Claude

The learner (the repo owner) studies Spanish with a flashcard PWA served from GitHub Pages
(jessejeter.github.io/spanish-tools). Most requests are about individual cards: tell two
words apart, fix a card's English or subtext, add new cards. Some are about the app or the
nightly Gemini jobs.

## How to work with the learner
- When they approve a change, carry it out and merge it to main yourself: branch, commit,
  open a PR with `gh api -X POST repos/jessejeter/spanish-tools/pulls`, then squash-merge
  with `gh api -X PUT .../pulls/N/merge -f merge_method=squash`. Don't stop at an open PR.
- When they ask "should we...?", give your recommendation and why; don't answer with a question.
- Be succinct. Be honest about mistakes; they check details closely and catch slips.
- Spanish explanations: general usage first. Don't over-anchor to Mexico; tag a region only
  when you're sure, and as precisely as is true.
- Before you tell them a card exists or is missing, check Sheet1 and the display edits.
- When a new rule is agreed (card format, subtext, analysis content, nightly behavior),
  write it into `card_style.md` and/or this file, and into the nightly code if it should
  apply automatically, in the same turn, without being asked. Then say where it went.

## Card style
Every card you write or edit follows `card_style.md` (the nightly Gemini prompts use it too).
Read it before writing cards. The rules people forget most:
- Show what follows in both languages: (algo)/(something), (a alguien)/(someone),
  (+ infinitivo), (+ gerundio). A phrase ending in a preposition shows its object:
  al borde de (algo) / on the verge of (something).
- Subtext (the note under the English) is English only, one meaning, no "(also)".
  "(general)" = the broad word, "esp. ..." = a narrower specialty, "only ..." = a strict limit.
- Narrower than the English (reclamo for "complaint", carretera for "road", a regional or
  vulgar word): the subtext says so, and propose the general word (queja, calle) as a card.
  Watch for it when a card is added or reviewed with a thin subtext. The nightly subtext
  writer does this for new cards: it tightens the subtext and puts "Add the general word: …"
  on the learner's to-do list.
- Parentheses in the English are only for slots to fill; hints, register and nuance go in
  the subtext (pasar / to go by, not "to go by (time)").
- An intransitive -se verb whose English verb could also take an object shows the subject:
  romperse / (something) to break (not for despertarse / to wake up).
- Exclamations/questions: ¡…! / ¿…? on the Spanish side whenever the English has ! or ?.
  Anything said to someone notes the addressee in the subtext: "(to one person, informal)".
- Keep "Grammatical context: none." in analyses. Don't list alternative prepositions for
  the same slot ("a/con" when either works); a second slot with its own role is fine:
  hacer quedar mal (a alguien) (con otra persona) / to make (someone) look bad (to someone else).
- Every noun shows its article in both languages: el umbral / the threshold (agreed Dec 29;
  format-only). Stressed-a feminine: "el arma · feminine"; one form for both genders:
  "el/la albañil · either gender"; person nouns that change form: "el despistado / la despistada". `noun_article.py` decides;
  subtext_writer adds it to new cards each night, and Inbox notes should include it.
  SpanishDict sometimes tags a noun phrase as "phrase" (ritmo cardíaco, media naranja), which
  the nightly rule skips: when you see one, add the article by hand (format-only).
  SpanishDict also tags some person nouns with one gender (alcalde, nieto): when a new card is
  a person with a form for the other gender, show both ("el alcalde / la alcaldesa") and add
  it to BOTH_FORMS in noun_article.py. Gendered English (niece, widow) keeps one form.
  New noun analyses get a "Gender:" section with the reason and a mnemonic (always).

## Where the data lives
- Google Sheet `14oqOzF2MXMDvhp8XbZo1fa3yFHTW3anVgfFrHvK4tNc`, readable without login as CSV:
  `https://docs.google.com/spreadsheets/d/<id>/gviz/tq?tqx=out:csv&sheet=<name>`
  - Sheet1: Date, Spanish, English, POS, Pop, Sense (the subtext), TransCtx. Rows synced
    from SpanishDict, plus Inbox cards (empty Pop).
  - Sheet2: label, AI analysis, Reviewed, date, Other Translations. A new card reaches the
    app only after the learner reviews its Sheet2 row.
  - Inbox: notes waiting to become cards. Usage: Gemini spend per run.
- Each night `sort_sheets` copies app subtexts (display edits) into Sheet1 Sense and adds an
  "App shows: …" line in Sheet2 when the Spanish or English was edited in the app.
- The sync store (Apps Script, URL in `card_tools.py`): GET returns every record, POST
  upserts records `[{word, reviews, lastReview, retired}]`. It holds review histories
  (keyed by the Spanish word if `srs_keys.json` says that card owns it, else by the card id)
  and these records, each split into parts of at most ~40,000 characters:
  - `__display__`: how a card shows (spanish, english, sense) plus edit history
  - `__suggest__`: subtext suggestions the learner accepts or dismisses in the app
  - `__analysis__`: "analysis updated" notes (blue outline until the next review)
  - `__notes__`, `__billing__` (Gemini billing alert, top-up, sync bookkeeping)
- A card id is "<Spanish>: <English>" from the raw Sheet1 row, lowercased.
- Retire a card by POSTing its review record with `retired: true` (keep its reviews).

## Changing cards
Use `card_tools.py` (`show`, `edit_card`, `suggest`, `withdraw_suggestions`):
- `kind="fmt"`: format-only (object slots, rewording, region tags). It doesn't affect the
  model's recall predictions and doesn't trigger an analysis rewrite.
- `kind="auto"`: a real change of what the card asks (new English, new meaning). The card
  comes up for review. Also put it first in `pro_rewrite_queue.json` with
  `parts: ["analysis", "other"]` and a one-line summary, and set its id in
  `examples_done.json` to the edit time so it isn't rewritten twice.
- Distinguishing a card from a similar one: `suggest(...)` with `siblings`, so the learner
  decides in the app. Linked suggestions are shown back to back.
- New cards: the `add-inbox.yml` workflow (notes separated by ";"), each note written as
  `spanish = english. Note under the English: subtext`. That form is kept word for word.
  `old => new` replaces a note that hasn't been processed yet (`old => ` blanks a stray note).
  Never put ";" inside a note: it splits the note in two. Use "," or ":" in subtexts.

## What affects recall predictions (the model, retrained nightly)
- Counts as "card changed": a real change of what the card asks (`auto`/`app`) and an
  accepted subtext suggestion that tells it apart from a similar card (`sugg`, its own
  model input). The learner wants these to count: disentangling a word from a new
  sibling really does affect recall. The card then comes up for review.
- Never counts: format-only edits (`fmt`), and Gemini rewrites of a card's back (analysis,
  Other Translations). An analysis rewrite only shows a blue outline and note until the
  card's next review.
- Any change to a card's text, the subtext alone included, gets its analysis rewritten
  once by refresh_examples (60 a night).

## Before suggesting or changing cards
- Skip retired cards, and never name one as a similar card (check `retired` in its review
  record). A suggestion whose similar cards are all retired is hidden in the app.
- Near-duplicate cards: retire the copy with fewer reviews.
- In the app, the 💬 button copies the whole card for the learner's coach chat (a claude.ai
  chat set up from `claude_coach_chat_setup.md`; `COACH_CHAT_URL` in index.html), and
  notes.html lists every card note.

## Nightly sync (`sync_vocab.yml`, about 3:30 AM ET)
sync_vocab → analyze_vocab (Inbox, new analyses) → le_check → subtext_writer →
refresh_examples (edited cards) → pro_rewrite (queue) → actual_costs → commit →
billing_alert finish. Gemini budget: $5/day (`analyze_vocab.py`, `budget_overrides.json`).
On a Gemini 402, the run stops calling Gemini, the app shows a red banner, and a failing
`billing_email` job makes GitHub email the learner (once a day).
Previews without writing: `le-check-preview.yml`, `subtext-preview.yml`,
`pro-rewrite.yml` (dry_run).

## Testing app changes
Serve the repo locally and drive it with Playwright: preinstalled, no install needed. Route
script.google.com to inject test data, and stub the Chart.js CDN, which the sandbox
blocks. Don't push test data to the real sync store.

## The "<90%" counts
The Cards top line ("<90%→3:30"), the Stats tile and the Search "low recall" list all count
cards projected to be under 90% at the next ~3:30 AM retrain (`nextRetrainTime()` in each
page), leaving out retired and snoozed cards; keep the three in step. Each card's own
P(recall) line and the card ordering still use the current probability.

## Holding cards back
`__snooze__` sync record: entries `{id, until: "YYYY-MM-DD"}` (set by Claude) or
`{id, until_t: ms}` (the app's ⏰ Snooze button, 5 min to 4 h). Until then the app
doesn't pick the card or count it as due (index.html `isSnoozed`, stats.html). Use it when
the learner asks to hold cards out until a day; the whole record is replaced on write.

## The learner's to-do list
Features they want and things to check later live in the sync store's `__todo__` record
(home page, "☑ To do"): entries `{id, title, detail, done, t}`. Add an item there when they
postpone something; tick it off (done = time in ms) when it's finished.

## Looking up and adding words in the app
Search page: "🔍 Ask Claude" opens claude.ai/new with a prefilled lookup prompt
(`lookup.js`, includes related deck cards); "＋ Inbox" saves a note to the sync store's
`__inbox_queue__`, which `analyze_vocab.import_app_inbox` copies into the Inbox tab each
night. Looking a word up never adds it.
