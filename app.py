"""Grocery Tracker - Monitoring System v3
Flask + SQLite — Philippine Peso (₱), multi-page, mobile-first.
Pages: Scan (hero) · Dashboard · Shopping · Log · History · Settings
"""
import sqlite3
import os
import json
import time
import base64
import html
import re
import subprocess
import tempfile
import urllib.request
import urllib.error
from urllib.parse import quote
from datetime import datetime, date
from flask import Flask, render_template_string, request, redirect, url_for, jsonify, g

app = Flask(__name__)
def _default_db_path():
    """Where grocery.db lives.

    - GROCERY_DB env var wins (e.g. a mounted volume).
    - Vercel/serverless filesystems are read-only except /tmp, and /tmp is
      per-instance, so data there is temporary.
    - Locally: next to app.py.
    """
    if os.environ.get("GROCERY_DB"):
        return os.environ["GROCERY_DB"]
    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return "/tmp/grocery.db"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "grocery.db")

DATABASE = _default_db_path()
os.makedirs(os.path.dirname(DATABASE) or ".", exist_ok=True)

TESSERACT_CMD = os.environ.get("TESSERACT_CMD", "tesseract")

CATEGORIES = ["Produce", "Dairy & Eggs", "Meat & Seafood", "Bakery", "Pantry", "Frozen", "Beverages", "Snacks", "Household", "Other"]
PH_STORES = ["SM Supermarket", "Puregold", "Robinsons Supermarket", "Landers", "S&R", "Hypermarket", "Palengke", "7-Eleven", "Mercury Drug", "Watsons", "Other"]

def php(x):
    try:
        return f"₱{float(x or 0):,.2f}"
    except Exception:
        return "₱0.00"

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db

@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()

