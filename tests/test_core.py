import os
import stat
from pathlib import Path

import pytest
from pypdf import PdfReader

from conftest import add_visits, make_customer, service_id
from rechnungen import billing, mailer, pdf as pdfmod
from rechnungen.billing import BillingError
from rechnungen.db import get_settings
from rechnungen.util import eur, parse_date, parse_eur

TODAY = "2026-11-30"


# ---------------------------------------------------------------- util
def test_money_formatting_and_parsing():
    assert eur(3000) == "30,00 €"
    assert eur(123456) == "1.234,56 €"
    assert eur(-5) == "-0,05 €"
    for text, cents in [("30", 3000), ("30,00", 3000), ("1.234,56", 123456), ("1,234.56", 123456),
                        ("30.50", 3050), ("1.234", 123400), ("30,00 €", 3000), ("-12,5", -1250), ("0,005", 1)]:
        assert parse_eur(text) == cents, text
    with pytest.raises(ValueError):
        parse_eur("abc")
    with pytest.raises(ValueError):
        parse_eur("")


def test_date_parsing():
    assert parse_date("30.11.2026") == "2026-11-30"
    assert parse_date("30.11.26") == "2026-11-30"
    assert parse_date("2026-11-30") == "2026-11-30"
    with pytest.raises(ValueError):
        parse_date("31.02.2026")


# ---------------------------------------------------------------- invoice run
def test_invoice_run_groups_per_customer_and_numbers_sequentially(conn, data_dir):
    a = make_customer(conn, "Mustermann", "Max")
    b = make_customer(conn, "Beispiel", "Berta", sal="Frau", email="")
    add_visits(conn, a, ["2026-11-02", "2026-11-09"])
    add_visits(conn, b, ["2026-11-05"], cents=1500)
    ids = billing.issue_invoices(conn, [a, b], "2026-11-30", data_dir)
    invs = [billing.get_invoice(conn, i) for i in ids]
    assert [i["number"] for i in invs] == ["26113001", "26113002"]
    assert [i["total_cents"] for i in invs] == [6000, 1500]
    assert [i["delivery"] for i in invs] == ["email", "post"]          # no e-mail address -> letter
    assert invs[0]["due_date"] == "2026-12-14"
    assert len(billing.get_lines(conn, ids[0])) == 2
    assert conn.execute("SELECT COUNT(*) FROM visits WHERE invoice_id IS NULL").fetchone()[0] == 0
    # a later run on the same day continues the counter; nothing is billed twice
    add_visits(conn, a, ["2026-11-20"])
    again = billing.issue_invoices(conn, [a, b], "2026-11-30", data_dir)
    assert len(again) == 1 and billing.get_invoice(conn, again[0])["number"] == "26113003"   # b had nothing new
    assert billing.issue_invoices(conn, [a, b], "2026-11-30", data_dir) == []
    numbers = [r["number"] for r in conn.execute("SELECT number FROM invoices ORDER BY id")]
    assert numbers == ["26113001", "26113002", "26113003"]


def test_guardian_with_two_patients_gets_one_invoice_naming_each_patient(conn, data_dir):
    guardian = make_customer(conn, "Brandt", "Anna", sal="Frau")
    add_visits(conn, guardian, ["2026-11-03"], patient="Frau Erna Brandt")
    add_visits(conn, guardian, ["2026-11-04"], patient="Herr Karl Brandt")
    (iid,) = billing.issue_invoices(conn, [guardian], TODAY, data_dir)
    texts = [l["description"] for l in billing.get_lines(conn, iid)]
    assert texts == ["Behandlung für Frau Erna Brandt", "Behandlung für Herr Karl Brandt"]


