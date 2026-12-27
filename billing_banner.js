// Gemini billing banners, shown at the top of the app's pages (needs cost_alerts.js).
// - Red: the nightly sync (or any Gemini job) got "402 Payment Required" from Google: the
//   API credit ran out. Shows when it happened, how many cards are still queued and a link
//   to the billing page. billing_alert.py saves it in the sync store's "__billing__"
//   record and clears it after the next successful Gemini call.
// - Yellow: "credit running low", an ESTIMATE: the last top-up you entered on the Costs
//   page minus the Usage tab's estimated spend since then, when that drops below $3.
const BILLING_KEY = '__billing__';
const BILLING_CACHE = 'spanish-billing-record';
const BILLING_LINK = 'https://aistudio.google.com/billing';
const BILLING_LOW_USD = 3;
const BILLING_STORE_URL = 'https://script.google.com/macros/s/AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec';

function billingRecordFrom(remote) {
  const r = remote?.[BILLING_KEY]?.reviews?.[0];
  return r && typeof r === 'object' ? r : {};
}

function cachedBillingRecord() {
  try { return JSON.parse(localStorage.getItem(BILLING_CACHE)) || {}; } catch { return {}; }
}

async function fetchBillingRecord() {
  const res = await fetch(BILLING_STORE_URL + '?t=' + Date.now(), { cache: 'no-store' });
  if (!res.ok) throw new Error('sync store ' + res.status);
  return billingRecordFrom(await res.json());
}

async function saveBillingRecord(update) {
  const rec = { ...(await fetchBillingRecord()), ...update };  // keep the sync's own fields
  const body = [{ word: BILLING_KEY, reviews: [rec], lastReview: etDateStr(), retired: false }];
  const res = await fetch(BILLING_STORE_URL, { method: 'POST', headers: { 'Content-Type': 'text/plain' },
                                               body: JSON.stringify(body) });
  if (!res.ok) throw new Error('sync store ' + res.status);
  localStorage.setItem(BILLING_CACHE, JSON.stringify(rec));
  return rec;
}

// "YYYY-MM-DD HH:MM" in Eastern time, the Usage tab's own format
function etStamp(d = new Date()) {
  const p = Object.fromEntries(new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', hourCycle: 'h23',
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
    .formatToParts(d).map(x => [x.type, x.value]));
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
}

// Estimated credit left: the last top-up minus what was spent since it. Whole days after
// the top-up day use Google's billed cost from the billing export ("Actual costs" tab)
// when it has them; the top-up day and days not exported yet (about a day behind) use the
// Usage tab's estimates. null when no top-up was entered. (Google offers no way to read
// the prepaid balance itself, so this is always an estimate.)
function estimatedCredit(rec, usageRows, actual = {}) {
  const top = rec?.topup;
  if (!top || !(Number(top.amount) > 0) || !top.time) return null;
  const topDay = top.time.slice(0, 10);
  let spent = 0;
  for (const [day, a] of Object.entries(actual)) if (day > topDay) spent += a.cost;
  for (const r of usageRows) {
    if (r.time < top.time) continue;
    if (r.date > topDay && actual[r.date]) continue;  // that day's billed cost is counted
    spent += r.cost;
  }
  return { left: Number(top.amount) - spent, spent, amount: Number(top.amount), since: top.time };
}

function billingStyle() {
  if (document.getElementById('billing-banner-style')) return;
  const st = document.createElement('style');
  st.id = 'billing-banner-style';
  st.textContent = `
    #billing-banners { position: relative; z-index: 900; font-family: -apple-system, BlinkMacSystemFont,
      'Segoe UI', system-ui, sans-serif; }
    .billing-banner { padding: 9px 14px; font-size: 13px; line-height: 1.4; text-align: center; }
    .billing-banner a { color: inherit; font-weight: 600; text-decoration: underline; }
    .billing-banner.red { background: #b3261e; color: #fff; }
    .billing-banner.yellow { background: #f0c040; color: #1a1a2e; }`;
  document.head.appendChild(st);
}

function fmtWhen(ms) {
  return new Date(ms).toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric',
                                           hour: 'numeric', minute: '2-digit' });
}

function renderBillingBanners(rec, credit) {
  billingStyle();
  let box = document.getElementById('billing-banners');
  if (!box) {
    box = document.createElement('div');
    box.id = 'billing-banners';
    document.body.prepend(box);
  }
  box.innerHTML = '';
  if (rec?.alert) {
    const a = rec.alert, n = Number(a.queued) || 0;
    const div = document.createElement('div');
    div.className = 'billing-banner red';
    div.id = 'billing-red';
    div.innerHTML = `⛔ Gemini credit ran out (${a.t ? fmtWhen(a.t) : 'time unknown'}). ` +
      `${n} card${n === 1 ? '' : 's'} still queued. <a target="_blank" rel="noopener" href="${BILLING_LINK}">Add credit</a>`;
    box.append(div);
  }
  if (credit && credit.left < BILLING_LOW_USD) {
    const div = document.createElement('div');
    div.className = 'billing-banner yellow';
    div.id = 'billing-yellow';
    div.innerHTML = `⚠️ Gemini credit running low: about ${fmtUSD(Math.max(credit.left, 0))} left ` +
      `<b>(estimate)</b>. <a target="_blank" rel="noopener" href="${BILLING_LINK}">Billing</a>`;
    box.append(div);
  }
}

// Show the banners: right away from the last known record, then from the live one.
// Pass the sync store's data if the page already fetched it.
async function showBillingBanners(remote) {
  let rec = cachedBillingRecord();
  let rows = [];
  const usage = fetchUsage().catch(() => []);
  const actualP = typeof fetchActual === 'function' ? fetchActual() : Promise.resolve({});
  renderBillingBanners(rec, null);
  try {
    rec = remote ? billingRecordFrom(remote) : await fetchBillingRecord();
    localStorage.setItem(BILLING_CACHE, JSON.stringify(rec));
  } catch {}
  rows = await usage;
  const credit = estimatedCredit(rec, rows, await actualP);
  renderBillingBanners(rec, credit);
  return { rec, credit };
}
