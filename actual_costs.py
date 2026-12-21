#!/usr/bin/env python3
"""
Actual Gemini costs from the Cloud Billing export

Reads the daily Gemini API cost from the BigQuery billing export and writes it to
the sheet's "Actual costs" tab, which the app's Costs page shows next to its own
estimates (the Usage tab). Billing data arrives with a delay of about a day and
is revised for a few days after, so the last 60 days are rewritten each run.

Uses the same service account as the Sheets work (GOOGLE_SHEETS_CREDENTIALS); it
needs BigQuery Data Viewer on the export dataset and BigQuery Job User on the project.
"""

import json
import os
import sys
from datetime import datetime

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

from analyze_vocab import EASTERN, SPREADSHEET_ID, execute_with_retry, get_sheets_service

BILLING_PROJECT = "project-82a20d92-6a00-431d-b65"
BILLING_DATASET = "billing_export"
ACTUAL_SHEET = "Actual costs"
ACTUAL_HEADER = ["Date (ET)", "Cost (USD)", "Credits (USD)", "Net cost (USD)", "Currency", "Updated (ET)"]
BQ = "https://bigquery.googleapis.com/bigquery/v2"


def bigquery_session():
    creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS")
    if not creds_json:
        sys.exit("Error: GOOGLE_SHEETS_CREDENTIALS environment variable not set")
    creds = Credentials.from_service_account_info(
        json.loads(creds_json), scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
    return AuthorizedSession(creds)


def export_table(session):
    """The standard usage cost table: gcp_billing_export_v1_<billing account id>."""
    res = session.get(f"{BQ}/projects/{BILLING_PROJECT}/datasets/{BILLING_DATASET}/tables",
                      params={"maxResults": 1000}, timeout=60)
    res.raise_for_status()
    names = [t["tableReference"]["tableId"] for t in res.json().get("tables", [])]
    standard = [n for n in names if n.startswith("gcp_billing_export_v1_")]
    if not standard:
        print(f"No billing export table yet in {BILLING_DATASET} (found: {names or 'none'}). "
              "Google creates it within about a day of turning the export on.")
        return None
    return standard[0]


def query_daily_costs(session, table):
    sql = f"""
      SELECT
        FORMAT_DATE('%Y-%m-%d', DATE(usage_start_time, 'America/New_York')) AS day,
        SUM(cost) AS cost,
        SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c), 0)) AS credits,
        ANY_VALUE(currency) AS currency
      FROM `{BILLING_PROJECT}.{BILLING_DATASET}.{table}`
      WHERE (LOWER(service.description) LIKE '%gemini%'
             OR LOWER(service.description) LIKE '%generative language%')
        AND usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 60 DAY)
      GROUP BY day
      ORDER BY day"""
    res = session.post(f"{BQ}/projects/{BILLING_PROJECT}/queries",
                       json={"query": sql, "useLegacySql": False, "timeoutMs": 60000,
                             "location": "US"}, timeout=120)
    if not res.ok:
        sys.exit(f"BigQuery query failed ({res.status_code}): {res.text[:500]}")
    data = res.json()
    if not data.get("jobComplete"):
        sys.exit("BigQuery query did not finish in time; it will be tried again next run")
    out = []
    for row in data.get("rows", []):
        day, cost, credits, currency = (c.get("v") for c in row["f"])
        cost, credits = float(cost or 0), float(credits or 0)
        out.append([day, round(cost, 4), round(credits, 4), round(cost + credits, 4), currency or ""])
    return out


def ensure_sheet(service):
    meta = execute_with_retry(service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title"))
    if any(sh["properties"]["title"] == ACTUAL_SHEET for sh in meta.get("sheets", [])):
        return
    print(f"Creating {ACTUAL_SHEET} sheet...")
    execute_with_retry(service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": ACTUAL_SHEET}}}]}))


def main():
    session = bigquery_session()
    table = export_table(session)
    if not table:
        return
    rows = query_daily_costs(session, table)
    updated = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M")
    rows = [r + [updated] for r in rows]
    print(f"{len(rows)} days of Gemini costs from {table}")
    for r in rows[-7:]:
        print("  ", r[:5])

    service = get_sheets_service()
    ensure_sheet(service)
    execute_with_retry(service.spreadsheets().values().clear(
        spreadsheetId=SPREADSHEET_ID, range=f"'{ACTUAL_SHEET}'!A:F", body={}))
    execute_with_retry(service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID, range=f"'{ACTUAL_SHEET}'!A1", valueInputOption="RAW",
        body={"values": [ACTUAL_HEADER] + rows}))
    print(f"Wrote {len(rows)} days to the {ACTUAL_SHEET} tab")


if __name__ == "__main__":
    main()
