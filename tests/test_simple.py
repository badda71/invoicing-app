"""Navigation by objects: Besuche, Kunden, Rechnungen, Zahlungen - each with overview, new, change, delete/deactivate -
plus the actions Rechnungslauf, Versand and Bankimport."""
import pytest

from conftest import add_visits, make_customer, post, service_id
from rechnungen import billing
from rechnungen.billing import BillingError
from rechnungen.db import connect
from test_web import add_customer, q

TODAY = "2026-11-30"


@pytest.fixture
def wconn(app):
    """A connection to the web app's own database (the plain `conn` fixture would use a different directory)."""
    c = connect(app.config["DATA_DIR"] / "rechnungen.db")
    yield c
    c.close()


def invoice_for(app, wconn, last="Roth", first="Ilse", sent=False):
    cid = make_customer(wconn, last, first)
    add_visits(wconn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(wconn, [cid], "2026-11-03", app.config["DATA_DIR"])
    if sent:
        billing.mark_sent(wconn, iid, "email")
    return cid, iid


# ------------------------------------------------------------------ navigation
def test_menu_follows_the_objects(client):
    page = client.get("/").get_data(as_text=True)
    nav = page[page.index("<nav>"):page.index("</nav>")]
    labels = [">Besuche", ">Kunden", ">Rechnungen", ">Zahlungen", ">Rechnungslauf", ">Versand", ">Bankimport", ">Einstellungen"]
    positions = [nav.index(l) for l in labels]
    assert positions == sorted(positions)                                  # objects first, then the actions
    assert nav.index('class="divider"') > nav.index(">Zahlungen") and nav.index('class="divider"') < nav.index(">Rechnungslauf")
    assert "Personen" not in nav and "Patienten" not in nav                  # the patient is a field of the visit, not an object


@pytest.mark.parametrize("url", ["/besuche", "/besuche/neu", "/kunden", "/kunden/neu",
                                 "/rechnungen", "/zahlungen", "/zahlungen/neu", "/rechnungslauf", "/versand", "/zahlungen/import"])
def test_every_overview_and_form_renders_with_nothing_in_the_database(client, url):
    r = client.get(url)
    assert r.status_code == 200 and "<nav>" in r.get_data(as_text=True)


# ------------------------------------------------------------------ billing rules
def test_patient_name_is_a_text_field_and_empty_means_the_customer(conn, data_dir):
    cid = make_customer(conn, "Roth", "Ilse", sal="Frau")
    sid = billing.add_visit(conn, cid, "", "2026-11-02", None, 3000, "Behandlung")
    own = billing.add_visit(conn, cid, "  Frau  Ilse Roth ", "2026-11-03", None, 3000, "Behandlung")    # the customer's own name -> ''
    swapped = billing.add_visit(conn, cid, "Roth, Ilse", "2026-11-04", None, 3000, "Behandlung")
    other = billing.add_visit(conn, cid, "Frau Erna Roth", "2026-11-05", None, 3000, "Behandlung")
    names = {r["id"]: r["patient_name"] for r in conn.execute("SELECT id, patient_name FROM visits")}
    assert names == {sid: "", own: "", swapped: "", other: "Frau Erna Roth"}
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-30", data_dir)
    texts = [l["description"] for l in billing.get_lines(conn, iid)]
    assert texts == ["Behandlung"] * 3 + ["Behandlung für Frau Erna Roth"]
    with pytest.raises(BillingError, match="Kunden aus"):
        billing.add_visit(conn, None, "Frau Erna Roth", "2026-11-02", None, 3000, "Behandlung")


def test_is_customer_name_ignores_salutation_order_and_case():
    c = {"first_name": "Max", "last_name": "Müller-Lüdenscheidt"}
    for name in ("Max Müller-Lüdenscheidt", "Herr Max Müller-Lüdenscheidt", "müller-lüdenscheidt, max", "Hr. Max Müller-Lüdenscheidt"):
        assert billing.is_customer_name(name, c), name
    for name in ("", "Max", "Max Müller", "Frau Anna Müller-Lüdenscheidt", "Max Maria Müller-Lüdenscheidt"):
        assert not billing.is_customer_name(name, c), name


def test_patient_suggestions_come_from_existing_visits_most_recent_first(conn):
    a = make_customer(conn, "Brandt", "Anna", sal="Frau")
    b = make_customer(conn, "Roth", "Peter")
    add_visits(conn, a, ["2026-10-01"], patient="Frau Erna Brandt")
    add_visits(conn, a, ["2026-11-05"], patient="Herr Karl Brandt")
    add_visits(conn, b, ["2026-09-01", "2026-11-20"], patient="Herr Karl Brandt")        # the same name under a second customer
    add_visits(conn, b, ["2026-11-21"])                                                   # no patient name -> not offered
    s = billing.patient_suggestions(conn)
    assert [x["name"] for x in s] == ["Herr Karl Brandt", "Frau Erna Brandt"]
    assert sorted(s[0]["customers"]) == [a, b] and s[1]["customers"] == [a]
    assert billing.customer_patients(conn, b) == [("", 1, "2026-11-21"), ("Herr Karl Brandt", 2, "2026-11-20")]


def test_delete_customer_rules(conn, data_dir):
    empty = make_customer(conn, "Leer", "Lena")
    billing.delete_customer(conn, empty)
    assert not conn.execute("SELECT * FROM customers WHERE id=?", (empty,)).fetchone()

    paying = make_customer(conn, "Roth", "Ilse")
    add_visits(conn, paying, ["2026-11-02"])
    with pytest.raises(BillingError, match="Besuche"):
        billing.delete_customer(conn, paying)
    billing.issue_invoices(conn, [paying], "2026-11-03", data_dir)
    with pytest.raises(BillingError, match="Rechnungen"):
        billing.delete_customer(conn, paying)
    assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 1


def test_old_database_layout_is_replaced_when_empty_and_refused_when_not(tmp_path):
    import sqlite3
    from rechnungen import db as dbmod
    old = "CREATE TABLE customers(id INTEGER PRIMARY KEY); CREATE TABLE invoices(id INTEGER PRIMARY KEY); CREATE TABLE patients(id INTEGER PRIMARY KEY); " \
          "CREATE TABLE visits(id INTEGER PRIMARY KEY, patient_id INTEGER);"
    path = tmp_path / "empty.db"
    raw = sqlite3.connect(path); raw.executescript(old); raw.close()
    conn = dbmod.connect(path); dbmod.init_db(conn)                                       # nothing to lose -> rebuilt
    assert "patient_name" in {r["name"] for r in conn.execute("PRAGMA table_info(visits)")}
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name='patients'").fetchone()
    conn.close()
    path = tmp_path / "full.db"
    raw = sqlite3.connect(path); raw.executescript(old + " INSERT INTO visits VALUES (1, 1);"); raw.close()
    conn = dbmod.connect(path)
    with pytest.raises(RuntimeError, match="Excel-Daten neu importieren"):
        dbmod.init_db(conn)
    conn.close()


def test_update_payment_recomputes_paid_state(conn, data_dir):
    cid = make_customer(conn, "Roth", "Ilse")
    add_visits(conn, cid, ["2026-11-02"], cents=3000)
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-03", data_dir)
    pid = billing.add_payment(conn, iid, "2026-11-10", 2000)
    assert billing.get_invoice(conn, iid)["paid_at"] is None
    billing.update_payment(conn, pid, "11.11.2026", 3000, "bar")
    inv = billing.get_invoice(conn, iid)
    assert inv["paid_at"] == "2026-11-11"
    row = conn.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    assert (row["pay_date"], row["amount_cents"], row["note"]) == ("2026-11-11", 3000, "bar")
    billing.update_payment(conn, pid, "2026-11-11", 1000)
    assert billing.get_invoice(conn, iid)["paid_at"] is None
    assert conn.execute("SELECT detail FROM events WHERE kind='payment_changed' ORDER BY id DESC").fetchone()["detail"] == "30.00 EUR -> 10.00 EUR"
    for bad, msg in [((pid, "2026-11-11", 0), "größer als 0"), ((pid, "gestern", 100), "ungültig"), ((999, "2026-11-11", 100), "nicht gefunden")]:
        with pytest.raises(BillingError, match=msg):
            billing.update_payment(conn, *bad)


# ------------------------------------------------------------------ Besuche
def test_visits_overview_new_edit_delete(client, app):
    cid = add_customer(client)
    svc = q(app, "SELECT id FROM services WHERE name='Behandlung'")[0]["id"]
    form = client.get(f"/besuche/neu?customer={cid}&patient=Frau+Erna").get_data(as_text=True)
    assert f'name="customer" value="{cid}"' in form and 'value="Frau Erna"' in form
    assert 'list="patient-names"' in form and "Speichern und weiteren Besuch" in form       # the combobox
    r = post(client, "/besuche", dict(date="02.11.2026", customer=cid, patient="", service=svc, amount="30,00"))
    assert r.headers["Location"].endswith("/besuche")                       # back to the overview
    r = post(client, "/besuche", dict(date="03.11.2026", customer=cid, patient="Frau Erna Brandt", service=svc, amount="30,00", again="1"))
    loc = r.headers["Location"]
    assert "/besuche/neu?" in loc and "customer=" in loc and "patient=Frau+Erna+Brandt" in loc and "date=03.11.2026" in loc
    r = post(client, "/besuche", dict(date="03.11.2026", customer="", patient="x", service=svc, amount="30,00"), follow_redirects=True)
    assert "Bitte wählen Sie den Kunden" in r.get_data(as_text=True)         # the error shows on the form
    assert [v["patient_name"] for v in q(app, "SELECT patient_name FROM visits ORDER BY id")] == ["", "Frau Erna Brandt"]
    page = client.get("/besuche").get_data(as_text=True)
    assert "Mustermann" in page and "+ Neuer Besuch" in page and page.count("Löschen</button>") == 2
    assert "Frau Erna Brandt" in page and "Kunde selbst" in page
    assert "Mustermann" in client.get("/besuche?q=muster").get_data(as_text=True)
    assert "Erna" in client.get("/besuche?q=erna").get_data(as_text=True)                    # search finds the patient name
    assert "Mustermann" not in client.get("/besuche?q=xyz").get_data(as_text=True)


def test_combobox_offers_names_of_existing_visits_and_accepts_new_ones(client, app):
    weber = add_customer(client, last="Brandt", first="Anna")
    roth = add_customer(client, last="Roth", first="Peter")
    svc = q(app, "SELECT id FROM services WHERE name='Behandlung'")[0]["id"]
    for cid, name in ((weber, "Frau Erna Brandt"), (roth, "Herr Karl Roth")):
        post(client, "/besuche", dict(date="02.11.2026", customer=cid, patient=name, service=svc, amount="30,00"))
    form = client.get("/besuche/neu").get_data(as_text=True)
    assert '"name": "Frau Erna Brandt"' in form and '"name": "Herr Karl Roth"' in form    # offered as suggestions
    assert f'"customers": [{weber}]' in form and f'"customers": [{roth}]' in form       # the page reorders by selected customer
    r = post(client, "/besuche", dict(date="09.11.2026", customer=weber, patient="Herr Neuer Name", service=svc, amount="30,00"))
    assert r.status_code == 302                                                           # a new name is simply accepted
    assert "Herr Neuer Name" in client.get("/besuche/neu").get_data(as_text=True)


def test_visit_edit_changes_customer_and_patient(client, app):
    a = add_customer(client, last="Brandt", first="Anna")
    b = add_customer(client, last="Roth", first="Peter")
    svc = q(app, "SELECT id FROM services WHERE name='Behandlung'")[0]["id"]
    post(client, "/besuche", dict(date="02.11.2026", customer=a, patient="", service=svc, amount="30,00"))
    vid = q(app, "SELECT id FROM visits")[0]["id"]
    page = client.get(f"/besuche/{vid}").get_data(as_text=True)
    assert 'name="patient"' in page and 'name="customer"' in page and 'list="patient-names"' in page and 'name="service"' in page
    r = post(client, f"/besuche/{vid}", dict(date="02.11.2026", customer=b, patient="Frau Erna Brandt", amount="30,00", description="Behandlung"))
    assert r.status_code == 302
    v = q(app, "SELECT * FROM visits")[0]
    assert (v["customer_id"], v["patient_name"]) == (b, "Frau Erna Brandt")
    r = post(client, f"/besuche/{vid}", dict(date="02.11.2026", customer=b, patient="Peter Roth", amount="30,00", description="Behandlung"))
    assert q(app, "SELECT patient_name FROM visits")[0]["patient_name"] == ""                # own name -> empty again


def test_billed_visit_is_read_only(client, app, wconn):
    cid, iid = invoice_for(app, wconn)
    vid = q(app, "SELECT id FROM visits")[0]["id"]
    page = client.get(f"/besuche/{vid}").get_data(as_text=True)
    assert "kann nicht mehr geändert werden" in page and "disabled" in page and "Speichern</button>" not in page
    assert client.get("/besuche").get_data(as_text=True).count("Löschen</button>") == 0       # nothing deletable on the open list
    r = post(client, f"/besuche/{vid}/loeschen", follow_redirects=True)
    assert "bereits abgerechnet" in r.get_data(as_text=True)


# ------------------------------------------------------------------ Kunden
def test_customer_overview_delete_and_deactivate(client, app, wconn):
    empty = add_customer(client, last="Leer", first="Lena")
    used = add_customer(client, last="Roth", first="Ilse")
    add_visits(wconn, used, ["2026-11-02"], patient="Frau Erna Roth")
    page = client.get("/kunden").get_data(as_text=True)
    leer = page[page.index("Leer</b>"):].split("</tr>")[0]
    roth = page[page.index("Roth</b>"):].split("</tr>")[0]
    assert "Löschen" in leer and "Deaktivieren" in roth and "Ändern" in roth and "Frau Erna Roth" in roth     # patients are listed
    r = post(client, f"/kunden/{used}/loeschen", follow_redirects=True)
    assert "Zu diesem Kunden gibt es Besuche" in r.get_data(as_text=True) and q(app, "SELECT * FROM customers WHERE id=?", used)
    post(client, f"/kunden/{used}/archivieren", dict(next="/kunden"))
    assert "Roth</b>" not in client.get("/kunden").get_data(as_text=True)
    assert "Roth</b>" in client.get("/kunden?alle=1").get_data(as_text=True)
    assert "Roth, Ilse" not in client.get("/besuche/neu").get_data(as_text=True)          # deactivated: not offered for visits
    post(client, f"/kunden/{empty}/loeschen")
    assert not q(app, "SELECT * FROM customers WHERE id=?", empty)


def test_customer_page_lists_patients_from_the_visits(client, app, wconn):
    cid = add_customer(client)
    page = client.get(f"/kunden/{cid}").get_data(as_text=True)
    assert f"/besuche/neu?customer={cid}" in page and "Noch keine Besuche" in page
    assert "selbst der Patient" not in client.get("/kunden/neu").get_data(as_text=True)      # no patient checkbox any more
    add_visits(wconn, cid, ["2026-11-02"], patient="Frau Erna Brandt")
    add_visits(wconn, cid, ["2026-11-09"])
    page = client.get(f"/kunden/{cid}").get_data(as_text=True)
    assert "Frau Erna Brandt" in page and "Kunde selbst" in page
    r = post(client, f"/kunden/{cid}", dict(first_name="Max", last_name="Neu", city="Selb"))
    assert r.headers["Location"].endswith("/kunden")                         # saved -> back to the overview


# ------------------------------------------------------------------ Rechnungen
def test_invoice_page_actions_are_flat_sections(client, app, wconn):
    cid, iid = invoice_for(app, wconn, sent=True)
    page = client.get(f"/rechnungen/{iid}").get_data(as_text=True)
    assert "Meine" not in page and "Weitere Möglichkeiten" not in page                # no menu inside the menu
    for needle in ("Notiz zum Verlauf hinzufügen", "Ausbuchen – die Rechnung wird nicht bezahlt", "Stornieren (die Rechnung „löschen“)",
                   "+ Zahlung buchen", "<summary>Verlauf</summary>"):
        assert needle in page
    assert f"/zahlungen/neu?rechnung={iid}" in page
    assert "+ Neue Rechnungen (Rechnungslauf)" in client.get("/rechnungen").get_data(as_text=True)


# ------------------------------------------------------------------ Zahlungen
def test_payment_new_edit_delete(client, app, wconn):
    cid, iid = invoice_for(app, wconn, sent=True)
    page = client.get(f"/zahlungen/neu?rechnung={iid}").get_data(as_text=True)
    assert f'name="invoice" value="{iid}"' in page and f'data-id="{iid}" data-open="30,00"' in page    # preselected, amount offered
    r = post(client, "/zahlungen/neu", dict(invoice="", date="2026-11-20", amount="10"), follow_redirects=True)
    assert "Bitte wählen Sie die Rechnung aus" in r.get_data(as_text=True)
    r = post(client, "/zahlungen/neu", dict(invoice=iid, date="2026-11-20", amount="10,00", note="bar"))
    assert r.headers["Location"].endswith("/zahlungen")
    pid = q(app, "SELECT id FROM payments")[0]["id"]
    assert "bar" in client.get("/zahlungen").get_data(as_text=True)
    assert "Von Hand" in client.get("/zahlungen").get_data(as_text=True)
    assert f"/zahlungen/{pid}" in client.get("/zahlungen").get_data(as_text=True)
    r = post(client, f"/zahlungen/{pid}", dict(date="2026-11-21", amount="30,00", note="komplett"), follow_redirects=True)
    assert "Zahlung geändert" in r.get_data(as_text=True)
    assert q(app, "SELECT paid_at FROM invoices")[0]["paid_at"] == "2026-11-21"
    post(client, f"/zahlungen/{pid}/loeschen")
    assert not q(app, "SELECT * FROM payments") and q(app, "SELECT paid_at FROM invoices")[0]["paid_at"] is None
    assert client.get("/zahlungen/999").status_code == 404


# ------------------------------------------------------------------ Start page & logo
def test_start_page_points_to_the_right_places(client, app, wconn):
    page = client.get("/").get_data(as_text=True)
    assert "Was ist zu tun?" in page and "Nichts zu tun" in page and "/besuche/neu" in page
    cid = make_customer(wconn, "Roth", "Ilse")
    add_visits(wconn, cid, ["2026-11-02"])
    assert "warten auf eine Rechnung" in client.get("/").get_data(as_text=True)
    billing.issue_invoices(wconn, [cid], "2026-11-03", app.config["DATA_DIR"])
    page = client.get("/").get_data(as_text=True)
    assert "noch nicht versendet" in page and "Zum Versand" in page


def _png(color=(40, 120, 90), size=(60, 40)) -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO(); Image.new("RGBA", size, color + (255,)).save(buf, "PNG"); return buf.getvalue()


def test_neutral_icons_are_served_and_the_program_ships_without_any_logo(client):
    page = client.get("/").get_data(as_text=True)
    assert 'rel="icon"' in page and "logo-square.png" in page and "apple-touch-icon" in page
    r = client.get("/favicon.ico")
    assert r.status_code == 200 and r.data[:4] == b"\x00\x00\x01\x00"              # a real .ico file
    for name in ("logo-square.png", "icon-192.png", "favicon-32.png", "apple-touch-icon.png"):
        assert client.get(f"/static/{name}").status_code == 200
    assert client.get("/static/logo.png").status_code == 404 and client.get("/logo").status_code == 404


def test_logo_upload_header_pdf_and_removal(client, app, conn, data_dir):
    import io
    from pypdf import PdfReader
    cid = make_customer(conn, "Roth", "Ilse")
    add_visits(conn, cid, ["2026-11-02"])
    (iid,) = billing.issue_invoices(conn, [cid], "2026-11-03", data_dir)                        # without a logo
    assert len(list(PdfReader(str(data_dir / billing.get_invoice(conn, iid)["pdf_path"])).pages[0].images)) == 0

    r = post(client, "/einstellungen/logo", {"logo": (io.BytesIO(_png()), "logo.png")}, content_type="multipart/form-data")
    assert r.status_code == 302 and (data_dir / "logo.png").read_bytes() == _png()
    assert client.get("/logo").status_code == 200 and client.get("/logo").data[:4] == b"\x89PNG"
    page = client.get("/").get_data(as_text=True)
    assert 'src="/logo"' in page                                                                  # the header shows it
    assert "Logo ersetzen" in client.get("/einstellungen").get_data(as_text=True)

    add_visits(conn, cid, ["2026-11-09"])
    (iid2,) = billing.issue_invoices(conn, [cid], "2026-11-10", data_dir)                       # with the logo
    page = PdfReader(str(data_dir / billing.get_invoice(conn, iid2)["pdf_path"])).pages[0]
    assert len(list(page.images)) == 1 and "Rechnung Nr." in page.extract_text()

    for bad, why in ((b"GIF89a....", "PNG-Datei"), (b"\x89PNG\r\n\x1a\nkaputt", "kein gültiges PNG"), (b"", "Datei auswählen")):
        r = post(client, "/einstellungen/logo", {"logo": (io.BytesIO(bad), "x.png")}, content_type="multipart/form-data", follow_redirects=True)
        assert why in r.get_data(as_text=True)
    assert (data_dir / "logo.png").read_bytes() == _png()                                       # a rejected upload changes nothing
    r = post(client, "/einstellungen/logo", {"logo": (io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"0" * (3 * 1024 * 1024)), "big.png")},
             content_type="multipart/form-data", follow_redirects=True)
    assert "zu groß" in r.get_data(as_text=True)

    post(client, "/einstellungen/logo/entfernen", {})
    assert not (data_dir / "logo.png").exists() and client.get("/logo").status_code == 404


