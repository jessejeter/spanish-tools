// Gemini cost data (the sheet's Usage tab, written by every Gemini run) and the
// pop-up alerts shown on the home and Costs pages. Costs are estimates made from
// token counts; see DAILY_BUDGET_USD / GEMINI_PRICES in analyze_vocab.py.
const COST_SHEET_ID = '14oqOzF2MXMDvhp8XbZo1fa3yFHTW3anVgfFrHvK4tNc';
const USAGE_URL = `https://docs.google.com/spreadsheets/d/${COST_SHEET_ID}/gviz/tq?tqx=out:json&sheet=Usage&headers=1`;
const COST_DAILY_LIMIT = 5;          // keep in step with DAILY_BUDGET_USD (or the GEMINI_DAILY_BUDGET_USD variable)
const COST_MONTHLY_ALERT = 15;       // pop up once a month's estimate passes this
const COST_SPIKE_MIN = 0.5;          // a day must cost at least this to count as a spike...
const COST_SPIKE_FACTOR = 5;         // ...and this many times the usual (median) day
const COST_DISMISSED_KEY = 'spanish-cost-alerts-dismissed';
const COST_ISSUES_URL = 'https://github.com/jessejeter/spanish-tools/issues';

function etDateStr(d = new Date()) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(d);
}

function fmtUSD(v) {
  if (v === 0) return '$0';
  if (v < 0.01) return '<$0.01';
  return '$' + v.toFixed(v < 10 ? 2 : 0);
}

// USD per 1M tokens (input, output incl. thinking), same as GEMINI_PRICES in analyze_vocab.py.
// Past Usage rows are re-priced with these, so the whole history uses today's prices.
const COST_PRICES = {
  'gemini-pro-latest': [2.50, 12.00],
  'gemini-3.8-flash': [0.75, 3.75],
  'gemini-2.5-flash': [0.30, 2.50],
};
function rowCost(model, c) {
  const p = COST_PRICES[model];
  if (!p) return Number(c[8]) || 0;
  return ((Number(c[5]) || 0) * p[0] + ((Number(c[6]) || 0) + (Number(c[7]) || 0)) * p[1]) / 1e6;
}

async function fetchUsage() {
  const res = await fetch(USAGE_URL + '&t=' + Date.now(), { cache: 'no-store' });
  const text = await res.text();
  const m = text.match(/google\.visualization\.Query\.setResponse\(({.*})\)/s);
  if (!m) throw new Error('Unexpected response from Google Sheets');
  const data = JSON.parse(m[1]);
  if (data.status === 'error') throw new Error(data.errors?.map(e => e.message).join(', ') || 'Sheet error');
  const val = c => (c && c.v != null) ? c.v : '';
  return data.table.rows.map(r => {
    const c = r.c.map(val);
    return {
      time: String(c[0]), date: String(c[1]).slice(0, 10), job: String(c[2]), model: String(c[3]),
      calls: Number(c[4]) || 0, tokensIn: Number(c[5]) || 0, tokensOut: Number(c[6]) || 0,
      thinking: Number(c[7]) || 0, cost: rowCost(String(c[3]), c), note: String(c[9] || ''),
    };
  }).filter(r => /^\d{4}-\d{2}-\d{2}$/.test(r.date));
}

// Actual daily Gemini cost from Google's billing export ("Actual costs" tab, written by
// actual_costs.py). {date: {cost, net}}; empty until the export has data.
const ACTUAL_URL = `https://docs.google.com/spreadsheets/d/${COST_SHEET_ID}/gviz/tq?tqx=out:json&sheet=${encodeURIComponent('Actual costs')}&headers=1`;
const COST_DRIFT_FACTOR = 1.5;   // alert when estimate and actual differ by more than this ratio
async function fetchActual() {
  try {
    const res = await fetch(ACTUAL_URL + '&t=' + Date.now(), { cache: 'no-store' });
    const m = (await res.text()).match(/google\.visualization\.Query\.setResponse\(({.*})\)/s);
    const data = m && JSON.parse(m[1]);
    if (!data || data.status === 'error') return {};
    const out = {};
    for (const r of data.table.rows) {
      const c = r.c.map(x => (x && x.v != null) ? x.v : '');
      const day = String(c[0]).slice(0, 10);
      if (/^\d{4}-\d{2}-\d{2}$/.test(day)) out[day] = { cost: Number(c[1]) || 0, net: Number(c[3]) || 0 };
    }
    return out;
  } catch { return {}; }
}

