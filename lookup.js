// Word lookup on the Search page: "Ask Claude" opens a new claude.ai chat with the question
// already written (no API, no cost beyond the learner's Claude plan), and "+ Inbox" saves a
// note for the nightly sync to turn into a card. Looking a word up never adds it.
// Notes saved here wait in the sync store's "__inbox_queue__" record ({id, text, t,
// imported}); analyze_vocab.py copies them into the Inbox tab each night.
const LOOKUP_STORE_URL = 'https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec';
const APP_INBOX_KEY = '__inbox_queue__';

// Cards in the deck that share a word with the lookup, so Claude can tell the new word
// apart from what the learner already knows (needs search.html's filterCards/display*)
function relatedCardsFor(q) {
  try {
    return filterCards(q).slice(0, 8)
      .map(c => `${displaySpanish(c)} = ${displayEnglish(c)}${displaySense(c) ? ` (${displaySense(c)})` : ''}`);
  } catch { return []; }
}

function lookupPrompt(q) {
  const related = relatedCardsFor(q);
  return [
    `Spanish lookup: "${q}"`,
    '',
    "I'm an intermediate Spanish learner. Answer like a good dictionary entry, concisely:",
    "1. Meanings, most common first. For each: what it means, register (neutral, formal, informal, vulgar), "
      + "where it's used (tag a region only when it really is regional; don't default to Mexico), "
      + "and one short example sentence with its translation. If I typed English, give the main Spanish "
      + "translations instead, each with when to use it.",
    '2. Words it gets confused with, and the difference.',
    '3. Gender for nouns, and a short etymology or memory hook if it helps.',
    '4. A suggested flashcard on one line, exactly in this form: '
      + 'spanish = english. Note under the English: subtext',
    '   Card style: show what follows in both languages, e.g. (algo)/(something), (a alguien)/(someone), '
      + '(+ infinitivo)/(to do something); one English meaning; the subtext is English only and pins down '
      + 'the meaning ("(general)" for the broad word, "esp. ..." for a narrower one, "(formal)" etc.).',
    ...(related.length ? ['', 'Cards I already have that may be related:', ...related.map(r => '- ' + r)] : []),
  ].join('\n');
}

function askClaudeLookup(q) {
  q = (q || '').trim();
  if (!q) return;
  window.open('https://claude.ai/new?q=' + encodeURIComponent(lookupPrompt(q)), '_blank');
}

async function saveToInbox(text) {
  const entry = { id: 'in' + Date.now().toString(36), text, t: Date.now(), imported: false };
  // Read, add, write: keeps anything saved from another device meanwhile
  let entries = [];
  try {
    const data = await (await fetch(LOOKUP_STORE_URL + '?t=' + Date.now(), { cache: 'no-store' })).json();
    entries = data?.[APP_INBOX_KEY]?.reviews || [];
  } catch {}
  if (entries.some(e => !e.imported && e.text.trim().toLowerCase() === text.toLowerCase())) return 'already';
  entries.push(entry);
  const body = [{ word: APP_INBOX_KEY, reviews: entries, lastReview: new Date().toISOString().slice(0, 10), retired: false }];
  const res = await fetch(LOOKUP_STORE_URL, { method: 'POST', headers: { 'Content-Type': 'text/plain' }, body: JSON.stringify(body) });
  if (!res.ok) throw new Error('sync store ' + res.status);
  return 'saved';
}

function renderLookupBar(query) {
  const bar = document.getElementById('lookup-bar');
  if (!bar) return;
  const q = (query || '').trim();
  bar.style.display = q ? 'flex' : 'none';
  if (!q) { document.getElementById('lookup-add').style.display = 'none'; return; }
  document.getElementById('lookup-ask').textContent = `🔍 Ask Claude about “${q.length > 24 ? q.slice(0, 24) + '…' : q}”`;
}

function openLookupAdd() {
  const box = document.getElementById('lookup-add');
  const inp = document.getElementById('lookup-add-text');
  if (box.style.display !== 'none') { box.style.display = 'none'; return; }
  inp.value = document.getElementById('search-input').value.trim();
  document.getElementById('lookup-add-status').textContent = '';
  box.style.display = 'block';
  inp.focus();
}

async function submitLookupAdd(e) {
  e.preventDefault();
  const text = document.getElementById('lookup-add-text').value.trim();
  const status = document.getElementById('lookup-add-status');
  if (!text) return;
  status.textContent = 'Saving…';
  try {
    const r = await saveToInbox(text);
    status.textContent = r === 'already'
      ? 'Already waiting in the Inbox.'
      : 'Saved. It becomes a card tonight; review it in Sheet2 tomorrow.';
  } catch (err) {
    status.textContent = "Couldn't save (" + err.message + '). Try again.';
  }
}