def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS budgets (
        category TEXT PRIMARY KEY,
        monthly_limit REAL NOT NULL DEFAULT 0,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS shopping_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        quantity REAL DEFAULT 1,
        unit TEXT DEFAULT 'pcs',
        est_price REAL DEFAULT 0,
        category TEXT DEFAULT 'Other',
        purchased INTEGER DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL,
        store TEXT DEFAULT '',
        category TEXT DEFAULT 'Other',
        amount REAL NOT NULL,
        notes TEXT DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS product_prices (
        barcode TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        price REAL NOT NULL DEFAULT 0,
        category TEXT DEFAULT 'Other',
        store TEXT DEFAULT '',
        source TEXT DEFAULT 'manual',
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        times_seen INTEGER DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
    CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category);
    CREATE INDEX IF NOT EXISTS idx_pp_name ON product_prices(name);
    """)
    # No demo/seed rows: the database starts empty so real data is never mixed
    # with sample budgets, prices, or purchases. Budgets are created from the
    # Dashboard/Settings forms as the user needs them.
    db.commit()
    db.close()

init_db()

# ---------- Exchange rate (live, cached 5 min) ----------
_cache = {"rate": None, "ts": 0, "source": None}

def fetch_usd_php():
    now = time.time()
    if _cache["rate"] and (now - _cache["ts"] < 300):
        return _cache["rate"], _cache["source"], _cache["ts"]
    rate = None
    source = None
    for url, src in [
        ("https://open.er-api.com/v6/latest/USD", "open.er-api.com"),
        ("https://api.exchangerate.host/convert?from=USD&to=PHP", "exchangerate.host"),
        ("https://api.frankfurter.dev/v2/rates?base=USD&symbols=PHP", "frankfurter.dev"),
    ]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GroceryTracker/3.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode())
            if src == "open.er-api.com" and data.get("rates", {}).get("PHP"):
                rate = float(data["rates"]["PHP"]); source = src; break
            if src == "exchangerate.host" and data.get("result"):
                rate = float(data["result"]); source = src; break
            if src == "frankfurter.dev" and data.get("rates", {}).get("PHP"):
                rate = float(data["rates"]["PHP"]); source = src; break
        except Exception:
            continue
    if rate is None:
        rate = 58.60
        source = "fallback (offline)"
    _cache.update({"rate": rate, "source": source, "ts": now})
    return rate, source, now

# ---------- Price Tag OCR ----------
def _clean_name(text):
    """Best-effort product name from OCR text: the line with the most letters,
    with prices and store/promo noise removed."""
    lines = [re.sub(r"\s+", " ", l).strip(" -:·|") for l in (text or "").splitlines()]
    lines = [l for l in lines if l]
    if not lines:
        return "Scanned Item"
    noise = ("supermarket", "hypermarket", "puregold", "robinsons", "savemore",
             "landers", "waltermart", "per kg", "/kg", "regular", "promo",
             "member", "discount", "price", "peso", "vat", "barcode")
    def score(line):
        letters = len(re.findall(r"[A-Za-z]", line))
        low = line.lower()
        return letters - 25 * sum(1 for n in noise if n in low)
    best = max(lines, key=score)
    best = re.sub(r"(?:₱|PHP|\bP)\s*[\d,]+(?:\.\d{1,2})?", " ", best, flags=re.I)
    best = re.sub(r"[\d,]+\.\d{2}", " ", best)
    best = re.sub(r"\s{2,}", " ", best).strip(" -:·|.,—_–")
    return best[:60] if len(best) >= 2 else "Scanned Item"

def _norm_name(s):
    """Comparison key so OCR punctuation/case differences still match one item."""
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

AUTO_SAVE_CONF = 80  # below this, the UI asks the user to confirm instead of auto-saving

# Words that mean "this number is not the shelf price"
_UNIT_AFTER = re.compile(
    r"\s*(?:(?:/\s*)|(?:per\s+))?(?:kg|kgs|g|grams?|ml|l|liters?|litres?|pcs?|pc|x)\b", re.I)
_STORE_WORDS = ("supermarket", "hypermarket", "puregold", "robinsons", "savemore",
                "landers", "waltermart", "sm store", "7-eleven", "mercury", "watsons",
                "price", "promo", "discount", "member", "regular", "per kg", "/kg",
                "vat", "barcode", "item", "total")

def _scan_price_candidates(text_line):
    """Every number on a line, with the context needed to judge if it's a price."""
    out = []
    for m in re.finditer(r"\d[\d,]*(?:\.\d{1,2})?", text_line or ""):
        raw = m.group(0)
        before = (text_line[max(0, m.start() - 8):m.start()] or "").strip().lower()
        after = (text_line[m.end():m.end() + 10] or "").strip().lower()
        digits = re.sub(r"\D", "", raw)
        try:
            value = float(raw.replace(",", ""))
        except Exception:
            continue
        out.append({
            "value": value, "raw": raw, "digits": digits,
            "decimals": len(raw.split(".")[1]) if "." in raw else 0,
            "has_currency": bool(re.search(r"(?:₱|php|p\.?)$", before)),
            "before": before, "after": after,
        })
    return out

def _score_price_candidate(c, line):
    """Higher = more likely to be the actual shelf price. None = reject outright."""
    v, digits = c["value"], c["digits"]
    if not (0.5 <= v <= 100000):
        return None
    if c["decimals"] == 0 and len(digits) >= 7:      # barcode / long product id
        return None
    if c["decimals"] == 0 and len(digits) == 6 and 1900 <= int(v) <= 2100:
        return None                                   # year
    score = 0.0
    if c["has_currency"]:
        score += 20
    if c["decimals"] == 2:
        score += 12
    elif c["decimals"] == 1:
        score += 4
    else:
        score -= 4
    if len(digits) > 6:
        score -= 12
    if v < 2:
        score -= 8
    if _UNIT_AFTER.match(c["after"]) or "/" in c["before"] or "per" in c["before"]:
        score -= 28                                   # unit price, not shelf price
    if re.search(r"\d{1,2}[/-]\d{1,2}", c["before"] + c["raw"] + c["after"]):
        score -= 18                                   # looks like a date
    score += min(6, (line.get("height") or 0) / 25.0)  # bigger text = shelf price
    score += max(-10, min(10, ((line.get("conf") or 0) - 50) / 5.0))
    return score

def _pick_price(lines):
    best = None
    for ln in lines:
        for c in _scan_price_candidates(ln.get("text", "")):
            s = _score_price_candidate(c, ln)
            if s is None:
                continue
            if best is None or s > best["score"]:
                best = dict(c, score=s, line=ln)
    return best

def _nice_case(s):
    s = (s or "").strip()
    if s.isupper():
        return " ".join(w.capitalize() if w.isalpha() else w for w in s.split())
    return s

def _choose_name(lines, price_line):
    """Best product-name line: most letters, minus store/promo lines, no price line."""
    best, best_score = None, 0.0
    for ln in lines:
        if ln is price_line:
            continue
        text = _clean_name(ln.get("text", ""))
        letters = len(re.findall(r"[A-Za-z]", text))
        if letters < 3:
            continue
        low = text.lower()
        score = letters + (ln.get("conf") or 0) / 4.0 + min(8, (ln.get("height") or 0) / 30.0)
        score -= 40 * sum(1 for w in _STORE_WORDS if w in low)
        if score > best_score:
            best, best_score = text, score
    return best

def _confidence(cand, name):
    """Deliberately conservative: a symbol-less integer read should not auto-save."""
    base = min(95.0, cand["line"].get("conf") or 70) * 0.7
    bonus = 0
    if cand["has_currency"]:
        bonus += 14
    if cand["decimals"] == 2:
        bonus += 12
    elif cand["decimals"] == 1:
        bonus += 8
    if 2 <= len(cand["digits"]) <= 6:
        bonus += 5
    if re.search(r"[A-Za-z]{3}", name or ""):
        bonus += 5
    if len(cand["digits"]) >= 7:
        bonus -= 25
    if cand["value"] < 1:
        bonus -= 15
    return int(max(0, min(99, round(base + bonus))))

def _lines_from_text(text):
    rows = [l for l in (text or "").splitlines() if l.strip()]
    rows = rows or [text or ""]
    return [{"text": r, "conf": 85, "height": 0} for r in rows]

def _extract_price_from_text(text):
    """Typed-text path: same scoring, but no image geometry."""
    lines = _lines_from_text(text)
    best = _pick_price(lines)
    if best is None:
        return None, _nice_case(_clean_name(text))
    name = _choose_name(lines, best["line"]) or _clean_name(text)
    return round(best["value"], 2), _nice_case(name)

@app.route("/api/exchange")
def api_exchange():
    rate, source, ts = fetch_usd_php()
    return jsonify({
        "pair": "USD/PHP",
        "usd_to_php": round(rate, 4),
        "php_to_usd": round(1 / rate, 6) if rate else None,
        "source": source,
        "fetched_at": datetime.utcfromtimestamp(ts).isoformat() + "Z",
        "live": source != "fallback (offline)",
    })

def _otsu_threshold(gray):
    """Otsu threshold from a grayscale PIL image histogram."""
    hist = gray.histogram()
    total = float(sum(hist))
    if not total:
        return 127
    sum_all = sum(i * h for i, h in enumerate(hist))
    w_b = sum_b = 0.0
    best_var = -1.0
    thr = 127
    for i, h in enumerate(hist):
        w_b += h
        if not w_b:
            continue
        w_f = total - w_b
        if not w_f:
            break
        sum_b += i * h
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > best_var:
            best_var, thr = var, i
    return thr

def _prepare_variants(img_bytes):
    """Write OCR-ready versions of the photo to temp files.

    Returns [(path, psm)]; the caller must delete the paths.
    Binarised + grayscale variants are tried because price tags vary a lot.
    """
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
        f.write(img_bytes)
        orig = f.name
    try:
        from PIL import Image, ImageOps, ImageFilter
    except Exception:
        return [(orig, "6"), (orig, "11")]
    paths = []
    try:
        with Image.open(orig) as im:
            im = ImageOps.exif_transpose(im).convert("L")
            w, h = im.size
            mx = max(w, h) or 1
            if mx > 2600:
                scale = 2600.0 / mx
            elif mx < 1000:
                scale = min(2.0, 1200.0 / mx)
            else:
                scale = 1.0
            if scale != 1.0:
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
            im = ImageOps.autocontrast(im)
            thr = _otsu_threshold(im)
            binar = im.point(lambda p: 255 if p > thr else 0, mode="L")
            sharp = im.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
            for variant, psm in ((binar, "6"), (sharp, "6"), (binar, "11")):
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                    path = f.name
                variant.save(path, "PNG")
                paths.append((path, psm))
        os.remove(orig)
    except Exception:
        paths.append((orig, "6"))
    return paths

def _run_tesseract_tsv(path, psm):
    return subprocess.run(
        [TESSERACT_CMD, path, "stdout", "--oem", "1", "--dpi", "300", "--psm", psm, "tsv"],
        capture_output=True, text=True, timeout=20,
    )

def _parse_tsv(stdout):
    """Group tesseract TSV words into lines with average confidence and height."""
    groups = {}
    for row in (stdout or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        try:
            conf = float(cols[10])
        except Exception:
            continue
        text = (cols[11] or "").strip()
        if conf < 0 or not text:
            continue
        try:
            left, top, width, height = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except Exception:
            left = top = width = height = 0
        key = (cols[1], cols[2], cols[3], cols[4])
        g = groups.setdefault(key, {"words": [], "conf": [], "top": 1 << 30, "height": 0})
        g["words"].append(text)
        g["conf"].append(conf)
        g["top"] = min(g["top"], top)
        g["height"] = max(g["height"], height)
    return [
        {"text": " ".join(g["words"]), "conf": sum(g["conf"]) / len(g["conf"]),
         "top": g["top"], "height": g["height"]}
        for g in groups.values()
    ]

def _read_tag_image(img_bytes):
    """OCR a price-tag photo and pick the most likely price + product name."""
    paths, lines = [], []
    try:
        paths = _prepare_variants(img_bytes)
        for path, psm in paths:
            out = _run_tesseract_tsv(path, psm)
            if out.returncode == 0 and out.stdout:
                lines.extend(_parse_tsv(out.stdout))
    finally:
        for path, _ in paths:
            try:
                os.remove(path)
            except Exception:
                pass
    # Collapse duplicate lines from the different variants, keeping the best read
    seen = {}
    for ln in lines:
        key = re.sub(r"\W+", " ", ln["text"].lower()).strip()
        if key and (key not in seen or ln["conf"] > seen[key]["conf"]):
            seen[key] = ln
    lines = list(seen.values())
    if not lines:
        return {"found": False, "confidence": 0,
                "error": "No text read from the photo. Fill the frame with the tag, well lit, and hold steady."}
    raw = "\n".join(ln["text"] for ln in lines)
    best = _pick_price(lines)
    if best is None:
        return {"found": False, "confidence": 0, "raw": raw[:500],
                "error": "No shelf price found. Point at the big ₱ number (e.g. 245.00)."}
    name = _choose_name(lines, best["line"]) or _clean_name(raw)
    name = _nice_case(name)
    return {"found": True, "price": round(best["value"], 2), "name": name,
            "confidence": _confidence(best, name), "raw": raw[:800]}

@app.route("/api/scan-tag", methods=["POST"])
def api_scan_tag():
    payload = request.get_json(silent=True) or {}
    img_b64 = payload.get("image", "")
    name_hint = (payload.get("name") or "").strip()
    if not img_b64:
        return jsonify({"found": False, "error": "No image provided"}), 400
    if "," in img_b64:
        img_b64 = img_b64.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(img_b64)
    except Exception:
        return jsonify({"found": False, "error": "Bad image data"}), 400
    try:
        result = _read_tag_image(img_bytes)
        if not result.get("found"):
            return jsonify({"found": False, "confidence": 0,
                            "error": result.get("error") or "Could not read the tag.",
                            "raw": result.get("raw", "")})
        price, name, conf = result["price"], name_hint or result["name"], result["confidence"]
        payload_out = {"found": True, "price": price, "name": name, "confidence": conf,
                       "raw": result.get("raw", "")}
        if conf < AUTO_SAVE_CONF:
            payload_out.update({
                "saved": False, "product": None,
                "message": f"Only {conf}% sure — check the name and price, then press Save changes.",
            })
            return jsonify(payload_out)
        product = _upsert_product(get_db(), name, price, source="tag-scan", bump=True)
        payload_out.update({"saved": True, "product": product})
        return jsonify(payload_out)
    except FileNotFoundError:
        return jsonify({"found": False, "error": "OCR engine (tesseract) not installed on the server. Install it with: brew install tesseract (macOS) or sudo apt install tesseract-ocr (Linux)."})
    except subprocess.TimeoutExpired:
        return jsonify({"found": False, "error": "OCR timed out — try a clearer photo."})
    except Exception as e:
        return jsonify({"found": False, "error": f"Scan failed: {e}"})

@app.route("/api/parse-tag-text", methods=["POST"])
def api_parse_tag_text():
    payload = request.get_json(silent=True) or {}
    text = payload.get("text", "")
    price, name = _extract_price_from_text(text)
    if price is None:
        return jsonify({"found": False, "error": "No price number in that text. Include a number like 245.00"})
    product = _upsert_product(get_db(), name, price, source="tag-scan", bump=True)
    return jsonify({
        "found": True, "price": round(price, 2), "confidence": 95, "saved": True,
        "name": product["name"] if product else name, "product": product,
    })

@app.route("/api/products")
def api_products():
    db = get_db()
    rows = db.execute("SELECT * FROM product_prices ORDER BY updated_at DESC, name LIMIT 300").fetchall()
    return jsonify({"count": len(rows), "products": [dict(r) for r in rows]})

@app.route("/api/parse-receipt", methods=["POST"])
def api_parse_receipt():
    text = (request.get_json(silent=True) or {}).get("text", "") or request.form.get("text", "")
    items = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.search(r"(?:₱|PHP|P)?\s*([\d,]+\.\d{2}|[\d,]+)", line)
        if not m:
            continue
        try:
            amt = float(m.group(1).replace(",", ""))
        except Exception:
            continue
        if amt <= 0 or amt > 50000:
            continue
        name = re.sub(r"(?:₱|PHP|P)?\s*[\d,]+\.\d{2}|[\d,]+", "", line).strip(" -:") or "Item"
        items.append({"name": name[:80], "price": round(amt, 2)})
    return jsonify({"count": len(items), "items": items, "total": round(sum(i["price"] for i in items), 2)})

@app.route("/api/lookup")
def api_lookup():
    barcode = (request.args.get("barcode") or "").strip()
    name = (request.args.get("name") or "").strip()
    db = get_db()
    if barcode:
        r = db.execute("SELECT * FROM product_prices WHERE barcode=?", (barcode,)).fetchone()
        if r:
            return jsonify({"found": True, "barcode": barcode, "name": r["name"], "price": r["price"], "category": r["category"], "store": r["store"], "source": r["source"], "times_seen": r["times_seen"]})
        return jsonify({"found": False, "barcode": barcode, "message": "Not in price history — enter name & price to save it as new."})
    if name:
        rows = db.execute("SELECT * FROM product_prices WHERE name LIKE ? ORDER BY times_seen DESC, updated_at DESC LIMIT 5", (f"%{name}%",)).fetchall()
        if rows:
            return jsonify({"found": True, "matches": [dict(r) for r in rows], "best": dict(rows[0])})
        return jsonify({"found": False, "matches": []})
    return jsonify({"found": False, "error": "Provide ?barcode= or ?name="})

# ---------- Product list helpers ----------
def _upsert_product(db, name, price, category=None, store=None, barcode=None,
                    source="tag-scan", bump=False):
    """Add or update a product in the scanned-products list.

    Matching: by barcode when given, otherwise by product name (so scanning the
    same item twice updates it instead of creating duplicates).
    """
    name = re.sub(r"\s+", " ", (name or "")).strip()
    try:
        price = round(float(price), 2)
    except Exception:
        return None
    if not name or price <= 0:
        return None
    row = None
    matched_by_name = False
    if barcode:
        row = db.execute("SELECT * FROM product_prices WHERE barcode=?", (barcode,)).fetchone()
    else:
        key_name = _norm_name(name)
        for cand in db.execute("SELECT * FROM product_prices").fetchall():
            if _norm_name(cand["name"]) == key_name:
                row = cand
                matched_by_name = True
                break
    if row:
        key = row["barcode"]
        # A re-scan shouldn't undo a nicer name/category/store set by the user.
        final_name = row["name"] if matched_by_name else name
        final_cat = category if category not in (None, "") else row["category"]
        final_store = store if store not in (None, "") else row["store"]
        db.execute("""
            UPDATE product_prices SET name=?, price=?, category=?, store=?, source=?,
                updated_at=CURRENT_TIMESTAMP, times_seen=times_seen+?
            WHERE barcode=?
        """, (final_name, price, final_cat, final_store,
              source or row["source"], 1 if bump else 0, key))
    else:
        prefix = "scan" if source == "tag-scan" else "item"
        key = barcode or f"{prefix}-{int(time.time()*1000)}"
        n = 1
        while db.execute("SELECT 1 FROM product_prices WHERE barcode=?", (key,)).fetchone():
            n += 1
            key = f"{prefix}-{int(time.time()*1000)}-{n}"
        db.execute("""
            INSERT INTO product_prices(barcode,name,price,category,store,source,times_seen)
            VALUES (?,?,?,?,?,?,1)
        """, (key, name, price, category or "Other", store or "", source or "tag-scan"))
    db.commit()
    return dict(db.execute("SELECT * FROM product_prices WHERE barcode=?", (key,)).fetchone())

# ---------- Data helpers ----------
def summary_data(month=None):
    month = month or date.today().strftime("%Y-%m")
    db = get_db()
    budgets = db.execute("SELECT * FROM budgets ORDER BY category").fetchall()
    spent_rows = db.execute("""
        SELECT category, SUM(amount) as total, COUNT(*) as cnt
        FROM transactions WHERE strftime('%Y-%m', date) = ?
        GROUP BY category
    """, (month,)).fetchall()
    spent_map = {r["category"]: r["total"] for r in spent_rows}
    categories = []
    total_budget = 0
    total_spent = 0
    alerts = []
    for b in budgets:
        limit = b["monthly_limit"] or 0
        spent = spent_map.get(b["category"], 0) or 0
        remaining = limit - spent
        pct = round((spent / limit * 100) if limit else 0, 1)
        total_budget += limit
        total_spent += spent
        if limit > 0 and pct >= 100:
            alerts.append(("red", f"{b['category']}: over budget by {php(abs(remaining))} ({pct}%)"))
        elif limit > 0 and pct >= 80:
            alerts.append(("", f"{b['category']}: 80%+ used — {php(remaining)} left of {php(limit)}"))
        categories.append({
            "category": b["category"], "limit": limit, "spent": round(spent,2),
            "remaining": round(remaining,2), "pct": pct,
            "status": "over" if pct>=100 else "warn" if pct>=80 else "ok"
        })
    remaining_total = total_budget - total_spent
    pct_total = round((total_spent/total_budget*100) if total_budget else 0,1)
    if pct_total >= 100:
        alerts.insert(0, ("red", f"Monthly budget exceeded: {php(total_spent)} / {php(total_budget)}"))
    shopping = db.execute("SELECT * FROM shopping_items ORDER BY purchased, created_at DESC").fetchall()
    pending = [s for s in shopping if not s["purchased"]]
    est_total = sum((s["quantity"] or 1)*(s["est_price"] or 0) for s in pending)
    recent = db.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC LIMIT 10").fetchall()
    stores = db.execute("SELECT store, SUM(amount) as total, COUNT(*) as cnt FROM transactions WHERE store!='' AND strftime('%Y-%m', date)=? GROUP BY store ORDER BY total DESC", (month,)).fetchall()
    prices_recent = db.execute("SELECT * FROM product_prices ORDER BY updated_at DESC LIMIT 20").fetchall()
    today_total = db.execute("SELECT COALESCE(SUM(amount),0) t, COUNT(*) c FROM transactions WHERE date=?", (date.today().isoformat(),)).fetchone()
    return {
        "month": month, "total_budget": total_budget, "total_spent": round(total_spent,2),
        "remaining": round(remaining_total,2), "pct_total": pct_total,
        "categories": categories, "alerts": alerts,
        "shopping": shopping, "pending": pending, "est_total": round(est_total,2),
        "recent": recent, "stores": stores, "prices_recent": prices_recent,
        "today_total": today_total["t"] or 0, "today_count": today_total["c"] or 0,
    }

# ---------- Shared layout (mobile-first) ----------
LAYOUT_CSS = """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
*{box-sizing:border-box} body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;background:#f3f6f4;color:#1c2b24;padding-bottom:78px}
a{color:#137547;text-decoration:none}
.wrap{max-width:1000px;margin:0 auto;padding:14px}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:10px;background:#0f3d2e;color:#fff;padding:10px 14px;border-radius:12px;margin-bottom:12px;flex-wrap:wrap}
.topbar h1{margin:0;font-size:18px}
.clock{text-align:right;line-height:1.1}
.clock .time{font-size:22px;font-weight:800;font-variant-numeric:tabular-nums}
.clock .date{font-size:11px;color:#bff0d4}
.card{background:#fff;border:1px solid #e3ebe6;border-radius:12px;padding:14px;margin-bottom:12px}
.card h3{margin:0 0 8px;font-size:13px;color:#5b6b62;text-transform:uppercase;letter-spacing:.04em}
.big{font-size:26px;font-weight:800}
.muted{color:#7a8a81;font-size:13px}
.bar{background:#eef3f0;border-radius:999px;height:10px;overflow:hidden;margin:8px 0}
.bar>div{height:100%;background:#1db954}
.bar>div.warn{background:#ff9800}.bar>div.over{background:#e53935}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:7px 6px;border-bottom:1px solid #edf1ee;vertical-align:top}
th{color:#5b6b62;font-size:11px;text-transform:uppercase}
form{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
input,select,textarea{padding:9px 10px;border:1px solid #d6e2db;border-radius:8px;font-size:15px}
textarea{width:100%;min-height:80px;font-family:ui-monospace,Menlo,monospace}
button{background:#137547;color:#fff;border:0;padding:10px 16px;border-radius:10px;cursor:pointer;font-weight:700;font-size:15px}
button.secondary{background:#e8f3ec;color:#137547}
button.scan{background:#0f3d2e;font-size:16px;padding:12px 18px}
.pill{display:inline-block;padding:2px 8px;border-radius:999px;background:#e8f3ec;color:#137547;font-size:12px;font-weight:700}
.alert{padding:10px 12px;border-radius:8px;background:#fff8e1;border:1px solid #ffe082;margin:8px 0;font-size:14px}
.alert.red{background:#ffebee;border-color:#ffcdd2}
.done{opacity:.6;text-decoration:line-through}
footer{color:#7a8a81;font-size:13px;text-align:center;padding:16px}
.bottomnav{position:fixed;left:0;right:0;bottom:0;background:#0f3d2e;display:flex;justify-content:space-around;padding:8px 4px calc(8px + env(safe-area-inset-bottom));z-index:50}
.bottomnav a{color:#bff0d4;font-size:12px;text-align:center;padding:6px 8px;border-radius:8px;line-height:1.1}
.bottomnav a.active{background:#137547;color:#fff;font-weight:700}
.bottomnav .ico{font-size:22px;display:block}
#tagCam{width:100%;border-radius:12px;background:#000;display:none;margin:8px 0}
#tagCanvas{display:none}
.prodgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:10px}
.prodcard{background:#fff;border:1px solid #e3ebe6;border-radius:12px;padding:12px}
.prodhead{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
.prodname{font-weight:700;font-size:16px;line-height:1.25}
.prodprice{font-size:21px;font-weight:900;color:#0f3d2e;white-space:nowrap}
.prodacts{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.prodedit{display:none;gap:6px;margin-top:10px}
.prodedit.open{display:flex}
.prodmini-row{display:flex;justify-content:space-between;gap:10px;padding:7px 0;border-bottom:1px solid #edf1ee;font-size:14px}
.prodmini-row:last-child{border-bottom:0}
.prodmini-name{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.prodmini-price{color:#0f3d2e;font-weight:800;white-space:nowrap}
button.danger{background:#fdecea;color:#b3261e}
.fxrow{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.tag{font-size:11px;padding:2px 7px;border-radius:999px;background:#fff3cd;color:#664d03;font-weight:700}
.tag.live{background:#d1e7dd;color:#0f5132}
.bigprice{font-size:42px;font-weight:900;text-align:center;color:#0f3d2e;margin:6px 0}
.scan-total{font-size:30px;font-weight:900;text-align:center}
.flash{animation:flash .4s}
@keyframes flash{0%{background:#fff3cd}100%{background:transparent}}
.quick{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.quick button{padding:14px}
@media(max-width:560px){
  .big{font-size:22px} .topbar h1{font-size:16px} .clock .time{font-size:18px}
  th,td{font-size:13px;padding:6px 4px}
}
</style>
"""

def layout(title, active, body, extra_js=""):
    nav_items = [
        ("scan_page", "🏷️", "Scan"),
        ("dashboard_page", "🏠", "Dashboard"),
        ("shopping_page", "🛍️", "Shopping"),
        ("log_page", "🧾", "Log"),
        ("products_page", "📦", "Products"),
        ("settings_page", "⚙️", "Settings"),
    ]
    # map active short-name -> endpoint for highlighting
    active_map = {
        "scan": "scan_page", "dashboard": "dashboard_page", "shopping": "shopping_page",
        "log": "log_page", "products": "products_page", "history": "products_page",
        "settings": "settings_page",
    }
    active_ep = active_map.get(active, active)
    nav = "".join(
        f'<a href="{url_for(k)}" class="{"active" if k==active_ep else ""}"><span class="ico">{ico}</span>{label}</a>'
        for k, ico, label in nav_items
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title} · Grocery Tracker</title>{LAYOUT_CSS}</head>
<body><div class="wrap">
<div class="topbar"><h1>🛒 Grocery Tracker</h1>
<div class="clock"><div class="time" id="clock">--:--:--</div><div class="date" id="dateline">Philippine Time</div></div></div>
{body}
<footer>₱ PHP · Flask + SQLite · <a href="/api/summary">API</a></footer>
</div>
<nav class="bottomnav">{nav}</nav>
<script>
function tickClock(){{
  const now = new Date();
  document.getElementById('clock').textContent = now.toLocaleTimeString('en-PH', {{timeZone:'Asia/Manila', hour12:false}});
  document.getElementById('dateline').textContent = now.toLocaleDateString('en-PH', {{timeZone:'Asia/Manila', weekday:'short', month:'short', day:'numeric', year:'numeric'}}) + ' · PHT';
}}
tickClock(); setInterval(tickClock, 1000);
const fmtPHP = n => '₱' + Number(n).toLocaleString('en-PH', {{minimumFractionDigits:2, maximumFractionDigits:2}});
const fmtUSD = n => '$' + Number(n).toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}});
{extra_js}
</script>
</body></html>"""

def cats_opts(selected=""):
    return "".join(f"<option {'selected' if c==selected else ''}>{c}</option>" for c in CATEGORIES)

def stores_opts(selected=""):
    return "".join(f"<option {'selected' if c==selected else ''}>{c}</option>" for c in PH_STORES)

# ---------- Page: SCAN (home / hero) ----------
@app.route("/")
@app.route("/scan")
def scan_page(next_url=None, msg=None):
    s = summary_data()
    barcode = request.args.get("barcode", "")
    ex = request.args.get("ex", "")
    body = f"""
    <div class="card">
      <h3>🏷️ Scan Price Tag</h3>
      <div class="muted">Point at the big ₱ number on the tag. The price is read for you.</div>
      <video id="tagCam" autoplay playsinline muted></video>
      <canvas id="tagCanvas"></canvas>
      <button class="scan" style="width:100%" onclick="startTagCam()">📷 Open Camera</button>
      <button class="scan" style="width:100%;margin-top:8px" onclick="snapAndScan()">Snap &amp; Read Price</button>
      <button class="secondary" style="width:100%;margin-top:8px" onclick="stopTagCam()">Close Camera</button>
      <input id="tagFile" type="file" accept="image/*" capture="environment" style="display:none" onchange="scanTagFile(this)">
      <button class="secondary" style="width:100%;margin-top:8px" onclick="scanByBarcode()">📥 Scan Barcode</button>
      <div id="tagMsg" class="muted" style="margin:10px 0"></div>
      <div id="tagResult"></div>
      <div id="bigPrice" class="bigprice" style="display:none"></div>
    </div>
    <div class="card">
      <h3>✍️ Type the tag instead <span class="muted">(no camera?)</span></h3>
      <form onsubmit="return parseTagText(event)">
        <input id="tagText" placeholder="e.g. Jasmine Rice 5kg — ₱245.00" style="flex:1;min-width:200px">
        <button type="submit">Read Price →</button>
      </form>
    </div>
    <div class="card" id="scanFormCard">
      <h3>Item details <span class="muted">(already saved — edit here if needed)</span></h3>
      <form method="post" action="/scan/save">
        <input type="hidden" id="fBarcode" name="barcode" value="">
        <input id="fName" name="name" placeholder="Item name" required style="flex:1;min-width:170px">
        <input id="fPrice" name="price" type="number" step="0.01" placeholder="Price ₱" required style="width:120px">
        <select id="fCategory" name="category">{cats_opts()}</select>
        <select id="fStore" name="store">{stores_opts()}</select>
        <button type="submit" style="width:100%">💾 Save changes</button>
      </form>
      <div class="quick">
        <button class="secondary" onclick="addScannedToShopping()">＋ Shopping List</button>
        <button onclick="logScannedPurchase()">🧾 Log Purchase</button>
      </div>
      <div id="scanMsg" class="muted" style="margin-top:8px">{msg or ''}</div>
    </div>
    <div class="card">
      <h3>📦 Scanned products <span class="muted">(auto-listed)</span></h3>
      <div id="prodList"><div class="muted">Loading…</div></div>
      <a href="/products" style="display:block;margin-top:10px"><button class="secondary" style="width:100%">View all · edit or delete →</button></a>
    </div>
    <div class="card">
      <h3>🛒 Today's Scan Run <span class="muted">(running total)</span></h3>
      <div class="scan-total" id="runTotal">{php(s['today_total'])}</div>
      <div class="muted" style="text-align:center">{s['today_count']} item(s) logged today</div>
      <div style="text-align:center;margin-top:8px">
        <button class="secondary" onclick="clearRun()">↺ Reset display</button>
      </div>
    </div>
    <div class="card">
      <h3>⚡ Quick add (known items, tap to log)</h3>
      <div class="quick">
        {"".join(f'''<form method="post" action="/transactions" style="margin:0"><input type="hidden" name="date" value="{date.today().isoformat()}"><input type="hidden" name="category" value="Other"><input type="hidden" name="amount" value="{p["price"]}"><input type="hidden" name="notes" value="{p["name"].replace(chr(34), "&quot;")}"><button class="secondary" style="width:100%">+ {p["name"][:22]} · {php(p["price"])}</button></form>''' for p in s["prices_recent"][:6])}
      </div>
    </div>
    <details class="card">
      <summary><strong>🧾 Paste a whole receipt instead →</strong></summary>
      <form onsubmit="return parseReceipt(event)">
        <textarea id="receiptText" placeholder="Paste receipt lines, e.g.:&#10;Jasmine Rice 5kg .... 245.00&#10;Eden Cheese 200g .... 85.50"></textarea>
        <button type="submit">Extract &amp; Total →</button>
      </form>
      <div id="receiptOut"></div>
    </details>
    """
    js = """
