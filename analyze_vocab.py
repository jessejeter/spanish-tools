#!/usr/bin/env python3
"""
Vocabulary AI Analysis

Reads vocabulary from Google Sheet (Sheet1), generates AI analysis
using Gemini API, and writes results to Sheet2.
"""

import atexit
import csv
import json
import re
import os
import ssl
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import billing_alert
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

CSV_FILE = Path(__file__).parent / "spanishdict_vocab.csv"

EASTERN = ZoneInfo("America/New_York")
SPREADSHEET_ID = "14oqOzF2MXMDvhp8XbZo1fa3yFHTW3anVgfFrHvK4tNc"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
# "latest" alias: fixed names get retired (gemini-2.5-pro stopped working), and the
# Pro model was clearly more accurate than Flash in testing (2026-12-17)
GEMINI_MODEL = "gemini-pro-latest"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
RATE_LIMIT_DELAY = 0.5  # seconds between Gemini calls (paid tier has ~1000 RPM)
MAX_RETRIES = 5  # retry on rate limit errors

# ---- Gemini spending: daily cap, "ask first" approval, and the Usage tab ----
# Every run appends its token counts and an estimated cost to the Usage tab.
# Before a run starts (and before each call) the estimate is checked against
# DAILY_BUDGET_USD for today (ET). Over the limit, the run stops Gemini work and
# opens a GitHub issue asking for approval; approve by re-running the workflow
# from the Actions tab with "Allow over budget" ticked (ALLOW_OVER_BUDGET=true).
# Change it in GitHub: Settings > Secrets and variables > Actions > Variables,
# GEMINI_DAILY_BUDGET_USD (blank = $5)
DAILY_BUDGET_USD = float(os.environ.get("GEMINI_DAILY_BUDGET_USD") or 5.00)
# One-off raises for a single day (ET), each with a note the app's Costs page shows:
# budget_overrides.json {"YYYY-MM-DD": {"limit": 10, "note": "...", "max_cards": 300}}
# ("max_cards": how many edited cards refresh_examples.py may handle that night).
BUDGET_OVERRIDES_FILE = Path(__file__).parent / "budget_overrides.json"


def budget_override(day=None):
    """Today's (ET) entry in budget_overrides.json, or {}."""
    day = day or datetime.now(EASTERN).strftime("%Y-%m-%d")
    try:
        return json.loads(BUDGET_OVERRIDES_FILE.read_text(encoding="utf-8")).get(day) or {}
    except (OSError, ValueError):
        return {}


if budget_override().get("limit"):
    DAILY_BUDGET_USD = float(budget_override()["limit"])
USAGE_SHEET = "Usage"
USAGE_HEADER = ["Time (ET)", "Date (ET)", "Job", "Model", "Calls", "Input tokens",
                "Output tokens", "Thinking tokens", "Est. cost (USD)", "Note"]
# USD per 1M tokens (input, output; thinking is billed as output). Pro's prices are set
# so estimates match what Google billed (the "Actual costs" tab); the Costs page warns
# if the two drift apart. Unknown models are charged at the most expensive rate listed.
# Keep in step with COST_PRICES in cost_alerts.js.
GEMINI_PRICES = {
    "gemini-pro-latest": (2.50, 12.00),  # matched to Google's billing export, Dec 18-22 2026
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-2.5-flash": (0.30, 2.50),
}
EST_TOKENS_PER_CALL = (1000, 1500)  # (input, output+thinking); real use averaged ~800 / ~1000 (Dec 2026)


class BudgetExceeded(Exception):
    """Raised before a Gemini call that would take today's estimated spend over budget."""


class BillingRefused(BudgetExceeded):
    """Gemini answered 402 Payment Required (credit ran out): no more calls this run.
    A kind of BudgetExceeded, so every loop that stops at the budget stops here too."""


_budget = {"service": None, "job": "", "spent_before": None, "usage": {}, "notified": False,
           "note": "", "registered": False}


def price_for(model):
    return GEMINI_PRICES.get(model, max(GEMINI_PRICES.values(), key=lambda p: p[1]))


def call_cost(model, tokens_in, tokens_out):
    p_in, p_out = price_for(model)
    return (tokens_in * p_in + tokens_out * p_out) / 1_000_000


def over_budget_allowed():
    return os.environ.get("ALLOW_OVER_BUDGET", "").strip().lower() in ("true", "1", "yes")


def start_budget(service, job):
    """Name this run for the Usage tab and make sure its row is written at exit."""
    _budget["service"] = service
    _budget["job"] = job
    if not _budget["registered"]:
        atexit.register(flush_usage)
        _budget["registered"] = True


def ensure_usage_sheet(service):
    meta = execute_with_retry(service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title"))
    if any(sh["properties"]["title"] == USAGE_SHEET for sh in meta.get("sheets", [])):
        return
    print(f"Creating {USAGE_SHEET} sheet...")
    execute_with_retry(service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": USAGE_SHEET}}}]},
    ))
    execute_with_retry(service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID, range=f"{USAGE_SHEET}!A1:J1",
        valueInputOption="RAW", body={"values": [USAGE_HEADER]},
    ))


def read_spent_today(service):
    """Sum the Usage tab's estimated cost for today (ET). Unreadable counts as 0."""
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    try:
        ensure_usage_sheet(service)
        rows = read_sheet(service, f"{USAGE_SHEET}!A:I")
    except Exception as e:
        print(f"  Warning: couldn't read the {USAGE_SHEET} tab ({e}); assuming nothing spent today")
        return 0.0
    total = 0.0
    for row in rows[1:]:
        if len(row) > 8 and row[1] == today:
            try:
                total += float(str(row[8]).replace("$", "").replace(",", ""))
            except ValueError:
                pass
    return total


def spent_this_run():
    return sum(call_cost(m, u["in"], u["out"] + u["thinking"]) for m, u in _budget["usage"].items())


def spent_today():
    if _budget["spent_before"] is None:
        service = _budget["service"]
        _budget["spent_before"] = read_spent_today(service) if service else 0.0
    return _budget["spent_before"] + spent_this_run()


def estimate_calls(n_calls, model=None):
    return n_calls * call_cost(model or GEMINI_MODEL, *EST_TOKENS_PER_CALL)


def notify_budget(title, body):
    """Ask for approval through a GitHub issue (one open issue; later blocks comment on it)."""
    if _budget["notified"]:
        return
    _budget["notified"] = True
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print(f"  (no GitHub token here, so no issue was opened) {title}")
        return
    api = f"https://api.github.com/repos/{repo}/issues"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    try:
        res = requests.get(api, headers=headers, params={"state": "open", "per_page": 100}, timeout=30)
        res.raise_for_status()
        existing = next((i for i in res.json()
                         if i["title"].startswith("Gemini budget") and "pull_request" not in i), None)
        if existing:
            requests.post(f"{api}/{existing['number']}/comments", headers=headers,
                          json={"body": f"**{title}**\n\n{body}"}, timeout=30).raise_for_status()
        else:
            requests.post(api, headers=headers, json={"title": f"Gemini budget: {title}", "body": body},
                          timeout=30).raise_for_status()
        print("  Opened/updated a GitHub issue asking for approval")
    except Exception as e:
        print(f"  Couldn't open a GitHub issue ({e})")


def budget_message(what, estimate):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    workflow = os.environ.get("GITHUB_WORKFLOW_REF", "").split("@")[0].rsplit("/", 1)[-1]
    link = f"https://github.com/{repo}/actions/workflows/{workflow}" if repo and workflow else "the Actions tab"
    return (f"{what} was stopped before using Gemini.\n\n"
            f"- Already spent today (ET, estimated): ${spent_today():.2f}\n"
            f"- This would add about: ${estimate:.2f}\n"
            f"- Daily limit: ${DAILY_BUDGET_USD:.2f}\n\n"
            f"To approve, open {link}, click **Run workflow**, tick **Allow over budget**, and run it. "
            f"Otherwise nothing is lost: the work waits and is retried tomorrow, when the limit resets. "
            f"Close this issue once it's handled.")


def preflight(n_calls, what, model=None):
    """Before a run: True if its estimated cost fits today's budget (or overspend is allowed).
    Otherwise records the block, asks for approval, and returns False."""
    estimate = estimate_calls(n_calls, model)
    already = spent_today()
    print(f"Budget: about ${estimate:.2f} for {n_calls} Gemini calls; ${already:.2f} spent today "
          f"(limit ${DAILY_BUDGET_USD:.2f})")
    if n_calls == 0 or already + estimate <= DAILY_BUDGET_USD:
        return True
    if over_budget_allowed():
        print("  Over the daily limit, but this run was approved (Allow over budget)")
        _budget["note"] = "approved over budget"
        return True
    print(f"  Over the daily limit: not running. {what} needs approval.")
    _budget["note"] = f"blocked: {what}, ~${estimate:.2f} for {n_calls} calls"
    notify_budget(f"approval needed for {what}", budget_message(what, estimate))
    return False