def test_invoice_is_a_snapshot(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    billing.save_customer(conn, cid, dict(last_name="Neuname", first_name="Max", street="Neue Str. 1", email="x@y.de"))
    inv = billing.get_invoice(conn, iid)
    assert inv["recipient_last"] == "Mustermann" and inv["recipient_street"] == "Irgendwo 2"


def test_failed_pdf_rolls_everything_back(conn, data_dir, monkeypatch):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(pdfmod, "render_invoice_file", boom)
    with pytest.raises(RuntimeError):
        billing.issue_invoices(conn, [cid], TODAY, data_dir)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM visits WHERE invoice_id IS NULL").fetchone()[0] == 1


def test_visit_validation(conn):
    cid = make_customer(conn)
    with pytest.raises(BillingError):
        billing.add_visit(conn, cid, "", "2026-11-02", service_id(conn), 0)
    with pytest.raises(BillingError):
        billing.add_visit(conn, cid, "", "kein datum", service_id(conn), 3000)
    with pytest.raises(BillingError, match="Kunden aus"):
        billing.add_visit(conn, None, "", "2026-11-02", service_id(conn), 3000)


def test_billed_visits_cannot_be_changed_or_deleted(conn, data_dir):
    cid = make_customer(conn)
    (vid,) = add_visits(conn, cid, ["2026-11-02"])
    billing.issue_invoices(conn, [cid], TODAY, data_dir)
    with pytest.raises(BillingError):
        billing.delete_visit(conn, vid)
    with pytest.raises(BillingError):
        billing.update_visit(conn, vid, "2026-11-03", 5000, "x")


# ---------------------------------------------------------------- state, sending, payments
def test_state_machine_and_partial_payments(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02", "2026-11-09"])
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-01", data_dir)       # due 2026-11-15

    def state(today=TODAY):
        return billing.get_overview_row(conn, iid, today)["state"]

    assert state() == "zu_versenden"
    billing.mark_sent(conn, iid, "email")
    assert state("2026-11-10") == "offen"
    assert state("2026-11-16") == "ueberfaellig"
    billing.add_payment(conn, iid, "2026-11-20", 2000)                          # partial
    row = billing.get_overview_row(conn, iid, TODAY)
    assert row["state"] == "ueberfaellig" and row["outstanding"] == 4000
    billing.add_payment(conn, iid, "2026-11-25", 4000)
    row = billing.get_overview_row(conn, iid, TODAY)
    assert row["state"] == "bezahlt" and row["paid_at"] == "2026-11-25"
    # removing a payment re-opens the invoice
    pid = conn.execute("SELECT id FROM payments ORDER BY id DESC").fetchone()["id"]
    billing.delete_payment(conn, pid)
    assert billing.get_overview_row(conn, iid, TODAY)["state"] == "ueberfaellig"


def test_cancel_releases_visits_keeps_number_used(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    billing.cancel_invoice(conn, iid, "falscher Betrag")
    assert billing.get_overview_row(conn, iid, TODAY)["state"] == "storniert"
    assert conn.execute("SELECT COUNT(*) FROM visits WHERE invoice_id IS NULL").fetchone()[0] == 1
    (iid2,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    assert billing.get_invoice(conn, iid2)["number"] == "26113002"             # 01 is never reused
    with pytest.raises(BillingError):
        billing.mark_sent(conn, iid, "post")
    with pytest.raises(BillingError):
        billing.add_payment(conn, iid, TODAY, 3000)


def test_cancel_refused_when_payments_exist(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    billing.add_payment(conn, iid, TODAY, 1000)
    with pytest.raises(BillingError):
        billing.cancel_invoice(conn, iid, "x")


def test_set_delivery_needs_email(conn, data_dir):
    cid = make_customer(conn, email="")
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    with pytest.raises(BillingError):
        billing.set_delivery(conn, iid, "email", "")
    billing.set_delivery(conn, iid, "email", "neu@example.de")
    inv = billing.get_invoice(conn, iid)
    assert inv["delivery"] == "email" and inv["recipient_email"] == "neu@example.de"


# ---------------------------------------------------------------- PDF
def test_pdf_content_and_readonly(conn, data_dir):
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02", "2026-11-09"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    inv = billing.get_invoice(conn, iid)
    path = data_dir / inv["pdf_path"]
    text = PdfReader(str(path)).pages[0].extract_text()
    for needle in ["Rechnung Nr. 26113001", "Herr", "Max Mustermann", "12345 Musterstadt", "Sehr geehrter Herr Mustermann,",
                   "02.11.2026", "09.11.2026", "60,00 €", "Rechnungsbetrag", "innerhalb von 14 Tagen", "§ 19",
                   "Verwendungszweck: Rechnung Nr. 26113001", "30.11.2026"]:
        assert needle in text, needle
    assert pdfmod.sha256_file(path) == inv["pdf_sha256"]
    assert not (path.stat().st_mode & stat.S_IWUSR)                  # read-only flag set


def test_long_invoice_flows_onto_a_second_page_with_header(conn, data_dir):
    cid = make_customer(conn)
    dates = [f"2026-10-{d:02d}" for d in range(1, 29)] + [f"2026-11-{d:02d}" for d in range(1, 29)]
    add_visits(conn, cid, dates)
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    reader = PdfReader(str(data_dir / billing.get_invoice(conn, iid)["pdf_path"]))
    assert len(reader.pages) >= 2
    assert "Seite 2" in reader.pages[1].extract_text()
    assert "1.680,00 €" in reader.pages[-1].extract_text()                    # total on the last page


def test_merge_pdfs(conn, data_dir):
    a, b = make_customer(conn, "A", "A"), make_customer(conn, "B", "B")
    add_visits(conn, a, ["2026-11-02"])
    add_visits(conn, b, ["2026-11-03"])
    ids = billing.issue_invoices(conn, [a, b], TODAY, data_dir)
    merged = pdfmod.merge_pdfs([data_dir / billing.get_invoice(conn, i)["pdf_path"] for i in ids])
    import io
    assert len(PdfReader(io.BytesIO(merged)).pages) == 2


# ---------------------------------------------------------------- mail
def test_mail_template_uses_correct_salutation(conn, data_dir):
    s = get_settings(conn)
    for sal, expected in [("Herr", "Sehr geehrter Herr Mustermann,"), ("Frau", "Sehr geehrte Frau Mustermann,")]:
        cid = make_customer(conn, "Mustermann", "X" + sal, sal=sal)
        add_visits(conn, cid, ["2026-11-02"])
        (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
        subject, body = mailer.compose(billing.get_invoice(conn, iid), s)
        assert body.startswith(expected)
        assert "Rechnung Nr. 2611300" in body and "$" not in body
        assert subject.startswith("Praxis Musterfrau: Ihre Rechnung 2611300")


def test_eml_is_an_unsent_draft_with_pdf_attached(conn, data_dir):
    import email
    cid = make_customer(conn)
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    inv = billing.get_invoice(conn, iid)
    eml = mailer.build_eml(inv, data_dir / inv["pdf_path"], get_settings(conn), data_dir / "mail")
    msg = email.message_from_bytes(eml.read_bytes())
    assert msg["X-Unsent"] == "1" and msg["To"] == "max@example.de"
    names = [p.get_filename() for p in msg.walk() if p.get_filename()]
    assert names == [Path(inv["pdf_path"]).name]


def test_open_draft_errors_are_reported_not_swallowed(conn, data_dir, monkeypatch):
    cid = make_customer(conn, email="")
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], TODAY, data_dir)
    inv = billing.get_invoice(conn, iid)
    with pytest.raises(mailer.MailError):
        mailer.open_draft(inv, data_dir / inv["pdf_path"], get_settings(conn), data_dir)       # no address
    billing.set_delivery(conn, iid, "email", "a@b.de")
    inv = billing.get_invoice(conn, iid)
    s = {**get_settings(conn), "mail_method": "eml"}
    opened = []
    monkeypatch.setattr(mailer, "_open_file", lambda p: opened.append(p) or True)
    assert mailer.open_draft(inv, data_dir / inv["pdf_path"], s, data_dir) == "eml"
    assert opened and opened[0].suffix == ".eml"
    monkeypatch.setattr(mailer, "_open_file", lambda p: False)
    with pytest.raises(mailer.MailError):
        mailer.open_draft(inv, data_dir / inv["pdf_path"], s, data_dir)
    with pytest.raises(mailer.MailError):
        mailer.open_draft(inv, data_dir / "missing.pdf", s, data_dir)
