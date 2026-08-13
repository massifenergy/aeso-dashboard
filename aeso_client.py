"""
AESO data client — fetches pool price and Active OR price data from the
ETS public web reports using CSV downloads.

Pool Price:
  URL:    http://ets.aeso.ca/ets_web/ip/Market/Reports/HistoricalPoolPriceReportServlet
  Params: beginDate=MMDDYYYY, endDate=MMDDYYYY (end is exclusive), contentType=csv
  CSV:    headers on row 4, data rows: "MM/DD/YYYY HH", price, 30-day-avg, AIL demand
  Max range: no documented limit; we fetch month-by-month for reliability

Active OR Price:
  URL:    http://ets.aeso.ca/ets_web/ip/Market/Reports/ASPActiveOperatingReservePriceReportServlet
  Params: beginDate=MMDDYYYY, endDate=MMDDYYYY (end is exclusive), contentType=csv
  CSV:    headers on row 2, columns:
          [0] Date | [1] RR ON $/MW | [2] RR ON MW | [3] RR OFF $/MW | [4] RR OFF MW |
          [5] RR SUPER AM $/MW | [6] MW | [7] RR SUPER PM $/MW | [8] MW |
          [9] SR ON $/MW | [10] MW | [11] SR OFF $/MW | [12] MW |
          [13] SUP ON $/MW | [14] MW | [15] SUP OFF $/MW | [16] MW
"""

import csv
import io
import logging
import re
from datetime import date, timedelta

import requests

log = logging.getLogger(__name__)

# ── ETS endpoints ──────────────────────────────────────────────────────────────
ETS_POOL_URL = "http://ets.aeso.ca/ets_web/ip/Market/Reports/HistoricalPoolPriceReportServlet"
ETS_AOR_URL  = "http://ets.aeso.ca/ets_web/ip/Market/Reports/ASPActiveOperatingReservePriceReportServlet"

REQUEST_TIMEOUT = 60

PRODUCTS = ("REGULATING", "SPINNING", "SUPPLEMENTAL")
PEAKS    = ("ON_PEAK", "OFF_PEAK")

# Fixed column indices for OR price CSV (confirmed from ETS report structure)
# Col 0: Date | Regulating: 1=On $/MW, 2=On MW, 3=Off $/MW, 4=Off MW,
#   5=Super AM $/MW, 6=Super AM MW, 7=Super PM $/MW, 8=Super PM MW |
# Spinning: 9=On $/MW, 10=On MW, 11=Off $/MW, 12=Off MW |
# Supplemental: 13=On $/MW, 14=On MW, 15=Off $/MW, 16=Off MW
_AOR_PRICE_COLS = {
    ("REGULATING",   "ON_PEAK"):       1,
    ("REGULATING",   "OFF_PEAK"):      3,
    ("REGULATING",   "SUPER_PEAK_AM"): 5,
    ("REGULATING",   "SUPER_PEAK_PM"): 7,
    ("SPINNING",     "ON_PEAK"):       9,
    ("SPINNING",     "OFF_PEAK"):      11,
    ("SUPPLEMENTAL", "ON_PEAK"):       13,
    ("SUPPLEMENTAL", "OFF_PEAK"):      15,
}


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _get_csv(url: str, params: dict) -> str:
    """Fetch a URL and return the response text, stripping any BOM."""
    resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp.text.lstrip("\ufeff").lstrip("\xef\xbb\xbf")


def _clean_num(s: str) -> float:
    """Strip currency symbols and commas, then parse as float."""
    return float(s.replace("$", "").replace(",", "").strip())


# ============================================================================
# Pool price
# ============================================================================

def fetch_pool_prices(start_date: date, end_date: date) -> list[dict]:
    """
    Fetch hourly pool prices for [start_date, end_date] from ETS CSV.

    Returns list of:
      {"begin_datetime_mpt": "YYYY-MM-DD HH:00", "pool_price": float}
    """
    # ETS end date is exclusive — add 1 day to include end_date
    fetch_end = end_date + timedelta(days=1)
    params = {
        "beginDate":   start_date.strftime("%m%d%Y"),
        "endDate":     fetch_end.strftime("%m%d%Y"),
        "contentType": "csv",
    }
    text = _get_csv(ETS_POOL_URL, params)
    records = _parse_pool_csv(text)
    if not records:
        raise ValueError(
            f"No pool price records from ETS CSV for {start_date}–{end_date}. "
            "Check that ets.aeso.ca is reachable."
        )
    return records