def check_budget(model):
    """Before each Gemini call: stop the run if one more call would cross the limit."""
    if over_budget_allowed():
        return
    estimate = estimate_calls(1, model)
    if spent_today() + estimate > DAILY_BUDGET_USD:
        what = _budget["job"] or "A Gemini run"
        _budget["note"] = "stopped at the daily limit"
        notify_budget("daily limit reached mid-run", budget_message(what, estimate))
        raise BudgetExceeded(f"today's estimated Gemini spend would pass ${DAILY_BUDGET_USD:.2f}")


def flush_usage():
    """Append one Usage row per model this run used (or one row for a blocked run)."""
    service = _budget["service"]
    if service is None or (not _budget["usage"] and not _budget["note"]):
        return
    now = datetime.now(EASTERN)
    rows = []
    for model, u in _budget["usage"].items():
        cost = call_cost(model, u["in"], u["out"] + u["thinking"])
        rows.append([now.strftime("%Y-%m-%d %H:%M"), now.strftime("%Y-%m-%d"), _budget["job"], model,
                     u["calls"], u["in"], u["out"], u["thinking"], round(cost, 4), _budget["note"]])
    if not rows:
        rows.append([now.strftime("%Y-%m-%d %H:%M"), now.strftime("%Y-%m-%d"), _budget["job"], "",
                     0, 0, 0, 0, 0, _budget["note"]])
    try:
        ensure_usage_sheet(service)
        execute_with_retry(service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID, range=f"{USAGE_SHEET}!A:J",
            valueInputOption="RAW", insertDataOption="INSERT_ROWS", body={"values": rows},
        ))
        print(f"Usage: est. ${spent_this_run():.4f} this run, logged to the {USAGE_SHEET} tab")
        _budget["spent_before"] = spent_today()
        _budget["usage"], _budget["note"] = {}, ""  # don't log the same calls twice
    except Exception as e:
        print(f"  Couldn't write to the {USAGE_SHEET} tab ({e})")


def normalize_date(date_str):
    """Convert any supported date format to YYYY-MM-DD. Returns original string if unparseable."""
    dt = parse_date(date_str)
    if dt == datetime.min:
        return date_str
    return dt.strftime("%Y-%m-%d")


def parse_date(date_str):
    """Parse date string in M/D/YYYY or YYYY-MM-DD format for correct chronological sorting."""
    if not date_str or not date_str.strip():
        return datetime.min
    s = date_str.strip().lstrip("'")
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        pass
    try:
        parts = s.split("/")
        if len(parts) == 3:
            return datetime(int(parts[2]), int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        pass
    return datetime.min


def get_sheets_service():
    """Authenticate and return Google Sheets API service."""
    creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS")
    if not creds_json:
        print("Error: GOOGLE_SHEETS_CREDENTIALS environment variable not set")
        sys.exit(1)

    creds_data = json.loads(creds_json)
    creds = Credentials.from_service_account_info(creds_data, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds)


def execute_with_retry(request, max_retries=5):
    """Execute a Google API request with retry on transient network/SSL errors."""
    for attempt in range(max_retries):
        try:
            return request.execute()
        except (ssl.SSLEOFError, ssl.SSLError, OSError, ConnectionError) as e:
            if attempt < max_retries - 1:
                wait = 15 * (2 ** attempt)  # 15, 30, 60, 120, 240s
                print(f"  Network/SSL error (attempt {attempt + 1}/{max_retries}), retrying in {wait}s: {e}")
                time.sleep(wait)
            else:
                raise
        except Exception as e:
            if attempt < max_retries - 1 and any(
                code in str(e) for code in ["500", "502", "503", "504"]
            ):
                wait = 15 * (2 ** attempt)
                print(f"  API server error, retrying in {wait}s: {e}")
                time.sleep(wait)
            else:
                raise


def ensure_sheet_capacity(service, sheet_names, min_rows=2000):
    """Expand any sheets that don't have enough rows."""
    spreadsheet = execute_with_retry(
        service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID)
    )
    requests = []
    for sheet in spreadsheet["sheets"]:
        props = sheet["properties"]
        if props.get("title") in sheet_names:
            current = props["gridProperties"]["rowCount"]
            if current < min_rows:
                requests.append({
                    "appendDimension": {
                        "sheetId": props["sheetId"],
                        "dimension": "ROWS",
                        "length": min_rows - current,
                    }
                })
    if requests:
        execute_with_retry(
            service.spreadsheets().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"requests": requests},
            )
        )
        print(f"Expanded sheets to {min_rows} rows.")


def read_sheet(service, range_name):
    """Read values from a sheet range."""
    result = execute_with_retry(
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name,
            valueRenderOption="FORMATTED_VALUE",
        )
    )
    return result.get("values", [])


def log_usage(model, usage):
    """Print and record one Gemini call's token usage (thinking is billed as output)."""
    t_in = usage.get("promptTokenCount", 0)
    t_out = usage.get("candidatesTokenCount", 0)
    t_think = usage.get("thoughtsTokenCount", 0)
    print(f"  [usage] model={model} in={t_in} out={t_out} thinking={t_think}")
    u = _budget["usage"].setdefault(model, {"calls": 0, "in": 0, "out": 0, "thinking": 0})
    u["calls"] += 1
    u["in"] += t_in
    u["out"] += t_out
    u["thinking"] += t_think


def call_gemini(prompt, api_key, json_output=False, model=None):
    """Call Gemini API with retry and exponential backoff on rate limits."""
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if json_output:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    url = GEMINI_URL if model is None else GEMINI_URL.replace(GEMINI_MODEL, model)
    if billing_alert.blocked():
        raise BillingRefused("Gemini refused payment earlier in this run (402)")
    check_budget(model or GEMINI_MODEL)
    for attempt in range(MAX_RETRIES):
        if billing_alert.simulate_402():  # tests: act as if Google answered 402
            response = requests.Response()
            response.status_code = 402
        else:
            response = requests.post(
                url,
                params={"key": api_key},
                json=body,
                timeout=180,  # Pro thinks before answering, so allow longer
            )
        if response.status_code == 402:  # credit ran out: stop all Gemini work this run
            _budget["note"] = "Gemini refused: 402 Payment Required"
            billing_alert.on_402(_budget["job"])
            raise BillingRefused("Gemini answered 402 Payment Required (credit ran out)")
        if response.status_code in (429, 503):
            wait = RATE_LIMIT_DELAY * (2 ** attempt)  # 5, 10, 20, 40, 80s
            label = "Rate limited" if response.status_code == 429 else "Service unavailable"
            print(f"  {label}, waiting {wait}s (attempt {attempt + 1}/{MAX_RETRIES})")
            if attempt == MAX_RETRIES - 1:  # say which limit it was (per minute, per day...)
                try:
                    err = response.json().get("error", {})
                    quota = [v.get("quotaId") for d in err.get("details", []) for v in d.get("violations", [])]
                    print(f"  Gemini says: {err.get('message', '')[:300]} {quota or ''}")
                except ValueError:
                    quota = []
                    print(f"  Gemini says: {response.text[:300]}")
                # Google's per-day request limit: stop the run cleanly; the rest waits for tomorrow
                if any("PerDay" in (q or "") for q in quota):
                    _budget["note"] = "Gemini's daily request limit reached"
                    raise BudgetExceeded("Gemini's daily request limit for this model is used up")
            time.sleep(wait)
            continue
        response.raise_for_status()
        data = response.json()
        log_usage(model or GEMINI_MODEL, data.get("usageMetadata", {}))
        billing_alert.on_success()
        return data["candidates"][0]["content"]["parts"][0]["text"]
    raise Exception("Rate limited after all retries")


def find_neodict(obj):
    """Recursively search a parsed JSON structure for the 'neodict' key."""
    if isinstance(obj, dict):
        if "neodict" in obj:
            return obj["neodict"]
        for v in obj.values():
            result = find_neodict(v)
            if result is not None:
                return result
    elif isinstance(obj, list):
        for item in obj:
            result = find_neodict(item)
            if result is not None:
                return result
    return None