# ------------------------------------------------------------------ no business data in the program
def test_program_starts_with_neutral_placeholders_and_refuses_to_invoice_until_filled_in(tmp_path):
    from rechnungen import db as dbmod
    from rechnungen.web import create_app
    data = tmp_path / "leer"
    app = create_app(data, today_fn=lambda: __import__("datetime").date(2026, 11, 30))
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["csrf"] = "testtoken"
    page = c.get("/").get_data(as_text=True)
    assert "Firmendaten sind noch nicht eingetragen" in page and "IBAN" in page                     # banner on every page
    assert "Firmendaten sind noch nicht eingetragen" not in c.get("/einstellungen").get_data(as_text=True)
    conn = dbmod.connect(data / "rechnungen.db")
    assert [r[0] for r in conn.execute("SELECT name FROM services ORDER BY name")] == ["Behandlung", "Sonderleistung"]
    cid = make_customer(conn, "Roth", "Ilse")
    add_visits(conn, cid, ["2026-11-02"])
    with pytest.raises(BillingError, match="Firmendaten.*IBAN"):
        billing.issue_invoices(conn, [cid], "2026-11-03", data)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    # ... and the Rechnungslauf page says so instead of crashing
    r = post(c, "/rechnungslauf", dict(invoice_date="03.11.2026", customer=str(cid)), follow_redirects=True)
    assert "Bitte zuerst unter Einstellungen Ihre Firmendaten eintragen" in r.get_data(as_text=True)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    # once the settings are filled in everything works
    post(c, "/einstellungen", dict(business_title="Praxis Muster", sender_line="E. Muster, Weg 1, 12345 Ort", iban="DE02 1203 0000 0000 2020 51",
                                   signature="E. Muster", payment_days="14", business_subtitle="", contact_lines="", intro_text="", thanks_text="",
                                   payment_text="", reference_text="", closing_text="", note_text="", mail_subject="", mail_body="", mail_method="auto"))
    assert "Firmendaten sind noch nicht eingetragen" not in c.get("/").get_data(as_text=True)
    assert len(billing.issue_invoices(conn, [cid], "2026-11-03", data)) == 1


