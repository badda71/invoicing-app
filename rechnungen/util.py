"""Small helpers: money, dates, text normalisation, placeholder filling."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def eur(cents) -> str:
    """12345 -> '123,45 €' (German format, thousands separator '.')."""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    whole = f"{c // 100:,}".replace(",", ".")
    return f"{sign}{whole},{c % 100:02d} €"


def parse_eur(text) -> int:
    """Parse '30', '30,00', '1.234,56', '1,234.56', '30.00 EUR' into cents."""
    t = str(text).replace(" ", "").strip()
    t = re.sub(r"(?i)eur|€|\s", "", t)
    if not t:
        raise ValueError("Betrag fehlt")
    neg = t.startswith("-")
    t = t.lstrip("+-")
    if "," in t and "." in t:
        if t.rfind(",") > t.rfind("."):          # 1.234,56
            t = t.replace(".", "").replace(",", ".")
        else:                                     # 1,234.56
            t = t.replace(",", "")
    elif "," in t:                                # 30,00
        t = t.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):   # 1.234 -> thousands separator
        t = t.replace(".", "")
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise ValueError(f"Ungültiger Betrag: {text!r}")
    cents = int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return -cents if neg else cents


def de_date(iso) -> str:
    """'2026-11-30' -> '30.11.2026'."""
    if not iso:
        return ""
    y, m, d = str(iso)[:10].split("-")
    return f"{d}.{m}.{y}"


def parse_date(text) -> str:
    """Accept 30.11.2026, 30.11.26, 2026-11-30 (and datetime/date objects); return ISO."""
    if isinstance(text, datetime):
        return text.date().isoformat()
    if isinstance(text, date):
        return text.isoformat()
    t = str(text).strip()
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t[:10] if fmt == "%Y-%m-%d" else t, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Ungültiges Datum: {text!r}")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def norm(s) -> str:
    """Lower-case, umlauts expanded, only [a-z0-9] - for fuzzy comparisons."""
    s = (s or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]", "", s)


def full_name(*parts) -> str:
    return " ".join(p for p in parts if p)


def fill(text: str, values: dict) -> str:
    """Replace $Name% placeholders (same syntax as the old Excel/Word setup)."""
    for key, val in values.items():
        text = text.replace(f"${key}%", str(val))
    return text


def geehrte_r(salutation: str) -> str:
    return {"Frau": "geehrte", "Herr": "geehrter"}.get(salutation, "geehrte/r")


def greeting(salutation: str, last_name: str) -> str:
    if salutation == "Frau":
        return f"Sehr geehrte Frau {last_name},"
    if salutation == "Herr":
        return f"Sehr geehrter Herr {last_name},"
    return "Sehr geehrte Damen und Herren,"
