"""
gen_revenue.py
==============
Generation CSV parser and Box shared-folder downloader for the
AESO Generation Revenue tab.

CSV parsing
-----------
Accepts any CSV that contains:
  • A date column  (various formats: YYYY-MM-DD, MM/DD/YYYY, DD-Mon-YYYY)
  • An hour-ending column  (HE 1–24, or a full datetime for AESO ETS files)
  • A generation column (MW or MWh numeric)
  • Optionally an asset-name column

If no asset-name column is present the filename (minus extension) is used.

The parsed rows are returned with datetime_mpt in "YYYY-MM-DD HH:00" format
matching the pool_price table, so revenue = SUM(gen * pool_price) via a JOIN.

HE mapping:  clock_hour = (he - 1) % 24
  HE 1  → 00:00
  HE 24 → 23:00

Box integration
---------------
Uses the Box public-shared-link API (no OAuth / no login required for
public/no-password folders).  Enumerates CSV files recursively (up to
depth 3) and downloads each one.
"""

import csv
import io
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path

import requests

log = logging.getLogger(__name__)

BOX_API      = "https://api.box.com/2.0"
REQUEST_TO   = 30   # seconds


# ── Date helpers ──────────────────────────────────────────────────────────────

_MONTHS = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04",
    "may": "05", "jun": "06", "jul": "07", "aug": "08",
    "sep": "09", "oct": "10", "nov": "11", "dec": "12",
}


def _parse_date(s: str) -> str | None:
    """Return 'YYYY-MM-DD' or None."""
    s = s.strip().strip('"\'')
    # YYYY-MM-DD (possibly with time)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    # MM/DD/YYYY
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return f"{m[3]}-{m[1].zfill(2)}-{m[2].zfill(2)}"
    # DD-Mon-YYYY
    m = re.match(r"^(\d{1,2})-([A-Za-z]{3})-(\d{4})", s)
    if m:
        mo = _MONTHS.get(m[2].lower())
        if mo:
            return f"{m[3]}-{mo}-{m[1].zfill(2)}"
    # YYYYMMDD
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    return None


def _parse_he(s: str) -> int | None:
    """Return clock hour 0–23 from an HE string, or None."""
    s = s.strip().strip('"\'')
    # Full datetime "YYYY-MM-DD HH:MM" — extract clock hour from HH
    m = re.match(r"\d{4}-\d{2}-\d{2}\s+(\d{2}):\d{2}", s)
    if m:
        h = int(m[1])
        return h  # already a clock hour
    # Time-only "HH:MM"
    m = re.match(r"^(\d{1,2}):\d{2}$", s)
    if m:
        h = int(m[1])
        return h
    # Plain number (HE 1-24)
    digits = re.sub(r"[^0-9]", "", s)
    if digits:
        he = int(digits)
        if 1 <= he <= 24:
            return (he - 1) % 24
        if he == 0:
            return 23
    return None


def _clock_to_dt(date_str: str, clock_hour: int) -> str:
    """Return 'YYYY-MM-DD HH:00' — the pool_price datetime_mpt format."""
    return f"{date_str} {clock_hour:02d}:00"


# ── Column detection ──────────────────────────────────────────────────────────

