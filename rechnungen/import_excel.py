"""One-time import of the old Excel workbook (Kunden / Rechnungen sheets) into the new database.

    python -m rechnungen.import_excel "Kunden_Rechnungen_Zahlungen.xlsm" [--old-pdf-dir "C:\\...\\PDF"]

What happens:
  * Kunden           -> customers
  * 'Leistung'       -> "Behandlung für Frau Anne Musterfrau" is split into service + patient. The patient is created
                        under the invoice recipient (or marked 'is the customer themself' if the names match).
                        Every old invoice line also becomes a (billed) visit of that patient, so the history is there.
  * Rechnungen rows with the same invoice number -> one invoice with several lines (history, marked 'imported')
  * 'Bezahlt'        -> X / a date / 'Bezahlt' = paid, empty = open, anything else = open + listed in the report
  * rows where 'Rechnung erzeugt' is empty -> NOT invoices, but unbilled visits for the next invoice run
  * old PDFs (optional folder) are copied next to the new ones and linked to their invoice
Cached cell values are read, so Excel does not need to be installed.
"""
from __future__ import annotations

import argparse
import re
import shutil
from difflib import SequenceMatcher
import stat
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl

from . import billing
from . import pdf as pdfmod
from .db import connect, get_settings, init_db
from .util import norm, now_iso, parse_date, parse_eur

PAID_WORDS = {"x", "bezahlt", "ja", "paid", "ok"}


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


SALUTATIONS = {"frau": "Frau", "herr": "Herr", "herrn": "Herr"}
NAME_PARTICLES = {"von", "vom", "van", "zu", "zur", "zum", "de", "der", "den", "ten", "ter", "da", "di", "du", "le", "la",
                  "dos", "das", "al", "el"}
TITLE_RE = re.compile(r"^(prof\.?|dr\.?|med\.?|dipl\.?)$", re.IGNORECASE)


def parse_leistung(text: str) -> dict:
    """'Behandlung für Frau Anne Musterfrau' or 'Behandlung für Frau Musterfrau, Anne' -> service + patient.

    Splits at the LAST ' für '. Behind it: optional salutation (Frau/Herr/Herrn), then either 'Nachname, Vorname(n)'
    (a comma) or 'Vorname(n) Nachname' (the last word is the last name). Without ' für ' (or without a name behind
    it) there is no patient (last == ''). 'flags' lists things worth a second look."""
    text = _s(text)
    parts = re.split(r"\s+für\s+", text, flags=re.IGNORECASE)
    out = {"service": text, "salutation": "", "first": "", "last": "", "flags": []}
    if len(parts) < 2:
        return out
    out["service"] = " für ".join(parts[:-1]).strip()
    tokens = parts[-1].split()
    if tokens and tokens[0].lower().rstrip(".") in SALUTATIONS:
        out["salutation"] = SALUTATIONS[tokens.pop(0).lower().rstrip(".")]
    elif tokens:
        out["flags"].append("ohne Anrede")
    if not tokens:
        return out
    name = " ".join(tokens)
    if "," in name:                                   # 'Nachname, Vorname(n)' - unambiguous
        last, _, first = name.partition(",")
        last, first = last.strip(), first.strip()
        if not last:                                  # ', Anne' -> only one usable part
            last, first = first, ""
        out["last"], out["first"] = last, first
        rest = f"{last} {first}"
    else:                                             # 'Vorname(n) Nachname': last word, plus name particles
        names = list(tokens)
        last_parts = [names.pop()]
        while names and names[-1].lower() in NAME_PARTICLES:
            last_parts.insert(0, names.pop())
        out["last"], out["first"] = " ".join(last_parts), " ".join(names)
        rest = name
        if len(names) >= 2 or len(last_parts) >= 2:
            out["flags"].append("mehrere Namensteile")
    if any(TITLE_RE.match(t) for t in rest.split()):
        out["flags"].append("Titel")
    if re.search(r"[\d(),;:/]", rest):
        out["flags"].append("Sonderzeichen")
    return out