def test_einstellungen_json_fills_a_new_database_only(tmp_path):
    from rechnungen import db as dbmod
    data = tmp_path / "d"; data.mkdir()
    (data / "einstellungen.json").write_text('{"einstellungen": {"business_title": "Praxis A", "iban": "DE02 1203 0000 0000 2020 51", "unbekannt": "x"},'
                                             ' "leistungen": [["Schnitt", 2500], ["Sonderfall", 0]]}', encoding="utf-8-sig")   # BOM like Notepad writes it
    conn = dbmod.connect(data / "r.db"); dbmod.init_db(conn, data)
    s = dbmod.get_settings(conn)
    assert s["business_title"] == "Praxis A" and s["iban"].startswith("DE02") and "unbekannt" not in s
    assert s["payment_days"] == "14"                                                   # not mentioned -> neutral default
    assert [(r["name"], r["price_cents"]) for r in conn.execute("SELECT name, price_cents FROM services ORDER BY name")] == [("Schnitt", 2500), ("Sonderfall", 0)]
    # an existing database keeps what is stored there; later changes of the file do not overwrite it
    dbmod.set_settings(conn, {"business_title": "Praxis B"})
    (data / "einstellungen.json").write_text('{"einstellungen": {"business_title": "Praxis C"}}', encoding="utf-8")
    dbmod.init_db(conn, data)
    assert dbmod.get_settings(conn)["business_title"] == "Praxis B"
    (data / "einstellungen.json").write_text("{kaputt", encoding="utf-8")
    with pytest.raises(RuntimeError, match="einstellungen.json"):
        dbmod.init_db(conn, data)


