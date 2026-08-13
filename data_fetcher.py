"""
Background data fetcher — populates the SQLite database with historical
pool price and Active OR price data, going back to config.HISTORY_START.

Fetching strategy:
  Both pool price and OR price are fetched in monthly chunks from ETS CSV
  reports. Already-fetched months are tracked in the fetch_log table so
  restarts never re-download data that's already present.

  The current month is never permanently cached — on every fetch pass it is
  cleared and re-downloaded so new daily data is always picked up.

Daily auto-refresh:
  A second daemon thread (start_daily_scheduler) wakes up at 03:00 MPT each
  day and triggers a fresh fetch of the current month.  This keeps the DB
  current without requiring a server restart.
"""

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
import calendar

import aeso_client
import config
import data_store as ds

log = logging.getLogger(__name__)

HISTORY_START = config.HISTORY_START

# MPT = UTC-7 (no DST adjustment — AESO uses fixed offset)
_MPT_OFFSET = timezone(timedelta(hours=-7))

# ── Fetch state (read by /api/status endpoint) ────────────────────────────────
_status: dict = {
    "running":      False,
    "phase":        "",
    "done":         0,
    "total":        0,
    "errors":       [],
    "next_refresh": None,   # ISO string — when the daily refresh will next fire
}
_lock = threading.Lock()


def status() -> dict:
    with _lock:
        return dict(_status)


def _set(**kw):
    with _lock:
        _status.update(kw)


# ── Public API ────────────────────────────────────────────────────────────────

def start_background_fetch(conn_factory) -> threading.Thread:
    """Spawn a daemon thread to fetch all missing data on startup."""
    t = threading.Thread(
        target=_run,
        args=(conn_factory,),
        name="aeso-fetcher",
        daemon=True,
    )
    t.start()
    return t


def start_daily_scheduler(conn_factory) -> threading.Thread:
    """
    Spawn a daemon thread that wakes at 03:00 MPT each day and re-fetches
    the current month (clearing its fetch_log entry first so new daily rows
    are pulled from ETS).
    """
    t = threading.Thread(
        target=_scheduler_loop,
        args=(conn_factory,),
        name="aeso-scheduler",
        daemon=True,
    )
    t.start()
    return t


def fetch_all_missing(conn) -> None:
    """Fetch any data not yet in the DB. Blocking call."""
    _run_inner(conn)


# ── Scheduler loop ────────────────────────────────────────────────────────────

def _scheduler_loop(conn_factory):
    conn = conn_factory()
    ds.init_db(conn)

    while True:
        next_run = _next_refresh_time()
        _set(next_refresh=next_run.isoformat())
        log.info("Daily refresh scheduled for %s MPT", next_run.strftime("%Y-%m-%d %H:%M"))

        # Sleep until 3 am MPT, waking every 60 s to stay responsive
        while datetime.now(_MPT_OFFSET) < next_run:
            time.sleep(60)

        log.info("Daily refresh starting — clearing current-month cache entries")
        today = datetime.now(_MPT_OFFSET).date()
        yest  = today - timedelta(days=1)
        _clear_month(conn, today)
        # On the 1st of a new month, also clear the prior month so the last
        # day of that month (which the scheduler hasn't fetched yet) gets pulled.
        if yest.month != today.month:
            _clear_month(conn, yest)

        _run_inner(conn)
        log.info("Daily refresh complete")


def _next_refresh_time() -> datetime:
    """Return the next 03:00 MPT datetime (always in the future)."""
    now  = datetime.now(_MPT_OFFSET)
    target = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


# ── Internal fetch ────────────────────────────────────────────────────────────

def _clear_month(conn, d: date) -> None:
    """Remove fetch-log entries for the month containing *d* so it is re-fetched."""
    key = f"{d.year}-{d.month:02d}"
    ds.clear_fetched(conn, f"pool:{key}")
    ds.clear_fetched(conn, f"or:{key}")


def _run(conn_factory):
    conn = conn_factory()
    ds.init_db(conn)
    # Always clear the current month so startup picks up the latest daily data.
    # Also clear yesterday's month — handles the month-boundary case where the
    # server restarts on the 1st and yesterday (last day of prior month) was
    # never fetched because the prior month was already marked done.
    today = date.today()
    yest  = today - timedelta(days=1)
    _clear_month(conn, today)
    if yest.month != today.month:
        _clear_month(conn, yest)
    _run_inner(conn)


def _run_inner(conn):
    if _status["running"]:
        return
    _set(running=True, errors=[])
    try:
        _fetch_or_prices(conn)
        _fetch_pool_prices(conn)
    except Exception as exc:
        log.exception("Fatal error in data fetcher")
        with _lock:
            _status["errors"].append(str(exc))
    finally:
        _set(running=False, phase="done")


# ── OR price fetcher ──────────────────────────────────────────────────────────

def _fetch_or_prices(conn) -> None:
    today = date.today()
    missing = [
        (y, m) for y, m in _all_months(HISTORY_START, today)
        if not ds.was_fetched(conn, f"or:{y}-{m:02d}")
    ]

    if not missing:
        log.info("OR prices: all months already cached")
        _set(phase="or_complete")
        return

    _set(phase="or_prices", done=0, total=len(missing))
    log.info("Fetching Active OR prices for %d months from ETS CSV...", len(missing))

    errors = []
    for i, (y, m) in enumerate(missing):
        start, end = _month_range(y, m)
        try:
            records = aeso_client.fetch_active_or_prices(start, end)
            ds.insert_or_prices(conn, records)
            ds.mark_fetched(conn, f"or:{y}-{m:02d}")
        except Exception as exc:
            errors.append(f"OR {y}-{m:02d}: {exc}")
            log.warning("OR fetch failed for %d-%02d: %s", y, m, exc)
        _set(done=i + 1)

    with _lock:
        _status["errors"].extend(errors)
    log.info("OR prices done. %d months saved, %d errors.", len(missing) - len(errors), len(errors))


# ── Pool price fetcher ────────────────────────────────────────────────────────

def _fetch_pool_prices(conn) -> None:
    today = date.today()
    missing = [
        (y, m) for y, m in _all_months(HISTORY_START, today)
        if not ds.was_fetched(conn, f"pool:{y}-{m:02d}")
    ]

    if not missing:
        log.info("Pool prices: all months already cached")
        _set(phase="pool_complete")
        return

    _set(phase="pool_prices", done=0, total=len(missing))
    log.info("Fetching pool prices for %d months from ETS CSV...", len(missing))

    errors = []
    for i, (y, m) in enumerate(missing):
        start, end = _month_range(y, m)
        try:
            records = aeso_client.fetch_pool_prices(start, end)
            ds.insert_pool_prices(conn, records)
            ds.mark_fetched(conn, f"pool:{y}-{m:02d}")
        except Exception as exc:
            errors.append(f"Pool {y}-{m:02d}: {exc}")
            log.warning("Pool fetch failed for %d-%02d: %s", y, m, exc)
        _set(done=i + 1)

    with _lock:
        _status["errors"].extend(errors)
    log.info("Pool prices done. %d months saved, %d errors.", len(missing) - len(errors), len(errors))


# ── Date helpers ──────────────────────────────────────────────────────────────

def _all_months(start: date, end: date) -> list[tuple[int, int]]:
    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m))
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return months


def _month_range(year: int, month: int) -> tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)