def _detect_cols(headers: list[str]) -> dict:
    """
    Given a list of header strings, return indices for:
      date_col, he_col, gen_col, asset_col, is_datetime
    """
    h = [x.lower().strip().strip('"\'').replace("_", " ") for x in headers]

    def first(tests):
        for test in tests:
            for i, col in enumerate(h):
                if test(col):
                    return i
        return -1

    # Detect AESO ETS end-datetime column (carries both date and hour)
    end_dt = first([
        lambda c: c in ("end datetime mpt", "end datetime utc", "end datetime"),
        lambda c: "end datetime" in c,
        lambda c: "end" in c and "datetime" in c,
    ])

    date_col = end_dt if end_dt >= 0 else first([
        lambda c: c == "date",
        lambda c: c.startswith("date"),
        lambda c: "begin datetime" in c,
        lambda c: "date" in c,
    ])
    he_col = end_dt if end_dt >= 0 else first([
        lambda c: c in ("he", "hour ending", "hour", "hr"),
        lambda c: c.startswith("hour end"),
    ])
    gen_col = first([
        lambda c: c in ("generation (mwh)", "generation mwh", "mwh", "volume"),
        lambda c: "generation" in c,
        lambda c: "dispatched" in c,
        lambda c: "output" in c,
        lambda c: c in ("mw", "gen"),
        lambda c: c.endswith("mw") or c.endswith("mwh"),
        lambda c: c == "volume",
    ])
    asset_col = first([
        lambda c: c in ("asset short name", "asset", "asset id", "asset name", "unit", "generator", "participant"),
        lambda c: "asset" in c and "id" not in c,
        lambda c: "unit name" in c,
    ])
    full_name_col = first([
        lambda c: c == "asset name",
        lambda c: "asset" in c and "name" in c and "short" not in c,
    ])
    max_mw_col = first([
        lambda c: c in ("maximum capability", "max capability", "max mw", "capacity mw", "capacity (mw)", "rated mw"),
        lambda c: "maximum" in c and ("capability" in c or "capacity" in c),
        lambda c: "max" in c and ("mw" in c or "capability" in c),
    ])
    fuel_type_col = first([
        lambda c: c in ("fuel type", "fuel", "technology type", "technology"),
        lambda c: "fuel" in c and "sub" not in c,
        lambda c: c == "type",
    ])
    sub_fuel_col = first([
        lambda c: c in ("sub fuel type", "sub fuel", "sub-fuel type"),
        lambda c: "sub" in c and "fuel" in c,
    ])

    return {
        "date_col":      date_col,
        "he_col":        he_col,
        "gen_col":       gen_col,
        "asset_col":     asset_col,
        "full_name_col": full_name_col,
        "max_mw_col":    max_mw_col,
        "fuel_type_col": fuel_type_col,
        "sub_fuel_col":  sub_fuel_col,
        "is_datetime":   end_dt >= 0,
    }


# ── CSV parser ────────────────────────────────────────────────────────────────