# ------------------------------------------------------------------ comboboxes
def test_customer_and_invoice_fields_are_comboboxes(client, app, wconn):
    a = make_customer(wconn, "Brandt", "Anna")
    b = make_customer(wconn, "Brandt", "Anna")                                  # looks exactly like the first one in a list
    off = make_customer(wconn, "Inaktiv", "Ida")
    add_visits(wconn, off, ["2026-11-02"])
    wconn.execute("UPDATE customers SET active=0 WHERE id=?", (off,)); wconn.commit()
    page = client.get("/besuche/neu").get_data(as_text=True)
    assert 'data-combo="customer"' in page and 'list="customer-list"' in page and "<select id=\"customer\"" not in page
    assert f'<option value="Brandt, Anna (Musterstadt)" data-id="{a}">' in page
    assert f'<option value="Brandt, Anna (Musterstadt) #{b}" data-id="{b}">' in page         # two equal labels are told apart
    assert "Inaktiv" not in page                                                      # deactivated customers are not offered ...
    vid = q(app, "SELECT id FROM visits")[0]["id"]
    assert "Inaktiv, Ida" in client.get(f"/besuche/{vid}").get_data(as_text=True)    # ... but stay selectable on their own visit
    assert f'name="customer" value="{off}"' in client.get(f"/besuche/{vid}").get_data(as_text=True)

    cid, iid = invoice_for(app, wconn, "Roth", "Ilse", sent=True)
    page = client.get("/zahlungen/neu").get_data(as_text=True)
    assert 'data-combo="inv"' in page and f'data-id="{iid}"' in page and "Roth, Ilse · offen 30,00 €" in page
    for name in ("combo.js", "more.js"):
        assert client.get(f"/static/{name}").status_code == 200 and f"/static/{name}" in client.get("/").get_data(as_text=True)


