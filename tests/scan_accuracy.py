"""Measure price-tag scanner accuracy on synthetic tags.

Run:  python3 tests/scan_accuracy.py
Needs tesseract on PATH (same requirement as the app).

Each case renders a realistic shelf tag (name, price, store, sometimes a unit
price, barcode, date, low contrast, rotation or blur) and checks that the
scanner returns the right price and a sensible product name.
"""
import io
import os
import re
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402


FONT_BOLD = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
FONT_REG = "/System/Library/Fonts/Supplemental/Arial.ttf"


def _font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def tag(*, name, price, store="SM Supermarket", currency="P", unit="", barcode="",
        date="", contrast=255, rotate=0, blur=0, size=(1000, 700), price_size=180):
    """Render a plausible price tag and return JPEG bytes."""
    img = Image.new("RGB", size, (contrast, contrast, contrast))
    d = ImageDraw.Draw(img)
    f_name = _font(FONT_REG, 52)
    f_price = _font(FONT_BOLD, price_size)
    f_small = _font(FONT_REG, 34)

    d.text((60, 50), name, fill=(0, 0, 0), font=f_name)
    if date:
        d.text((60, 120), date, fill=(0, 0, 0), font=f_small)
    d.text((70, 250), f"{currency} {price}", fill=(0, 0, 0), font=f_price)
    if unit:
        d.text((70, 250 + price_size + 20), unit, fill=(0, 0, 0), font=f_small)
    d.text((60, size[1] - 80), store, fill=(0, 0, 0), font=f_small)
    if barcode:
        d.text((size[0] - 380, size[1] - 80), barcode, fill=(0, 0, 0), font=f_small)

    if blur:
        img = img.filter(ImageFilter.GaussianBlur(blur))
    if rotate:
        img = img.rotate(rotate, expand=True, fillcolor=(contrast, contrast, contrast))

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def old_extract(text):
    """The original (inaccurate) logic, kept here to show the improvement."""
    best = None
    for m in re.finditer(r"(?:₱|PHP|\bP)\s*([\d,]+\.\d{2})", text):
        try:
            v = float(m.group(1).replace(",", ""))
        except Exception:
            continue
        if 0.5 <= v <= 100000 and (best is None or v > best):
            best = v
    if best is None:
        for m in re.finditer(r"([\d,]+\.\d{2})", text):
            try:
                v = float(m.group(1).replace(",", ""))
            except Exception:
                continue
            if 0.5 <= v <= 100000 and (best is None or v > best):
                best = v
    if best is None:
        cands = []
        for m in re.finditer(r"([\d,]{2,})", text):
            try:
                v = float(m.group(1).replace(",", ""))
            except Exception:
                continue
            if 1 <= v <= 1000000:
                cands.append(round(v / 100, 2) if v >= 10000 else v)
        if cands:
            best = max(cands)
    return best


CASES = [
    dict(id="clean", name="Jasmine Rice 5kg", price=245.00, want_name="rice",
         barcode="4809012345678"),
    dict(id="no-symbol", name="Eden Cheese 200g", price=85.50, currency="",
         want_name="cheese"),
    dict(id="unit-price", name="Pork Belly 1kg", price=380.00, unit="P 420.00 / kg",
         want_name="pork"),
    dict(id="unit-price-first", name="Chicken Breast 1kg", price=185.00,
         unit="per kg 210.00", want_name="chicken"),
    dict(id="barcode", name="Lucky Me Pancit Canton", price=168.00,
         barcode="4800016643029", want_name="lucky me"),
    dict(id="date", name="Magnolia Fresh Milk 1L", price=125.00,
         date="Best before 2026-12-30", want_name="magnolia"),
    dict(id="comma", name="Alaska Evaporada 370g", price=1245.00, want_name="alaska"),
    dict(id="low-contrast", name="Egg Tray 30s", price=270.00, contrast=205,
         want_name="egg"),
    dict(id="rotated", name="San Miguel Pale Pilsen", price=210.00, rotate=3,
         want_name="san miguel"),
    dict(id="blurry", name="Skyflakes Crackers", price=42.75, blur=0.6,
         want_name="skyflakes"),
    dict(id="big-number-small", name="Nescafe Classic 100g", price=99.00,
         price_size=110, want_name="nescafe"),
    dict(id="no-decimals", name="Datu Puti Vinegar 1L", price=38, currency="P",
         want_name="datu puti"),
]


def run():
    price_ok = name_ok = 0
    print(f"{'case':<20}{'want':>10}{'new':>10}{'conf':>6}   name")
    print("-" * 78)
    for c in CASES:
        want_price = float(c["price"])
        img = tag(**{k: v for k, v in c.items() if k not in ("id", "want_name")})
        res = app._read_tag_image(img)

        got_price = res.get("price")
        got_name = res.get("name", "")
        ok_p = got_price is not None and abs(got_price - want_price) < 0.01
        ok_n = c["want_name"] in got_name.lower()
        price_ok += ok_p
        name_ok += ok_n

        # what the old scanner would have said, for comparison
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            f.write(img)
            tmp = f.name
        try:
            txt = subprocess.run(["tesseract", tmp, "stdout", "--psm", "6"],
                                 capture_output=True, text=True).stdout
        finally:
            os.remove(tmp)
        old = old_extract(txt)

        mark = "OK " if ok_p else "BAD"
        print(f"{c['id']:<20}{want_price:>10.2f}{(got_price if got_price is not None else -1):>10.2f}"
              f"{res.get('confidence', 0):>6}   {got_name[:34]:<34} {mark}  old={old}")

    total = len(CASES)
    print("-" * 78)
    print(f"price accuracy: {price_ok}/{total} ({price_ok/total:.0%})")
    print(f"name  accuracy: {name_ok}/{total} ({name_ok/total:.0%})")

    # Safety: a scanner that refuses beats one that saves wrong data.
    blank = app._read_tag_image(_blank("white"))
    barcode_only = app._read_tag_image(_barcode_only())
    blurred_noise = app._read_tag_image(_blurred_number())
    refuses_blank = not blank.get("found")
    refuses_barcode = not barcode_only.get("found")
    asks_on_noise = (blurred_noise.get("confidence") or 0) < app.AUTO_SAVE_CONF
    print(f"refuses blank photo:    {'PASS' if refuses_blank else 'FAIL'}")
    print(f"refuses barcode-only:   {'PASS' if refuses_barcode else 'FAIL'}")
    print(f"asks before saving noise: {'PASS' if asks_on_noise else 'FAIL'}"
          f" (conf {blurred_noise.get('confidence', 0)} < {app.AUTO_SAVE_CONF})")
    return price_ok == total and name_ok == total and refuses_blank and refuses_barcode and asks_on_noise


def _blank(color):
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), color).save(buf, "JPEG", quality=70)
    return buf.getvalue()


def _barcode_only():
    img = Image.new("RGB", (800, 600), "white")
    d = ImageDraw.Draw(img)
    f = _font(FONT_REG, 60)
    d.text((60, 60), "4800016643029", fill="black", font=f)
    d.text((60, 200), "NO PRICE ON TAG", fill="black", font=f)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    return buf.getvalue()


def _blurred_number():
    img = Image.new("RGB", (500, 350), "white")
    d = ImageDraw.Draw(img)
    f = _font(FONT_BOLD, 50)
    d.text((40, 120), "GROCERY ITEM 1234567 45", fill="black", font=f)
    img = img.filter(ImageFilter.GaussianBlur(2))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=50)
    return buf.getvalue()


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