// One-off limit raises with a note (budget_overrides.json, also read by analyze_vocab.py):
// {"YYYY-MM-DD": {"limit": 10, "note": "..."}}
async function fetchOverrides() {
  try {
    const res = await fetch('budget_overrides.json?t=' + Date.now(), { cache: 'no-store' });
    return res.ok ? await res.json() : {};
  } catch { return {}; }
}

function limitFor(day, overrides = {}) {
  return Number(overrides[day]?.limit) || COST_DAILY_LIMIT;
}

function dailyTotals(rows) {
  const by = {};
  for (const r of rows) by[r.date] = (by[r.date] || 0) + r.cost;
  return by;
}

function median(xs) {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b), mid = s.length >> 1;
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

function shiftDate(dateStr, days) {
  const d = new Date(dateStr + 'T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

// Each alert has a stable id, so dismissing it hides it until something new happens.
function computeCostAlerts(rows, actual = {}, overrides = {}) {
  const alerts = [];
  const today = etDateStr();
  const yesterday = shiftDate(today, -1);
  const daily = dailyTotals(rows);

  // 1. A run was stopped at the limit (last two days) and hasn't been approved since
  const recent = rows.filter(r => r.date >= yesterday);
  const lastBlock = [...recent].reverse().find(r => /^(blocked|stopped)/.test(r.note));
  if (lastBlock) {
    const approvedLater = recent.some(r => r.time > lastBlock.time && r.note.startsWith('approved'));
    if (!approvedLater) {
      const what = lastBlock.note.replace(/^blocked: /, '').replace(/, ~.*$/, '');
      alerts.push({
        id: 'blocked:' + lastBlock.time, level: 'critical',
        title: 'Gemini run waiting for approval',
        body: lastBlock.note.startsWith('stopped')
          ? `"${lastBlock.job}" stopped at the $${limitFor(lastBlock.date, overrides)}/day limit on ${lastBlock.date}. The rest waits for the next run.`
          : `${what} was held back on ${lastBlock.date} because it would pass the $${limitFor(lastBlock.date, overrides)}/day limit.`,
        link: COST_ISSUES_URL, linkText: 'Approve on GitHub',
      });
    }
  }

  // 2. Today is close to the daily limit
  const todayCost = daily[today] || 0;
  if (todayCost >= 0.8 * limitFor(today, overrides) && !overrides[today]) {
    alerts.push({
      id: 'near-limit:' + today, level: 'warning',
      title: 'Close to today\'s Gemini limit',
      body: `About ${fmtUSD(todayCost)} spent today, of the $${limitFor(today, overrides)} limit. Further runs today will ask first.`,
    });
  }

  // 3. A spike: today or yesterday far above a usual day
  for (const day of [today, yesterday]) {
    const cost = daily[day] || 0;
    const prior = Object.entries(daily).filter(([d]) => d < day && d >= shiftDate(day, -30)).map(([, v]) => v);
    const usual = median(prior);
    // Days with a planned raise are expected to cost more
    if (!overrides[day] && cost >= COST_SPIKE_MIN && cost >= COST_SPIKE_FACTOR * usual) {
      alerts.push({
        id: 'spike:' + day, level: 'warning',
        title: 'Gemini spending jumped',
        body: `${day === today ? 'Today' : 'Yesterday'} cost about ${fmtUSD(cost)}` +
          (usual > 0 ? `, against a usual day of ${fmtUSD(usual)}.` : '.') + ' See the Costs page for which job it was.',
      });
      break;
    }
  }

  // 4. This month passed the monthly threshold
  const month = today.slice(0, 7);
  const monthCost = Object.entries(daily).filter(([d]) => d.startsWith(month)).reduce((s, [, v]) => s + v, 0);
  if (monthCost >= COST_MONTHLY_ALERT) {
    alerts.push({
      id: 'month:' + month, level: 'warning',
      title: 'Monthly Gemini spending is high',
      body: `About ${fmtUSD(monthCost)} so far this month (alert at $${COST_MONTHLY_ALERT}).`,
    });
  }
  // Planned one-off raises (shown on the Costs page, never as a pop-up)
  for (const [day, o] of Object.entries(overrides).sort()) {
    if (day < shiftDate(today, -6) || day > shiftDate(today, 1)) continue;
    alerts.push({
      id: 'override:' + day, level: 'info',
      title: `${day === today ? 'Today' : day > today ? 'Tonight (' + day + ')' : day}: limit raised to $${o.limit}`,
      body: o.note || '',
    });
  }

  // 5. Estimates and Google's actual costs disagree (last 14 days that have both)
  const days = Object.keys(actual).filter(d => d >= shiftDate(today, -14) && (daily[d] || 0) > 0);
  const est = days.reduce((s, d) => s + daily[d], 0), act = days.reduce((s, d) => s + actual[d].cost, 0);
  if (days.length >= 3 && Math.max(est, act) >= 1 &&
      Math.max(est, act) > COST_DRIFT_FACTOR * Math.max(Math.min(est, act), 0.01)) {
    alerts.push({
      id: 'drift:' + days[days.length - 1], level: 'warning',
      title: 'Cost estimates are off',
      body: `Over the last ${days.length} days with data, the app estimated ${fmtUSD(est)} and Google billed ${fmtUSD(act)}. ` +
        'The prices used for estimates (and the daily limit check) may need updating.',
    });
  }
  return alerts;
}

function getDismissedAlerts() {
  try { return JSON.parse(localStorage.getItem(COST_DISMISSED_KEY)) || []; } catch { return []; }
}

function dismissAlert(id) {
  const ids = getDismissedAlerts().filter(x => x !== id).concat(id).slice(-100);
  localStorage.setItem(COST_DISMISSED_KEY, JSON.stringify(ids));
}

// Pop up undismissed alerts one at a time. Returns the alerts (all, dismissed or not).
async function showCostAlerts() {
  let rows;
  try { rows = await fetchUsage(); } catch { return []; }
  const [actual, overrides] = await Promise.all([fetchActual(), fetchOverrides()]);
  const alerts = computeCostAlerts(rows, actual, overrides);
  const dismissed = new Set(getDismissedAlerts());
  const queue = alerts.filter(a => a.level !== 'info' && !dismissed.has(a.id));
  showNextCostAlert(queue);
  return alerts;
}

function showNextCostAlert(queue) {
  const a = queue.shift();
  if (!a) return;
  if (!document.getElementById('cost-alert-style')) {
    const st = document.createElement('style');
    st.id = 'cost-alert-style';
    st.textContent = `
      .cost-alert-backdrop { position: fixed; inset: 0; background: rgba(0,0,0,0.55); display: flex;
        align-items: center; justify-content: center; padding: 24px; z-index: 1000; }
      .cost-alert { background: #16213e; border-radius: 14px; padding: 20px; max-width: 340px; width: 100%;
        box-shadow: 0 8px 30px rgba(0,0,0,0.5); border-top: 4px solid #f0c040; color: #e4e4e4;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif; user-select: text; }
      .cost-alert.critical { border-top-color: #e94560; }
      .cost-alert h2 { font-size: 17px; margin-bottom: 8px; }
      .cost-alert h2 .icon { margin-right: 6px; }
      .cost-alert p { font-size: 14px; line-height: 1.45; opacity: 0.9; }
      .cost-alert .row { display: flex; gap: 10px; margin-top: 16px; justify-content: flex-end; flex-wrap: wrap; }
      .cost-alert button, .cost-alert a { border: none; border-radius: 8px; padding: 10px 14px; font-size: 14px;
        cursor: pointer; text-decoration: none; }
      .cost-alert .primary { background: #e94560; color: #fff; }
      .cost-alert .secondary { background: #0f3460; color: #e4e4e4; }
      .cost-alert .ghost { background: none; color: #8888aa; }`;
    document.head.appendChild(st);
  }
  const back = document.createElement('div');
  back.className = 'cost-alert-backdrop';
  const icon = a.level === 'critical' ? '⛔' : '⚠️';
  back.innerHTML = `<div class="cost-alert ${a.level}" role="alertdialog" aria-labelledby="cost-alert-title">
      <h2 id="cost-alert-title"><span class="icon">${icon}</span></h2><p></p>
      <div class="row">
        <button class="ghost" data-act="later">Later</button>
        ${location.pathname.endsWith('costs.html') || a.link ? '' : '<a class="secondary" href="costs.html">Costs</a>'}
        ${a.link ? `<a class="primary" target="_blank" rel="noopener"></a>` : ''}
        <button class="${a.link ? 'secondary' : 'primary'}" data-act="dismiss">Got it</button>
      </div></div>`;
  back.querySelector('h2').append(a.title);
  back.querySelector('p').textContent = a.body;
  if (a.link) { const l = back.querySelector('a.primary'); l.href = a.link; l.textContent = a.linkText; }
  const close = dismiss => {
    if (dismiss) dismissAlert(a.id);
    back.remove();
    showNextCostAlert(queue);
  };
  back.querySelector('[data-act="dismiss"]').onclick = () => close(true);
  back.querySelector('[data-act="later"]').onclick = () => close(false);
  document.body.appendChild(back);
}