def _clean(s) -> str:
    """'Lerch , Jürgen' / 'Lerch,  Jürgen' -> 'Lerch, Jürgen' (the old sheet had stray blanks around the comma)."""
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", _s(s)))


def _similar(a, b) -> bool:
    """a, b = (salutation, norm first, norm last): do these look like one person typed twice (typo, swapped, shortened)?"""
    (sa, fa, la), (sb, fb, lb) = a, b
    if sa and sb and sa != sb:                        # Herr vs Frau: two people
        return False
    if fa and la and (fa, la) == (lb, fb):            # first/last name swapped
        return True
    if la == lb and fa and fb:
        return fa.startswith(fb) or fb.startswith(fa) or SequenceMatcher(None, fa, fb).ratio() >= 0.75
    if fa == fb and fa and la and lb:
        return SequenceMatcher(None, la, lb).ratio() >= 0.75
    return False


def _headers(ws, row: int) -> dict:
    return {_s(c.value): i for i, c in enumerate(ws[row]) if _s(c.value)}


def _display(last: str, first: str) -> str:
    """Same rule as the ID column formula in the old Kunden table."""
    if last and first:
        return f"{last}, {first}"
    return last or first


def compute_numbers(rows: list) -> list:
    """Fallback if the workbook has no cached 'Nummer' values: the old formula, reproduced."""
    out, prev = [], None
    for r in rows:
        d, who, desc = r["date"], r["recipient"], r["desc"]
        if prev and (d, who, desc) == (prev["date"], prev["recipient"], prev["desc"]):
            num = prev["number"]
        else:
            prefix = d.strftime("%y%m%d")
            counter = f"{int(prev['number'][-2:]) + 1:02d}" if prev and prev["date"] == d else "01"
            num = prefix + counter
        r["number"] = num
        out.append(num)
        prev = r
    return out


def classify_paid(v):
    """-> ('paid', date|None) | ('open', None) | ('unclear', raw text)"""
    if isinstance(v, (datetime, date)):
        return "paid", parse_date(v)
    t = _s(v)
    if not t:
        return "open", None
    if t.lower() in PAID_WORDS:
        return "paid", None
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            return "paid", datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            pass
    return "unclear", t