def parse_generation_csv(text: str, filename: str = "") -> dict:
    """
    Parse a generation CSV and return:
      {
        "rows":   [{"datetime_mpt": str, "generation_mwh": float, "asset": str}],
        "assets": [str],          # unique asset names found
        "errors": [str],
        "row_count": int,
      }

    datetime_mpt is in "YYYY-MM-DD HH:00" format (clock hour, matching pool_price).
    """
    reader    = csv.reader(io.StringIO(text))
    all_rows  = list(reader)

    # Find header row (first row matching known column keywords)
    header_idx = 0
    for i, row in enumerate(all_rows[:10]):
        joined = " ".join(row).lower()
        if re.search(r"\b(date|hour|he\b|generation|mwh|asset)\b", joined):
            header_idx = i
            break

    if header_idx >= len(all_rows):
        return {"rows": [], "assets": [], "errors": ["No header row found"], "row_count": 0}

    headers = all_rows[header_idx]
    # Strip BOM from first header if present
    if headers and headers[0].startswith("﻿"):
        headers[0] = headers[0].lstrip("﻿")
    cols    = _detect_cols(headers)
    log.debug("CSV '%s' headers: %s | detected cols: %s", filename, headers[:8], cols)

    # Infer asset name from filename if no asset column
    inferred_asset = None
    if cols["asset_col"] < 0 and filename:
        stem = Path(filename).stem
        inferred_asset = re.sub(r"[_\-]+", " ", stem).strip()
        # Remove common suffixes
        inferred_asset = re.sub(r"\s*(hourly|generation|gen|data|csv)\s*$", "", inferred_asset, flags=re.I).strip()

    out_rows   = []
    errors     = []
    bad        = 0
    asset_set  = set()
    asset_meta : dict[str, dict] = {}   # asset_name → {full_name, max_mw, fuel_type, sub_fuel_type}

    def _cell(row, idx):
        return row[idx].strip() if 0 <= idx < len(row) else ""

    for i, row in enumerate(all_rows[header_idx + 1:], start=header_idx + 2):
        if not row or all(c.strip() == "" for c in row):
            continue

        # Date + hour
        raw_date_val = _cell(row, cols["date_col"])
        raw_he_val   = _cell(row, cols["he_col"])

        if cols["is_datetime"] and raw_date_val:
            # Single column carries both date and clock hour
            dt_str = _parse_date(raw_date_val)
            clock  = _parse_he(raw_date_val)
        else:
            dt_str = _parse_date(raw_date_val)
            # If no dedicated HE column, try to extract hour from the date field
            # (handles full datetime columns like "YYYY-MM-DD HH:MM:SS")
            clock  = _parse_he(raw_he_val) if raw_he_val else _parse_he(raw_date_val)

        if not dt_str or clock is None:
            bad += 1
            if bad <= 3:
                errors.append(f"Row {i}: cannot parse date='{raw_date_val}' he='{raw_he_val}'")
            continue

        # Generation
        raw_gen = _cell(row, cols["gen_col"])
        try:
            gen_mwh = float(re.sub(r"[,$\s]", "", raw_gen))
        except ValueError:
            bad += 1
            if bad <= 3:
                errors.append(f"Row {i}: cannot parse generation='{raw_gen}'")
            continue

        # Asset
        if cols["asset_col"] >= 0 and cols["asset_col"] < len(row):
            asset = _cell(row, cols["asset_col"]).strip('"\'') or inferred_asset or "Unknown"
        else:
            asset = inferred_asset or "Unknown"

        asset_set.add(asset)

        # Collect metadata once per asset (from first row seen)
        if asset not in asset_meta:
            max_mw_raw = _cell(row, cols["max_mw_col"])
            try:
                max_mw = float(re.sub(r"[,$\s]", "", max_mw_raw)) if max_mw_raw else None
            except ValueError:
                max_mw = None
            asset_meta[asset] = {
                "full_name":     _cell(row, cols["full_name_col"]) or None,
                "max_mw":        max_mw,
                "fuel_type":     _cell(row, cols["fuel_type_col"]) or None,
                "sub_fuel_type": _cell(row, cols["sub_fuel_col"])  or None,
            }

        out_rows.append({
            "datetime_mpt":   _clock_to_dt(dt_str, clock),
            "generation_mwh": gen_mwh,
            "asset":          asset,
        })

    if bad > 3:
        errors.append(f"… and {bad - 3} more rows with parse errors.")

    if not out_rows and not errors:
        errors.append(f"Headers found: {headers[:8]} | cols: date={cols['date_col']} he={cols['he_col']} gen={cols['gen_col']} asset={cols['asset_col']}")

    return {
        "rows":       out_rows,
        "assets":     sorted(asset_set),
        "asset_meta": asset_meta,
        "errors":     errors,
        "row_count":  len(out_rows),
    }


# ── Box integration ───────────────────────────────────────────────────────────

def _box_headers(shared_link: str) -> dict:
    return {"BoxApi": f"shared_link={shared_link}"}


def list_box_csv_files(shared_link: str) -> list[dict]:
    """
    Resolve a Box public shared folder link and return a flat list of
    {"id", "name", "size"} for every CSV/TXT file found (recursive, depth ≤ 3).

    NOTE: Box requires an OAuth bearer token even for publicly shared folders.
    If you receive a 401 error, register a Box app at developer.box.com and
    set the BOX_ACCESS_TOKEN environment variable.
    """
    token = os.environ.get("BOX_ACCESS_TOKEN", "")
    if not token:
        raise RuntimeError(
            "Box API requires authentication. "
            "Set the BOX_ACCESS_TOKEN environment variable with a valid Box OAuth token, "
            "or upload CSV files directly using the Upload CSV button."
        )
    log.info("Box: resolving shared link…")
    resp = requests.get(
        f"{BOX_API}/shared_items",
        headers={**_box_headers(shared_link), "Authorization": f"Bearer {token}"},
        timeout=REQUEST_TO,
    )
    resp.raise_for_status()
    root = resp.json()
    if not root.get("id"):
        raise ValueError("Box: shared link did not resolve to a folder.")
    log.info("Box: folder '%s' (id %s)", root.get("name"), root["id"])

    csv_files: list[dict] = []
    _collect_csv_files(root["id"], shared_link, csv_files, depth=0)
    log.info("Box: found %d CSV file(s)", len(csv_files))
    return csv_files