def scrape_sense(spanish_word, english_translation):
    """Return (sense_ctx, trans_ctx) for the given translation.

    sense_ctx: contextEn from the sense group (e.g. "to be") → Sheet1 col F
    trans_ctx: contextEn from the specific translation (e.g. "height") → Sheet1 col G
    Returns ("", "") on any error or no match.
    """
    try:
        url = f"https://www.spanishdict.com/translate/{spanish_word}"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()

        marker = "window.SD_COMPONENT_DATA = "
        idx = resp.text.find(marker)
        if idx == -1:
            return ("", "")

        decoder = json.JSONDecoder()
        data, _ = decoder.raw_decode(resp.text, idx + len(marker))

        neodict = find_neodict(data)
        if not neodict:
            return ("", "")

        eng_lower = english_translation.lower().strip()
        for entry in neodict:
            for pos_group in entry.get("posGroups", []):
                for sense in pos_group.get("senses", []):
                    for trans in sense.get("translations", []):
                        t = trans.get("translation", "").lower().strip()
                        if not t:
                            continue
                        # 1. Exact match
                        if t == eng_lower:
                            return (sense.get("contextEn", ""), trans.get("contextEn", ""))
                        # 2. Sheet1 english is a prefix of SD translation
                        if t.startswith(eng_lower):
                            return (sense.get("contextEn", ""), trans.get("contextEn", ""))
                        # 3. SD translation is a prefix of Sheet1 english
                        if eng_lower.startswith(t):
                            return (sense.get("contextEn", ""), trans.get("contextEn", ""))
        return ("", "")
    except Exception:
        return ("", "")


def backfill_senses(service):
    """Fill Sheet1 col F (Sense) and col G (Trans Context) for rows that are missing them."""
    # Ensure headers exist
    execute_with_retry(
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={"valueInputOption": "RAW", "data": [
                {"range": "Sheet1!F1", "values": [["Sense"]]},
                {"range": "Sheet1!G1", "values": [["Trans Context"]]},
            ]},
        )
    )
    print("Wrote headers to Sheet1!F1 and G1")

    print("Reading Sheet1 (cols A:G)...")
    sheet1_rows = read_sheet(service, "Sheet1!A:G")

    if len(sheet1_rows) < 2:
        print("No data rows found.")
        return

    data_rows = sheet1_rows[1:]  # skip header
    total_words = len(data_rows)
    pending = []
    filled = 0

    for i, row in enumerate(data_rows):
        while len(row) < 7:
            row.append("")

        spanish   = row[1]
        english   = row[2]
        sense     = row[5]
        trans_ctx = row[6]

        if not spanish or (sense and trans_ctx):
            continue  # skip empty rows or rows where both cols are already filled

        sheet_row = i + 2
        print(f"[{i + 1}/{total_words}] {spanish} ({english}): ", end="", flush=True)

        sense_result, trans_result = scrape_sense(spanish, english)
        print(f"sense={sense_result or '—'}  trans_ctx={trans_result or '—'}")

        if sense_result and not sense:
            pending.append({"range": f"Sheet1!F{sheet_row}", "values": [[sense_result]]})
            filled += 1
        if trans_result and not trans_ctx:
            pending.append({"range": f"Sheet1!G{sheet_row}", "values": [[trans_result]]})
            filled += 1

        time.sleep(0.5)

        if len(pending) >= 20:
            execute_with_retry(
                service.spreadsheets().values().batchUpdate(
                    spreadsheetId=SPREADSHEET_ID,
                    body={"valueInputOption": "RAW", "data": pending},
                )
            )
            pending = []

    if pending:
        execute_with_retry(
            service.spreadsheets().values().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"valueInputOption": "RAW", "data": pending},
            )
        )

    print(f"\nDone! Filled {filled} cells.")


def backfill_trans_context(service):
    """Fill Sheet1 col G (Trans Context) for all rows where it is currently empty."""
    execute_with_retry(
        service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet1!G1",
            valueInputOption="RAW",
            body={"values": [["Trans Context"]]},
        )
    )
    print("Wrote 'Trans Context' header to Sheet1!G1")

    print("Reading Sheet1 (cols A:G)...")
    sheet1_rows = read_sheet(service, "Sheet1!A:G")

    if len(sheet1_rows) < 2:
        print("No data rows found.")
        return

    data_rows = sheet1_rows[1:]
    total_words = len(data_rows)
    pending = []
    filled = 0

    for i, row in enumerate(data_rows):
        while len(row) < 7:
            row.append("")

        spanish   = row[1]
        english   = row[2]
        trans_ctx = row[6]

        if not spanish or trans_ctx:
            continue  # skip empty rows or already-filled

        sheet_row = i + 2
        print(f"[{i + 1}/{total_words}] {spanish} ({english}): ", end="", flush=True)

        _, trans_result = scrape_sense(spanish, english)
        print(trans_result if trans_result else "(no match)")

        if trans_result:
            pending.append({"range": f"Sheet1!G{sheet_row}", "values": [[trans_result]]})
            filled += 1

        time.sleep(0.5)

        # Write immediately after the first match, then every 10 rows processed
        if pending and (filled == 1 or (i + 1) % 10 == 0):
            print(f"  Writing batch of {len(pending)} updates...")
            execute_with_retry(
                service.spreadsheets().values().batchUpdate(
                    spreadsheetId=SPREADSHEET_ID,
                    body={"valueInputOption": "RAW", "data": pending},
                )
            )
            pending = []

    if pending:
        print(f"  Writing final batch of {len(pending)} updates...")
        execute_with_retry(
            service.spreadsheets().values().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"valueInputOption": "RAW", "data": pending},
            )
        )

    print(f"\nDone! Filled {filled} trans context cells.")


def needs_generation(value):
    """Check if a cell value is empty or contains an error."""
    if not value or not value.strip():
        return True
    v = value.strip().upper()
    return v in ("#ERROR!", "#VALUE!", "#REF!", "#N/A", "#NAME?", "LOADING...")


# The "Redundant le:" line of the AI analysis: only these answers are kept
REDUNDANT_LE_ANSWERS = (
    "Redundant le: required.",
    "Redundant le: almost always in speech.",
    "Redundant le: optional.",
)

REDUNDANT_LE_INSTRUCTIONS = (
    "Redundant le: Most words get no Redundant le section. Include it only if, in "
    "this sense (read the English and the note), a PERSON normally appears as an "
    "indirect object: the person something is given to, told to, shown to, taken "
    "from, or who experiences it. Leave it out when the action is done to a thing "
    "(apagar la luz, podar el árbol), when the person is the direct object (urgir a "
    "alguien a actuar, castigar a alguien), when the note says no specific person is "
    "meant, and whenever you are unsure. Never write 'none'. When included, it says how "
    "often le is used when that person is also named with 'a + person'. Test: with a "
    "pronoun for the person, would you say le or lo/la? Only le gets this section "
    "(le presté el libro: yes; lo traicionó, la regañó, lo sobornó: no). Write exactly "
    "one of these, word for word:\n"
    "'Redundant le: required.' when le can't be left out: gustar-type verbs (A Juan le "
    "gusta el café) and taking something from a person (Le quitaron la cartera a Juan).\n"
    "'Redundant le: almost always in speech.' for giving, telling, showing, promising "
    "and similar verbs (Le dije la verdad a María), which formal writing sometimes "
    "leaves without le.\n"
    "'Redundant le: optional.' when le is common but often left out, especially in "
    "formal writing (Otorgaron el premio al ganador).\n"
    "This section is only about how often le appears. It does not make a verb "
    "gustar-type: in Grammatical context, call a verb gustar-type only when the thing "
    "is the grammatical subject and the person is the one affected (me gusta el café, "
    "me cuesta, te toca). A verb where someone does something to or for a person (dar, "
    "decir, quitar, prestar, refregar) is not gustar-type, and neither is urgir in the "
    "sense of urging someone to act. A person who is the direct object (arrullar al "
    "bebé, castigar a alguien: lo/la, not le) gets no Redundant le section.\n\n"
)


def clean_analysis(text):
    """Keep a "Redundant le:" line only as one of the allowed answers: tidy one
    that matches an answer apart from repeats or punctuation, drop any other."""
    answers = {a.split(":", 1)[1].strip(" .").lower(): a for a in REDUNDANT_LE_ANSWERS}
    out = []
    for para in text.split("\n\n"):
        stripped = para.strip()
        if stripped.lower().startswith("redundant le"):
            body = stripped
            while body.lower().startswith("redundant le"):
                body = body.split(":", 1)[1].strip() if ":" in body else ""
            answer = answers.get(body.strip(" .'\"").lower())
            if not answer:
                print(f"  Dropped unexpected line: {stripped[:80]!r}")
                continue
            para = answer
        out.append(para)
    return "\n\n".join(out)