def import_workbook(conn, xlsm_path, data_dir, old_pdf_dir=None, partial: str = "open") -> dict:
    """partial: what to do when only SOME rows of one invoice carry a paid mark in the old sheet.
       open = invoice stays fully open and is listed in the report (safe default),
       paid = treat the invoice as paid, sum = book only the marked rows, remainder stays open."""
    if conn.execute("SELECT 1 FROM invoices WHERE imported=1 LIMIT 1").fetchone():
        raise billing.BillingError("Die Excel-Daten wurden schon importiert (es gibt importierte Rechnungen).")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(xlsm_path, data_only=True)
    noted = set()
    report = {"customers": 0, "patients": 0, "invoices": 0, "lines": 0, "paid": 0, "open": 0, "visits": 0, "pdfs": 0,
              "review": []}
    settings = get_settings(conn)
    days = int(settings.get("payment_days") or 14)

    # ---- customers (the patient is just a name on each visit, taken from the invoice title)
    by_display, customers, seen, own, swap_noted = {}, {}, {}, {}, set()
    services = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM services")}

    def make_customer(**kw) -> int:
        cid = billing.save_customer(conn, None, kw)
        customers[cid] = dict(conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone())
        report["customers"] += 1
        return cid

    def patient_name(cid: int, sal: str, first: str, last: str, source: str = "") -> str:
        """'Frau Erna Weber' for somebody else, '' if the name is the customer himself (also with first/last swapped)."""
        c = customers[cid]
        cf, cl = norm(c["first_name"]), norm(c["last_name"])
        if billing.is_customer_name(f"{first} {last}", c):
            if (norm(first), norm(last)) == (cl, cf) and cf != cl and cf and cid not in swap_noted:
                swap_noted.add(cid)
                report["review"].append(f"Kunde '{c['last_name']}, {c['first_name']}': Vor- und Nachname sind wohl vertauscht "
                                        f"(Rechnungstext: '{source}') - bitte unter Kunden korrigieren")
            own.setdefault(cid, {}).setdefault((norm(sal), norm(first), norm(last)), billing.full_name(sal, first, last))
            return ""                                   # (kept only to spot typo twins of the customer's own name)
        key = (norm(sal), norm(first), norm(last))
        seen.setdefault(cid, {}).setdefault(key, billing.full_name(sal, first, last))
        return billing.full_name(sal, first, last)

    def resolve(r: dict, cid: int) -> None:
        """Fill r['patient'], r['svc_id'] and r['svc_text'] from the old 'Leistung' text."""
        pl = parse_leistung(r["desc"])
        r["svc_text"] = pl["service"] or "Leistung"
        r["svc_id"] = services.get(pl["service"].lower())
        if pl["last"]:
            r["patient"] = patient_name(cid, pl["salutation"], pl["first"], pl["last"], r["desc"])
        else:                                    # no 'für <Name>' in the text -> the customer themself
            if (cid, r["desc"]) not in noted:
                noted.add((cid, r["desc"]))
                report["review"].append(f"Zeile {r['xl']} ({r['recipient']}): '{r['desc']}' enthält keinen Patientennamen - "
                                        "dem Kunden selbst zugeordnet")
            r["patient"] = ""

    ws = wb["Kunden"]
    h = _headers(ws, 1)
    for row in ws.iter_rows(min_row=2, values_only=True):
        g = lambda name: _s(row[h[name]]) if name in h and h[name] < len(row) else ""
        if not (g("Nachname") or g("Vorname")):
            continue
        plz = g("PLZ")
        email = g("Email")
        try:
            cid = make_customer(salutation=g("Anrede"), first_name=g("Vorname"), last_name=g("Nachname"),
                                street=g("Strasse"), zip=plz.zfill(5) if plz.isdigit() else plz, city=g("Stadt"),
                                email=email, phone=g("Tel"), mobile=g("Handy"))
        except billing.BillingError as e:
            report["review"].append(f"Kunde {g('Nachname')}, {g('Vorname')}: {e} - E-Mail-Adresse leer gelassen")
            cid = make_customer(salutation=g("Anrede"), first_name=g("Vorname"), last_name=g("Nachname"),
                                street=g("Strasse"), zip=plz, city=g("Stadt"), email="", phone=g("Tel"),
                                mobile=g("Handy"))
        by_display[_clean(_display(g("Nachname"), g("Vorname"))).casefold()] = cid

    # ---- invoice rows
    ws = wb["Rechnungen"]
    h = _headers(ws, 2)
    rows = []
    for xl_row, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
        get = lambda name: row[h[name]] if name in h and h[name] < len(row) else None
        if not get("Datum"):
            break                         # same stop condition as the old macro: empty date
        try:
            amount = parse_eur(get("Betrag")) if not isinstance(get("Betrag"), (int, float)) else round(get("Betrag") * 100)
        except ValueError:
            report["review"].append(f"Zeile {xl_row}: Betrag '{_s(get('Betrag'))}' nicht lesbar - Zeile nicht importiert")
            continue
        rows.append({"xl": xl_row, "date": datetime.combine(date.fromisoformat(parse_date(get("Datum"))), datetime.min.time()),
                     "recipient": _s(get("Empfaenger")), "service_date": parse_date(get("Leistungsdatum") or get("Datum")),
                     "desc": _s(get("Leistung")), "amount": amount, "created": _s(get("Rechnung erzeugt")) != "",
                     "paid_raw": get("Bezahlt"), "number": _s(get("Nummer"))})
    if rows and not all(r["number"] for r in rows):
        compute_numbers(rows)

    def customer_for(display: str) -> int:
        key = _clean(display).casefold()
        if key not in by_display:
            last, _, first = _clean(display).partition(", ")
            by_display[key] = make_customer(last_name=last or display, first_name=first)
            report["review"].append(f"Empfänger '{display}' stand nicht in der Kundenliste - neu angelegt, bitte Adresse ergänzen")
        return by_display[key]

    # group consecutive rows with the same number
    groups, used = [], set()
    for r in rows:
        if groups and groups[-1]["number"] == r["number"] and groups[-1]["recipient"] == r["recipient"]:
            groups[-1]["rows"].append(r)
        else:
            groups.append({"number": r["number"], "recipient": r["recipient"], "rows": [r]})

    for gr in groups:
        cid = customer_for(gr["recipient"])
        cust = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        for r in gr["rows"]:
            resolve(r, cid)
        if not all(r["created"] for r in gr["rows"]):
            for r in gr["rows"]:          # never invoiced in the old system -> unbilled visits
                try:
                    billing.add_visit(conn, cid, r["patient"], r["service_date"], r["svc_id"], r["amount"], r["svc_text"])
                    report["visits"] += 1
                except billing.BillingError as e:
                    report["review"].append(f"Zeile {r['xl']} ({gr['recipient']}): {e} - nicht als Besuch übernommen")
            continue
        number = gr["number"]
        if number in used or conn.execute("SELECT 1 FROM invoices WHERE number=?", (number,)).fetchone():
            alt = next(f"{number}-{n}" for n in range(2, 100) if f"{number}-{n}" not in used
                       and not conn.execute("SELECT 1 FROM invoices WHERE number=?", (f"{number}-{n}",)).fetchone())
            report["review"].append(f"Rechnungsnummer {number} kam mehrfach vor - zweite Rechnung heißt jetzt {alt}")
            number = alt
        used.add(number)
        inv_date = gr["rows"][0]["date"].date().isoformat()
        due = (date.fromisoformat(inv_date) + timedelta(days=days)).isoformat()
        total = sum(r["amount"] for r in gr["rows"])
        delivery = "email" if cust["email"].strip() else "post"
        with conn:
            cur = conn.execute("""INSERT INTO invoices(number, customer_id, invoice_date, due_date, recipient_salutation,
                    recipient_first, recipient_last, recipient_street, recipient_zip, recipient_city, recipient_email,
                    delivery, total_cents, sent_at, sent_via, imported, created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                               (number, cid, inv_date, due, cust["salutation"], cust["first_name"], cust["last_name"],
                                cust["street"], cust["zip"], cust["city"], cust["email"], delivery, total,
                                inv_date + "T00:00:00", delivery, now_iso()))
            iid = cur.lastrowid
            for pos, r in enumerate(gr["rows"], 1):
                vid = None
                if r["amount"] > 0:       # the old invoice line becomes a billed visit
                    vid = conn.execute("INSERT INTO visits(customer_id, patient_name, visit_date, service_id, description, "
                                       "amount_cents, invoice_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                                       (cid, r["patient"], r["service_date"], r["svc_id"], r["svc_text"], r["amount"], iid,
                                        now_iso())).lastrowid
                else:
                    report["review"].append(f"Zeile {r['xl']} ({gr['recipient']}): Betrag 0 - Rechnungszeile übernommen, "
                                            "aber kein Besuch angelegt")
                conn.execute("INSERT INTO invoice_lines(invoice_id, pos, service_date, description, amount_cents, visit_id) "
                             "VALUES (?,?,?,?,?,?)", (iid, pos, r["service_date"], r["desc"], r["amount"], vid))
            billing.log(conn, iid, "imported", f"aus Excel, {len(gr['rows'])} Positionen")
        report["invoices"] += 1
        report["lines"] += len(gr["rows"])

        # ---- payment status
        paid_amount, paid_rows, paid_dates, unclear = 0, 0, [], []
        for r in gr["rows"]:
            kind, val = classify_paid(r["paid_raw"])
            if kind == "paid":
                paid_amount += r["amount"]
                paid_rows += 1
                if val:
                    paid_dates.append(val)
            elif kind == "unclear":
                unclear.append(f"Zeile {r['xl']}: '{val}'")
        if unclear:
            report["review"].append(f"Rechnung {number} ({gr['recipient']}): unklarer Wert in 'Bezahlt' -> als nicht bezahlt "
                                    f"behandelt, bitte prüfen ({'; '.join(unclear[:3])}{' …' if len(unclear) > 3 else ''})")
        book = paid_amount
        if 0 < paid_amount < total:
            msg = f"Rechnung {number} ({gr['recipient']}): nur {paid_rows} von {len(gr['rows'])} Zeilen als bezahlt markiert ({paid_amount / 100:.2f} von {total / 100:.2f} €)"
            if partial == "paid":
                book = total
                report["review"].append(msg + " -> als vollständig bezahlt übernommen")
            elif partial == "sum":
                report["review"].append(msg + " -> nur der markierte Betrag wurde gebucht")
            else:
                book = 0
                report["review"].append(msg + " -> als offen übernommen, bitte prüfen")
        if book:
            billing.add_payment(conn, iid, max(paid_dates) if paid_dates else inv_date, book, "import",
                                note="aus Excel übernommen" + ("" if paid_dates else " (Zahlungsdatum unbekannt)"))
        report["paid" if book >= total else "open"] += 1

        # ---- old PDF
        if old_pdf_dir:
            src = Path(old_pdf_dir) / pdfmod.safe_filename(f"{gr['number']} - {gr['recipient']}.pdf")
            if src.exists():
                dest_dir = Path(data_dir) / "invoices" / inv_date[:4]
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / f"{number} - {gr['recipient']}.pdf"
                dest = dest_dir / pdfmod.safe_filename(dest.name)
                if not dest.exists():
                    shutil.copy2(src, dest)
                    dest.chmod(stat.S_IREAD)
                with conn:
                    conn.execute("UPDATE invoices SET pdf_path=?, pdf_sha256=? WHERE id=?",
                                 (str(dest.relative_to(data_dir)), pdfmod.sha256_file(dest), iid))
                report["pdfs"] += 1

    # possible duplicates / typos among the patient names of one customer (the report is the only place that shows them)
    for cid in set(seen) | set(own):
        names, mine = seen.get(cid, {}), own.get(cid, {})
        report["patients"] += len(names)                # the customer himself is not counted as a patient name
        keys = list(names) + list(mine)
        for i, ka in enumerate(keys):
            for kb in keys[i + 1:]:
                if ka in mine and kb in mine:
                    continue
                if _similar(ka, kb):
                    c = customers[cid]
                    report["review"].append(f"Kunde '{c['last_name']}, {c['first_name']}': Patientennamen "
                                            f"'{names.get(ka) or mine[ka]}' und '{names.get(kb) or mine[kb]}' "
                                            "sehen nach Tippfehler oder Dublette aus - bitte prüfen")
    return report


def main() -> None:
    from .config import data_dir

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("xlsm")
    ap.add_argument("--old-pdf-dir", help="folder with the old PDFs ('Nummer - Empfaenger.pdf')")
    ap.add_argument("--partial", choices=["open", "paid", "sum"], default="open",
                    help="invoices where only some rows are marked paid: keep open (default), count as paid, or book the marked sum")
    args = ap.parse_args()
    data = data_dir()
    conn = connect(data / "rechnungen.db")
    init_db(conn, data)
    rep = import_workbook(conn, args.xlsm, data, args.old_pdf_dir, args.partial)
    print(f"Kunden: {rep['customers']}  Patienten: {rep['patients']}  Rechnungen: {rep['invoices']} ({rep['lines']} Positionen, "
          f"{rep['paid']} bezahlt, {rep['open']} offen)  nicht abgerechnete Besuche: {rep['visits']}  PDFs verknüpft: {rep['pdfs']}")
    if rep["review"]:
        out = data / "import-bericht.txt"
        out.write_text("\n".join(rep["review"]), encoding="utf-8")
        print(f"{len(rep['review'])} Punkte zum Prüfen, gespeichert in: {out}")


if __name__ == "__main__":
    main()