def _collect_csv_files(folder_id: str, shared_link: str, out: list, depth: int,
                        token: str = "") -> None:
    if depth > 3:
        return
    hdrs = _box_headers(shared_link)
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    resp = requests.get(
        f"{BOX_API}/folders/{folder_id}/items",
        headers=hdrs,
        params={"limit": 200, "fields": "id,name,type,size"},
        timeout=REQUEST_TO,
    )
    resp.raise_for_status()
    for item in resp.json().get("entries", []):
        if item["type"] == "file":
            ext = Path(item["name"]).suffix.lower()
            if ext in (".csv", ".txt"):
                out.append(item)
        elif item["type"] == "folder":
            if re.search(r"hourly|generation|data|gen", item["name"], re.I):
                _collect_csv_files(item["id"], shared_link, out, depth + 1, token)


def download_box_file(file_id: str, shared_link: str, token: str = "") -> str:
    """Download a Box file by ID and return its text content."""
    hdrs = _box_headers(shared_link)
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    resp = requests.get(
        f"{BOX_API}/files/{file_id}/content",
        headers=hdrs,
        timeout=60,
        allow_redirects=True,
    )
    resp.raise_for_status()
    return resp.text


# ── Sync state ────────────────────────────────────────────────────────────────

import threading

_sync_lock   = threading.Lock()
_sync_status = {
    "running":   False,
    "last_run":  None,
    "last_ok":   None,
    "log":       [],
}


def sync_status() -> dict:
    with _sync_lock:
        return dict(_sync_status)


def _log(msg: str) -> None:
    entry = {"time": datetime.utcnow().isoformat(), "msg": msg}
    with _sync_lock:
        _sync_status["log"].append(entry)
        if len(_sync_status["log"]) > 100:
            _sync_status["log"].pop(0)
    log.info("[GenSync] %s", msg)


def run_box_sync(conn_factory, shared_link: str) -> dict:
    """
    Download all CSV generation files from the Box shared folder,
    parse them, and upsert into gen_hourly.

    Returns {"assets": [...], "rows": int, "errors": [...]}
    """
    import data_store as ds

    with _sync_lock:
        if _sync_status["running"]:
            raise RuntimeError("Sync already in progress")
        _sync_status["running"] = True
        _sync_status["log"]     = []

    result = {"assets": [], "rows": 0, "errors": []}
    try:
        conn = conn_factory()

        token = os.environ.get("BOX_ACCESS_TOKEN", "")
        _log("=== Box generation sync started ===")
        files = list_box_csv_files(shared_link)

        if not files:
            _log("No CSV files found in Box folder.")
            return result

        for f in files:
            _log(f"  Downloading '{f['name']}' ({f['size'] // 1024:.0f} KB)…")
            try:
                text   = download_box_file(f["id"], shared_link, token)
                parsed = parse_generation_csv(text, f["name"])

                if parsed["row_count"] == 0:
                    _log(f"    ✗ No parseable rows")
                    result["errors"].append(f"{f['name']}: no rows")
                    continue

                by_asset: dict[str, list] = {}
                for row in parsed["rows"]:
                    by_asset.setdefault(row["asset"], []).append(row)

                for asset_name, rows in by_asset.items():
                    asset_id = ds.get_or_create_asset(conn, asset_name)
                    db_rows  = [
                        {"asset_id": asset_id,
                         "datetime_mpt": r["datetime_mpt"],
                         "generation_mwh": r["generation_mwh"]}
                        for r in rows
                    ]
                    ds.bulk_upsert_gen_hourly(conn, db_rows)
                    result["rows"]  += len(db_rows)
                    result["assets"].append(asset_name)
                    _log(f"    → '{asset_name}': {len(db_rows):,} rows")

                if parsed["errors"]:
                    result["errors"].extend([f"{f['name']}: {e}" for e in parsed["errors"][:3]])

            except Exception as exc:
                _log(f"    ✗ Error: {exc}")
                result["errors"].append(f"{f['name']}: {exc}")

        _log("=== Sync complete ===")
        with _sync_lock:
            _sync_status["last_ok"] = datetime.utcnow().isoformat()

    except Exception as exc:
        _log(f"Sync failed: {exc}")
        result["errors"].append(str(exc))
    finally:
        with _sync_lock:
            _sync_status["running"]  = False
            _sync_status["last_run"] = datetime.utcnow().isoformat()

    return result