let tagStream = null;
function tagMsg(){ return document.getElementById('tagMsg'); }
async function startTagCam(){
  const v = document.getElementById('tagCam');
  const msg = tagMsg();
  if(!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    msg.innerHTML = '📷 The live camera only works on <strong>localhost</strong> or <strong>HTTPS</strong>. You are probably opening this from a phone over Wi-Fi — tap <strong>🖼️ Use a Photo Instead</strong> below, it works everywhere.';
    return;
  }
  msg.textContent = 'Requesting camera…';
  try{
    const hd = {width:{ideal:1920}, height:{ideal:1080}};
    try{
      tagStream = await navigator.mediaDevices.getUserMedia({video:Object.assign({facingMode:{ideal:'environment'}}, hd), audio:false});
    }catch(e1){
      tagStream = await navigator.mediaDevices.getUserMedia({video:hd, audio:false});
    }
    v.srcObject = tagStream; v.style.display='block';
    await new Promise(res => {
      if(v.readyState >= 2 && v.videoWidth) return res();
      v.onloadedmetadata = res; setTimeout(res, 3000);
    });
    try{ await v.play(); }catch(e){}
    msg.textContent = 'Camera live — fill the frame with the price tag, then Snap & Read Price.';
  }catch(e){
    const name = (e && e.name) || String(e);
    const why = name === 'NotAllowedError' ? 'Camera permission was blocked. Allow camera access for this site, then retry.'
              : name === 'NotFoundError' ? 'No camera found on this device.'
              : 'Camera unavailable (' + name + ').';
    msg.textContent = why + ' You can still use 🖼️ Use a Photo Instead below.';
  }
}
function stopTagCam(){ if(tagStream){ tagStream.getTracks().forEach(t=>t.stop()); tagStream=null; } document.getElementById('tagCam').style.display='none'; }
function frameToDataUrl(source, w, h){
  const c = document.getElementById('tagCanvas');
  const max = 2000;
  const s = Math.min(1, max / Math.max(w, h));
  c.width = Math.round(w*s); c.height = Math.round(h*s);
  c.getContext('2d').drawImage(source, 0, 0, c.width, c.height);
  return c.toDataURL('image/jpeg', 0.9);
}
async function snapAndScan(){
  const v = document.getElementById('tagCam');
  const msg = tagMsg();
  if(!v.srcObject){ msg.textContent='Open the camera first — or tap 🖼️ Use a Photo Instead.'; return; }
  if(v.readyState < 2 || !v.videoWidth){ msg.textContent='Camera is still warming up — tap Snap again in a second.'; return; }
  sendTagImage(frameToDataUrl(v, v.videoWidth, v.videoHeight));
}
function scanTagFile(input){
  const file = input.files && input.files[0];
  if(!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const im = new Image();
    im.onload = () => sendTagImage(frameToDataUrl(im, im.naturalWidth, im.naturalHeight));
    im.onerror = () => { tagMsg().textContent='Could not read that image file — try another photo.'; };
    im.src = reader.result;
  };
  reader.readAsDataURL(file);
  input.value = '';
}
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function loadProducts(){
  const box = document.getElementById('prodList');
  if(!box) return;
  try{
    const r = await fetch('/api/products');
    const d = await r.json();
    if(!d.products.length){
      box.innerHTML = '<div class="muted">Nothing yet — scan a price tag and the product shows up here.</div>';
      return;
    }
    box.innerHTML = d.products.slice(0,6).map(p =>
      '<div class="prodmini-row"><span class="prodmini-name">'+esc(p.name)+'</span><span class="prodmini-price">'+fmtPHP(p.price)+'</span></div>'
    ).join('');
  }catch(e){ box.innerHTML = '<div class="muted">Could not load products.</div>'; }
}
loadProducts();

