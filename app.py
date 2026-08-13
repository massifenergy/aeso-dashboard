"""
AESO Reserve Income Dashboard — Flask application.

Run:  python app.py
Then: http://localhost:5000
"""

import logging
import os
import threading
import time
from datetime import date, datetime, timedelta

import config

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS

import calculations as calc
import data_fetcher as fetcher
import data_store as ds
import gen_revenue as gen

# ── Dashboard cache (invalidated after each upload) ───────────────────
_gen_dashboard_cache: dict = {"payload": None, "ts": 0}
_GEN_CACHE_TTL = 600   # seconds — also acts as safety expiry

def _invalidate_gen_cache():
    _gen_dashboard_cache["payload"] = None
    _gen_dashboard_cache["ts"]      = 0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

app = Flask(__name__)
CORS(app)

_conn = ds.get_connection()
ds.init_db(_conn)

fetcher.start_background_fetch(ds.get_connection)
fetcher.start_daily_scheduler(ds.get_connection)


# ── Core routes ────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    return jsonify({"fetch": fetcher.status(), "db": ds.db_stats(_conn)})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    """Manually trigger a data fetch. Returns immediately; fetch runs in background."""
    if fetcher.status()["running"]:
        return jsonify({"ok": False, "message": "Fetch already in progress"})
    threading.Thread(
        target=fetcher.fetch_all_missing,
        args=(ds.get_connection(),),
        name="manual-refresh",
        daemon=True,
    ).start()
    return jsonify({"ok": True, "message": "Refresh started"})


