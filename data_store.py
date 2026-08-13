"""
SQLite data store for AESO pool price and operating reserve prices.

Tables:
  pool_price  — hourly pool price (one row per hour)
  or_price    — weekly OR price by product and peak type (Regulating/Spinning/Supplemental, On/Off Peak)
  fetch_log   — tracks which date ranges have been fetched so we don't re-fetch
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

# Allow DATA_DIR env var so Railway (or any host) can point to a persistent volume.
# Falls back to the local ./data directory for development.
_data_dir = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
DB_PATH = _data_dir / "aeso_data.db"

OR_PRODUCTS  = ("REGULATING", "SPINNING", "SUPPLEMENTAL")
OR_PEAKS     = ("ON_PEAK", "OFF_PEAK")


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection):
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(conn: sqlite3.Connection) -> None:
    with tx(conn):
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS pool_price (
            datetime_mpt TEXT PRIMARY KEY,   -- "YYYY-MM-DD HH:00"
            pool_price   REAL NOT NULL,
            ail_demand   REAL               -- Alberta Internal Load (MW)
        );

        CREATE TABLE IF NOT EXISTS or_price (
            date         TEXT NOT NULL,   -- "YYYY-MM-DD"  (specific calendar date)
            product      TEXT NOT NULL,   -- REGULATING | SPINNING | SUPPLEMENTAL
            peak_type    TEXT NOT NULL,   -- ON_PEAK | OFF_PEAK
            price        REAL NOT NULL,
            PRIMARY KEY (date, product, peak_type)
        );

        CREATE TABLE IF NOT EXISTS fetch_log (
            key         TEXT PRIMARY KEY,  -- e.g. "pool:2024-01" or "or:2024-01"
            fetched_at  TEXT NOT NULL
        );

        -- Generation revenue tables
        CREATE TABLE IF NOT EXISTS gen_assets (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL UNIQUE COLLATE NOCASE,
            full_name     TEXT,
            max_mw        REAL,
            fuel_type     TEXT,
            sub_fuel_type TEXT,
            created_at    TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS gen_hourly (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            asset_id       INTEGER NOT NULL,
            datetime_mpt   TEXT NOT NULL,   -- "YYYY-MM-DD HH:00" matching pool_price
            generation_mwh REAL NOT NULL DEFAULT 0,
            UNIQUE(asset_id, datetime_mpt),
            FOREIGN KEY(asset_id) REFERENCES gen_assets(id)
        );

        -- General key-value settings
        CREATE TABLE IF NOT EXISTS app_settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE INDEX IF NOT EXISTS ix_pool_dt    ON pool_price(datetime_mpt);
        CREATE INDEX IF NOT EXISTS ix_or_date    ON or_price(date);
        CREATE INDEX IF NOT EXISTS ix_gen_asset  ON gen_hourly(asset_id);
        CREATE INDEX IF NOT EXISTS ix_gen_dt     ON gen_hourly(datetime_mpt);
        CREATE INDEX IF NOT EXISTS ix_gen_cover  ON gen_hourly(datetime_mpt, asset_id, generation_mwh);
        """)
    # Migrate existing pool_price table — add ail_demand if missing
    pool_cols = {row[1] for row in conn.execute("PRAGMA table_info(pool_price)").fetchall()}
    if "ail_demand" not in pool_cols:
        conn.execute("ALTER TABLE pool_price ADD COLUMN ail_demand REAL")

    # Migrate existing gen_assets tables that lack the metadata columns
    existing = {row[1] for row in conn.execute("PRAGMA table_info(gen_assets)").fetchall()}
    for col, defn in [("full_name", "TEXT"), ("max_mw", "REAL"),
                      ("fuel_type", "TEXT"), ("sub_fuel_type", "TEXT")]:
        if col not in existing:
            conn.execute(f"ALTER TABLE gen_assets ADD COLUMN {col} {defn}")


# ── Pool price ────────────────────────────────────────────────────────────────

