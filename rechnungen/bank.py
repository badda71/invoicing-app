"""Bank statement CSV import and matching of incoming transfers to open invoices.

German banks export slightly different CSVs (delimiter, encoding, column names, preamble lines).
The parser detects the header row by looking for a date column and an amount column.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re

from .util import norm, parse_date, parse_eur


class BankCsvError(Exception):
    pass


DATE_NAMES = ["buchungstag", "buchungsdatum", "buchung", "bookingdate", "datum", "valuta",
              "valutadatum", "wertstellung"]
REF_PREFIX = "verwendungszweck"
REF_FALLBACK = ["zweck", "beschreibung", "buchungstext"]
PAYER_KEYS = ["zahlungspflichtiger", "beguenstigter", "auftraggeber", "zahlungsbeteiligter", "name", "empfaenger"]


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _columns(names: list):
    """Map normalised header names to column indices, or None if this is not the header row."""
    date_idx = None
    for wanted in DATE_NAMES:
        if wanted in names:
            date_idx = names.index(wanted)
            break
    amount_idx = next((i for i, n in enumerate(names) if n.startswith("betrag")), None)
    soll = names.index("soll") if "soll" in names else None
    haben = names.index("haben") if "haben" in names else None
    if date_idx is None or (amount_idx is None and (soll is None or haben is None)):
        return None
    ref = [i for i, n in enumerate(names) if n.startswith(REF_PREFIX)]
    if not ref:
        for fb in REF_FALLBACK:
            ref = [i for i, n in enumerate(names) if n == fb]
            if ref:
                break
    payer = None
    for key in PAYER_KEYS:
        payer = next((i for i, n in enumerate(names) if key in n), None)
        if payer is not None:
            break
    return {"date": date_idx, "amount": amount_idx, "soll": soll, "haben": haben, "ref": ref, "payer": payer}


def _cell(row, idx) -> str:
    return row[idx].strip() if idx is not None and idx < len(row) else ""


def parse_bank_csv(data: bytes) -> list:
    """Return [{date, amount_cents, payer, reference, hash}] for all rows with a date and an amount."""
    text = _decode(data)
    for delim in (";", "\t", ","):
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        for i, row in enumerate(rows):
            cols = _columns([norm(c) for c in row]) if len(row) >= 3 else None
            if cols:
                return _rows(rows[i + 1:], cols)
    raise BankCsvError("Die Spalten der CSV-Datei wurden nicht erkannt. Erwartet werden mindestens eine "
                       "Datumsspalte (z. B. 'Buchungstag') und eine Betragsspalte ('Betrag').")


def _rows(rows, cols) -> list:
    out, seen = [], {}
    for row in rows:
        try:
            d = parse_date(_cell(row, cols["date"]))
            if cols["amount"] is not None:
                cents = parse_eur(_cell(row, cols["amount"]))
            else:
                cents = parse_eur(_cell(row, cols["haben"]) or "0") - parse_eur(_cell(row, cols["soll"]) or "0")
        except ValueError:
            continue    # footer lines, empty rows, ...
        payer = _cell(row, cols["payer"])
        reference = re.sub(r"\s+", " ", " ".join(_cell(row, i) for i in cols["ref"])).strip()
        key = f"{d}|{cents}|{norm(payer)}|{norm(reference)}"
        seen[key] = seen.get(key, 0) + 1      # identical rows on the same day stay distinguishable
        digest = hashlib.sha1(f"{key}|{seen[key]}".encode()).hexdigest()
        out.append({"date": d, "amount_cents": cents, "payer": payer, "reference": reference, "hash": digest})
    if not out:
        raise BankCsvError("In der CSV-Datei wurden keine Buchungen gefunden.")
    return out


NUMBER_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")


def _numbers_in(reference: str) -> list:
    found = NUMBER_RE.findall(reference)
    collapsed = re.sub(r"(?<=\d)\s+(?=\d)", "", reference)      # '2611 3001' -> '26113001'
    found += [n for n in NUMBER_RE.findall(collapsed) if n not in found]
    return found


def suggest_matches(rows: list, open_invoices: list, known_hashes: set, customer_names: dict = None) -> list:
    """Classify every bank row.

    open_invoices: dicts with id, number, outstanding, recipient_last, customer_id.
    customer_names: customer_id -> list of last names (customer + patients) used for name hints.
    Returns dicts: row, kind ('credit'|'debit'|'duplicate'), invoice_id, confidence, note,
    and split_ids (several invoices that this one transfer probably settles) when it looks like a collective payment.
    confidence: 'sicher' (number and amount fit), 'wahrscheinlich' (amount + name fit),
                'pruefen' (a hint, but not certain), None.
    """
    by_number = {i["number"]: i for i in open_invoices}
    customer_names = customer_names or {}
    out = []
    for r in rows:
        item = {"row": r, "kind": "credit", "invoice_id": None, "split_ids": None, "confidence": None, "note": ""}
        out.append(item)
        if r["hash"] in known_hashes:
            item["kind"] = "duplicate"
            continue
        if r["amount_cents"] <= 0:
            item["kind"] = "debit"
            continue
        ref_numbers = _numbers_in(r["reference"])
        hits = [by_number[n] for n in dict.fromkeys(ref_numbers) if n in by_number]          # distinct open invoices named in the text
        hit = hits[0] if hits else None
        if len(hits) >= 2:                                   # one transfer for several invoices
            item["split_ids"] = [h["id"] for h in hits]
            open_sum = sum(h["outstanding"] for h in hits)
            names = ", ".join(h["number"] for h in hits)
            if open_sum == r["amount_cents"]:
                item["confidence"] = "sicher"
                item["note"] = f"{len(hits)} Rechnungsnummern im Verwendungszweck ({names}), Summe passt"
            else:
                item["confidence"] = "pruefen"
                item["note"] = (f"{len(hits)} Rechnungsnummern gefunden ({names}), offen zusammen {open_sum / 100:.2f} € - "
                                f"überwiesen {r['amount_cents'] / 100:.2f} € (Teilzahlung oder Trinkgeld?)")
            continue
        if hit:
            item["invoice_id"] = hit["id"]
            if hit["outstanding"] == r["amount_cents"]:
                item["confidence"] = "sicher"
                item["note"] = f"Rechnungsnummer {hit['number']} im Verwendungszweck, Betrag passt"
            else:
                item["confidence"] = "pruefen"
                item["note"] = (f"Rechnungsnummer {hit['number']} gefunden, aber der Betrag weicht ab "
                                f"(offen: {hit['outstanding'] / 100:.2f} €)")
            continue
        if ref_numbers:
            item["note"] = f"Rechnungsnummer {ref_numbers[0]} gehört zu keiner offenen Rechnung"
        same_amount = [i for i in open_invoices if i["outstanding"] == r["amount_cents"]]
        payer = norm(r["payer"])
        by_name = [i for i in same_amount
                   if any(norm(n) and norm(n) in payer for n in customer_names.get(i["customer_id"], [i["recipient_last"]]))]
        by_customer = {}
        for i in open_invoices:
            by_customer.setdefault(i["customer_id"], []).append(i)
        all_of_one = [grp for cid, grp in by_customer.items()                     # the sum of everything one customer still owes
                      if len(grp) >= 2 and sum(x["outstanding"] for x in grp) == r["amount_cents"]
                      and any(norm(n) and norm(n) in payer for n in customer_names.get(cid, [grp[0]["recipient_last"]]))]
        if len(by_name) == 1:
            item["invoice_id"], item["confidence"] = by_name[0]["id"], "wahrscheinlich"
            item["note"] = f"Betrag und Name passen zu Rechnung {by_name[0]['number']}"
        elif not by_name and len(all_of_one) == 1:
            grp = all_of_one[0]
            item["split_ids"], item["confidence"] = [x["id"] for x in grp], "wahrscheinlich"
            item["note"] = f"Name passt, und der Betrag ist die Summe der {len(grp)} offenen Rechnungen ({', '.join(x['number'] for x in grp)})"
        elif len(same_amount) == 1 and not by_name:
            item["invoice_id"], item["confidence"] = same_amount[0]["id"], "pruefen"
            item["note"] = f"Nur der Betrag passt zu Rechnung {same_amount[0]['number']}"
    return out