GENDER_INSTRUCTIONS = (
    "Gender: (nouns only) Help the learner remember this noun's ending and gender: they "
    "often mix up which ending a noun has (tornillo or tornilla?). In one or two short "
    "sentences, give the reason it has this ending and gender where there is a real one: "
    "e.g. the Latin or other source word's own gender or ending, Greek -ma words being "
    "masculine (el problema), shortened words keeping the full word's gender (la foto, "
    "from fotografía), stressed a- taking el (el agua), Latin -tas/-tio giving feminine "
    "-dad/-ción. Only state a reason you are sure of; if it is simply conventional, say "
    "so. Then always add a short memory hook starting \"Mnemonic:\" that ties the word "
    "to its exact ending and gender, even for a regular -o or -a noun: e.g. a related "
    "word with the same ending that the learner may know, a vivid image, or a contrast "
    "with the wrong ending.\n\n"
)


def make_analysis_prompt(spanish_word, english=None, sense=None, pos=None):
    """Build the Gemini prompt for AI Analysis (Sheet2 col B). For nouns (pos starting
    with "noun"), adds a Gender section (new analyses only, Dec 2026)."""
    is_noun = (pos or "").strip().lower().startswith(("noun", "plural noun"))
    if sense:
        intro = (
            f"For the Spanish word \"{spanish_word}\" in the \"{sense}\" sense "
            f"(English: \"{english}\"), write the following sections.\n"
            f"Important: the Definition and Sample sentence must cover only this "
            f"specific sense — do not cover unrelated senses.\n\n"
        )
    else:
        intro = f"For the Spanish word \"{spanish_word}\", write the following sections:\n\n"
    return (
        intro +
        "Definition: Main definition(s) and usages. Ignore uncommon ones.\n\n"
        "Grammatical context: Flag only what is genuinely surprising or important to "
        "know — write 'Grammatical context: none.' if nothing is worth flagging, which "
        "is expected most of the time. If there is something to flag, state it in one "
        "short sentence, or two if two things genuinely matter. Do not mention things "
        "that are standard or expected — only note what would catch a learner off guard. "
        "Never list things that don't apply. The word as given may already show its "
        "structure (an attached pronoun such as -le, a preposition, or a parenthetical "
        "such as \"(algo a alguien)\"); do not restate what it already shows — flag what "
        "it hides. Mention a stem change or other conjugation irregularity only if you "
        "are certain of it; most verbs are regular, and spelling changes (c→qu, g→gu, "
        "z→c) are not irregularities. "
        "Things worth flagging: unexpected or meaning-changing gender (e.g. el problema, "
        "el/la capital); irregular plural; invariable adjective; gustar-type structure; "
        "preposition(s) the word takes; notable conjugation irregularities (not spelling "
        "changes that merely preserve pronunciation); defective usage; subjunctive "
        "trigger; transitive vs. intransitive when the distinction matters; preterite vs. "
        "imperfect meaning shift; reflexive vs. non-reflexive meaning split when -se "
        "creates a meaningfully different sense; notably colloquial, formal, literary, or "
        "vulgar register; primarily Spain or Latin America usage.\n\n"
        + REDUNDANT_LE_INSTRUCTIONS +
        "Sample sentence: One Spanish sentence only — no English translation.\n\n"
        "Root origin: Etymology.\n\n"
        + (GENDER_INSTRUCTIONS if is_noun else "") +
        "Related English words: Closest etymologically related English words (one to "
        "three). Define rare ones in parentheses. Explain non-obvious relationships "
        "or meaning/phonetic drift in parentheses. Write 'none' if none exist.\n\n"
        "Related Spanish words: Very common etymologically related Spanish words worth "
        "knowing. Define each in parentheses. Omit the section if none are worth noting.\n\n"
        "IMPORTANT formatting rules: Write in plain text only. No markdown — no bold, "
        "no headers, no bullet points, no numbered lists. Write in flowing prose. "
        "Be concise. Use section labels: \"Definition:\", \"Grammatical context:\", "
        "\"Redundant le:\" (only when it applies), "
        "\"Sample sentence:\", \"Root origin:\", "
        + ("\"Gender:\", " if is_noun else "") +
        "\"Related English words:\", "
        "\"Related Spanish words:\". Separate each "
        "section with a blank line. For the sample sentence, write only the Spanish "
        "sentence — no English translation."
    )


def make_other_translations_prompt(spanish, english, sense='', trans_ctx=''):
    """Build the Gemini prompt for Synonyms (Sheet2 col E)."""
    if sense and trans_ctx:
        sense_str = f' in the "{sense}" sense ({trans_ctx})'
    elif sense:
        sense_str = f' in the "{sense}" sense'
    elif trans_ctx:
        sense_str = f' in the "{trans_ctx}" context'
    else:
        sense_str = ''

    clarification = (
        f' The parenthetical/bracketed info{sense_str} is disambiguation — '
        f'it clarifies which sense of "{english}" we mean, not a second anchor. '
        f'"{english}" is the core concept.'
    ) if sense_str else ''
    # A region or register tag in the card's subtext ("(Mexico, colloquial)", "(Spain)",
    # "(general)", "esp. ...") describes the card's word; it is not a place to rate within
    tags = (
        " If that info includes a region or register tag such as \"(Mexico)\", \"(Spain)\", "
        "\"(Southern Cone)\", \"(informal)\", \"(general)\" or \"esp. ...\", it describes "
        f"\"{spanish}\" itself, not where the learner is: rate every entry for Spanish in "
        "general and say where each one is used. If \"" + spanish + "\" is regional, always "
        "include the widely used general word as a synonym."
    ) if sense_str else ''

    return (
        f"A Spanish learner wants to express \"{english}\" in Spanish.{clarification}{tags} "
        f"Produce a short translation guide covering \"{spanish}\" and its closest synonyms.\n\n"
        f"Always include \"{spanish}\" as the first entry. Then add 1 to 2 synonyms if "
        f"meaningful ones exist — skip this if there are none. A synonym must pass the "
        f"substitution test: you could swap it for \"{spanish}\" in a sentence and preserve "
        f"the core meaning. Domain overlap (e.g. eating and swallowing both involve food) "
        f"does not qualify. Common, everyday words only; no obscure or highly regional terms "
        f"unless there's genuinely nothing else.\n\n"
        f"For each entry, give a suitability rating (how natural and common it is for this "
        f"specific meaning of \"{english}\") and a plain-language note of 1–2 sentences:\n"
        f"  ★★★★★ the go-to word — natural and common\n"
        f"  ★★★★☆ very good fit, minor nuance or frequency difference\n"
        f"  ★★★☆☆ decent option, but notable register/regional/connotation gap\n"
        f"  ★★☆☆☆ possible but not ideal — formal, regional, or imprecise\n"
        f"  ★☆☆☆☆ rarely used or quite specialized for this meaning\n\n"
        f"For \"{spanish}\" itself, the note should say whether it's the natural default "
        f"and flag any important register or regional caveats. For synonyms, note when "
        f"you'd reach for them over \"{spanish}\".\n\n"
        "Format: plain text only, no markdown. One entry per line: "
        "\"- [stars] word: note\". Separate each entry with a blank line. "
        "Example: \"- ★★★★☆ engullir: Use when implying speed or greediness.\""
    )


def find_new_sheet1_rows(csv_rows, sheet1_rows):
    """
    CSV rows (one per saved SpanishDict meaning) that aren't in Sheet1 yet.

    A word can have several meanings, so a CSV row counts as already present
    when Sheet1 has the same Spanish word with:
      - the same English, or
      - the same date added (the same saved meaning, English edited in the sheet), or
      - the same part of speech, a date within a day (older rows were dated in
        UTC) and near-identical English ("work day" vs "working day").
    CSV columns: [Date Added, Spanish, English, Part of Speech, Popularity]
    """
    from difflib import SequenceMatcher

    def norm(v):
        return (v or "").strip().lower()

    existing = {}  # spanish -> [(english, date, pos)]
    for row in sheet1_rows[1:]:  # skip header
        row = row + [""] * (4 - len(row))
        if row[1].strip():
            existing.setdefault(norm(row[1]), []).append((norm(row[2]), parse_date(row[0]), norm(row[3])))

    def present(spanish, english, date, pos):
        for e_eng, e_date, e_pos in existing.get(spanish, []):
            if english == e_eng or (date != datetime.min and date == e_date):
                return True
            if (pos == e_pos and date != datetime.min and e_date != datetime.min
                    and abs((date - e_date).days) <= 1
                    and SequenceMatcher(None, english, e_eng).ratio() >= 0.75):
                return True
        return False

    new_rows = []
    for row in csv_rows:
        if len(row) < 3 or not row[1].strip():
            continue
        row4 = row + [""] * (4 - len(row))
        spanish, english, date, pos = norm(row[1]), norm(row[2]), parse_date(row[0]), norm(row4[3])
        if present(spanish, english, date, pos):
            continue
        existing.setdefault(spanish, []).append((english, date, pos))  # same meaning saved in two lists
        new_rows.append(row)
    return new_rows