def test_patient_suggestions_name_the_customer_of_the_latest_visit_first(conn):
    old, new = make_customer(conn, "Brandt", "Anna"), make_customer(conn, "Roth", "Peter")
    add_visits(conn, old, ["2026-09-01"], patient="Frau Erna Brandt")
    add_visits(conn, new, ["2026-11-20"], patient="Frau Erna Brandt")           # new guardian
    add_visits(conn, old, ["2026-10-01", "2026-10-15"], patient="Frau Erna Brandt")
    (s,) = billing.patient_suggestions(conn)
    assert s["customers"] == [new, old]                                          # the form fills in customers[0]


def test_new_visit_form_hands_the_names_and_customers_to_the_page(client, wconn):
    a, b = make_customer(wconn, "Brandt", "Anna"), make_customer(wconn, "Roth", "Peter")
    add_visits(wconn, a, ["2026-10-01"], patient="Frau Erna Brandt")
    add_visits(wconn, b, ["2026-11-01"], patient="Frau Erna Brandt")
    page = client.get("/besuche/neu").get_data(as_text=True)
    assert f'"customers": [{b}, {a}]' in page                                      # latest customer first
    assert "autofill" in page and "Combo.set('customer'" in page                  # empty customer -> latest customer of the patient


# ------------------------------------------------------------------ editing a visit: service and text
def test_update_visit_service_and_text(conn):
    cid = make_customer(conn)
    massage = conn.execute("SELECT id FROM services WHERE name='Sonderleistung'").fetchone()
    assert massage, "default services should contain Sonderleistung"
    (vid,) = add_visits(conn, cid, ["2026-11-02"])
    row = lambda: conn.execute("SELECT * FROM visits WHERE id=?", (vid,)).fetchone()
    billing.update_visit(conn, vid, "2026-11-02", 3000, "Behandlung")                         # service unchanged
    assert row()["service_id"] == service_id(conn) and row()["description"] == "Behandlung"
    billing.update_visit(conn, vid, "2026-11-02", 4500, "", service_id=massage["id"])         # empty text = name of the service
    assert (row()["service_id"], row()["description"], row()["amount_cents"]) == (massage["id"], "Sonderleistung", 4500)
    billing.update_visit(conn, vid, "2026-11-02", 4500, "Sonderleistung Rücken", service_id=massage["id"])
    assert row()["description"] == "Sonderleistung Rücken"
    billing.update_visit(conn, vid, "2026-11-02", 4500, "Sonderleistung", service_id=None)    # no service at all
    assert row()["service_id"] is None and row()["description"] == "Sonderleistung"
    with pytest.raises(BillingError, match="Leistung auswählen oder eine Bezeichnung"):
        billing.update_visit(conn, vid, "2026-11-02", 4500, " ", service_id=None)
    with pytest.raises(BillingError, match="Betrag"):
        billing.update_visit(conn, vid, "2026-11-02", 0, "x")
    with pytest.raises(BillingError, match="Datum"):
        billing.update_visit(conn, vid, "morgen", 100, "x")