@app.route("/api/data/table")
def data_table():
    try:
        start = date.fromisoformat(request.args["start"])
        end   = date.fromisoformat(request.args["end"])
    except (KeyError, ValueError) as exc:
        return jsonify({"error": f"Bad params: {exc}"}), 400

    pool   = ds.get_pool_prices(_conn, start, end)
    or_raw = ds.get_or_prices(_conn, start, end)

    or_lookup: dict = {}
    for row in or_raw:
        or_lookup.setdefault(row["date"], {}) \
                 .setdefault(row["product"], {})[row["peak_type"]] = float(row["price"])

    rows = []
    for p in pool:
        try:
            dt = datetime.strptime(p["datetime_mpt"][:16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        date_key = dt.date().isoformat()
        on_peak  = calc.is_on_peak(dt.hour)
        peak_key = "ON_PEAK" if on_peak else "OFF_PEAK"
        day_or   = or_lookup.get(date_key, {})
        rows.append({
            "date":       date_key,
            "hour":       dt.hour,
            "on_peak":    on_peak,
            "pool_price": round(float(p["pool_price"]), 2),
            "ail_demand": round(float(p["ail_demand"]), 0) if p.get("ail_demand") is not None else None,
            "reg_price":  round(day_or.get("REGULATING",   {}).get(peak_key, 0.0), 2),
            "spin_price": round(day_or.get("SPINNING",     {}).get(peak_key, 0.0), 2),
            "supp_price": round(day_or.get("SUPPLEMENTAL", {}).get(peak_key, 0.0), 2),
        })
    return jsonify({"rows": rows, "count": len(rows)})


@app.route("/api/income/hourly")
def income_hourly():
    try:
        d = date.fromisoformat(request.args.get("date", calc.yesterday_mpt().isoformat()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    pool   = ds.get_pool_prices(_conn, d, d)
    or_raw = ds.get_or_prices(_conn, d, d)
    return jsonify({"date": d.isoformat(), "hourly": calc.build_hourly_income(pool, or_raw)})


@app.route("/api/income/table")
def income_table():
    try:
        start = date.fromisoformat(request.args["start"])
        end   = date.fromisoformat(request.args["end"])
    except (KeyError, ValueError) as exc:
        return jsonify({"error": f"Bad params: {exc}"}), 400
    pool   = ds.get_pool_prices(_conn, start, end)
    or_raw = ds.get_or_prices(_conn, start, end)
    hourly = calc.build_hourly_income(pool, or_raw)
    rows = [{
        "datetime_mpt": h["datetime_mpt"], "date": h["date"], "hour": h["hour"],
        "period": h["period"], "pool_price": h["pool_price"],
        "ail_demand":  round(float(h["ail_demand"]), 0) if h.get("ail_demand") is not None else None,
        "reg_income":  max(0.0, h["reg_income"]),
        "spin_income": max(0.0, h["spin_income"]),
        "supp_income": max(0.0, h["supp_income"]),
    } for h in hourly]
    return jsonify({"rows": rows, "count": len(rows)})


@app.route("/api/dashboard")
def dashboard_data():
    today = calc.today_mpt()
    yest  = calc.yesterday_mpt()
    pool_all   = ds.get_pool_prices(_conn, config.HISTORY_START, yest)
    or_all     = ds.get_or_prices  (_conn, config.HISTORY_START, yest)
    hourly_all = calc.build_hourly_income(pool_all, or_all)

    def _sum(s, e):
        rows = [h for h in hourly_all if s <= h["date"] <= e]
        reg  = round(sum(max(0.0, h["reg_income"])  for h in rows), 2)
        spin = round(sum(max(0.0, h["spin_income"]) for h in rows), 2)
        supp = round(sum(max(0.0, h["supp_income"]) for h in rows), 2)
        return {"reg": reg, "spin": spin, "supp": supp, "total": round(reg+spin+supp, 2), "hours": len(rows)}

    lm_start, lm_end = calc.last_month_range()
    ly_start, ly_end = calc.last_year_range()

    annual = {}
    for y in range(config.HISTORY_START.year, today.year + 1):
        yr_end = date(y, 12, 31) if y < today.year else yest
        annual[y] = _sum(date(y, 1, 1).isoformat(), yr_end.isoformat())

    last30_start = (yest - timedelta(days=29)).isoformat()
    daily_acc: dict = {}
    monthly_acc: dict = {}
    for h in hourly_all:
        # last-30 daily
        if last30_start <= h["date"] <= yest.isoformat():
            d = h["date"]
            if d not in daily_acc:
                daily_acc[d] = {"reg": 0.0, "spin": 0.0, "supp": 0.0, "pool_sum": 0.0, "pool_n": 0}
            daily_acc[d]["reg"]      += max(0.0, h["reg_income"])
            daily_acc[d]["spin"]     += max(0.0, h["spin_income"])
            daily_acc[d]["supp"]     += max(0.0, h["supp_income"])
            daily_acc[d]["pool_sum"] += h["pool_price"]
            daily_acc[d]["pool_n"]   += 1
        # all-time monthly
        month_key = h["date"][:7]   # "YYYY-MM"
        if month_key not in monthly_acc:
            monthly_acc[month_key] = {"reg": 0.0, "spin": 0.0, "supp": 0.0}
        monthly_acc[month_key]["reg"]  += max(0.0, h["reg_income"])
        monthly_acc[month_key]["spin"] += max(0.0, h["spin_income"])
        monthly_acc[month_key]["supp"] += max(0.0, h["supp_income"])

    last30_daily = [
        {"date": d, "reg": round(v["reg"], 2), "spin": round(v["spin"], 2),
         "supp": round(v["supp"], 2),
         "avg_pool": round(v["pool_sum"]/v["pool_n"], 2) if v["pool_n"] else 0.0}
        for d, v in sorted(daily_acc.items())
    ]
    monthly_income = [
        {"month": m, "reg": round(v["reg"], 2),
         "spin": round(v["spin"], 2), "supp": round(v["supp"], 2)}
        for m, v in sorted(monthly_acc.items())
    ]

    return jsonify({
        "yesterday":      _sum(yest.isoformat(), yest.isoformat()),
        "last_month":     {**_sum(lm_start.isoformat(), lm_end.isoformat()), "label": lm_start.strftime("%b %Y")},
        "last_year":      {**_sum(ly_start.isoformat(), ly_end.isoformat()),  "label": str(ly_start.year)},
        "annual":         annual,
        "last30_daily":   last30_daily,
        "monthly_income": monthly_income,
        "as_of":        yest.isoformat(),
    })


# ── Generation Revenue routes ──────────────────────────────────────

@app.route("/api/gen/dashboard")
def gen_dashboard():
    cached = _gen_dashboard_cache
    if cached["payload"] and (time.time() - cached["ts"]) < _GEN_CACHE_TTL:
        return jsonify(cached["payload"])

    yest             = calc.yesterday_mpt()
    lm_start, lm_end = calc.last_month_range()
    ly_start, ly_end = calc.last_year_range()
    def _dt(d, h): return f"{d} {h:02d}:00"
    payload = {
        "assets":           ds.list_gen_assets(_conn),
        "annual":           ds.get_all_revenue_annual(_conn),
        "yesterday":        ds.get_all_revenue_period(_conn, _dt(yest, 0),      _dt(yest, 23)),
        "last_month":       ds.get_all_revenue_period(_conn, _dt(lm_start, 0),  _dt(lm_end, 23)),
        "last_year":        ds.get_all_revenue_period(_conn, _dt(ly_start, 0),  _dt(ly_end, 23)),
        "last_month_label": lm_start.strftime("%b %Y"),
        "last_year_label":  str(ly_start.year),
        "as_of":            yest.isoformat(),
        "box_link":         ds.get_setting(_conn, "box_shared_link") or "",
    }
    cached["payload"] = payload
    cached["ts"]      = time.time()
    return jsonify(payload)


@app.route("/api/gen/assets")
def gen_assets():
    return jsonify({"assets": ds.list_gen_assets(_conn),
                    "pool_price_range": ds.get_pool_price_range(_conn),
                    "box_link": ds.get_setting(_conn, "box_shared_link") or ""})


@app.route("/api/gen/assets/<int:asset_id>", methods=["DELETE"])
def delete_gen_asset(asset_id: int):
    ds.delete_gen_asset(_conn, asset_id)
    _invalidate_gen_cache()
    return jsonify({"ok": True})


@app.route("/api/gen/assets/<int:asset_id>/summary")
def gen_asset_summary(asset_id: int):
    monthly  = ds.get_revenue_monthly(_conn, asset_id)
    annual   = ds.get_revenue_annual(_conn, asset_id)
    this_year = str(date.today().year)
    return jsonify({
        "monthly":      monthly,
        "annual":       annual,
        "ytd":          round(sum(r["revenue"] or 0 for r in monthly if r["year"] == this_year), 2),
        "all_time":     round(sum(r["revenue"] or 0 for r in monthly), 2),
        "latest_month": monthly[-1] if monthly else None,
    })


@app.route("/api/gen/upload", methods=["POST"])
def gen_upload():
    import zipfile, io as _io

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files uploaded"}), 400

    def _process_csv(fname: str, text: str, results: list) -> None:
        """Parse one CSV text and upsert into DB. Appends to results."""
        try:
            parsed = gen.parse_generation_csv(text, fname)
            if parsed["row_count"] == 0:
                results.append({"file": fname, "ok": False,
                                 "error": "No parseable rows", "warnings": parsed["errors"]})
                return
            # Resolve all asset IDs up front (with metadata), then one bulk upsert
            asset_id_map: dict = {
                name: ds.get_or_create_asset(_conn, name, parsed["asset_meta"].get(name))
                for name in parsed["assets"]
            }
            db_rows = [
                {"asset_id": asset_id_map[r["asset"]],
                 "datetime_mpt": r["datetime_mpt"],
                 "generation_mwh": r["generation_mwh"]}
                for r in parsed["rows"]
            ]
            ds.bulk_upsert_gen_hourly(_conn, db_rows)
            total_rows = len(db_rows)
            assets_imported = list(parsed["assets"])
            del db_rows, parsed  # free memory
            results.append({"file": fname, "ok": True, "rows": total_rows,
                             "assets": assets_imported, "warnings": []})
            logging.getLogger(__name__).info("Uploaded %s: %d rows, %d assets",
                                             fname, total_rows, len(assets_imported))
        except Exception as exc:
            logging.getLogger(__name__).exception("Upload error for %s", fname)
            results.append({"file": fname, "ok": False, "error": str(exc)})

    results = []
    for f in files:
        name = f.filename or ""
        if name.lower().endswith(".zip"):
            raw = f.read()
            try:
                with zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                    for member in zf.namelist():
                        if member.lower().endswith((".csv", ".txt")) and not member.startswith("__"):
                            text = zf.read(member).decode("utf-8", errors="replace")
                            _process_csv(member.split("/")[-1], text, results)
                            del text   # free after each CSV
            except zipfile.BadZipFile as e:
                results.append({"file": name, "ok": False, "error": str(e)})
            finally:
                del raw
        else:
            text = f.read().decode("utf-8", errors="replace")
            _process_csv(name, text, results)
            del text

    _invalidate_gen_cache()
    return jsonify({"ok": True, "results": results})


@app.route("/api/gen/box-link", methods=["GET"])
def get_box_link():
    return jsonify({"box_link": ds.get_setting(_conn, "box_shared_link") or ""})


@app.route("/api/gen/box-link", methods=["POST"])
def set_box_link():
    data = request.get_json(silent=True) or {}
    link = data.get("box_link", "").strip() or None
    ds.set_setting(_conn, "box_shared_link", link)
    return jsonify({"ok": True, "box_link": link or ""})


@app.route("/api/gen/sync/status")
def gen_sync_status():
    return jsonify(gen.sync_status())


@app.route("/api/gen/sync", methods=["POST"])
def trigger_gen_sync():
    if gen.sync_status()["running"]:
        return jsonify({"ok": False, "error": "Sync already running"}), 409
    link = ds.get_setting(_conn, "box_shared_link")
    if not link:
        return jsonify({"ok": False, "error": "No Box shared link configured"}), 400
    threading.Thread(target=lambda: gen.run_box_sync(ds.get_connection, link),
                     name="gen-box-sync", daemon=True).start()
    return jsonify({"ok": True, "message": "Sync started"})


if __name__ == "__main__":
    port  = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
