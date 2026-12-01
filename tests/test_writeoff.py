import sqlite3

import pytest

from conftest import add_visits, make_customer, post
from rechnungen import billing, db as dbmod
from rechnungen.billing import BillingError


def sent_invoice(conn, data_dir, cents_visits=("2026-11-02", "2026-11-09")):
    cid = make_customer(conn)
    add_visits(conn, cid, list(cents_visits))
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-01", data_dir)
    billing.mark_sent(conn, iid, "email")
    return iid


TODAY = "2026-11-30"


def row(conn, iid, today=TODAY):
    return billing.get_overview_row(conn, iid, today)


def test_write_off_removes_invoice_from_open_and_overdue(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    assert row(conn, iid)["state"] == "ueberfaellig"
    before = billing.dashboard(conn, TODAY)
    assert before["outstanding_cents"] == 6000 and len(before["overdue"]) == 1

    billing.write_off(conn, iid, "keine Reaktion")
    r = row(conn, iid)
    assert r["state"] == "abgeschrieben" and r["outstanding"] == 6000      # amount stays visible, but not as 'open'
    d = billing.dashboard(conn, TODAY)
    assert d["outstanding_cents"] == 0 and d["overdue"] == []
    assert d["written_off_count"] == 1 and d["written_off_cents"] == 6000
    # nothing destroyed: number, pdf and the billed visits stay
    inv = billing.get_invoice(conn, iid)
    assert inv["number"] and inv["write_off_reason"] == "keine Reaktion"
    detail = conn.execute("SELECT detail FROM events WHERE kind='written_off'").fetchone()["detail"]
    assert detail == "60,00 € ausgebucht - keine Reaktion"
    assert conn.execute("SELECT COUNT(*) c FROM visits WHERE invoice_id=?", (iid,)).fetchone()["c"] == 2


def test_write_off_only_for_sent_unpaid_uncancelled(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-01", data_dir)
    with pytest.raises(BillingError):                                       # never sent
        billing.write_off(conn, iid)
    billing.mark_sent(conn, iid, "post")
    billing.add_payment(conn, iid, "2026-11-20", 3000)
    with pytest.raises(BillingError):                                       # already paid
        billing.write_off(conn, iid)
    with pytest.raises(BillingError):
        billing.write_off(conn, 9999)


def test_cancelled_invoice_cannot_be_written_off(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-01", data_dir)
    billing.cancel_invoice(conn, iid, "falsch")
    with pytest.raises(BillingError):
        billing.write_off(conn, iid)


def test_partial_payment_then_write_off_keeps_remaining_amount(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.add_payment(conn, iid, "2026-11-20", 2000)
    billing.write_off(conn, iid, "Rest wird nicht gezahlt")
    r = row(conn, iid)
    assert r["state"] == "abgeschrieben" and r["outstanding"] == 4000
    assert billing.dashboard(conn, TODAY)["written_off_cents"] == 4000


def test_undo_write_off_reopens(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.write_off(conn, iid)
    billing.undo_write_off(conn, iid)
    assert row(conn, iid)["state"] == "ueberfaellig"
    with pytest.raises(BillingError):
        billing.undo_write_off(conn, iid)                                   # nothing to undo any more


def test_late_payment_after_write_off_makes_it_paid_again(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.write_off(conn, iid, "x")
    billing.add_payment(conn, iid, "2026-12-15", 6000)
    r = row(conn, iid, "2026-12-16")
    assert r["state"] == "bezahlt" and r["paid_at"] == "2026-12-15"
    inv = billing.get_invoice(conn, iid)
    assert inv["written_off_at"] is None
    kinds = [e["kind"] for e in conn.execute("SELECT kind FROM events WHERE invoice_id=? ORDER BY id", (iid,))]
    assert "written_off" in kinds and "writeoff_reverted" in kinds


def test_partial_late_payment_stays_written_off(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.write_off(conn, iid)
    billing.add_payment(conn, iid, "2026-12-15", 1000)
    r = row(conn, iid, "2026-12-16")
    assert r["state"] == "abgeschrieben" and r["outstanding"] == 5000


def test_written_off_invoice_is_still_offered_for_bank_matching(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.write_off(conn, iid)
    ids = [d["id"] for d in billing.open_invoices(conn, TODAY)]
    assert iid in ids


def test_notes_are_logged_and_validated(conn, data_dir):
    iid = sent_invoice(conn, data_dir)
    billing.add_note(conn, iid, "  telefonisch erinnert  ")
    ev = conn.execute("SELECT kind, detail FROM events WHERE invoice_id=? ORDER BY id DESC LIMIT 1", (iid,)).fetchone()
    assert ev["kind"] == "note" and ev["detail"] == "telefonisch erinnert"
    with pytest.raises(BillingError):
        billing.add_note(conn, iid, "   ")
    with pytest.raises(BillingError):
        billing.add_note(conn, 9999, "x")


# ------------------------------------------------------------------------ web
def _web_invoice(client, app):
    from test_web import add_customer, add_visit, q
    cid = add_customer(client)
    add_visit(client, app, cid)
    post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-01"))
    iid = q(app, "SELECT id FROM invoices")[0]["id"]
    post(client, f"/rechnungen/{iid}/versendet", dict(via="email"))
    return iid


def test_web_write_off_undo_and_note(client, app):
    from test_web import q
    iid = _web_invoice(client, app)
    page = client.get(f"/rechnungen/{iid}").get_data(as_text=True)
    assert "Rechnung wird nicht bezahlt" in page and "Als uneinbringlich ausbuchen" in page

    r = post(client, f"/rechnungen/{iid}/notiz", dict(text="Zahlungserinnerung per Brief"), follow_redirects=True)
    assert "Notiz gespeichert" in r.get_data(as_text=True)
    r = post(client, f"/rechnungen/{iid}/ausbuchen", dict(reason="keine Reaktion"), follow_redirects=True)
    page = r.get_data(as_text=True)
    assert "ausgebucht" in page.lower() and "Ausbuchung zurücknehmen" in page
    assert "keine Reaktion" in page and "Zahlungserinnerung per Brief" in page
    assert q(app, "SELECT written_off_at FROM invoices")[0]["written_off_at"]

    assert "Ausgebucht" in client.get("/rechnungen?status=abgeschrieben").get_data(as_text=True)
    assert "Ausgebucht (uneinbringlich)" in client.get("/").get_data(as_text=True)

    r = post(client, f"/rechnungen/{iid}/ausbuchen/zurueck", follow_redirects=True)
    assert "Ausbuchung zurückgenommen" in r.get_data(as_text=True)
    assert q(app, "SELECT written_off_at FROM invoices")[0]["written_off_at"] is None


def test_web_write_off_needs_csrf_and_valid_state(client, app):
    iid = _web_invoice(client, app)
    r = client.post(f"/rechnungen/{iid}/ausbuchen", data={"reason": "x"})            # no token
    assert r.status_code in (400, 403)
    # a cancelled invoice cannot be written off - the error is shown, nothing changes
    post(client, f"/rechnungen/{iid}/stornieren", dict(reason="falsch"))
    r = post(client, f"/rechnungen/{iid}/ausbuchen", dict(reason="x"), follow_redirects=True)
    assert "storniert" in r.get_data(as_text=True).lower()