async function scanByBarcode(){
  const barcode = prompt('Enter the product barcode (e.g. 4800012345678)');
  if(!barcode) return;
  const msg = tagMsg();
  msg.textContent = 'Looking up barcode…';
  try{
    const r = await fetch('/api/lookup?barcode=' + encodeURIComponent(barcode));
    const d = await r.json();
    msg.textContent = '';
    if(d.found){
      document.getElementById('fPrice').value = d.price;
      document.getElementById('fName').value = d.name;
      document.getElementById('fBarcode').value = d.barcode;
      const big = document.getElementById('bigPrice');
      big.textContent = fmtPHP(d.price); big.style.display='block'; big.classList.remove('flash'); void big.offsetWidth; big.classList.add('flash');
      tagMsg().innerHTML = '✅ Found in database: <strong>' + esc(d.name) + '</strong> — <strong>' + fmtPHP(d.price) + '</strong> — press <strong>Save changes</strong>.';
      document.getElementById('tagResult').innerHTML = '<div class="alert">🏷️ <strong>' + fmtPHP(d.price) + '</strong> · ' + esc(d.name||'') + '</div>';
    } else {
      tagMsg().innerHTML = '❌ Barcode not found in database. You can <strong>save it as a new product</strong> — enter name, price, category, store below.<br><br>' + d.message;
      document.getElementById('fBarcode').value = barcode;
    }
  }catch(e){
    msg.textContent='❌ Could not reach the lookup service.';
  }
}

