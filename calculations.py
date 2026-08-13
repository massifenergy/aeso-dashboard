"""
Income calculation engine for AESO pool price + Active OR price data.

Period classification (clock hours):
    SUPER_PEAK_AM : HE 08–12  (clock 07–11)   — Regulating AM super peak formula
    ON_PEAK       : HE 13–18  (clock 12–17)   — standard on-peak formula
    SUPER_PEAK_PM : HE 19–23  (clock 18–22)   — Regulating PM super peak formula
    OFF_PEAK      : HE 01–07 + HE 24  (clock 00–06, 23)

Income formulas ($/MWh):
    Regulating AM super peak : ((reg_am_price  + 100) / 2) + pool_price
    Regulating on-peak       : ((reg_on_price  +  40) / 2) + pool_price
    Regulating PM super peak : ((reg_pm_price  +  30) / 2) + pool_price
    Regulating off-peak      : ((reg_off_price + 100) / 2) + pool_price
    Spinning on-peak         : ((spin_on_price +  40) / 2) + pool_price
    Spinning off-peak        : ((spin_off_price+  40) / 2) + pool_price
    Supplemental on-peak     : ((supp_on_price +  40) / 2) + pool_price
    Supplemental off-peak    : ((supp_off_price+   5) / 2) + pool_price
"""

from datetime import date, datetime, timedelta

PRODUCTS = ("REGULATING", "SPINNING", "SUPPLEMENTAL")

# Addends applied per product × period in income formula: price + addend
_ADDEND: dict[tuple, float] = {
    ("REGULATING",   "SUPER_PEAK_AM"): 100.0,
    ("REGULATING",   "ON_PEAK"):        40.0,
    ("REGULATING",   "SUPER_PEAK_PM"):  30.0,
    ("REGULATING",   "OFF_PEAK"):      100.0,
    ("SPINNING",     "SUPER_PEAK_AM"):  40.0,
    ("SPINNING",     "ON_PEAK"):        40.0,
    ("SPINNING",     "SUPER_PEAK_PM"):  40.0,
    ("SPINNING",     "OFF_PEAK"):       40.0,
    ("SUPPLEMENTAL", "SUPER_PEAK_AM"):  40.0,
    ("SUPPLEMENTAL", "ON_PEAK"):        40.0,
    ("SUPPLEMENTAL", "SUPER_PEAK_PM"):  40.0,
    ("SUPPLEMENTAL", "OFF_PEAK"):        5.0,
}

# Which OR peak_type to look up for each product × period combination
_OR_PEAK_KEY: dict[tuple, str] = {
    ("REGULATING",   "SUPER_PEAK_AM"): "SUPER_PEAK_AM",
    ("REGULATING",   "ON_PEAK"):       "ON_PEAK",
    ("REGULATING",   "SUPER_PEAK_PM"): "SUPER_PEAK_PM",
    ("REGULATING",   "OFF_PEAK"):      "OFF_PEAK",
    ("SPINNING",     "SUPER_PEAK_AM"): "ON_PEAK",   # spinning has no super-peak split
    ("SPINNING",     "ON_PEAK"):       "ON_PEAK",
    ("SPINNING",     "SUPER_PEAK_PM"): "ON_PEAK",
    ("SPINNING",     "OFF_PEAK"):      "OFF_PEAK",
    ("SUPPLEMENTAL", "SUPER_PEAK_AM"): "ON_PEAK",   # supplemental has no super-peak split
    ("SUPPLEMENTAL", "ON_PEAK"):       "ON_PEAK",
    ("SUPPLEMENTAL", "SUPER_PEAK_PM"): "ON_PEAK",
    ("SUPPLEMENTAL", "OFF_PEAK"):      "OFF_PEAK",
}


# ── Period classification ─────────────────────────────────────────────────────

def get_period(clock_hour: int) -> str:
    """
    Return the AESO price period for a clock hour (0-23).
        SUPER_PEAK_AM : clock 07–11
        ON_PEAK       : clock 12–17
        SUPER_PEAK_PM : clock 18–22
        OFF_PEAK      : clock 00–06, 23
    """
    if 7 <= clock_hour <= 11:
        return "SUPER_PEAK_AM"
    if 12 <= clock_hour <= 17:
        return "ON_PEAK"
    if 18 <= clock_hour <= 22:
        return "SUPER_PEAK_PM"
    return "OFF_PEAK"