def test_visit_edit_form_offers_the_service_and_the_text(client, app, wconn):
    cid = add_customer(client)
    svc = q(app, "SELECT id, name FROM services ORDER BY id")
    post(client, "/besuche", dict(date="02.11.2026", customer=cid, patient="", service=svc[0]["id"], amount="30,00"))
    vid = q(app, "SELECT id FROM visits")[0]["id"]
    page = client.get(f"/besuche/{vid}").get_data(as_text=True)
    assert f'<option value="{svc[0]["id"]}" data-price' in page and "selected>" in page and 'name="description"' in page
    other = svc[1]
    r = post(client, f"/besuche/{vid}", dict(date="02.11.2026", customer=cid, patient="", service=other["id"], amount="45,00", description=""))
    assert r.status_code == 302
    v = q(app, "SELECT * FROM visits")[0]
    assert (v["service_id"], v["description"], v["amount_cents"]) == (other["id"], other["name"], 4500)
    wconn.execute("UPDATE visits SET service_id=NULL"); wconn.commit()                          # like an imported line without service
    assert "– keine –" in client.get(f"/besuche/{vid}").get_data(as_text=True)


# ------------------------------------------------------------------ Rechnungen: default filter
def test_invoice_list_starts_with_the_open_ones(client, app, wconn):
    cid, open_iid = invoice_for(app, wconn, "Roth", "Ilse", sent=True)
    paid_cid, paid_iid = invoice_for(app, wconn, "Bezahlt", "Berta", sent=True)
    billing.add_payment(wconn, paid_iid, "2026-11-10", 3000)
    page = client.get("/rechnungen").get_data(as_text=True)
    assert 'active">Offen' in page
    assert "Roth" in page and "Bezahlt, Berta" not in page
    everything = client.get("/rechnungen?status=alle").get_data(as_text=True)
    assert "Roth" in everything and "Bezahlt, Berta" in everything
    assert "Bezahlt, Berta" in client.get("/rechnungen?status=bezahlt").get_data(as_text=True)