# ---------------------------------------------------------------------------
# Inbox: free-form notes for words that aren't in SpanishDict
# ---------------------------------------------------------------------------
# One rough note per row in column A, in any form ("Loma: in between a
# mountain and a hill?", "To be down (for something): apuntarse", grammar
# patterns, ...). Each night Gemini turns new notes into a standard Sheet1
# entry, which then gets the usual sense, AI analysis and review in Sheets.

INBOX_SHEET = "Inbox"
# Column E keeps the note text as processed, so editing a note re-processes it
INBOX_HEADER = ["Note", "Added as", "Flag", "Processed", "Processed note"]
INBOX_MAX_PER_RUN = 50


# How this learner's cards are written: the conventions worked out by hand, given to
# Gemini so new cards come out the same way.
# The learner's card style: one file read by every Gemini prompt that writes or reshapes
# cards (Inbox notes here, the nightly le/shape check in le_check.py). Edit it there.
CARD_STYLE = (Path(__file__).parent / "card_style.md").read_text(encoding="utf-8").strip()


def make_inbox_prompt(note):
    return f"""You turn a Spanish learner's vocabulary note into one flashcard, written in their card style.

The note was typed quickly. Spanish and English may be in either order, separated by
":", "=", "-" or nothing. The learner may be unsure ("???", "?") or simply wrong. It may
be a single word, an idiom, a phrase, or a grammar pattern.

Note: {note!r}

Return JSON with exactly these keys:
- "spanish": the card's Spanish, in the card style below. Idioms in their usual
  citation form (e.g. "no tener pelos en la lengua"). For grammar patterns, a short
  template in Spanish, e.g. "llevar + [tiempo] + gerundio".
- "english": ONE concise, natural English equivalent in the card style below (never two
  glosses joined by ";"), like a dictionary headword
  ("to take a dip", "hill"). For grammar patterns, the English template
  ("to have been doing (for [time])"). If the note draws a distinction or nuance
  (often why the learner wrote it: telling near-synonyms apart), keep it here in a
  short parenthetical, e.g. "to delay (take longer than expected)" vs "to delay (make
  late, set back)", so the card is distinguishable from a plain dictionary entry.
- "part_of_speech": one of: noun (M), noun (F), adjective, adverb, transitive verb,
  intransitive verb, pronominal verb, reflexive verb, phrase, conjunction, preposition,
  interjection, grammar pattern.
- "sense": a 2-6 word English gloss (English only, never Spanish: it is shown on the
  English side of the card) that pins down which meaning this is (e.g. "small
  rounded hill", "to remove by force", "Caribbean usage"). Must add information beyond
  "english"; never repeat it. "" if nothing to add. Never a grammar hint such as
  'used with "con"' or 'used with adjectives': prepositions belong in "spanish".
- "flag": "" unless the learner's note has a real problem. Only flag when: their Spanish
  is wrong or doesn't mean what they wrote (e.g. an idiom that needs "no"), their Spanish
  is grammatical but not what native speakers would normally say for that meaning (give
  the usual expression), the word is vulgar or strongly regional, or the meaning they
  wrote is off. Do NOT flag when you merely reworded the English or standardized the form.
  One or two short, accurate sentences; don't overstate what the learner's version means.

Choose the Spanish a native speaker would actually use for the meaning the learner
intended, not a literal translation of the English (e.g. "I can't wait" -> "tener muchas
ganas (de algo)" or "no ver la hora (de algo)", not "no poder esperar"). If the learner's
own Spanish is natural for that meaning, keep it. Prefer neutral, widely understood
Spanish.

{CARD_STYLE}"""


def inbox_duplicate(entry, sheet1_rows):
    """Sheet1 already has exactly this card: same Spanish and same English (the
    card's identity in the app). Anything else is kept: an Inbox note is usually
    written on purpose, often to capture nuance a plain entry lacks."""
    spanish, english = entry["spanish"].strip().lower(), entry["english"].strip().lower()
    for row in sheet1_rows[1:]:
        row = row + [""] * (3 - len(row))
        if row[1].strip().lower() == spanish and row[2].strip().lower() == english:
            return f"{row[1].strip()}: {row[2].strip()}"
    return None


def interpret_inbox_note(note, api_key):
    raw = call_gemini(make_inbox_prompt(note), api_key, json_output=True)
    entry = json.loads(raw)
    if isinstance(entry, list):
        entry = entry[0]
    out = {k: str(entry.get(k, "") or "").strip() for k in ("spanish", "english", "part_of_speech", "sense", "flag")}
    # The note shows on the English side of the card: never let Spanish into it
    stems = {w[:5] for w in re.findall(r"[\wáéíóúüñ]+", out["spanish"].lower())
             if len(w) > 4 and w not in ("alguien",)}
    sense_words = re.findall(r"[\wáéíóúüñ]+", out["sense"].lower())
    spanish_only = {"el", "los", "las", "que", "del", "una", "por", "para", "yo", "está", "algo", "alguien"}
    if (re.search(r"[áéíóúñ¿¡]", out["sense"]) or any(w[:5] in stems for w in sense_words if len(w) > 4)
            or spanish_only & set(sense_words)):
        out["sense"] = ""
    # A fully spelled-out note ("spanish = english. Note under the English: subtext",
    # the form Claude writes after agreeing a card with the learner) is kept word for
    # word: Gemini only supplies the part of speech and any flag
    exact = exact_inbox_card(note)
    if exact:
        out.update(exact)
    if not out["spanish"] or not out["english"]:
        raise ValueError(f"incomplete entry: {raw[:200]}")
    return out


EXACT_NOTE = re.compile(r"^\s*(?P<spanish>.+?)\s+=\s+(?P<english>.+?)\.\s*Note under the English:\s*(?P<sense>.+?)\.?\s*$", re.S)


def exact_inbox_card(note):
    """{spanish, english, sense} from a note in the exact form
    "spanish = english. Note under the English: subtext", else None."""
    m = EXACT_NOTE.match(note or "")
    return {k: m.group(k).strip() for k in ("spanish", "english", "sense")} if m else None


def ensure_inbox_sheet(service):
    meta = execute_with_retry(service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title"))
    if any(sh["properties"]["title"] == INBOX_SHEET for sh in meta.get("sheets", [])):
        return
    print(f"Creating {INBOX_SHEET} sheet...")
    execute_with_retry(service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": INBOX_SHEET}}}]},
    ))
    execute_with_retry(service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID, range=f"{INBOX_SHEET}!A1:E1",
        valueInputOption="RAW", body={"values": [INBOX_HEADER]},
    ))


def replace_inbox_notes(pairs):
    """Replace notes not yet processed: pairs "old note => new note", ";"-separated."""
    service = get_sheets_service()
    rows = read_sheet(service, f"{INBOX_SHEET}!A:D")
    updates = []
    for pair in [p for p in pairs.split(";") if "=>" in p]:
        old, new = (x.strip() for x in pair.split("=>", 1))
        hits = [i for i, r in enumerate(rows[1:], start=2) if r and r[0].strip() == old]
        if not hits:
            print(f"Not found in the Inbox: {old}")
            continue
        i = hits[-1]
        if len(rows[i - 1]) > 3 and rows[i - 1][3].strip():
            print(f"Already turned into a card (row {i}), not changed: {old}")
            continue
        updates.append({"range": f"{INBOX_SHEET}!A{i}", "values": [[new]]})
        print(f"Row {i}: {old}\n     -> {new}")
    if updates:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": updates}))
    print(f"Replaced {len(updates)} notes")


def add_inbox_notes(notes):
    """Append notes (";"-separated) to the Inbox tab; the nightly sync turns them into cards."""
    notes = [n.strip() for n in notes.split(";") if n.strip()]
    if not notes:
        print("No notes given")
        sys.exit(1)
    service = get_sheets_service()
    ensure_inbox_sheet(service)
    existing = {(r[0].strip().lower() if r else "") for r in read_sheet(service, f"{INBOX_SHEET}!A:A")[1:]}
    new = [n for n in notes if n.lower() not in existing]
    for n in notes:
        print(("Adding: " if n in new else "Already in the Inbox: ") + n)
    if new:
        execute_with_retry(service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID, range=f"{INBOX_SHEET}!A:A", valueInputOption="RAW",
            insertDataOption="INSERT_ROWS", body={"values": [[n] for n in new]},
        ))
    print(f"Added {len(new)} notes; they become cards on the next nightly sync.")


