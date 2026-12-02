"""Business logic: customers, visits, invoice run, sending state, payments."""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from . import pdf as pdfmod
from .db import get_settings, settings_problems
from .util import eur, full_name, norm, now_iso, parse_date


class BillingError(Exception):
    """Raised with a German, user-readable message."""


def log(conn, invoice_id, kind: str, detail: str = "") -> None:
    conn.execute("INSERT INTO events(ts, invoice_id, kind, detail) VALUES (?,?,?,?)",
                 (now_iso(), invoice_id, kind, detail))


# --------------------------------------------------------------------------- customers
CUSTOMER_FIELDS = ("salutation", "first_name", "last_name", "street", "zip", "city",
                   "email", "phone", "mobile", "note")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def save_customer(conn, customer_id, data: dict) -> int:
    d = {k: (data.get(k) or "").strip() for k in CUSTOMER_FIELDS}
    if not d["last_name"]:
        raise BillingError("Der Nachname fehlt.")
    if d["email"] and not EMAIL_RE.fullmatch(d["email"]):
        raise BillingError("Die E-Mail-Adresse sieht ungültig aus.")
    with conn:
        if customer_id:
            sets = ", ".join(f"{k}=?" for k in CUSTOMER_FIELDS)
            conn.execute(f"UPDATE customers SET {sets} WHERE id=?", (*d.values(), customer_id))
        else:
            cols = ",".join(CUSTOMER_FIELDS)
            marks = ",".join("?" * len(CUSTOMER_FIELDS))
            cur = conn.execute(f"INSERT INTO customers ({cols}, created_at) VALUES ({marks}, ?)",
                               (*d.values(), now_iso()))
            customer_id = cur.lastrowid
    return customer_id


def customer_blocker(conn, customer_id: int):
    """None if the customer can be deleted for good, otherwise the reason why not (then: deactivate)."""
    if conn.execute("SELECT 1 FROM invoices WHERE customer_id=? LIMIT 1", (customer_id,)).fetchone():
        return "Zu diesem Kunden gibt es Rechnungen."
    if conn.execute("SELECT 1 FROM visits WHERE customer_id=? LIMIT 1", (customer_id,)).fetchone():
        return "Zu diesem Kunden gibt es Besuche."
    return None


def delete_customer(conn, customer_id: int) -> None:
    if not conn.execute("SELECT 1 FROM customers WHERE id=?", (customer_id,)).fetchone():
        raise BillingError("Kunde nicht gefunden.")
    why = customer_blocker(conn, customer_id)
    if why:
        raise BillingError(f"{why} Der Kunde kann nicht gelöscht werden - deaktivieren Sie ihn stattdessen.")
    with conn:
        conn.execute("DELETE FROM customers WHERE id=?", (customer_id,))


def customer_patients(conn, customer_id: int) -> list:
    """The patient names that appear in this customer's visits: [(name, visits, last_visit_date)]. '' = the customer himself."""
    return [(r["patient_name"], r["n"], r["last"]) for r in conn.execute(
        "SELECT patient_name, COUNT(*) AS n, MAX(visit_date) AS last FROM visits WHERE customer_id=? "
        "GROUP BY patient_name ORDER BY patient_name = '' DESC, lower(patient_name)", (customer_id,))]


# --------------------------------------------------------------------------- patient names (a text field of the visit)
SALUTATION_WORDS = {"frau", "herr", "herrn", "fr", "hr"}


def clean_patient_name(name) -> str:
    return " ".join((name or "").split())


def _name_key(name: str) -> str:
    words = [norm(w) for w in name.replace(",", " ").split()]
    return " ".join(sorted(w for w in words if w and w not in SALUTATION_WORDS))   # 'Anna Muster' == 'Muster, Anna'


def is_customer_name(name: str, cust) -> bool:
    """True if the entered patient name just names the customer himself (then the patient field stays empty)."""
    key = _name_key(name)
    return bool(key) and key == _name_key(f"{cust['first_name']} {cust['last_name']}")