# ------------------------------------------------------------------ long lists load while scrolling
def _rows(html):
    return html.count("<tr>") + html.count("<tr ")


def test_payments_load_page_by_page(client, app, wconn):
    cid, iid = invoice_for(app, wconn, "Roth", "Ilse", sent=True)
    for n in range(120):
        billing.add_payment(wconn, iid, f"2026-01-{n % 28 + 1:02d}", 100, note=f"Teilzahlung {n}")
    first = client.get("/zahlungen").get_data(as_text=True)
    assert first.count("Teilzahlung") == 50 and 'data-next="50"' in first and 'id="more"' in first and "hidden" not in first.split('id="more"')[1].split(">")[0]
    r = client.get("/zahlungen?teil=1&offset=50")
    html = r.get_data(as_text=True)
    assert "<html" not in html and html.count("Teilzahlung") == 50 and r.headers["X-Next-Offset"] == "100"
    r = client.get("/zahlungen?teil=1&offset=100")
    assert r.get_data(as_text=True).count("Teilzahlung") == 20 and r.headers["X-Next-Offset"] == ""     # the end
    # every row exactly once, newest first
    seen = [m for off in (0, 50, 100) for m in client.get(f"/zahlungen?teil=1&offset={off}").get_data(as_text=True).split("Teilzahlung ")[1:]]
    assert len({x.split("<")[0].split()[0] for x in seen}) == 120
    # the search looks through all rows, not only the first page
    found = client.get("/zahlungen?q=119+Teilzahlung").get_data(as_text=True)                 # words in any order
    assert found.count("Löschen</button>") == 1 and "hidden" in found.split('id="more"')[1].split(">")[0]
    assert client.get("/zahlungen?q=gibtesnicht").get_data(as_text=True).count("Löschen</button>") == 0
    assert "Noch keine Zahlungen" in client.get("/zahlungen?q=gibtesnicht").get_data(as_text=True)
    assert 'q=Teilzahlung&amp;teil=1' in client.get("/zahlungen?q=Teilzahlung").get_data(as_text=True)    # 'more' keeps the search


def test_visits_load_page_by_page_and_search_all(client, app, wconn):
    cid = make_customer(wconn, "Müller", "Max")
    dates = [f"2025-{m:02d}-{d:02d}" for m in range(1, 13) for d in (3, 10, 17, 24)]            # 48
    add_visits(wconn, cid, dates + ["2026-01-05", "2026-01-06", "2026-01-07"], patient="Frau Erna Müller")
    page = client.get("/besuche").get_data(as_text=True)
    assert page.count("Frau Erna Müller") == 50 and 'data-next="50"' in page
    part = client.get("/besuche?teil=1&offset=50")
    assert part.get_data(as_text=True).count("Frau Erna Müller") == 1 and part.headers["X-Next-Offset"] == ""
    (iid,) = billing.issue_invoices(wconn, [cid], "2026-11-30", app.config["DATA_DIR"])
    assert client.get("/besuche").get_data(as_text=True).count("Frau Erna Müller") == 0                # all billed now
    page = client.get("/besuche?alle=1").get_data(as_text=True)
    assert page.count("Frau Erna Müller") == 50 and 'alle=1' in page.split('id="more"')[1].split(">")[0]
    assert client.get("/besuche?alle=1&teil=1&offset=50").get_data(as_text=True).count("Frau Erna Müller") == 1
    # umlaut-insensitive search over the whole list
    assert client.get("/besuche?alle=1&q=erna+mueller").get_data(as_text=True).count("Frau Erna Müller") == 50
    assert client.get("/besuche?alle=1&q=" + __import__("urllib.parse").parse.quote(billing.get_invoice(wconn, iid)["number"])).get_data(as_text=True).count("Frau Erna Müller") == 50
    assert "Keine Besuche" in client.get("/besuche?alle=1&q=xyz").get_data(as_text=True)