def is_on_peak(clock_hour: int) -> bool:
    """True for any on-peak or super-peak hour (clock 07–22)."""
    return 7 <= clock_hour <= 22


# ── Income calculation ────────────────────────────────────────────────────────

def calc_hour_income(pool_price: float, day_or: dict, period: str) -> dict:
    """
    Calculate income for each reserve product for one hour.

    day_or   : {product: {peak_type: price}}  — from _build_or_lookup
    period   : one of SUPER_PEAK_AM / ON_PEAK / SUPER_PEAK_PM / OFF_PEAK

    Returns:
      {
        "REGULATING":   income_float,
        "SPINNING":     income_float,
        "SUPPLEMENTAL": income_float,
        "total":        sum_float,
      }
    """
    result: dict = {}
    for product in PRODUCTS:
        pk_key  = _OR_PEAK_KEY[(product, period)]
        addend  = _ADDEND[(product, period)]
        or_p    = day_or.get(product, {}).get(pk_key, 0.0)
        income  = ((or_p + addend) / 2.0) + pool_price
        result[product] = round(income, 2)
    result["total"] = round(sum(result[p] for p in PRODUCTS), 2)
    return result


# ── Hourly record builder ─────────────────────────────────────────────────────

def build_hourly_income(
    pool_rows: list[dict],
    or_rows:   list[dict],
) -> list[dict]:
    """
    Merge pool and OR prices into one income record per hour.

    Returns list of:
      {
        "datetime_mpt": "YYYY-MM-DD HH:00",
        "date":         "YYYY-MM-DD",
        "hour":         int,
        "period":       "SUPER_PEAK_AM" | "ON_PEAK" | "SUPER_PEAK_PM" | "OFF_PEAK",
        "pool_price":   float,
        "reg_income":   float,
        "spin_income":  float,
        "supp_income":  float,
        "total_income": float,
      }
    """
    or_lookup = _build_or_lookup(or_rows)
    records   = []

    for row in pool_rows:
        dt_str = row["datetime_mpt"]
        try:
            dt = datetime.strptime(dt_str[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue

        date_key = dt.date().isoformat()
        period   = get_period(dt.hour)
        pool_p   = float(row["pool_price"])
        day_or   = or_lookup.get(date_key, {})
        income   = calc_hour_income(pool_p, day_or, period)

        records.append({
            "datetime_mpt": dt_str,
            "date":         date_key,
            "hour":         dt.hour,
            "period":       period,
            "pool_price":   pool_p,
            "ail_demand":   row.get("ail_demand"),
            "reg_income":   income["REGULATING"],
            "spin_income":  income["SPINNING"],
            "supp_income":  income["SUPPLEMENTAL"],
            "total_income": income["total"],
        })

    return records


def _build_or_lookup(or_rows: list[dict]) -> dict:
    """
    Build a nested lookup from flat DB rows.
    Returns: {date_str: {product: {peak_type: price}}}
    """
    lookup: dict = {}
    for row in or_rows:
        (lookup
         .setdefault(row["date"], {})
         .setdefault(row["product"], {})[row["peak_type"]]) = float(row["price"])
    return lookup


# ── Aggregation ───────────────────────────────────────────────────────────────

def aggregate_income_by_day(hourly: list[dict]) -> dict:
    """Returns {date_str: {reg, spin, supp, total}} summed across all hours."""
    out: dict = {}
    for h in hourly:
        d = h["date"]
        if d not in out:
            out[d] = {"reg": 0.0, "spin": 0.0, "supp": 0.0, "total": 0.0}
        out[d]["reg"]   += h["reg_income"]
        out[d]["spin"]  += h["spin_income"]
        out[d]["supp"]  += h["supp_income"]
        out[d]["total"] += h["total_income"]
    return out


# ── Date range helpers ────────────────────────────────────────────────────────

def today_mpt() -> date:
    import datetime as _dt
    return (_dt.datetime.utcnow() - _dt.timedelta(hours=7)).date()


def yesterday_mpt() -> date:
    return today_mpt() - timedelta(days=1)


def last_month_range() -> tuple[date, date]:
    first    = today_mpt().replace(day=1)
    last_prev = first - timedelta(days=1)
    return last_prev.replace(day=1), last_prev


def last_year_range() -> tuple[date, date]:
    y = today_mpt().year - 1
    return date(y, 1, 1), date(y, 12, 31)


def ytd_range() -> tuple[date, date]:
    t = today_mpt()
    return date(t.year, 1, 1), t