def insert_pool_prices(conn: sqlite3.Connection, records: list[dict]) -> int:
    """Insert/replace hourly pool price records. Returns count inserted."""
    with tx(conn):
        conn.executemany(
            "INSERT OR REPLACE INTO pool_price(datetime_mpt, pool_price, ail_demand) VALUES(?,?,?)",
            [(r["begin_datetime_mpt"], r["pool_price"], r.get("ail_demand")) for r in records],
        )
    return len(records)


def get_pool_prices(conn: sqlite3.Connection, start: date, end: date) -> list[dict]:
    start_str = f"{start} 00:00"
    end_str   = f"{end} 23:00"
    rows = conn.execute(
        "SELECT datetime_mpt, pool_price, ail_demand FROM pool_price "
        "WHERE datetime_mpt BETWEEN ? AND ? ORDER BY datetime_mpt",
        (start_str, end_str),
    ).fetchall()
    return [dict(r) for r in rows]


def pool_coverage(conn: sqlite3.Connection, start: date, end: date) -> float:
    """Fraction of expected hours that exist in the DB (0–1)."""
    start_str = f"{start} 00:00"
    end_str   = f"{end} 23:00"
    from datetime import timedelta
    expected = ((end - start).days + 1) * 24
    actual = conn.execute(
        "SELECT COUNT(*) FROM pool_price WHERE datetime_mpt BETWEEN ? AND ?",
        (start_str, end_str),
    ).fetchone()[0]
    return actual / expected if expected else 0.0


# ── OR price ──────────────────────────────────────────────────────────────────

def insert_or_prices(conn: sqlite3.Connection, daily_records: list[dict]) -> int:
    """
    Insert daily Active OR price records.

    daily_records: list of {
        "date": "YYYY-MM-DD",
        "REGULATING":   {"ON_PEAK": float, "OFF_PEAK": float},
        "SPINNING":     {"ON_PEAK": float, "OFF_PEAK": float},
        "SUPPLEMENTAL": {"ON_PEAK": float, "OFF_PEAK": float},
    }
    Returns count of records inserted.
    """
    rows = [
        (rec["date"], product, peak, price)
        for rec in daily_records
        for product in ("REGULATING", "SPINNING", "SUPPLEMENTAL")
        for peak, price in rec[product].items()
    ]
    with tx(conn):
        conn.executemany(
            "INSERT OR REPLACE INTO or_price(date, product, peak_type, price) VALUES(?,?,?,?)",
            rows,
        )
    return len(daily_records)


def get_or_prices(conn: sqlite3.Connection, start: date, end: date) -> list[dict]:
    """Returns daily OR price rows within [start, end] inclusive."""
    rows = conn.execute(
        "SELECT date, product, peak_type, price FROM or_price "
        "WHERE date BETWEEN ? AND ? ORDER BY date, product, peak_type",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return [dict(r) for r in rows]


def or_days_coverage(conn: sqlite3.Connection, start: date, end: date) -> set[str]:
    """Returns set of date ISO strings already in DB for the given range."""
    rows = conn.execute(
        "SELECT DISTINCT date FROM or_price WHERE date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return {r[0] for r in rows}


# ── Fetch log ─────────────────────────────────────────────────────────────────

def mark_fetched(conn: sqlite3.Connection, key: str) -> None:
    with tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO fetch_log(key, fetched_at) VALUES(?, ?)",
            (key, datetime.utcnow().isoformat()),
        )


def was_fetched(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM fetch_log WHERE key=?", (key,)
    ).fetchone()
    return row is not None


def clear_fetched(conn: sqlite3.Connection, key: str) -> None:
    """Remove a fetch_log entry so the month will be re-downloaded next pass."""
    with tx(conn):
        conn.execute("DELETE FROM fetch_log WHERE key=?", (key,))


# ── App settings ──────────────────────────────────────────────────────────────

def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    with tx(conn):
        if value is None:
            conn.execute("DELETE FROM app_settings WHERE key=?", (key,))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (key, value)
            )