function showScanResult(d){
  document.getElementById('fPrice').value = d.price;
  document.getElementById('fBarcode').value = (d.product && d.product.barcode) || '';
  if(d.name) document.getElementById('fName').value = d.name;
  const big = document.getElementById('bigPrice');
  big.textContent = fmtPHP(d.price); big.style.display='block';
  big.classList.remove('flash'); void big.offsetWidth; big.classList.add('flash');
  const pct = (typeof d.confidence === 'number') ? ' (' + d.confidence + '% sure)' : '';
  if(d.saved){
    tagMsg().innerHTML = '✅ Added to products: <strong>' + esc(d.name) + '</strong> — <strong>' + fmtPHP(d.price) + '</strong>' + pct + ' · <a href="/products">Edit in Products →</a>';
    loadProducts();
  } else {
    tagMsg().innerHTML = '⚠️ Low confidence' + pct + ' — check the name &amp; price, then press <strong>Save changes</strong>.';
  }
  document.getElementById('tagResult').innerHTML =
    '<div class="alert' + (d.saved ? '' : ' red') + '">🏷️ <strong>' + fmtPHP(d.price) + '</strong> · ' + esc(d.name||'') + pct + '</div>';
}
async function sendTagImage(dataUrl){
  const msg = tagMsg();
  msg.textContent = 'Reading price tag…';
  document.getElementById('tagResult').innerHTML = '';
  try{
    const r = await fetch('/api/scan-tag',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({image:dataUrl})});
    const d = await r.json();
    if(d.found){ showScanResult(d); }
    else { msg.textContent='❌ '+(d.error||'No price detected')+' — hold steady & well-lit, or type the tag below.'; }
  }catch(e){
    msg.textContent='❌ Could not reach the scanner ('+e+'). Is the server still running?';
  }
}
async function parseTagText(e){
  e.preventDefault();
  const r = await fetch('/api/parse-tag-text',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:document.getElementById('tagText').value})});
  const d = await r.json();
  if(d.found){ showScanResult(d); }
  else { tagMsg().textContent='❌ '+(d.error||'No price found'); }
  return false;
}
async function quickLog(name, price){
  const today = new Date().toISOString().slice(0,10);
  await fetch('/transactions',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({date:today, store:'', category:'Other', amount:price, notes:name})});
  location.reload();
}
function clearRun(){ document.getElementById('runTotal').textContent='₱0.00'; }
function addScannedToShopping(){
  const name=document.getElementById('fName').value.trim();
  const price=parseFloat(document.getElementById('fPrice').value)||0;
  const cat=document.getElementById('fCategory').value;
  if(!name){ alert('Enter an item name first (scan or type).'); return; }
  const f=document.createElement('form'); f.method='POST'; f.action='/shopping';
  f.innerHTML='<input name="name" value="'+name.replace(/"/g,'&quot;')+'"><input name="quantity" value="1"><input name="unit" value="pcs"><input name="est_price" value="'+price+'"><input name="category" value="'+cat+'">';
  document.body.appendChild(f); f.submit();
}
function logScannedPurchase(){
  const name=document.getElementById('fName').value.trim();
  const price=parseFloat(document.getElementById('fPrice').value);
  const cat=document.getElementById('fCategory').value;
  const store=document.getElementById('fStore').value;
  if(!name||isNaN(price)){ alert('Enter name & price first.'); return; }
  const f=document.createElement('form'); f.method='POST'; f.action='/transactions';
  f.innerHTML='<input name="date" value="'+new Date().toISOString().slice(0,10)+'"><input name="store" value="'+store.replace(/"/g,'&quot;')+'"><input name="category" value="'+cat+'"><input name="amount" value="'+price+'"><input name="notes" value="'+name.replace(/"/g,'&quot;')+'">';
  document.body.appendChild(f); f.submit();
}
async function parseReceipt(e){
  e.preventDefault();
  const r = await fetch('/api/parse-receipt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:document.getElementById('receiptText').value})});
  const d = await r.json();
  const out=document.getElementById('receiptOut');
  if(!d.count){ out.innerHTML='<p class="muted">No prices found.</p>'; return false; }
  out.innerHTML='<p><strong>'+d.count+' item(s), total '+fmtPHP(d.total)+'</strong></p>'+d.items.map(i=>'<div>'+i.name+' — <strong>'+fmtPHP(i.price)+'</strong></div>').join('')+'<button type="button" onclick="importReceipt('+JSON.stringify(d.items).replace(/"/g,'&quot;')+')">＋ Log all as purchase</button>';
  return false;
}
async function importReceipt(items){
  for(const i of items){ await fetch('/transactions',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({date:new Date().toISOString().slice(0,10), store:'Receipt Import', category:'Other', amount:i.price, notes:i.name})}); }
  location.reload();
}
"""
    return render_template_string(layout("Scan", "scan", body, js))

@app.route("/scan/save", methods=["POST"])
def save_scan():
    name = (request.form.get("name") or "").strip()
    try: price = float(request.form.get("price") or 0)
    except: price = 0
    category = request.form.get("category") or "Other"
    store = (request.form.get("store") or "").strip()
    barcode = (request.form.get("barcode") or "").strip() or None
    if name and price > 0:
        _upsert_product(get_db(), name, price, category, store, barcode=barcode, source="tag-scan")
    return redirect(url_for("products_page"))

# ---------- Page: DASHBOARD ----------
@app.route("/dashboard")
def dashboard_page():
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    s = summary_data(month)
    rates_ok = True
    alerts_html = "".join(f'<div class="alert {cls}">{msg}</div>' for cls, msg in s["alerts"]) or '<div class="muted">No budget alerts — you\'re on track.</div>'
    cat_rows = "".join(f"""
      <tr><td><span class="pill">{c['category']}</span></td><td>{php(c['spent'])} / {php(c['limit'])}</td>
      <td style="min-width:110px"><div class="bar"><div class="{c['status']}" style="width:{min(c['pct'],100)}%"></div></div><span class="muted">{c['pct']}%</span></td>
      <td>{php(c['remaining'])}</td></tr>""" for c in s["categories"])
    body = f"""
    <form method="get"><label class="muted">Month <input type="month" name="month" value="{s['month']}"></label> <button>View</button></form>
    <div class="grid">
      <div class="card"><h3>Monthly Budget</h3><div class="big">{php(s['total_budget'])}</div><div class="muted">{s['month']}</div></div>
      <div class="card"><h3>Total Spent</h3><div class="big">{php(s['total_spent'])}</div><div class="bar"><div class="{'over' if s['pct_total']>=100 else 'warn' if s['pct_total']>=80 else ''}" style="width:{min(s['pct_total'],100)}%"></div></div><div class="muted">{s['pct_total']}% used</div></div>
      <div class="card"><h3>Remaining</h3><div class="big">{php(s['remaining'])}</div><div class="muted">{'⚠️ Over budget' if s['remaining']<0 else 'Budget left'}</div></div>
      <div class="card"><h3>Shopping Est.</h3><div class="big">{php(s['est_total'])}</div><div class="muted">{len(s['pending'])} item(s) pending</div></div>
    </div>
    <div class="card"><h3>⚠️ Monitoring Alerts</h3>{alerts_html}</div>
    <div class="card"><h3>Category Budgets</h3>
      <table><tr><th>Category</th><th>Spent / Limit</th><th>Usage</th><th>Left</th></tr>{cat_rows or '<tr><td colspan=4 class="muted">No category budgets yet — set your first one below.</td></tr>'}</table>
      <h4 style="margin-top:12px">Update a budget (₱)</h4>
      <form method="post" action="/budgets"><select name="category">{cats_opts()}</select><input name="limit" type="number" step="0.01" min="0" placeholder="Monthly limit ₱" required><button>Save</button></form>
    </div>
    <div class="card"><h3>🏬 Spending by Store (this month)</h3>
      {"".join(f'<div>{r["store"]} — <strong>{php(r["total"])}</strong> ({r["cnt"]} trips)</div>' for r in s["stores"]) or '<div class="muted">No store data this month.</div>'}
    </div>
    """
    return render_template_string(layout("Dashboard", "dashboard", body))

# ---------- Page: SHOPPING ----------
@app.route("/shopping")
def shopping_page():
    s = summary_data()
    shop_rows = "".join(f"""
      <tr>
        <td><form method="post" action="/shopping/{r['id']}/toggle" style="margin:0"><button class="secondary" style="padding:6px 10px">{'✓' if r['purchased'] else '○'}</button></form></td>
        <td class="{'done' if r['purchased'] else ''}"><strong>{r['name']}</strong><br><span class="muted">{r['category']}</span></td>
        <td>{r['quantity']} {r['unit']}<br>{php(r['est_price'] or 0)}</td>
        <td><form method="post" action="/shopping/{r['id']}/delete" style="margin:0" onsubmit="return confirm('Delete?')"><button class="secondary" style="padding:6px 10px">✕</button></form></td>
      </tr>""" for r in s["shopping"]) or "<tr><td colspan=4 class=muted>Empty — add below or scan on the Scan page.</td></tr>"
    body = f"""
    <div class="card"><h3>🛍️ Shopping List</h3>
      <div class="muted">Estimated total for pending items: <strong>{php(s['est_total'])}</strong></div>
      <table><tr><th>✓</th><th>Item</th><th>Qty · Price</th><th></th></tr>{shop_rows}</table>
    </div>
    <div class="card"><h3>Add item</h3>
      <form method="post" action="/shopping">
        <input name="name" placeholder="Item name" required style="flex:1;min-width:170px">
        <input name="quantity" type="number" step="0.1" value="1" style="width:80px">
        <input name="unit" placeholder="pcs/kg/L" value="pcs" style="width:90px">
        <input name="est_price" type="number" step="0.01" placeholder="Est ₱" style="width:100px">
        <select name="category">{cats_opts()}</select>
        <button>Add</button>
      </form>
    </div>
    """
    return render_template_string(layout("Shopping", "shopping", body))

# ---------- Page: LOG ----------
@app.route("/log")
def log_page():
    s = summary_data()
    recent_rows = "".join(f"""
      <tr><td>{r['date']}<br><span class="muted">{r['store'] or '—'}</span></td><td>{r['category']}<br><span class="muted">{r['notes']}</span></td><td><strong>{php(r['amount'])}</strong></td>
      <td><form method="post" action="/transactions/{r['id']}/delete" style="margin:0" onsubmit="return confirm('Delete?')"><button class="secondary" style="padding:6px 10px">✕</button></form></td></tr>"""
      for r in s["recent"]) or "<tr><td colspan=4 class=muted>No transactions yet.</td></tr>"
    body = f"""
    <div class="card"><h3>🧾 Log Purchase</h3>
      <form method="post" action="/transactions">
        <input name="date" type="date" value="{date.today().isoformat()}" required>
        <input name="store" placeholder="Store (Puregold, SM…)" list="stores" style="flex:1;min-width:150px">
        <datalist id="stores">{stores_opts()}</datalist>
        <select name="category">{cats_opts()}</select>
        <input name="amount" type="number" step="0.01" placeholder="Amount ₱" required style="width:120px">
        <input name="notes" placeholder="Notes (optional)" style="flex:1;min-width:150px">
        <button style="width:100%">🧾 Log Purchase</button>
      </form>
    </div>
    <div class="card"><h3>Recent Transactions</h3>
      <table><tr><th>Date · Store</th><th>Category · Notes</th><th>Amount</th><th></th></tr>{recent_rows}</table>
    </div>
    """
    return render_template_string(layout("Log", "log", body))

# ---------- Page: PRODUCTS (auto-listed scans, full CRUD) ----------
def _product_card(r):
    bc = html.escape(quote(r["barcode"] or "", safe=""))
    nm = html.escape(r["name"] or "")
    store = html.escape(r["store"] or "")
    cat = html.escape(r["category"] or "Other")
    seen = r["times_seen"] or 1
    seen_txt = f"seen {seen}×" if seen > 1 else "new"
    search = html.escape(((r["name"] or "") + " " + (r["store"] or "") + " " + (r["category"] or "")).lower())
    return f"""
    <div class="prodcard" data-search="{search}">
      <div class="prodhead">
        <div>
          <div class="prodname">{nm}</div>
          <div class="muted" style="margin-top:4px">
            <span class="pill">{cat}</span> · {store or 'No store'} · {seen_txt}
          </div>
        </div>
        <div class="prodprice">{php(r['price'])}</div>
      </div>
      <div class="prodacts">
        <form method="post" action="/products/{bc}/log" style="margin:0">
          <button class="secondary" style="padding:7px 10px">🧾 Log purchase</button>
        </form>
        <button class="secondary" style="padding:7px 10px" onclick="toggleEdit(this)">✏️ Edit</button>
        <form method="post" action="/products/{bc}/delete" style="margin:0" onsubmit="return confirm('Delete this product?')">
          <button class="danger" style="padding:7px 10px">🗑 Delete</button>
        </form>
      </div>
      <form class="prodedit" method="post" action="/products/save">
        <input type="hidden" name="barcode" value="{bc}">
        <input name="name" value="{nm}" required placeholder="Item name" style="flex:1;min-width:150px">
        <input name="price" type="number" step="0.01" min="0.01" value="{r['price']}" required style="width:110px">
        <select name="category">{cats_opts(r['category'])}</select>
        <input name="store" value="{store}" list="stores" placeholder="Store" style="flex:1;min-width:120px">
        <button style="padding:8px 12px">💾 Save changes</button>
      </form>
    </div>"""

@app.route("/products")
@app.route("/history")
def products_page():
    db = get_db()
    rows = db.execute("SELECT * FROM product_prices ORDER BY updated_at DESC, name LIMIT 300").fetchall()
    cards = "".join(_product_card(r) for r in rows) or (
        '<div class="card"><div class="muted">No products yet. Scan a price tag on the '
        '<a href="/scan">Scan page</a> and it appears here automatically.</div></div>'
    )
    body = f"""
    <div class="card">
      <h3>📦 Products <span class="muted">{len(rows)} item(s)</span></h3>
      <div class="muted">Every scan adds the product name + price here automatically. Edit or delete anything below.</div>
      <input id="prodSearch" placeholder="🔍 Search by name, store or category…" oninput="filterProducts(this.value)" style="width:100%;margin-top:10px">
    </div>
    <div class="grid prodgrid" id="prodGrid">{cards}</div>
    <div class="card">
      <details>
        <summary><strong>＋ Add a product manually</strong></summary>
        <form method="post" action="/products/save">
          <input name="name" placeholder="Item name" required style="flex:1;min-width:160px">
          <input name="price" type="number" step="0.01" min="0.01" placeholder="Price ₱" required style="width:110px">
          <select name="category">{cats_opts()}</select>
          <input name="store" placeholder="Store" list="stores" style="flex:1;min-width:130px">
          <button style="width:100%">💾 Add to products</button>
        </form>
      </details>
    </div>
    <datalist id="stores">{stores_opts()}</datalist>
    """
    js = """
function toggleEdit(btn){
  const form = btn.closest('.prodcard').querySelector('.prodedit');
  form.classList.toggle('open');
  if(form.classList.contains('open')) form.querySelector('input[name=name]').focus();
}
function filterProducts(q){
  q = (q||'').toLowerCase().trim();
  document.querySelectorAll('#prodGrid .prodcard').forEach(c=>{
    c.style.display = (!q || (c.dataset.search||'').indexOf(q) !== -1) ? '' : 'none';
  });
}
"""
    return render_template_string(layout("Products", "products", body, js))

@app.route("/products/save", methods=["POST"])
def save_product():
    name = (request.form.get("name") or "").strip()
    try: price = float(request.form.get("price") or 0)
    except: price = 0
    category = request.form.get("category") or "Other"
    store = (request.form.get("store") or "").strip()
    barcode = (request.form.get("barcode") or "").strip() or None
    if name and price > 0:
        _upsert_product(get_db(), name, price, category, store, barcode=barcode, source="manual")
    return redirect(url_for("products_page"))

@app.route("/products/<barcode>/delete", methods=["POST"])
def delete_product(barcode):
    db = get_db()
    db.execute("DELETE FROM product_prices WHERE barcode=?", (barcode,))
    db.commit()
    return redirect(url_for("products_page"))

@app.route("/products/<barcode>/log", methods=["POST"])
def log_product(barcode):
    db = get_db()
    r = db.execute("SELECT * FROM product_prices WHERE barcode=?", (barcode,)).fetchone()
    if r:
        db.execute("INSERT INTO transactions(date, store, category, amount, notes) VALUES (?,?,?,?,?)",
                   (date.today().isoformat(), r["store"] or "", r["category"] or "Other", r["price"], r["name"]))
        db.commit()
    return redirect(url_for("products_page"))

# ---------- Page: SETTINGS ----------
@app.route("/settings")
def settings_page():
    rate, src, ts = fetch_usd_php()
    live = src != "fallback (offline)"
    body = f"""
    <div class="card">
      <h3>💱 Live Exchange Rate — USD ⇄ PHP <span class="tag {'live' if live else ''}" id="fxTag">{'LIVE' if live else 'OFFLINE FALLBACK'}</span></h3>
      <div class="big">₱<span id="fxRate">{rate:.4f}</span> <span class="muted" style="font-size:14px">/ $1 USD</span></div>
      <div class="muted">₱1 = $<span id="fxInv">{(1/rate):.4f}</span> USD · source: <span id="fxSrc">{src}</span> · <a href="/api/exchange" target="_blank">raw JSON</a></div>
      <div class="fxrow" style="margin-top:10px">
        <label>$ USD <input id="usdIn" type="number" step="0.01" placeholder="100" style="width:120px"></label><span>→</span><strong id="phpOut">₱—</strong>
      </div>
      <div class="fxrow">
        <label>₱ PHP <input id="phpIn" type="number" step="0.01" placeholder="5900" style="width:120px"></label><span>→</span><strong id="usdOut">$—</strong>
      </div>
      <div class="muted">Auto-refresh every 60s.</div>
    </div>
    <div class="card"><h3>ℹ️ About</h3>
      <p class="muted">Grocery Tracker v3 · Prices in Philippine Peso (₱)<br>
      Scan: camera OCR reads the price tag number.<br>
      Dashboard: budgets &amp; alerts · Shopping: list · Log: purchases<br>
      History: scanned prices · Settings: live USD/PHP rate.</p>
    </div>
    """
    js = f"""
let FX = {{rate: {rate}}};
function convert(){{
  const usd = parseFloat(document.getElementById('usdIn').value);
  const php = parseFloat(document.getElementById('phpIn').value);
  document.getElementById('phpOut').textContent = isNaN(usd) ? '₱—' : fmtPHP(usd * FX.rate);
  document.getElementById('usdOut').textContent = isNaN(php) ? '$—' : fmtUSD(php / FX.rate);
}}
['usdIn','phpIn'].forEach(id => document.getElementById(id).addEventListener('input', convert));
async function refreshFX(){{
  try{{
    const r = await fetch('/api/exchange'); const d = await r.json();
    FX.rate = d.usd_to_php;
    document.getElementById('fxRate').textContent = d.usd_to_php.toFixed(4);
    document.getElementById('fxInv').textContent = d.php_to_usd.toFixed(4);
    document.getElementById('fxSrc').textContent = d.source;
    const tag = document.getElementById('fxTag');
    tag.textContent = d.live ? 'LIVE' : 'OFFLINE FALLBACK'; tag.className = 'tag' + (d.live ? ' live' : '');
    convert();
  }}catch(e){{}}
}}
setInterval(refreshFX, 60000);
"""
    return render_template_string(layout("Settings", "settings", body, js))

# ---------- POST actions (shared) ----------
@app.route("/budgets", methods=["POST"])
def update_budget():
    cat = request.form.get("category")
    try: limit = float(request.form.get("limit") or 0)
    except: limit = 0
    db = get_db()
    db.execute("INSERT INTO budgets(category,monthly_limit) VALUES (?,?) ON CONFLICT(category) DO UPDATE SET monthly_limit=excluded.monthly_limit, updated_at=CURRENT_TIMESTAMP", (cat, limit))
    db.commit()
    return redirect(url_for("dashboard_page"))

@app.route("/shopping", methods=["POST"])
def add_shopping():
    db = get_db()
    db.execute("INSERT INTO shopping_items(name,quantity,unit,est_price,category) VALUES (?,?,?,?,?)",
        (request.form.get("name","").strip(), float(request.form.get("quantity") or 1), request.form.get("unit") or "pcs",
         float(request.form.get("est_price") or 0), request.form.get("category") or "Other"))
    db.commit()
    return redirect(url_for("shopping_page"))

@app.route("/shopping/<int:id>/toggle", methods=["POST"])
def toggle_shopping(id):
    db = get_db(); db.execute("UPDATE shopping_items SET purchased = 1-purchased WHERE id=?", (id,)); db.commit()
    return redirect(url_for("shopping_page"))

@app.route("/shopping/<int:id>/delete", methods=["POST"])
def delete_shopping(id):
    db = get_db(); db.execute("DELETE FROM shopping_items WHERE id=?", (id,)); db.commit()
    return redirect(url_for("shopping_page"))

@app.route("/transactions", methods=["POST"])
def add_transaction():
    db = get_db()
    db.execute("INSERT INTO transactions(date,store,category,amount,notes) VALUES (?,?,?,?,?)",
        (request.form.get("date") or date.today().isoformat(), (request.form.get("store") or "").strip(),
         request.form.get("category") or "Other", float(request.form.get("amount") or 0), (request.form.get("notes") or "").strip()))
    db.commit()
    return redirect(url_for("log_page"))

@app.route("/transactions/<int:id>/delete", methods=["POST"])
def delete_transaction(id):
    db = get_db(); db.execute("DELETE FROM transactions WHERE id=?", (id,)); db.commit()
    return redirect(url_for("log_page"))

@app.route("/api/summary")
def api_summary():
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    s = summary_data(month)
    rate, src, ts = fetch_usd_php()
    return jsonify({
        "currency": "PHP",
        "month": s["month"], "total_budget": s["total_budget"], "total_spent": s["total_spent"],
        "remaining": s["remaining"], "pct_used": s["pct_total"], "categories": s["categories"],
        "alerts": [m for _,m in s["alerts"]], "pending_shopping": len(s["pending"]),
        "shopping_estimate": s["est_total"], "stores": [{"store": r["store"], "total": r["total"], "trips": r["cnt"]} for r in s["stores"]],
        "usd_php_rate": round(rate, 4), "fx_source": src,
        "spent_usd_equiv": round(s["total_spent"]/rate, 2) if rate else None,
    })

if __name__ == "__main__":
    # 5050 avoids macOS AirPlay (port 5000). Host 0.0.0.0 lets phones on same Wi-Fi use it.
    app.run(debug=True, port=int(os.environ.get("PORT", "5050")), host="0.0.0.0")
