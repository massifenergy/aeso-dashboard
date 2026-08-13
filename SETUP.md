# AESO Reserve Income Dashboard — Setup

## 1. Install dependencies

```bash
cd aeso_dashboard
pip install -r requirements.txt
```

## 2. Get your AESO API key

1. Register at https://developer-apim.aeso.ca/
2. Subscribe to **Pool Price API** and **Operating Reserve API** products
3. Copy your primary key from your profile page

## 3. Run

```bash
# Option A — set key via environment variable
set AESO_API_KEY=your_key_here    # Windows
python app.py

# Option B — paste key in the dashboard UI at runtime
python app.py
# Then open http://localhost:5000 and paste your key in the field
```

## Formula

For each hour (Mountain time):

```
aor_price = on_peak_price   if HE 08-23  (07:00 – 22:59, all days)
           off_peak_price  if HE 01-07 or HE 24  (23:00 – 06:59)

hourly_income = (pool_price + aor_price) / 2
```

Periods reported:
- **Yesterday** — full 24-hour day (last complete day)
- **Last Month** — prior calendar month  
- **Last Year** — prior calendar year

## AOR price endpoint

The dashboard first tries the AESO APIM gateway:

```
https://apimgw.aeso.ca/public/operatingreserve-api/v1.1/price/operatingReservePrice
```

If that endpoint returns an error (AESO may change URLs), it falls back to scraping the ETS weekly HTML report. If neither works, update `AOR_API_URL` in `aeso_client.py` with the correct path from your developer portal subscription.

## Embedding in an existing website

The Flask app exposes a JSON API at `/api/income/*` and serves the dashboard at `/`. You can:
- Run it as a sidecar service and iframe it in
- Or call the `/api/*` routes from your existing frontend
- Or copy the HTML template and point `fetch()` calls at the Flask URLs