# ── Generation assets ──────────────────────────────────────────────────────────

def get_or_create_asset(conn: sqlite3.Connection, name: str,
                         meta: dict | None = None) -> int:
    """
    Get or create a gen_asset record.  If meta is provided and the record
    already exists, update the metadata columns (full_name, max_mw, etc.).
    meta keys: full_name, max_mw, fuel_type, sub_fuel_type
    """
    row = conn.execute(
        "SELECT id FROM gen_assets WHERE name=? COLLATE NOCASE", (name,)
    ).fetchone()
    if row:
        asset_id = row[0]
        if meta:
            with tx(conn):
                conn.execute(
                    """UPDATE gen_assets
                       SET full_name=COALESCE(?,full_name),
                           max_mw=COALESCE(?,max_mw),
                           fuel_type=COALESCE(?,fuel_type),
                           sub_fuel_type=COALESCE(?,sub_fuel_type)
                       WHERE id=?""",
                    (meta.get("full_name"), meta.get("max_mw"),
                     meta.get("fuel_type"), meta.get("sub_fuel_type"), asset_id),
                )
        return asset_id
    with tx(conn):
        conn.execute(
            """INSERT INTO gen_assets(name, full_name, max_mw, fuel_type, sub_fuel_type, created_at)
               VALUES(?,?,?,?,?,?)""",
            (name,
             meta.get("full_name") if meta else None,
             meta.get("max_mw")    if meta else None,
             meta.get("fuel_type") if meta else None,
             meta.get("sub_fuel_type") if meta else None,
             datetime.utcnow().isoformat()),
        )
    return conn.execute(
        "SELECT id FROM gen_assets WHERE name=? COLLATE NOCASE", (name,)
    ).fetchone()[0]