def patient_suggestions(conn) -> list:
    """For the combobox: every patient name used in a visit so far, most recently used first,
    as [{'name': ..., 'customers': [ids that have visits for this name]}] - the first id is the customer of the
    latest visit (the form fills it in when the customer field is still empty)."""
    out = {}
    for r in conn.execute("SELECT patient_name, customer_id, MAX(visit_date) AS last FROM visits WHERE patient_name <> '' "
                          "GROUP BY patient_name, customer_id ORDER BY last DESC, MAX(id) DESC"):
        out.setdefault(r["patient_name"], []).append(r["customer_id"])
    return [{"name": n, "customers": c} for n, c in out.items()]


# --------------------------------------------------------------------------- visits
def _visit_args(conn, customer_id, patient_name):
    cust = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone() if customer_id else None
    if not cust:
        raise BillingError("Bitte wählen Sie den Kunden aus, der die Rechnung bekommt.")
    name = clean_patient_name(patient_name)
    return cust, ("" if is_customer_name(name, cust) else name)


def add_visit(conn, customer_id, patient_name, visit_date, service_id, amount_cents: int, description: str = "") -> int:
    """patient_name empty = the customer is the patient himself."""
    cust, name = _visit_args(conn, customer_id, patient_name)
    try:
        iso = parse_date(visit_date)
    except ValueError:
        raise BillingError("Das Datum ist ungültig.")
    if amount_cents <= 0:
        raise BillingError("Der Betrag muss größer als 0 sein.")
    service = conn.execute("SELECT * FROM services WHERE id=?", (service_id,)).fetchone() if service_id else None
    text = (description or "").strip() or (service["name"] if service else "")
    if not text:
        raise BillingError("Bitte eine Leistung auswählen oder eine Bezeichnung eingeben.")
    with conn:
        cur = conn.execute("INSERT INTO visits(customer_id, patient_name, visit_date, service_id, description, amount_cents, "
                           "created_at) VALUES (?,?,?,?,?,?,?)",
                           (cust["id"], name, iso, service["id"] if service else None, text, amount_cents, now_iso()))
    return cur.lastrowid


_KEEP = object()


def update_visit(conn, visit_id, visit_date, amount_cents, description, customer_id=None, patient_name=None,
                 service_id=_KEEP) -> None:
    """Change a visit that is not billed yet. service_id: _KEEP = unchanged, None = no service, else the service id.
    An empty description means the name of the service (like when a visit is created)."""
    v = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not v:
        raise BillingError("Besuch nicht gefunden.")
    if v["invoice_id"]:
        raise BillingError("Dieser Besuch ist bereits abgerechnet und kann nicht mehr geändert werden.")
    if amount_cents <= 0:
        raise BillingError("Der Betrag muss größer als 0 sein.")
    sid = v["service_id"] if service_id is _KEEP else service_id
    service = conn.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone() if sid else None
    text = (description or "").strip() or (service["name"] if service else "")
    if not text:
        raise BillingError("Bitte eine Leistung auswählen oder eine Bezeichnung eingeben.")
    cust, name = _visit_args(conn, v["customer_id"] if customer_id is None else customer_id,
                             v["patient_name"] if patient_name is None else patient_name)
    try:
        iso = parse_date(visit_date)
    except ValueError:
        raise BillingError("Das Datum ist ungültig.")
    with conn:
        conn.execute("UPDATE visits SET visit_date=?, amount_cents=?, description=?, customer_id=?, patient_name=?, "
                     "service_id=? WHERE id=?",
                     (iso, amount_cents, text, cust["id"], name, service["id"] if service else None, visit_id))


