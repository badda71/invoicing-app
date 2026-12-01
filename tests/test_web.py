import io
import re
import sqlite3

import pytest
from pypdf import PdfReader

from conftest import post
from rechnungen import mailer


def q(app, sql, *args):
    c = sqlite3.connect(app.config["DATA_DIR"] / "rechnungen.db")
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def add_customer(client, last="Mustermann", first="Max", email="max@example.de"):
    r = post(client, "/kunden/neu", dict(salutation="Herr", first_name=first, last_name=last, street="Irgendwo 2",
                                         zip="12345", city="Musterstadt", email=email))
    assert r.status_code == 302
    return int(r.headers["Location"].rsplit("/", 1)[1])


def add_visit(client, app, cid, date="02.11.2026", amount="30,00"):
    svc = q(app, "SELECT id FROM services WHERE name='Behandlung'")[0]["id"]
    return post(client, "/besuche", dict(date=date, customer=cid, patient="", service=svc, amount=amount),
                follow_redirects=True)


def test_all_pages_render(client, app):
    cid = add_customer(client)
    add_visit(client, app, cid)
    post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-30"))
    for url in ["/", "/besuche", "/besuche?alle=1", "/kunden", "/kunden?archiv=1", f"/kunden/{cid}", "/kunden/neu",
                "/rechnungslauf", "/rechnungen", "/rechnungen?status=zu_versenden", "/rechnungen?status=offen&q=muster",
                "/rechnungen/1", "/versand", "/zahlungen", "/zahlungen/import", "/einstellungen"]:
        r = client.get(url)
        assert r.status_code == 200, url
        assert b"Traceback" not in r.data


def test_full_flow_visit_to_paid(client, app):
    cid = add_customer(client)
    r = add_visit(client, app, cid)
    assert "Besuch gespeichert" in r.get_data(as_text=True)
    add_visit(client, app, cid, date="09.11.2026")

    page = client.get("/rechnungslauf").get_data(as_text=True)
    assert "Mustermann" in page and "60,00 €" in page and "E-Mail" in page

    r = post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-30"), follow_redirects=True)
    text = r.get_data(as_text=True)
    assert "1 Rechnung(en) erstellt" in text and "26113001" in text

    pdf = client.get("/rechnungen/1/pdf")
    assert pdf.mimetype == "application/pdf" and "26113001" in PdfReader(io.BytesIO(pdf.data)).pages[0].extract_text()

    # e-mail draft: opened is not the same as sent
    opened = []
    import rechnungen.mailer as m
    orig = m._open_file
    m._open_file = lambda p: opened.append(p) or True
    try:
        post(client, "/rechnungen/1/mail", dict(next="/versand"))
    finally:
        m._open_file = orig
    assert opened and q(app, "SELECT sent_at, draft_opened_at FROM invoices")[0]["sent_at"] is None
    assert "Entwurf geöffnet" in client.get("/versand").get_data(as_text=True)
    post(client, "/rechnungen/1/versendet", dict(via="email", next="/versand"))
    assert q(app, "SELECT sent_at FROM invoices")[0]["sent_at"]
    assert "Es gibt nichts zu versenden" in client.get("/versand").get_data(as_text=True)

    # bank import: matches by number, books only after confirmation
    csv = ("Buchungstag;Betrag;Verwendungszweck;Name\n"
           "02.12.2026;60,00;RE 26113001 Behandlung;Max Mustermann\n"
           "02.12.2026;-20,00;Kaffee;Markt\n").encode("utf-8")
    r = client.post("/zahlungen/import", data={"csrf": "testtoken", "csv": (io.BytesIO(csv), "k.csv")},
                    content_type="multipart/form-data")
    body = r.get_data(as_text=True)
    assert "sicher" in body and "1 Ausgaben übersprungen" in body
    token = re.search(r'name="token" value="([0-9a-f]{16})"', body).group(1)
    assert q(app, "SELECT COUNT(*) c FROM payments")[0]["c"] == 0
    inv_id = re.search(r'<option value="(\d+)" selected', body).group(1)
    r = post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": inv_id}, follow_redirects=True)
    assert "1 Zahlung(en) gebucht" in r.get_data(as_text=True)
    assert q(app, "SELECT paid_at FROM invoices")[0]["paid_at"] == "2026-12-02"
    assert "Bezahlt" in client.get("/rechnungen/1").get_data(as_text=True)

    # importing the same file again offers nothing new
    r = client.post("/zahlungen/import", data={"csrf": "testtoken", "csv": (io.BytesIO(csv), "k.csv")},
                    content_type="multipart/form-data")
    assert "schon früher importiert" in r.get_data(as_text=True)
    assert "Keine neuen Zahlungseingänge" in r.get_data(as_text=True)