def list_gen_assets(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT a.id, a.name, a.full_name, a.max_mw, a.fuel_type, a.sub_fuel_type,
               a.created_at,
               COUNT(g.id)         AS row_count,
               MIN(g.datetime_mpt) AS earliest_dt,
               MAX(g.datetime_mpt) AS latest_dt
        FROM gen_assets a
        LEFT JOIN gen_hourly g ON g.asset_id = a.id
        GROUP BY a.id
        ORDER BY a.fuel_type ASC, a.name ASC
    """).fetchall()
    return [dict(r) for r in rows]


def delete_gen_asset(conn: sqlite3.Connection, asset_id: int) -> None:
    with tx(conn):
        conn.execute("DELETE FROM gen_hourly WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM gen_assets  WHERE id=?",       (asset_id,))


def bulk_upsert_gen_hourly(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """
    rows: list of {"asset_id": int, "datetime_mpt": "YYYY-MM-DD HH:00", "generation_mwh": float}
    All rows are inserted in one transaction.
    """
    tuples = [(r["asset_id"], r["datetime_mpt"], r["generation_mwh"]) for r in rows]
    with tx(conn):
        conn.executemany(
            """INSERT INTO gen_hourly(asset_id, datetime_mpt, generation_mwh) VALUES(?,?,?)
               ON CONFLICT(asset_id, datetime_mpt) DO UPDATE SET generation_mwh=excluded.generation_mwh""",
            tuples,
        )
    return len(rows)


# ── Revenue queries ────────────────────────────────────────────────────────────

def get_revenue_monthly(conn: sqlite3.Connection, asset_id: int) -> list[dict]:
    """Monthly revenue = SUM(generation_mwh * pool_price), joined on datetime_mpt."""
    rows = conn.execute("""
        SELECT
            strftime('%Y-%m', g.datetime_mpt)                AS month,
            strftime('%Y',    g.datetime_mpt)                AS year,
            ROUND(SUM(g.generation_mwh * p.pool_price), 2)  AS revenue,
            ROUND(SUM(g.generation_mwh), 2)                  AS gen_mwh,
            COUNT(*)                                          AS hours
        FROM gen_hourly g
        JOIN pool_price p ON p.datetime_mpt = g.datetime_mpt
        WHERE g.asset_id = ?
        GROUP BY month
        ORDER BY month ASC
    """, (asset_id,)).fetchall()
    return [dict(r) for r in rows]


def get_revenue_annual(conn: sqlite3.Connection, asset_id: int) -> list[dict]:
    rows = conn.execute("""
        SELECT
            strftime('%Y', g.datetime_mpt)                  AS year,
            ROUND(SUM(g.generation_mwh * p.pool_price), 2) AS revenue,
            ROUND(SUM(g.generation_mwh), 2)                 AS gen_mwh
        FROM gen_hourly g
        JOIN pool_price p ON p.datetime_mpt = g.datetime_mpt
        WHERE g.asset_id = ?
        GROUP BY year
        ORDER BY year ASC
    """, (asset_id,)).fetchall()
    return [dict(r) for r in rows]


def get_all_revenue_annual(conn: sqlite3.Connection) -> list[dict]:
    """Annual revenue for ALL assets in one DB pass — used by the gen dashboard."""
    rows = conn.execute("""
        SELECT
            a.id                                            AS asset_id,
            a.name                                          AS asset_name,
            strftime('%Y', g.datetime_mpt)                  AS year,
            ROUND(SUM(g.generation_mwh * p.pool_price), 2) AS revenue
        FROM gen_hourly g
        JOIN pool_price  p ON p.datetime_mpt = g.datetime_mpt
        JOIN gen_assets  a ON a.id = g.asset_id
        GROUP BY a.id, year
        ORDER BY a.name ASC, year ASC
    """).fetchall()
    return [dict(r) for r in rows]


def get_all_revenue_period(conn: sqlite3.Connection,
                            start_dt: str, end_dt: str) -> list[dict]:
    """
    Total revenue per asset over a date range.
    start_dt / end_dt are 'YYYY-MM-DD HH:MM' strings matching datetime_mpt.
    """
    rows = conn.execute("""
        SELECT
            a.id                                            AS asset_id,
            a.name                                          AS asset_name,
            ROUND(SUM(g.generation_mwh * p.pool_price), 2) AS revenue,
            ROUND(SUM(g.generation_mwh), 2)                 AS gen_mwh
        FROM gen_hourly g
        JOIN pool_price  p ON p.datetime_mpt = g.datetime_mpt
        JOIN gen_assets  a ON a.id = g.asset_id
        WHERE g.datetime_mpt BETWEEN ? AND ?
        GROUP BY a.id
        ORDER BY a.name ASC
    """, (start_dt, end_dt)).fetchall()
    return [dict(r) for r in rows]


def get_pool_price_range(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT MIN(datetime_mpt) AS earliest, MAX(datetime_mpt) AS latest, COUNT(*) AS rows FROM pool_price"
    ).fetchone()
    return dict(row) if row else {"earliest": None, "latest": None, "rows": 0}


def db_stats(conn: sqlite3.Connection) -> dict:
    pool_count = conn.execute("SELECT COUNT(*) FROM pool_price").fetchone()[0]
    or_count   = conn.execute("SELECT COUNT(DISTINCT date) FROM or_price").fetchone()[0]
    pool_min   = conn.execute("SELECT MIN(datetime_mpt) FROM pool_price").fetchone()[0]
    pool_max   = conn.execute("SELECT MAX(datetime_mpt) FROM pool_price").fetchone()[0]
    or_min     = conn.execute("SELECT MIN(date) FROM or_price").fetchone()[0]
    or_max     = conn.execute("SELECT MAX(date) FROM or_price").fetchone()[0]
    return {
        "pool_hours": pool_count,
        "or_days":    or_count,
        "pool_from":  pool_min,
        "pool_to":    pool_max,
        "or_from":    or_min,
        "or_to":      or_max,
    }