APP_INBOX_KEY = "__inbox_queue__"


def import_app_inbox(service):
    """Notes saved with the app's "+ Inbox" button wait in the sync store's
    "__inbox_queue__" record ({id, text, t, imported}); copy the new ones into the
    Inbox tab and mark them imported. Never blocks the rest of the run."""
    try:
        from card_tools import fetch_store, record_parts, write_record
        keys, entries = record_parts(fetch_store(), APP_INBOX_KEY)
        new = [e for e in entries if isinstance(e, dict) and (e.get("text") or "").strip() and not e.get("imported")]
        if not new:
            return
        existing = {(r[0].strip().lower() if r else "") for r in read_sheet(service, f"{INBOX_SHEET}!A:A")[1:]}
        rows = []
        for e in new:
            text = e["text"].strip()
            if text.lower() not in existing:
                rows.append([text])
                existing.add(text.lower())
            print(f"  From the app: {text}")
        if rows:
            execute_with_retry(service.spreadsheets().values().append(
                spreadsheetId=SPREADSHEET_ID, range=f"{INBOX_SHEET}!A:A", valueInputOption="RAW",
                insertDataOption="INSERT_ROWS", body={"values": rows},
            ))
        now = int(time.time() * 1000)
        for e in new:
            e["imported"] = now
        write_record(APP_INBOX_KEY, entries, len(keys))
        print(f"Inbox: {len(rows)} notes added from the app")
    except Exception as e:
        print(f"  Couldn't import notes saved in the app ({e}); they stay queued for tomorrow")


def process_inbox(service, api_key, dry_run=False, notes=None):
    """
    Turn new Inbox notes into Sheet1 rows. With dry_run, print the entries
    instead of writing anything (notes may then be passed in directly).
    """
    if notes is None:
        ensure_inbox_sheet(service)
        if not dry_run:
            import_app_inbox(service)
        rows = read_sheet(service, f"{INBOX_SHEET}!A:E")
        pending, backfill = [], [{"range": f"{INBOX_SHEET}!E1", "values": [[INBOX_HEADER[4]]]}]
        for i, row in enumerate(rows[1:], start=2):  # sheet row numbers, after header
            row = row + [""] * (5 - len(row))
            note, processed, processed_note = row[0].strip(), row[3].strip(), row[4].strip()
            if not note:
                continue
            if not processed:
                pending.append((i, note))
            elif not processed_note:  # processed before column E existed
                backfill.append({"range": f"{INBOX_SHEET}!E{i}", "values": [[note]]})
            elif note != processed_note:  # edited since: process again
                pending.append((i, note))
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": backfill}))
    else:
        pending = [(None, n) for n in notes]
    if not pending:
        print("Inbox: nothing new")
        return
    pending = pending[:INBOX_MAX_PER_RUN]
    print(f"Inbox: {len(pending)} new notes")

    sheet1_rows = read_sheet(service, "Sheet1!A:E") if service else [["header"]]
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    new_sheet1, inbox_updates = [], []
    for sheet_row, note in pending:
        try:
            e = interpret_inbox_note(note, api_key)
        except BudgetExceeded as ex:  # leave the rest for tomorrow
            print(f"  Stopping inbox: {ex}")
            break
        except Exception as ex:
            print(f"  could not interpret {note!r}: {ex}")
            if sheet_row:
                inbox_updates.append({"range": f"{INBOX_SHEET}!C{sheet_row}",
                                      "values": [["Couldn't interpret yet; will retry tonight"]]})
            continue
        row = [today, e["spanish"], e["english"], e["part_of_speech"], ""]
        added_as = f"{e['spanish']}: {e['english']}" + (f" ({e['sense']})" if e["sense"] else "")
        existing = inbox_duplicate(e, sheet1_rows)
        if existing:
            added_as = ""
            e["flag"] = (f"Not added: exact duplicate of {existing}. "
                         "Edit the note (e.g. add nuance) and it will be processed again.")
        else:
            new_sheet1.append(row + [e["sense"], ""])
            sheet1_rows.append(row)  # so a repeated note in the same batch is caught
        print(f"  {note!r}\n    -> {added_as}  [{e['part_of_speech']}]" + (f"\n    flag: {e['flag']}" if e["flag"] else ""))
        if sheet_row:
            inbox_updates.append({"range": f"{INBOX_SHEET}!B{sheet_row}:E{sheet_row}",
                                  "values": [[added_as, e["flag"], today, note]]})
        time.sleep(0.5)

    if dry_run:
        print(f"Dry run: would add {len(new_sheet1)} rows to Sheet1")
        return
    if new_sheet1:
        execute_with_retry(service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID, range="Sheet1!A1", valueInputOption="RAW",
            insertDataOption="INSERT_ROWS", body={"values": new_sheet1},
        ))
        print(f"Inbox: added {len(new_sheet1)} rows to Sheet1")
    if inbox_updates:
        execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID, body={"valueInputOption": "RAW", "data": inbox_updates},
        ))


def sync_csv_to_sheet1(service):
    """Sync new words from the CSV to Sheet1, appending any missing entries."""
    if not CSV_FILE.exists():
        print(f"CSV file not found: {CSV_FILE}")
        return

    # Read CSV
    with open(CSV_FILE, encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        csv_header = next(reader)
        csv_rows = list(reader)

    # Read current Sheet1
    sheet1_rows = read_sheet(service, "Sheet1!A:E")
    new_rows = find_new_sheet1_rows(csv_rows, sheet1_rows)

    if not new_rows:
        print("Sheet1 is up to date with CSV")
        return

    # Track where new rows will land (header = row 1, existing data fills rows 2..N)
    first_new_sheet_row = len(sheet1_rows) + 1  # 1-indexed

    print(f"Adding {len(new_rows)} new words to Sheet1...")
    execute_with_retry(
        service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet1!A1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": new_rows},
        )
    )
    print(f"Synced {len(new_rows)} new words to Sheet1")

    # Scrape sense + trans context for newly added rows
    print("Scraping senses for new words...")
    context_updates = []
    for idx, row in enumerate(new_rows):
        spanish = row[1] if len(row) > 1 else ""
        english = row[2] if len(row) > 2 else ""
        if not spanish or not english:
            continue
        sense_ctx, trans_ctx = scrape_sense(spanish, english)
        print(f"  {spanish}: sense={sense_ctx or '—'}  trans_ctx={trans_ctx or '—'}")
        sheet_row = first_new_sheet_row + idx
        if sense_ctx:
            context_updates.append({"range": f"Sheet1!F{sheet_row}", "values": [[sense_ctx]]})
        if trans_ctx:
            context_updates.append({"range": f"Sheet1!G{sheet_row}", "values": [[trans_ctx]]})
        time.sleep(0.5)

    if context_updates:
        execute_with_retry(
            service.spreadsheets().values().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"valueInputOption": "RAW", "data": context_updates},
            )
        )