def test_invoices_load_page_by_page_with_filter_and_search(client, app, wconn):
    ids = []
    for n in range(60):                                                         # one customer each, two days (max 99 invoices a day)
        cid = make_customer(wconn, f"Kunde{n:03d}", "Karla")
        add_visits(wconn, cid, ["2026-11-02"])
    cust = [r["id"] for r in wconn.execute("SELECT id FROM customers ORDER BY id")]
    ids += billing.issue_invoices(wconn, cust[:35], "2026-11-03", app.config["DATA_DIR"])
    ids += billing.issue_invoices(wconn, cust[35:], "2026-11-04", app.config["DATA_DIR"])
    for iid in ids:
        billing.mark_sent(wconn, iid, "email")
    for iid in ids[:5]:
        billing.add_payment(wconn, iid, "2026-11-10", 3000)                      # 5 paid, 55 open
    first = client.get("/rechnungen").get_data(as_text=True)                     # default tab: Offen
    assert first.count("Öffnen</a>") == 50 and 'data-next="50"' in first and "Offen (55)" in first
    r = client.get("/rechnungen?teil=1&offset=50")
    assert "<html" not in r.get_data(as_text=True) and r.get_data(as_text=True).count("Öffnen</a>") == 5 and r.headers["X-Next-Offset"] == ""
    seen = set()
    for off in (0, 50):
        seen |= {x for x in __import__("re").findall(r'<td><a href="/rechnungen/\d+">(\d+)</a>', client.get(f"/rechnungen?teil=1&offset={off}").get_data(as_text=True))}
    assert len(seen) == 55                                                         # every open invoice exactly once, none twice
    allp = client.get("/rechnungen?status=alle").get_data(as_text=True)
    assert allp.count("Öffnen</a>") == 50 and 'status=alle' in allp.split('id="more"')[1].split(">")[0]
    assert client.get("/rechnungen?status=alle&teil=1&offset=50").get_data(as_text=True).count("Öffnen</a>") == 10
    assert client.get("/rechnungen?status=bezahlt").get_data(as_text=True).count("Öffnen</a>") == 5
    # search: all words, any order, looks through the whole list (not just the first page)
    found = client.get("/rechnungen?status=alle&q=karla+kunde059").get_data(as_text=True)
    assert found.count("Öffnen</a>") == 1 and "hidden" in found.split('id="more"')[1].split(">")[0]
    assert "Keine Rechnungen" in client.get("/rechnungen?q=gibtesnicht").get_data(as_text=True)


def test_settings_page_shows_the_program_version(client):
    from rechnungen import config
    assert "Programmversion: lokal" in client.get("/einstellungen").get_data(as_text=True)
    version = config.APP_DIR.parent / ".version"
    assert not version.exists()                                                      # a development copy is not an installed one
    version.write_text("1234567890abcdef1234567890abcdef12345678 req\n")
    try:
        assert "Programmversion: 1234567" in client.get("/einstellungen").get_data(as_text=True)
    finally:
        version.unlink()


# ------------------------------------------------------------------ Rechnungen: Patienten sichtbar und durchsuchbar
def test_invoice_list_shows_and_finds_the_patients(client, app, wconn):
    cid = make_customer(wconn, "Betreuer", "Bernd")
    add_visits(wconn, cid, ["2026-11-02"], patient="Anna Alt")
    add_visits(wconn, cid, ["2026-11-03"], patient="Ärmel Zweitpatient")
    add_visits(wconn, cid, ["2026-11-04"])                                    # the customer himself
    (iid,) = billing.issue_invoices(wconn, [cid], "2026-11-05", app.config["DATA_DIR"])
    other, _ = invoice_for(app, wconn, "Andere", "Olga")                      # an invoice without a patient name
    page = client.get("/rechnungen?status=alle").get_data(as_text=True)
    assert "<th>Patient</th>" in page
    row = page[page.index("Betreuer, Bernd"):]
    row = row[:row.index("</tr>")]
    assert "Anna Alt" in row and "Ärmel Zweitpatient" in row and "selbst" in row
    assert row.index("selbst") < row.index("Anna Alt") < row.index("Ärmel")    # the customer first, then alphabetical
    for q in ("anna", "ärmel", "aermel", "alt anna", "zweitpatient bernd"):   # ä = ae, any order, name + patient mixed
        found = client.get("/rechnungen?status=alle&q=" + q).get_data(as_text=True)
        assert "Betreuer, Bernd" in found and "Andere, Olga" not in found, q
    assert "Keine Rechnungen" in client.get("/rechnungen?status=alle&q=niemand").get_data(as_text=True)
    assert "Patient suchen" in page                                               # the placeholder says so


# ------------------------------------------------------------------ Live-Suche: markierte Bereiche in allen Listen
@pytest.mark.parametrize("url, regions", [
    ("/besuche", {"table", "more", "toggle"}), ("/zahlungen", {"table", "more"}),
    ("/rechnungen", {"tabs", "table", "more"}), ("/kunden", {"table", "toggle"}),
])
def test_every_list_searches_while_typing(client, url, regions):
    import re
    page = client.get(url).get_data(as_text=True)
    assert '<form method="get" class="' in page and "data-live>" in page and 'type="search" name="q"' in page
    assert "Suchen</button>" not in page                                          # no search button needed any more
    assert regions <= set(re.findall(r'data-live-region="(\w+)"', page))
    assert "live.js" in page and "more.js" in page
    assert client.get("/static/live.js").status_code == 200


def test_search_text_survives_the_toggle_links(client):
    page = client.get("/besuche?q=anna").get_data(as_text=True)
    assert 'href="/besuche?alle=1&amp;q=anna"' in page
    assert 'value="anna"' in page
    page = client.get("/kunden?q=roth&alle=1").get_data(as_text=True)
    assert 'href="/kunden?alle=0&amp;q=roth"' in page