def delete_visit(conn, visit_id) -> None:
    v = conn.execute("SELECT * FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not v:
        return
    if v["invoice_id"]:
        raise BillingError("Dieser Besuch ist bereits abgerechnet und kann nicht gelöscht werden.")
    with conn:
        conn.execute("DELETE FROM visits WHERE id=?", (visit_id,))


# --------------------------------------------------------------------------- invoice run
def line_description(v) -> str:
    """'Behandlung' or, when somebody else is treated, 'Behandlung für Frau Erna Weber'."""
    return v["description"] + (" für " + v["patient_name"] if v["patient_name"] else "")


def _unbilled_rows(conn, customer_id=None):
    sql = "SELECT v.*, v.customer_id AS recipient_id FROM visits v WHERE v.invoice_id IS NULL"
    args = ()
    if customer_id is not None:
        sql += " AND v.customer_id = ?"
        args = (customer_id,)
    return conn.execute(sql + " ORDER BY v.visit_date, v.id", args).fetchall()


def unbilled_groups(conn) -> list:
    """Customers that have unbilled visits, with their visits and the total."""
    groups = {}
    for v in _unbilled_rows(conn):
        g = groups.setdefault(v["recipient_id"], {"visits": [], "total": 0})
        g["visits"].append({**dict(v), "text": line_description(v)})
        g["total"] += v["amount_cents"]
    result = []
    for cid, g in groups.items():
        cust = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        g.update(customer=dict(cust), delivery="email" if cust["email"].strip() else "post")
        result.append(g)
    result.sort(key=lambda g: (g["customer"]["last_name"].lower(), g["customer"]["first_name"].lower()))
    return result


def next_invoice_number(conn, invoice_date: str) -> str:
    """YYMMDD + two-digit counter - same scheme as the old Excel sheet, e.g. 26113001."""
    y, m, d = invoice_date.split("-")
    prefix = f"{y[2:]}{m}{d}"
    used = [int(r["number"][-2:]) for r in
            conn.execute("SELECT number FROM invoices WHERE number LIKE ?", (prefix + "__",))]
    n = max(used, default=0) + 1
    if n > 99:
        raise BillingError("Mehr als 99 Rechnungen an einem Tag werden nicht unterstützt.")
    return f"{prefix}{n:02d}"


def get_invoice(conn, invoice_id):
    return conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()


def get_lines(conn, invoice_id):
    return conn.execute("SELECT * FROM invoice_lines WHERE invoice_id=? ORDER BY pos", (invoice_id,)).fetchall()


def issue_invoices(conn, customer_ids, invoice_date: str, data_dir, settings=None) -> list:
    """Create one invoice per customer from all unbilled visits. Each invoice is created atomically:
    DB rows and PDF succeed together or not at all."""
    settings = settings or get_settings(conn)
    missing = settings_problems(settings)
    if missing:
        raise BillingError("Bitte zuerst unter Einstellungen Ihre Firmendaten eintragen: " + ", ".join(missing) + ".")
    invoice_date = parse_date(invoice_date)
    days = int(settings.get("payment_days") or 14)
    due = (date.fromisoformat(invoice_date) + timedelta(days=days)).isoformat()
    created = []
    for cid in customer_ids:
        cust = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        visits = _unbilled_rows(conn, cid)
        if not cust or not visits:
            continue
        number = next_invoice_number(conn, invoice_date)
        pdf_file = None
        try:
            with conn:
                cur = conn.execute("""INSERT INTO invoices(number, customer_id, invoice_date, due_date,
                        recipient_salutation, recipient_first, recipient_last, recipient_street, recipient_zip,
                        recipient_city, recipient_email, delivery, created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                   (number, cid, invoice_date, due, cust["salutation"], cust["first_name"],
                                    cust["last_name"], cust["street"], cust["zip"], cust["city"], cust["email"],
                                    "email" if cust["email"].strip() else "post", now_iso()))
                inv_id = cur.lastrowid
                total = 0
                for pos, v in enumerate(visits, 1):
                    conn.execute("INSERT INTO invoice_lines(invoice_id, pos, service_date, description, amount_cents, visit_id) "
                                 "VALUES (?,?,?,?,?,?)",
                                 (inv_id, pos, v["visit_date"], line_description(v), v["amount_cents"], v["id"]))
                    conn.execute("UPDATE visits SET invoice_id=? WHERE id=?", (inv_id, v["id"]))
                    total += v["amount_cents"]
                conn.execute("UPDATE invoices SET total_cents=? WHERE id=?", (total, inv_id))
                inv = get_invoice(conn, inv_id)
                rel, digest = pdfmod.render_invoice_file(inv, get_lines(conn, inv_id), settings, Path(data_dir))
                pdf_file = Path(data_dir) / rel
                conn.execute("UPDATE invoices SET pdf_path=?, pdf_sha256=? WHERE id=?", (rel, digest, inv_id))
                log(conn, inv_id, "issued", f"{len(visits)} Positionen")
        except Exception:
            if pdf_file:
                pdfmod.remove_file(pdf_file)
            raise
        created.append(inv_id)
    return created


# --------------------------------------------------------------------------- state & lists
def invoice_state(inv, paid_cents: int, today_iso: str):
    """(key, label, css-class). Order matters: cancelled > paid > written off > not sent > overdue > open."""
    if inv["cancelled_at"]:
        return "storniert", "Storniert", "grey"
    if inv["paid_at"] or (inv["total_cents"] > 0 and paid_cents >= inv["total_cents"]):
        return "bezahlt", "Bezahlt", "green"
    if inv["written_off_at"]:
        return "abgeschrieben", "Ausgebucht", "grey"
    if not inv["sent_at"]:
        return "zu_versenden", "Zu versenden", "blue"
    if today_iso > inv["due_date"]:
        return "ueberfaellig", "Überfällig", "red"
    return "offen", "Offen", "amber"


def invoice_overview(conn, today_iso: str) -> list:
    rows = conn.execute("""SELECT i.*, COALESCE(SUM(p.amount_cents), 0) AS paid_cents
                           FROM invoices i LEFT JOIN payments p ON p.invoice_id = i.id
                           GROUP BY i.id ORDER BY i.invoice_date DESC, i.number DESC""").fetchall()
    patients = {}                       # invoice id -> patient names of its visits; '' (the customer himself) comes first
    for v in conn.execute("""SELECT invoice_id, patient_name FROM visits WHERE invoice_id IS NOT NULL
                             GROUP BY invoice_id, patient_name ORDER BY invoice_id, patient_name = '' DESC, lower(patient_name)"""):
        patients.setdefault(v["invoice_id"], []).append(v["patient_name"])
    out = []
    for r in rows:
        d = dict(r)
        d["patients"] = patients.get(r["id"], [])
        d["state"], d["state_label"], d["state_css"] = invoice_state(r, r["paid_cents"], today_iso)
        d["outstanding"] = max(r["total_cents"] - r["paid_cents"], 0)
        d["recipient"] = ", ".join(x for x in (r["recipient_last"], r["recipient_first"]) if x)
        out.append(d)
    return out


def get_overview_row(conn, invoice_id, today_iso):
    for d in invoice_overview(conn, today_iso):
        if d["id"] == invoice_id:
            return d
    return None


def open_invoices(conn, today_iso: str) -> list:
    """Sent-or-not, but not paid and not cancelled - candidates for payment matching."""
    return [d for d in invoice_overview(conn, today_iso) if d["state"] not in ("bezahlt", "storniert")]


def dashboard(conn, today_iso: str) -> dict:
    groups = unbilled_groups(conn)
    inv = invoice_overview(conn, today_iso)
    outstanding = [d for d in inv if d["state"] in ("offen", "ueberfaellig")]
    overdue = [d for d in inv if d["state"] == "ueberfaellig"]
    recent = conn.execute("""SELECT p.*, i.number FROM payments p LEFT JOIN invoices i ON i.id = p.invoice_id
                             WHERE p.invoice_id IS NOT NULL ORDER BY p.pay_date DESC, p.id DESC LIMIT 8""").fetchall()
    written_off = [d for d in inv if d["state"] == "abgeschrieben"]
    return {
        "written_off_count": len(written_off),
        "written_off_cents": sum(d["outstanding"] for d in written_off),
        "unbilled_customers": len(groups),
        "unbilled_visits": sum(len(g["visits"]) for g in groups),
        "unbilled_cents": sum(g["total"] for g in groups),
        "to_send": [d for d in inv if d["state"] == "zu_versenden"],
        "outstanding_count": len(outstanding),
        "outstanding_cents": sum(d["outstanding"] for d in outstanding),
        "overdue": overdue,
        "recent_payments": recent,
    }


# --------------------------------------------------------------------------- sending
def mark_draft_opened(conn, invoice_id) -> None:
    with conn:
        conn.execute("UPDATE invoices SET draft_opened_at=? WHERE id=?", (now_iso(), invoice_id))
        log(conn, invoice_id, "mail_draft", "E-Mail-Entwurf geöffnet")


def mark_sent(conn, invoice_id, via: str, when: str = None) -> None:
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise BillingError("Rechnung nicht gefunden.")
    if inv["cancelled_at"]:
        raise BillingError("Eine stornierte Rechnung kann nicht versendet werden.")
    if via not in ("email", "post"):
        raise BillingError("Unbekannter Versandweg.")
    if inv["sent_at"]:
        return
    with conn:
        conn.execute("UPDATE invoices SET sent_at=?, sent_via=? WHERE id=?", (when or now_iso(), via, invoice_id))
        log(conn, invoice_id, "sent", "per " + ("E-Mail" if via == "email" else "Post"))


def set_delivery(conn, invoice_id, delivery: str, email: str = "") -> None:
    inv = get_invoice(conn, invoice_id)
    if inv["sent_at"]:
        raise BillingError("Die Rechnung wurde schon versendet.")
    email = (email or "").strip()
    if email and not EMAIL_RE.fullmatch(email):
        raise BillingError("Die E-Mail-Adresse sieht ungültig aus.")
    if delivery == "email" and not email:
        raise BillingError("Für den Versand per E-Mail wird eine E-Mail-Adresse benötigt.")
    with conn:
        conn.execute("UPDATE invoices SET delivery=?, recipient_email=? WHERE id=?", (delivery, email, invoice_id))
        log(conn, invoice_id, "delivery", f"Versandweg: {delivery}")


def cancel_invoice(conn, invoice_id, reason: str) -> None:
    inv = get_invoice(conn, invoice_id)
    if not inv or inv["cancelled_at"]:
        raise BillingError("Rechnung nicht gefunden oder bereits storniert.")
    if conn.execute("SELECT 1 FROM payments WHERE invoice_id=? LIMIT 1", (invoice_id,)).fetchone():
        raise BillingError("Zu dieser Rechnung gibt es schon Zahlungen - bitte erst die Zahlungen prüfen.")
    with conn:
        conn.execute("UPDATE invoices SET cancelled_at=?, cancel_reason=? WHERE id=?",
                     (now_iso(), reason.strip(), invoice_id))
        released = conn.execute("UPDATE visits SET invoice_id=NULL WHERE invoice_id=?", (invoice_id,)).rowcount
        log(conn, invoice_id, "cancelled", f"{reason.strip()} ({released} Besuche wieder freigegeben)")


# --------------------------------------------------------------------------- payments
def refresh_paid(conn, invoice_id) -> None:
    inv = get_invoice(conn, invoice_id)
    row = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s, MAX(pay_date) d FROM payments WHERE invoice_id=?",
                       (invoice_id,)).fetchone()
    paid_at = row["d"] if (not inv["cancelled_at"] and inv["total_cents"] > 0 and row["s"] >= inv["total_cents"]) else None
    conn.execute("UPDATE invoices SET paid_at=? WHERE id=?", (paid_at, invoice_id))
    if paid_at and inv["written_off_at"]:       # late payment after write-off: the invoice is simply paid
        conn.execute("UPDATE invoices SET written_off_at=NULL, write_off_reason=NULL WHERE id=?", (invoice_id,))
        log(conn, invoice_id, "writeoff_reverted", "Zahlung nach der Ausbuchung eingegangen")


def add_payment(conn, invoice_id, pay_date: str, amount_cents: int, source: str = "manual",
                payer: str = "", reference: str = "", bank_hash: str = None, note: str = "") -> int:
    """invoice_id=None stores an ignored bank row (so it does not show up again at the next import)."""
    if invoice_id is not None:
        inv = get_invoice(conn, invoice_id)
        if not inv:
            raise BillingError("Rechnung nicht gefunden.")
        if inv["cancelled_at"]:
            raise BillingError("Auf eine stornierte Rechnung kann nicht gebucht werden.")
        if amount_cents <= 0:
            raise BillingError("Der Betrag muss größer als 0 sein.")
    with conn:
        cur = conn.execute("""INSERT INTO payments(invoice_id, pay_date, amount_cents, source, payer, reference,
                              bank_hash, note, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                           (invoice_id, parse_date(pay_date), amount_cents, source, payer, reference,
                            bank_hash, note, now_iso()))
        if invoice_id is not None:
            refresh_paid(conn, invoice_id)
            log(conn, invoice_id, "payment", f"{amount_cents / 100:.2f} EUR ({source})")
    return cur.lastrowid


def add_split_payment(conn, parts: list, total_cents: int, pay_date: str, source: str = "manual", payer: str = "",
                      reference: str = "", bank_hash: str = None, note: str = "", write_off_rest=()) -> list:
    """One transfer that settles several invoices. parts = [(invoice_id, cents), ...] must add up to total_cents exactly.
    A part may be smaller than the open amount (agreed reduction: the rest stays open, or is written off if the invoice
    is in write_off_rest) or larger (tip: the invoice counts as paid). Everything is stored in one step or not at all:
    one payment per invoice, tied together by group_id (= id of the first part). Returns the payment ids."""
    parts = [(int(i), int(c)) for i, c in parts]
    if not parts:
        raise BillingError("Bitte mindestens eine Rechnung auswählen.")
    if len({i for i, _ in parts}) != len(parts):
        raise BillingError("Eine Rechnung kommt mehrfach vor.")
    if any(c <= 0 for _, c in parts):
        raise BillingError("Jeder Betrag muss größer als 0 sein.")
    if sum(c for _, c in parts) != total_cents:
        diff = total_cents - sum(c for _, c in parts)
        raise BillingError(f"Die Beträge ergeben zusammen {eur(sum(c for _, c in parts))}, die Zahlung beträgt aber {eur(total_cents)} "
                           f"({'noch ' + eur(diff) + ' zu verteilen' if diff > 0 else eur(-diff) + ' zu viel'}).")
    for iid, _ in parts:
        inv = get_invoice(conn, iid)
        if not inv:
            raise BillingError("Rechnung nicht gefunden.")
        if inv["cancelled_at"]:
            raise BillingError(f"Auf die stornierte Rechnung {inv['number']} kann nicht gebucht werden.")
    if len(parts) == 1:                                  # nothing to split: an ordinary payment
        (iid, cents), = parts
        pid = add_payment(conn, iid, pay_date, cents, source, payer, reference, bank_hash, note)
        if iid in set(write_off_rest):
            _write_off_if_possible(conn, iid)
        return [pid]
    iso = parse_date(pay_date)
    ids = []
    with conn:
        for n, (iid, cents) in enumerate(parts, 1):
            h = None if not bank_hash else (bank_hash if n == 1 else f"{bank_hash}#{n}")
            cur = conn.execute("""INSERT INTO payments(invoice_id, pay_date, amount_cents, source, payer, reference,
                                  bank_hash, note, created_at, group_id) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                               (iid, iso, cents, source, payer, reference, h, (note or "").strip(), now_iso(),
                                ids[0] if ids else None))
            ids.append(cur.lastrowid)
            if n == 1:
                conn.execute("UPDATE payments SET group_id=id WHERE id=?", (ids[0],))
        for (iid, cents) in parts:
            refresh_paid(conn, iid)
            log(conn, iid, "payment", f"{cents / 100:.2f} EUR ({source}) - Teil einer Sammelzahlung über {total_cents / 100:.2f} EUR")
    for iid in write_off_rest:
        _write_off_if_possible(conn, int(iid))
    return ids


def _write_off_if_possible(conn, invoice_id) -> None:
    """The rest of a part-paid invoice is waived (agreed by phone): only for sent invoices that are still unpaid."""
    inv = get_invoice(conn, invoice_id)
    if inv and inv["sent_at"] and not inv["paid_at"] and not inv["cancelled_at"] and not inv["written_off_at"]:
        write_off(conn, invoice_id, "Rest nach Absprache erlassen")


def group_parts(conn, group_id) -> list:
    """The payments of one split transfer: [(payment id, invoice id, invoice number, cents)]; [] without a group."""
    if not group_id:
        return []
    return [(r["id"], r["invoice_id"], r["number"], r["amount_cents"]) for r in conn.execute(
        """SELECT p.id, p.invoice_id, p.amount_cents, i.number FROM payments p JOIN invoices i ON i.id = p.invoice_id
           WHERE p.group_id=? ORDER BY i.number""", (group_id,))]


def update_payment(conn, payment_id, pay_date: str, amount_cents: int, note: str = "") -> None:
    p = conn.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not p or p["invoice_id"] is None:
        raise BillingError("Zahlung nicht gefunden.")
    if amount_cents <= 0:
        raise BillingError("Der Betrag muss größer als 0 sein.")
    try:
        iso = parse_date(pay_date)
    except ValueError:
        raise BillingError("Das Datum ist ungültig.")
    with conn:
        conn.execute("UPDATE payments SET pay_date=?, amount_cents=?, note=? WHERE id=?",
                     (iso, amount_cents, (note or "").strip(), payment_id))
        if p["group_id"]:                               # one transfer: date and note are the same for all its parts
            conn.execute("UPDATE payments SET pay_date=?, note=? WHERE group_id=?", (iso, (note or "").strip(), p["group_id"]))
        for (_, inv_id, _, _) in (group_parts(conn, p["group_id"]) or [(0, p["invoice_id"], 0, 0)]):
            refresh_paid(conn, inv_id)
        log(conn, p["invoice_id"], "payment_changed", f"{p['amount_cents'] / 100:.2f} EUR -> {amount_cents / 100:.2f} EUR")


def delete_payment(conn, payment_id) -> None:
    p = conn.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not p:
        return
    parts = group_parts(conn, p["group_id"]) or [(p["id"], p["invoice_id"], "", p["amount_cents"])]
    with conn:                                          # a split transfer is removed as a whole, never half
        conn.execute("DELETE FROM payments WHERE id IN (%s)" % ",".join("?" * len(parts)), [x[0] for x in parts])
        for (_, inv_id, _, cents) in parts:
            if inv_id:
                refresh_paid(conn, inv_id)
                log(conn, inv_id, "payment_removed", f"{cents / 100:.2f} EUR" + (" (Sammelzahlung)" if len(parts) > 1 else ""))


# --------------------------------------------------------------------------- unpaid invoices
def write_off(conn, invoice_id, reason: str = "") -> None:
    """Mark an unpaid, sent invoice as uncollectable. Nothing is deleted: the invoice, its number and the
    visits stay as they are (the service was delivered), it just stops counting as open/overdue.
    A later payment (e.g. found in a bank import) automatically reverses it."""
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise BillingError("Rechnung nicht gefunden.")
    if inv["cancelled_at"]:
        raise BillingError("Eine stornierte Rechnung kann nicht ausgebucht werden.")
    if inv["paid_at"]:
        raise BillingError("Die Rechnung ist bereits bezahlt.")
    if not inv["sent_at"]:
        raise BillingError("Die Rechnung wurde noch nicht versendet - zuerst versenden oder stornieren.")
    if inv["written_off_at"]:
        return
    row = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM payments WHERE invoice_id=?", (invoice_id,)).fetchone()
    outstanding = inv["total_cents"] - row["s"]
    with conn:
        conn.execute("UPDATE invoices SET written_off_at=?, write_off_reason=? WHERE id=?",
                     (now_iso(), reason.strip(), invoice_id))
        log(conn, invoice_id, "written_off", f"{eur(outstanding)} ausgebucht" + (f" - {reason.strip()}" if reason.strip() else ""))


def undo_write_off(conn, invoice_id) -> None:
    inv = get_invoice(conn, invoice_id)
    if not inv or not inv["written_off_at"]:
        raise BillingError("Diese Rechnung ist nicht ausgebucht.")
    with conn:
        conn.execute("UPDATE invoices SET written_off_at=NULL, write_off_reason=NULL WHERE id=?", (invoice_id,))
        log(conn, invoice_id, "writeoff_undone", "Ausbuchung zurückgenommen")


def add_note(conn, invoice_id, text: str) -> None:
    """Free-text entry in the invoice history, e.g. 'telefonisch erinnert, zahlt Ende des Monats'."""
    if not get_invoice(conn, invoice_id):
        raise BillingError("Rechnung nicht gefunden.")
    if not text.strip():
        raise BillingError("Die Notiz ist leer.")
    with conn:
        log(conn, invoice_id, "note", text.strip())