def main():
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key:
        print("Error: GEMINI_API_KEY environment variable not set")
        sys.exit(1)

    print("Authenticating with Google Sheets API...")
    service = get_sheets_service()
    if not _budget["job"]:
        start_budget(service, "nightly sync")

    ensure_sheet_capacity(service, ["Sheet1", "Sheet2"])

    print("Syncing CSV to Sheet1...")
    sync_csv_to_sheet1(service)

    print("Processing Inbox notes...")
    try:
        process_inbox(service, gemini_key)
    except Exception as e:  # never block the rest of the nightly run
        print(f"  Inbox processing failed: {e}")

    print("Sorting and formatting Sheet1...")
    sort_sheets(service)

    print("Reading Sheet1...")
    sheet1_rows = read_sheet(service, "Sheet1!A:G")

    print("Reading Sheet2...")
    sheet2_rows = read_sheet(service, "Sheet2!A:E")

    # Sheet1: [Date Added, Spanish, English, POS, Popularity]
    # Sheet2: [?, AI Analysis, Reviewed, ?, Other Translations]

    if len(sheet1_rows) < 2:
        print("No data in Sheet1")
        return

    # Find rows that need generation (skip header at index 0)
    # Sheet2 has no header row, so Sheet2[i-1] pairs with Sheet1[i].
    # Sheet2 spreadsheet row number = i (1-indexed, since no header offset).
    words_to_process = []
    for i in range(1, len(sheet1_rows)):
        s1_row = sheet1_rows[i]
        s2_row = sheet2_rows[i] if i < len(sheet2_rows) else []

        # Pad rows to expected width
        while len(s1_row) < 7:
            s1_row.append("")
        while len(s2_row) < 5:
            s2_row.append("")

        spanish   = s1_row[1]  # Sheet1 col B
        english   = s1_row[2]  # Sheet1 col C
        sense     = s1_row[5]  # Sheet1 col F
        trans_ctx = s1_row[6]  # Sheet1 col G

        if not spanish:
            continue

        need_analysis = needs_generation(s2_row[1])  # Sheet2 col B
        need_other = needs_generation(s2_row[4])  # Sheet2 col E

        if need_analysis or need_other:
            words_to_process.append(
                {
                    "sheet1_row": i + 1,  # 1-indexed Sheet1 row (has header)
                    "sheet2_row": i + 1,  # 1-indexed Sheet2 row (header at row 1)
                    "spanish": spanish,
                    "english": english,
                    "sense": sense,
                    "trans_ctx": trans_ctx,
                    "pos": s1_row[3],
                    "need_analysis": need_analysis,
                    "need_other": need_other,
                }
            )

    print(f"Found {len(words_to_process)} words needing analysis")

    if not words_to_process:
        print("Nothing to do!")
        return

    n_calls = sum(w["need_analysis"] + w["need_other"] for w in words_to_process)
    if not preflight(n_calls, f"Analysis of {len(words_to_process)} words"):
        return

    # Process each word, writing in batches to preserve progress
    BATCH_SIZE = 10
    pending_updates = []
    total_written = 0

    try:
        for idx, word in enumerate(words_to_process):
            s2_row    = word["sheet2_row"]
            spanish   = word["spanish"]
            english   = word["english"]
            sense     = word["sense"]
            trans_ctx = word.get("trans_ctx", "")

            print(f"[{idx + 1}/{len(words_to_process)}] Processing: {spanish} ({english})")

            if word["need_analysis"]:
                try:
                    result = clean_analysis(call_gemini(
                        make_analysis_prompt(spanish, english, sense, word.get("pos")), gemini_key))
                    pending_updates.append({"range": f"Sheet2!B{s2_row}", "values": [[result]]})
                    print(f"  Analysis generated ({len(result)} chars)")
                except BudgetExceeded:
                    raise
                except Exception as e:
                    print(f"  Analysis failed: {e}")
                time.sleep(RATE_LIMIT_DELAY)

            if word["need_other"]:
                try:
                    result = call_gemini(
                        make_other_translations_prompt(spanish, english, sense, trans_ctx), gemini_key
                    )
                    pending_updates.append({"range": f"Sheet2!E{s2_row}", "values": [[result]]})
                    print(f"  Other translations generated ({len(result)} chars)")
                except BudgetExceeded:
                    raise
                except Exception as e:
                    print(f"  Other translations failed: {e}")
                time.sleep(RATE_LIMIT_DELAY)

            # Write first word immediately, then batch the rest
            if idx == 0 or len(pending_updates) >= BATCH_SIZE:
                print(f"  Writing batch of {len(pending_updates)} updates...")
                execute_with_retry(
                    service.spreadsheets().values().batchUpdate(
                        spreadsheetId=SPREADSHEET_ID,
                        body={"valueInputOption": "RAW", "data": pending_updates},
                    )
                )
                total_written += len(pending_updates)
                pending_updates = []
    except BudgetExceeded as e:
        print(f"Stopping: {e}. The rest waits for tomorrow.")

    # Write any remaining updates
    if pending_updates:
        print(f"Writing final batch of {len(pending_updates)} updates...")
        execute_with_retry(
            service.spreadsheets().values().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"valueInputOption": "RAW", "data": pending_updates},
            )
        )
        total_written += len(pending_updates)

    print(f"Done! Wrote {total_written} updates total.")


def sort_sheets(service):
    """Sort Sheet1 and Sheet2 together: unreviewed on top (newest first), reviewed below."""
    print("\nSorting sheets...")

    # Get Sheet2's numeric sheetId for data validation requests
    spreadsheet = execute_with_retry(service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID))
    sheet2_id = next(
        s["properties"]["sheetId"]
        for s in spreadsheet["sheets"]
        if s["properties"]["title"] == "Sheet2"
    )

    sheet1_rows = read_sheet(service, "Sheet1!A:G")
    sheet2_rows = read_sheet(service, "Sheet2!A:E")

    if len(sheet1_rows) < 2:
        return

    header1 = sheet1_rows[0]
    header2 = sheet2_rows[0] if sheet2_rows else []

    # Pair data rows, skipping empty rows (no Spanish word in Sheet1 col B).
    # Both sheets have a header row, so Sheet2[i] corresponds to Sheet1[i].
    pairs = []
    max_rows = max(len(sheet1_rows), len(sheet2_rows))
    for i in range(1, max_rows):
        s1 = sheet1_rows[i] if i < len(sheet1_rows) else []
        s2 = sheet2_rows[i] if i < len(sheet2_rows) else []
        while len(s1) < 7:
            s1.append("")
        while len(s2) < 5:
            s2.append("")
        if not s1[1].strip():
            continue
        pairs.append((s1, s2))

    # Sort: unreviewed first (newest date first), then reviewed (newest date first).
    # Use parse_date() to handle both M/D/YYYY and YYYY-MM-DD formats correctly.
    unreviewed = [(s1, s2) for s1, s2 in pairs if s2[2].strip().upper() != "TRUE"]
    reviewed = [(s1, s2) for s1, s2 in pairs if s2[2].strip().upper() == "TRUE"]
    unreviewed.sort(key=lambda p: parse_date(p[0][0]), reverse=True)
    reviewed.sort(key=lambda p: parse_date(p[0][0]), reverse=True)
    pairs = unreviewed + reviewed

    if not pairs:
        print("No data rows to sort")
        return

    # What the app shows: subtexts edited in the app (display edits) go into Sheet1's
    # Sense column, so Sheet2 shows them too; an edited Spanish or English (which can't
    # change in the sheet: it's the card's identity) gets an "App shows:" line in Sheet2
    try:
        from card_tools import card_id, fetch_store, record_parts
        shown = {e["id"]: e for e in record_parts(fetch_store(), "__display__")[1] if e.get("id")}
    except Exception as e:
        print(f"  Couldn't read the app's card edits ({e}); the sheet keeps its own text")
        shown = {}
    app_line = {}
    copied = 0
    for s1, _ in pairs:
        e = shown.get(card_id(s1[1], s1[2])) if shown else None
        if not e:
            continue
        if e.get("sense") and e["sense"] != s1[5]:
            s1[5] = e["sense"]
            copied += 1
        sp, en = e.get("spanish") or s1[1], e.get("english") or s1[2]
        if (sp, en) != (s1[1], s1[2]):
            app_line[id(s1)] = f"App shows: {sp} = {en}"
    if shown:
        print(f"  App subtexts copied into the sheet: {copied}; cards with an 'App shows' line: {len(app_line)}")

    n_rows = len(pairs)
    last_row = n_rows + 1  # last data row number (1-indexed, since data starts at row 2)

    # Clear data rows only (preserve header row 1 in both sheets).
    execute_with_retry(
        service.spreadsheets().values().clear(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet1!A2:G10000",
        )
    )
    execute_with_retry(
        service.spreadsheets().values().clear(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet2!A2:E10000",
        )
    )

    all_s1 = [[normalize_date(p[0][0])] + p[0][1:] for p in pairs]

    execute_with_retry(
        service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet1!A2",
            valueInputOption="RAW",
            body={"values": all_s1},
        )
    )

    # Write all Sheet2 columns in one atomic call to prevent partial-write misalignment.
    # Col A formula + col C "TRUE"/"FALSE" need USER_ENTERED so they evaluate correctly.
    # AI text in cols B/D/E is very unlikely to start with "=" so USER_ENTERED is safe.
    # Sheet2 data starts at row 2 (has header). Sheet1 data starts at row 2 (has header).
    def make_col_a(s1, date_str):
        spanish = s1[1] if len(s1) > 1 else ''
        english = s1[2] if len(s1) > 2 else ''
        pos     = s1[3] if len(s1) > 3 else ''
        pop     = s1[4] if len(s1) > 4 else ''
        sense     = s1[5] if len(s1) > 5 else ''
        trans_ctx = s1[6] if len(s1) > 6 else ''
        line1     = f'{spanish}: {english} ({sense})' if sense else f'{spanish}: {english}'
        if trans_ctx:
            line1 += f' [{trans_ctx}]'
        extra = f'\n\n{app_line[id(s1)]}' if id(s1) in app_line else ''
        return f'{line1}{extra}\n\n{date_str}\n\nPOS: {pos}\n\nPop: {pop}'

    all_s2 = [
        [
            make_col_a(p[0], normalize_date(p[0][0])),           # col A: plain text summary
            p[1][1],                                              # col B: AI analysis
            "TRUE" if p[1][2].strip().upper() == "TRUE" else "FALSE",  # col C: checkbox
            p[1][3],                                              # col D: review date
            p[1][4],                                              # col E: other translations
        ]
        for i, p in enumerate(pairs)
    ]

    execute_with_retry(
        service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range="Sheet2!A2",
            valueInputOption="USER_ENTERED",
            body={"values": all_s2},
        )
    )

    # Re-apply checkbox data validation to Sheet2 col C for all data rows.
    # Values.clear() and values.update() only affect cell values, not formatting/validation.
    # After a sort, rows shift positions so validation from old positions no longer matches.
    execute_with_retry(
        service.spreadsheets().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={"requests": [{
                "setDataValidation": {
                    "range": {
                        "sheetId": sheet2_id,
                        "startRowIndex": 1,        # 0-based; row 2 (skip header)
                        "endRowIndex": n_rows + 1,
                        "startColumnIndex": 2,     # col C
                        "endColumnIndex": 3,
                    },
                    "rule": {
                        "condition": {"type": "BOOLEAN"},
                        "showCustomUi": True,
                    },
                }
            }]},
        )
    )

    print(f"Sorted: {len(unreviewed)} unreviewed on top, {len(reviewed)} reviewed below")


