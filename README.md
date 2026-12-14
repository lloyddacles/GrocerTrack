# Grocery Tracker — Monitoring System

A web dashboard to **monitor grocery spending** (budgets + shopping list).

## Features
- **Scan a price tag** (camera OCR or typed text): reads only the **price** and the **product name**
- **Products list**: every scan is added automatically (name + price), with **full CRUD** — search, edit, delete, add manually, and log a purchase in one tap
- **Monthly budget dashboard**: total budget vs spent, % used, remaining
- **Category budgets** (Produce, Dairy, Meat, Pantry, Frozen, etc.) with progress bars and **alerts at 80% and over 100%**
- **Shopping list**: add items, qty/unit, estimated price, category, check off, delete — shows pending estimate
- **Log purchases**: date, store, category, amount → updates budget automatically
- **Store breakdown**: spending by store this month
- **API**: `GET /api/summary?month=YYYY-MM` summary, `GET /api/products` scanned products

## Run it
```bash
pip install -r requirements.txt
python app.py
```
Then open http://127.0.0.1:5050 (port 5050 avoids macOS AirPlay on 5000).

The **Scan** page needs the `tesseract` OCR engine on the machine running the app:
```bash
brew install tesseract        # macOS
sudo apt install tesseract-ocr  # Debian/Ubuntu
```
`Pillow` (in requirements.txt) is optional but recommended — it shrinks big phone photos before OCR.

### Scanning from a phone
Browsers only allow the live camera on `localhost` or `https://`. If you open the app from a phone using
the computer's Wi-Fi address (e.g. `http://192.168.1.20:5050`), the camera button cannot work — use
**🖼️ Use a Photo Instead**, which opens the phone camera/gallery and works on any origin.

## Scanner accuracy
The scanner is built to **refuse rather than guess**:

- **Preprocessing** — auto-rotate (EXIF), grayscale, autocontrast, Otsu binarization, and upscaling of
  small images before OCR.
- **Three OCR passes** — binarized / sharpened / sparse-text, combined with per-word confidence (TSV).
- **Price scoring** — each number is scored: a `₱`/`P` prefix, two decimals, large text and high OCR
  confidence raise it; barcodes (7+ digits), years, dates, and `per kg` / `/kg` unit prices are rejected.
- **Name selection** — the line with the most letters, skipping store/promo lines and the price line.
- **Confidence gate** — at **≥ 80%** the product is added to the Products list automatically. Below that
  it is shown as *“Only NN% sure — check the name and price”* and nothing is saved until you press
  **Save changes**.
- **Duplicate-safe** — re-scanning the same product updates its price and “seen” count.

Measure it anytime:
```bash
python3 tests/scan_accuracy.py
```
It renders 12 synthetic tags (unit prices, barcodes, dates, low contrast, rotation, blur, comma prices,
no currency symbol, no decimals) and reports price/name accuracy, plus safety checks that a blank photo,
a barcode-only tag, and heavily blurred nonsense are not auto-saved.

Tips for the best real-world result: fill the frame with the tag, avoid glare, and keep the whole `₱`
number sharp — the scanner now asks for confirmation when the photo is ambiguous.

Data is stored locally in `grocery.db` (SQLite) and starts empty — no sample budgets, prices, or purchases. The first scan adds the first product; set your own category budgets on the Dashboard.

## Deploying to Vercel
Vercel's Python runtime auto-detects the Flask `app` object in `app.py` (supported entrypoints:
`app.py`, `index.py`, `server.py`, `main.py`, `wsgi.py`), so no `vercel.json` or `api/` folder is
needed — adding rewrites there breaks routing and produces a Flask 404.

Two limitations to know about:

1. **Storage is temporary on Vercel.** Serverless filesystems are read-only except `/tmp`, so when the
   `VERCEL` env var is set the DB is `/tmp/grocery.db` — wiped on cold start and not shared between
   instances. For durable data set `GROCERY_DB` to a writable, persistent path (e.g. a mounted volume)
   or move to a hosted database.
2. **OCR needs the `tesseract` binary, which Vercel does not provide.** Photo scanning returns a clear
   "OCR engine not installed" message there; typed-tag scanning, budgets, shopping list and the products
   CRUD all work. For camera scanning, run the app on a machine/VPS with tesseract (or a Docker image).

Environment variables:
| Variable | Purpose |
|---|---|
| `GROCERY_DB` | Path to the SQLite file (overrides the default) |
| `TESSERACT_CMD` | Path/name of the tesseract binary (default `tesseract`) |

## Roadmap
- [ ] Expiry / inventory tracking
- [ ] Price trend charts per item/store
- [ ] Export to CSV
- [ ] Auth / multi-user

## API example
```
GET /api/summary?month=2026-11
{
  "month": "2026-11",
  "total_budget": 1235.0,
  "total_spent": 142.5,
  "remaining": 1092.5,
  "pct_used": 11.5,
  "categories": [{"category": "Produce", "limit": 150, "spent": 42.5, "pct": 28.3, ...}],
  "alerts": []
}
```