def _parse_pool_csv(text: str) -> list[dict]:
    """
    Parse ETS Historical Pool Price CSV.

    Format:
      Row 0:  title "Pool Price"
      Row 1-3: blank / empty
      Row 4:  headers — "Date (HE)", "Price ($)", "30Ravg ($)", "AIL Demand (MW)"
      Row 5+: data — "MM/DD/YYYY HH", price, ...

    The HE (Hour Ending) number maps to clock hour: clock = (HE - 1) % 24
    """
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)

    records: list[dict] = []
    for row in rows:
        if len(row) < 2:
            continue
        # Data rows start with "MM/DD/YYYY HH" (date + space + hour-ending number)
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2})$", row[0].strip())
        if not m:
            continue
        mo, dy, yr, he = (int(m.group(i)) for i in range(1, 5))
        try:
            base_date = date(yr, mo, dy)
            price     = _clean_num(row[1])
        except (ValueError, IndexError):
            continue

        clock_hour = (he - 1) % 24
        # Column 3 is AIL Demand (MW) — optional, may be missing or blank
        ail = None
        if len(row) > 3:
            try:
                ail = _clean_num(row[3])
            except (ValueError, IndexError):
                pass
        records.append({
            "begin_datetime_mpt": f"{base_date} {clock_hour:02d}:00",
            "pool_price": price,
            "ail_demand": ail,
        })

    return records


# ============================================================================
# Active OR price
# ============================================================================

def fetch_active_or_prices(start_date: date, end_date: date) -> list[dict]:
    """
    Fetch daily Active OR prices for [start_date, end_date] from ETS CSV.

    Returns list of:
      {
        "date": "YYYY-MM-DD",
        "REGULATING":   {"ON_PEAK": float, "OFF_PEAK": float},
        "SPINNING":     {"ON_PEAK": float, "OFF_PEAK": float},
        "SUPPLEMENTAL": {"ON_PEAK": float, "OFF_PEAK": float},
      }
    """
    # ETS end date is exclusive — add 1 day to include end_date
    fetch_end = end_date + timedelta(days=1)
    params = {
        "beginDate":   start_date.strftime("%m%d%Y"),
        "endDate":     fetch_end.strftime("%m%d%Y"),
        "contentType": "csv",
    }
    text = _get_csv(ETS_AOR_URL, params)
    records = _parse_aor_csv(text)
    if not records:
        raise ValueError(
            f"No Active OR records from ETS CSV for {start_date}–{end_date}. "
            "Check that ets.aeso.ca is reachable and the date range is valid."
        )
    return records


def _parse_aor_csv(text: str) -> list[dict]:
    """
    Parse ETS Active OR Price CSV.

    Header row (row 2, 0-indexed) contains column names like:
      "Date", " RR ON PEAK $/MW", " RR ON PEAK MW", " RR OFF PEAK $/MW", ...
    Data rows start with "MM/DD/YYYY" in column 0.

    We use fixed column indices confirmed from the ETS report:
      Col 1  → Regulating   ON_PEAK  $/MW
      Col 3  → Regulating   OFF_PEAK $/MW
      Col 9  → Spinning     ON_PEAK  $/MW
      Col 11 → Spinning     OFF_PEAK $/MW
      Col 13 → Supplemental ON_PEAK  $/MW
      Col 15 → Supplemental OFF_PEAK $/MW
    """
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)

    records: list[dict] = []
    for row in rows:
        if not row:
            continue
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", row[0].strip())
        if not m:
            continue
        try:
            row_date = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            continue

        max_col = max(_AOR_PRICE_COLS.values())
        if len(row) <= max_col:
            log.debug("AOR CSV row too short (%d cols, need >%d): %s", len(row), max_col, row)
            continue

        prices: dict = {p: {} for p in PRODUCTS}
        ok = True
        for (product, peak), col in _AOR_PRICE_COLS.items():
            try:
                prices[product][peak] = _clean_num(row[col])
            except ValueError:
                log.debug("AOR CSV bad value col %d=%r on %s", col, row[col], row_date)
                ok = False
                break

        if ok:
            records.append({"date": row_date.isoformat(), **prices})

    return records