def sort_only():
    """Sync CSV to Sheet1, normalize dates, and sort — without touching Sheet2 AI content."""
    service = get_sheets_service()
    ensure_sheet_capacity(service, ["Sheet1", "Sheet2"])
    print("Syncing CSV to Sheet1...")
    sync_csv_to_sheet1(service)
    print("Sorting and formatting Sheet1...")
    sort_sheets(service)
    print("Done.")


def regenerate_synonyms():
    """Clear Sheet2 col E (synonyms) and regenerate with the improved prompt."""
    service = get_sheets_service()
    start_budget(service, "regenerate other translations")
    if not preflight(max(len(read_sheet(service, "Sheet1!B:B")) - 1, 0), "Regenerating all other translations"):
        sys.exit(1)
    print("Clearing Sheet2 col E (synonyms)...")
    execute_with_retry(
        service.spreadsheets().values().clear(
            spreadsheetId=SPREADSHEET_ID,
            body={},
            range="Sheet2!E2:E10000",
        )
    )
    print("Cleared. Running regeneration...")
    main()


def regenerate_analysis(words, preview=False, model=None):
    """Rewrite the AI analysis (Sheet2 col B) of one or more words (";"-separated),
    matched on Sheet1's Spanish column (case-insensitive). Doesn't sort or touch
    anything else. With preview, prints the new analysis without writing it."""
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key:
        print("Error: GEMINI_API_KEY environment variable not set")
        sys.exit(1)
    if model == "list":  # print the models this key can use, then stop
        res = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                           params={"key": gemini_key, "pageSize": 1000}, timeout=60)
        res.raise_for_status()
        for m in res.json().get("models", []):
            if "generateContent" in m.get("supportedGenerationMethods", []):
                print(m["name"].removeprefix("models/"))
        return
    service = get_sheets_service()
    sheet1_rows = read_sheet(service, "Sheet1!A:G")
    sheet2_rows = read_sheet(service, "Sheet2!A:A")
    targets = [w.strip().lower() for w in words.split(";") if w.strip()]
    matches = [i for i in range(1, len(sheet1_rows))
               if len(sheet1_rows[i]) > 1 and sheet1_rows[i][1].strip().lower() in targets]
    found = {sheet1_rows[i][1].strip().lower() for i in matches}
    for t in targets:
        if t not in found:
            print(f"No Sheet1 row has Spanish = {t!r}")
    if not matches:
        sys.exit(1)
    start_budget(service, "regenerate analysis" + (" (preview)" if preview else ""))
    if not preflight(len(matches), f"Regenerating {len(matches)} " + ("analysis" if len(matches) == 1 else "analyses"), model):
        sys.exit(1)
    for i in matches:
        row = sheet1_rows[i] + [""] * (7 - len(sheet1_rows[i]))
        spanish, english, sense = row[1], row[2], row[5]
        # Sheet2 row i+1 pairs with Sheet1 row i+1; its col A label starts with the word
        label = sheet2_rows[i][0] if i < len(sheet2_rows) and sheet2_rows[i] else ""
        if not label.lower().startswith(spanish.strip().lower()):
            print(f"Sheet2 row {i + 1} is {label[:60]!r}, not {spanish!r}; not writing")
            sys.exit(1)
        print(f"\n===== {spanish} ({english}){' [preview]' if preview else ''}, Sheet2 row {i + 1}")
        result = clean_analysis(call_gemini(make_analysis_prompt(spanish, english, sense), gemini_key, model=model))
        if preview:
            print(result)
            time.sleep(RATE_LIMIT_DELAY)
            continue
        execute_with_retry(
            service.spreadsheets().values().update(
                spreadsheetId=SPREADSHEET_ID,
                range=f"Sheet2!B{i + 1}",
                valueInputOption="RAW",
                body={"values": [[result]]},
            )
        )
        print(result)


def full_regenerate():
    """Clear all Sheet2 col B (analysis) and col E (other translations) and regenerate from scratch.

    Use this after fixing sort_sheets bugs to wipe stale/scrambled AI data and
    regenerate everything correctly aligned.
    """
    service = get_sheets_service()
    start_budget(service, "full regenerate")
    if not preflight(2 * max(len(read_sheet(service, "Sheet1!B:B")) - 1, 0), "Regenerating every analysis"):
        sys.exit(1)
    print("Clearing Sheet2 col B (AI analysis) and col E (other translations)...")
    execute_with_retry(
        service.spreadsheets().values().batchClear(
            spreadsheetId=SPREADSHEET_ID,
            body={"ranges": ["Sheet2!B2:B10000", "Sheet2!E2:E10000"]},
        )
    )
    print("Cleared. Running full regeneration...")
    main()


def repair_sheet2_offset():
    """Fix the 1-row data offset in Sheet2.

    Sheet2's content columns (B:E) are shifted 1 row up relative to Sheet1.
    This inserts a blank row at Sheet2 row 2 so every word's data lines up
    with the correct Sheet1 row again.  Run once, then re-run normally to
    regenerate the missing analysis for the first word.
    """
    service = get_sheets_service()

    # Get Sheet2's numeric sheetId (required for insertDimension)
    spreadsheet = service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()
    sheet2_id = next(
        s['properties']['sheetId']
        for s in spreadsheet['sheets']
        if s['properties']['title'] == 'Sheet2'
    )

    print("Inserting blank row at Sheet2 row 2 to fix 1-row offset...")
    execute_with_retry(
        service.spreadsheets().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={"requests": [{
                "insertDimension": {
                    "range": {
                        "sheetId": sheet2_id,
                        "dimension": "ROWS",
                        "startIndex": 1,  # 0-based → inserts before row 2
                        "endIndex": 2,
                    },
                    "inheritFromBefore": False,
                }
            }]},
        )
    )
    print("Done. Sheet2 data is now aligned with Sheet1.")
    print("The first vocabulary word has blank Sheet2 data — run analyze_vocab.py normally to fill it in.")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if sys.argv[1] == "--repair-offset":
            repair_sheet2_offset()
        elif sys.argv[1] == "--full-regenerate":
            full_regenerate()
        elif sys.argv[1] == "--sort-only":
            sort_only()
        elif sys.argv[1] == "--backfill-senses":
            backfill_senses(get_sheets_service())
        elif sys.argv[1] == "--backfill-trans-context":
            backfill_trans_context(get_sheets_service())
        elif sys.argv[1] == "--regenerate-synonyms":
            regenerate_synonyms()
        elif sys.argv[1] == "--inbox-preview" and len(sys.argv) > 2:
            # Show how notes ("|"-separated) would become cards; writes nothing
            process_inbox(None, os.environ.get("GEMINI_API_KEY"), dry_run=True,
                          notes=[n.strip() for n in sys.argv[2].split("|") if n.strip()])
        elif sys.argv[1] == "--replace-inbox" and len(sys.argv) > 2:
            replace_inbox_notes(sys.argv[2])
        elif sys.argv[1] == "--add-inbox" and len(sys.argv) > 2:
            add_inbox_notes(sys.argv[2])
        elif sys.argv[1] == "--regenerate-analysis" and len(sys.argv) > 2:
            model = next((a.split("=", 1)[1] for a in sys.argv[3:] if a.startswith("--model=")), None)
            regenerate_analysis(sys.argv[2], preview="--preview" in sys.argv[3:], model=model or None)
        else:
            print(f"Unknown argument: {sys.argv[1]}")
            sys.exit(1)
    else:
        main()