def test_letters_are_merged_into_one_pdf_and_marked_sent(client, app):
    a = add_customer(client, "Alt", "Anna", email="")
    b = add_customer(client, "Bauer", "Bernd", email="")
    add_visit(client, app, a)
    add_visit(client, app, b)
    post(client, "/rechnungslauf", dict(customer=[a, b], invoice_date="2026-11-30"))
    page = client.get("/versand").get_data(as_text=True)
    assert "Per Brief (2)" in page and "Per E-Mail" not in page
    r = post(client, "/versand/briefe", dict(invoice=[1, 2]))
    assert r.mimetype == "application/pdf" and len(PdfReader(io.BytesIO(r.data)).pages) == 2
    assert q(app, "SELECT COUNT(*) c FROM invoices WHERE sent_at IS NOT NULL")[0]["c"] == 0   # printing != sent
    post(client, "/versand/markieren", dict(invoice=[1, 2]))
    assert q(app, "SELECT COUNT(*) c FROM invoices WHERE sent_at IS NOT NULL")[0]["c"] == 2


def test_manual_payment_cancel_and_visit_edit_delete(client, app):
    cid = add_customer(client)
    add_visit(client, app, cid)
    add_visit(client, app, cid, date="09.11.2026")
    # edit and delete an unbilled visit
    vid = q(app, "SELECT id FROM visits ORDER BY id")[0]["id"]
    assert post(client, f"/besuche/{vid}", dict(date="03.11.2026", customer=cid, patient="", amount="35,00", description="Behandlung")).status_code == 302
    assert q(app, "SELECT amount_cents FROM visits WHERE id=?", vid)[0]["amount_cents"] == 3500
    post(client, f"/besuche/{vid}/loeschen")
    assert q(app, "SELECT COUNT(*) c FROM visits")[0]["c"] == 1
    post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-30"))
    post(client, "/rechnungen/1/versendet", dict(via="email"))
    post(client, "/zahlungen/neu", dict(invoice="1", date="2026-12-01", amount="10", note="bar"))
    page = client.get("/rechnungen/1").get_data(as_text=True)
    assert "offen 20,00 €" in page
    r = post(client, "/rechnungen/1/stornieren", dict(reason="x"), follow_redirects=True)
    assert "Zahlungen" in r.get_data(as_text=True) and q(app, "SELECT cancelled_at FROM invoices")[0]["cancelled_at"] is None


def test_settings_and_service_forms(client, app):
    s = {k: "x" for k in ["business_title", "business_subtitle", "sender_line", "contact_lines", "intro_text",
                          "thanks_text", "payment_text", "iban", "reference_text", "closing_text", "signature",
                          "note_text", "mail_subject", "mail_body", "mail_method"]}
    assert "Zahlungsfrist muss eine Zahl sein" in post(client, "/einstellungen", {**s, "payment_days": "abc"},
                                                       follow_redirects=True).get_data(as_text=True)
    post(client, "/einstellungen", {**s, "payment_days": "21", "mail_method": "eml", "business_title": "Neuer Titel"})
    vals = {r["key"]: r["value"] for r in q(app, "SELECT * FROM settings")}
    assert vals["payment_days"] == "21" and vals["business_title"] == "Neuer Titel"
    post(client, "/einstellungen/leistung", dict(name="Sonderbehandlung", price="45,50"))
    assert q(app, "SELECT price_cents FROM services WHERE name='Sonderbehandlung'")[0]["price_cents"] == 4550


def test_backup(client, app):
    assert list((app.config["DATA_DIR"] / "backups").glob("rechnungen-*.db"))          # daily copy made on start
    cid = add_customer(client)
    add_visit(client, app, cid)
    post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-30"))
    post(client, "/einstellungen/backup")
    import zipfile
    (z,) = (app.config["DATA_DIR"] / "backups").glob("komplett-*.zip")
    names = zipfile.ZipFile(z).namelist()
    assert "rechnungen.db" in names and any(n.endswith(".pdf") for n in names)


# ---------------------------------------------------------------- security
def test_post_without_csrf_token_is_rejected(app):
    c = app.test_client()
    assert c.post("/besuche", data={"date": "02.11.2026"}).status_code == 400
    assert c.post("/einstellungen/backup", data={"csrf": "wrong"}).status_code == 400


def test_foreign_host_header_is_rejected(client):
    assert client.get("/", headers={"Host": "evil.example.com"}).status_code == 400
    assert client.get("/", headers={"Host": "127.0.0.1:5000"}).status_code == 200


def test_pdf_route_cannot_leave_data_folder(client, app):
    cid = add_customer(client)
    add_visit(client, app, cid)
    post(client, "/rechnungslauf", dict(customer=cid, invoice_date="2026-11-30"))
    c = sqlite3.connect(app.config["DATA_DIR"] / "rechnungen.db")
    c.execute("UPDATE invoices SET pdf_path='../../etc/passwd'")
    c.commit()
    c.close()
    assert client.get("/rechnungen/1/pdf").status_code == 404


def test_html_is_escaped(client, app):
    add_customer(client, last="<script>alert(1)</script>")
    page = client.get("/kunden").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
