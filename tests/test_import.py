from datetime import datetime
from pathlib import Path

import openpyxl
import pytest

from rechnungen import billing, import_excel


def build_workbook(path, with_numbers=True):
    """A small workbook shaped like the old one (same sheets, headers, header row positions)."""
    wb = openpyxl.Workbook()
    k = wb.active
    k.title = "Kunden"
    k.append(["ID", "Anrede", "Nachname", "Vorname", "Strasse", "PLZ", "Stadt", "Tel", "Handy", "Email"])
    k.append(["Mustermann, Max", "Herr", "Mustermann", "Max", "Irgendwo 2", 12345, "Musterstadt", None, 16972393, "me@home.de"])
    k.append(["Beispiel, Berta", "Frau", "Beispiel", "Berta", "Weg 1", "01067", "Dresden", None, None, None])
    r = wb.create_sheet("Rechnungen")
    r.append([])
    r.append(["Datum", "Empfaenger", "Leistungsdatum", "Leistung", "Betrag", "Rechnung erzeugt", "Bezahlt", "Nummer"])
    d = datetime
    rows = [  # invoice 1: two positions, both paid (one with a date, one with X)
        (d(2026, 1, 20), "Mustermann, Max", d(2026, 1, 5), "Behandlung", 30, "X", d(2026, 2, 1), "26012001"),
        (d(2026, 1, 20), "Mustermann, Max", d(2026, 1, 12), "Behandlung", 30, "X", "X", "26012001"),
        # invoice 2: same day, other customer, open
        (d(2026, 1, 20), "Beispiel, Berta", d(2026, 1, 7), "Behandlung", 30, "X", None, "26012002"),
        # invoice 3: messy paid marks (only one of two rows marked; stray text)
        (d(2026, 3, 10), "Mustermann, Max", d(2026, 3, 1), "Behandlung", 30, "X", "X", "26031001"),
        (d(2026, 3, 10), "Mustermann, Max", d(2026, 3, 8), "Behandlung", 15, "X", "15Euro", "26031001"),
        # row never invoiced -> must become an unbilled visit
        (d(2026, 4, 2), "Beispiel, Berta", d(2026, 4, 1), "Behandlung", 30, "  ", None, "26040201"),
        # unknown recipient
        (d(2026, 5, 4), "Unbekannt, Uwe", d(2026, 5, 3), "Behandlung", 30, "X", "X", "26050401"),
    ]
    for row in rows:
        row = list(row)
        if not with_numbers:
            row[7] = None
        r.append(row)
    wb.create_sheet("Zahlungen")
    wb.save(path)


@pytest.mark.parametrize("with_numbers", [True, False])
def test_import(conn, data_dir, tmp_path, with_numbers):
    xl = tmp_path / "alt.xlsx"
    build_workbook(xl, with_numbers)
    rep = import_excel.import_workbook(conn, xl, data_dir)

    assert rep["customers"] == 3                                  # 2 from Kunden + 'Unbekannt, Uwe'
    assert (rep["invoices"], rep["lines"], rep["visits"]) == (4, 6, 1)
    numbers = [r["number"] for r in conn.execute("SELECT number FROM invoices ORDER BY invoice_date, number")]
    assert numbers == ["26012001", "26012002", "26031001", "26050401"]   # recomputed numbers equal the old ones

    ov = {d["number"]: d for d in billing.invoice_overview(conn, "2026-11-30")}
    assert ov["26012001"]["state"] == "bezahlt" and ov["26012001"]["paid_at"] == "2026-02-01"
    assert ov["26012002"]["state"] == "ueberfaellig" and ov["26012002"]["outstanding"] == 3000
    assert ov["26031001"]["state"] == "ueberfaellig" and ov["26031001"]["outstanding"] == 4500   # default: stays open
    assert ov["26050401"]["state"] == "bezahlt"

    review = "\n".join(rep["review"])
    assert "15Euro" in review and "nur 1 von 2 Zeilen" in review and "Unbekannt, Uwe" in review

    # data detail: customer fields, numeric postcode padded, phone numbers as text, unbilled visit
    c = conn.execute("SELECT * FROM customers WHERE last_name='Beispiel'").fetchone()
    assert c["zip"] == "01067" and c["email"] == ""
    assert conn.execute("SELECT mobile FROM customers WHERE last_name='Mustermann'").fetchone()[0] == "16972393"
    v = conn.execute("SELECT * FROM visits WHERE invoice_id IS NULL").fetchone()
    assert v["invoice_id"] is None and v["visit_date"] == "2026-04-01" and v["amount_cents"] == 3000
    assert [g["customer"]["last_name"] for g in billing.unbilled_groups(conn)] == ["Beispiel"]

    # imported invoices are history: marked as sent, flagged imported, no PDF
    assert conn.execute("SELECT COUNT(*) FROM invoices WHERE imported=1 AND sent_at IS NOT NULL").fetchone()[0] == 4

    with pytest.raises(billing.BillingError):                     # no accidental double import
        import_excel.import_workbook(conn, xl, data_dir)


def test_partial_policies(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_workbook(xl)
    import_excel.import_workbook(conn, xl, data_dir, partial="paid")
    ov = {d["number"]: d for d in billing.invoice_overview(conn, "2026-11-30")}
    assert ov["26031001"]["state"] == "bezahlt"


def test_partial_sum_policy(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_workbook(xl)
    import_excel.import_workbook(conn, xl, data_dir, partial="sum")
    ov = {d["number"]: d for d in billing.invoice_overview(conn, "2026-11-30")}
    assert ov["26031001"]["outstanding"] == 1500


def test_old_pdfs_are_linked(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_workbook(xl)
    old = tmp_path / "PDF"
    old.mkdir()
    (old / "26012001 - Mustermann, Max.pdf").write_bytes(b"%PDF-1.4 old")
    rep = import_excel.import_workbook(conn, xl, data_dir, old_pdf_dir=old)
    assert rep["pdfs"] == 1
    row = conn.execute("SELECT pdf_path, pdf_sha256 FROM invoices WHERE number='26012001'").fetchone()
    assert (data_dir / row["pdf_path"]).read_bytes() == b"%PDF-1.4 old" and row["pdf_sha256"]


SAMPLE = Path("/mnt/user-data/uploads/c699cda3-Kunden_Rechnungen_Zahlungen.xlsm")


@pytest.mark.skipif(not SAMPLE.exists(), reason="real sample workbook not available")
def test_real_sample_workbook_every_row_accounted_for(conn, data_dir):
    rep = import_excel.import_workbook(conn, SAMPLE, data_dir)
    assert rep["lines"] + rep["visits"] == 622                    # every data row became a line or a visit
    assert conn.execute("SELECT COUNT(*) FROM invoice_lines").fetchone()[0] == rep["lines"]
    # the patient comes from the invoice title, not from the customer list
    names = [r[0] for r in conn.execute("SELECT DISTINCT patient_name FROM visits")]
    assert names == ["Frau Anne Musterfrau"] and rep["patients"] == 1
    assert conn.execute("SELECT COUNT(*) FROM visits WHERE patient_name=?", (names[0],)).fetchone()[0] == 622
    assert conn.execute("SELECT COUNT(*) FROM invoice_lines WHERE visit_id IS NULL").fetchone()[0] == 0


# ------------------------------------------------------------------ patients from the invoice titles
def build_patient_workbook(path):
    wb = openpyxl.Workbook()
    k = wb.active
    k.title = "Kunden"
    k.append(["ID", "Anrede", "Nachname", "Vorname", "Strasse", "PLZ", "Stadt", "Tel", "Handy", "Email"])
    k.append(["Mustermann, Max", "Herr", "Mustermann", "Max", "Weg 2", "12345", "Musterstadt", None, None, "max@example.de"])
    k.append(["Brandt, Anna", "Frau", "Brandt", "Anna", "Weg 3", "12345", "Musterstadt", None, None, ""])
    k.append(["Beispiel, Berta", "Frau", "Beispiel", "Berta", "Weg 1", "01067", "Dresden", None, None, None])
    r = wb.create_sheet("Rechnungen")
    r.append([])
    r.append(["Datum", "Empfaenger", "Leistungsdatum", "Leistung", "Betrag", "Rechnung erzeugt", "Bezahlt", "Nummer"])
    d = datetime
    for row in [
        # a customer who is treated themself (title names the customer)
        (d(2026, 1, 20), "Mustermann, Max", d(2026, 1, 5), "Behandlung für Herr Max Mustermann", 30, "X", "X", "26012001"),
        # a guardian with two patients: one invoice each (same number only for same title, like the old formula)
        (d(2026, 2, 5), "Brandt, Anna", d(2026, 2, 1), "Behandlung für Frau Erna Brandt", 30, "X", "X", "26020501"),
        (d(2026, 2, 5), "Brandt, Anna", d(2026, 2, 3), "Behandlung für Frau Erna Brandt", 30, "X", "X", "26020501"),
        (d(2026, 2, 5), "Brandt, Anna", d(2026, 2, 2), "Behandlung für Herr Karl Brandt", 30, "X", None, "26020502"),
        # unusual name -> patient is created but listed for review
        (d(2026, 3, 5), "Brandt, Anna", d(2026, 3, 1), "Behandlung für Frau Dr. Ilse Roth", 30, "X", "X", "26030501"),
        # amount 0 on an old invoice: the line stays, no visit can be created (visits need an amount)
        (d(2026, 4, 5), "Brandt, Anna", d(2026, 4, 1), "Sonderleistung für Frau Erna Brandt", 0, "X", "X", "26040501"),
        # never invoiced -> unbilled visit of Erna (not of the guardian)
        (d(2026, 5, 4), "Brandt, Anna", d(2026, 5, 3), "Behandlung für Frau Erna Brandt", 30, None, None, "26050401"),
    ]:
        r.append(list(row))
    wb.create_sheet("Zahlungen")
    wb.save(path)


def test_patient_names_come_from_invoice_titles(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_patient_workbook(xl)
    rep = import_excel.import_workbook(conn, xl, data_dir)

    def pats(last):
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT v.patient_name FROM visits v JOIN customers c ON c.id=v.customer_id WHERE c.last_name=? "
            "ORDER BY v.id", (last,))]

    assert pats("Mustermann") == [""]                                           # same name as the customer -> empty = himself
    assert pats("Brandt") == ["Frau Erna Brandt", "Herr Karl Brandt", "Frau Dr. Ilse Roth"]   # guardian herself is NOT a patient
    assert rep["patients"] == 3

    # each old invoice line is a billed visit, linked to its line
    rows = conn.execute("""SELECT l.description, v.patient_name, v.invoice_id, v.service_id, v.description vdesc
                           FROM invoice_lines l JOIN visits v ON v.id = l.visit_id ORDER BY l.id""").fetchall()
    assert [(r["patient_name"], r["description"]) for r in rows] == [
        ("", "Behandlung für Herr Max Mustermann"), ("Frau Erna Brandt", "Behandlung für Frau Erna Brandt"),
        ("Frau Erna Brandt", "Behandlung für Frau Erna Brandt"), ("Herr Karl Brandt", "Behandlung für Herr Karl Brandt"),
        ("Frau Dr. Ilse Roth", "Behandlung für Frau Dr. Ilse Roth")]             # old invoice text is kept verbatim
    assert all(r["invoice_id"] and r["service_id"] and r["vdesc"] == "Behandlung" for r in rows)

    # amount 0: line is kept without a visit and reported
    zero = conn.execute("SELECT visit_id FROM invoice_lines WHERE description LIKE 'Sonderleistung%'").fetchone()
    assert zero["visit_id"] is None
    review = "\n".join(rep["review"])
    assert "Betrag 0" in review

    # the unbilled row belongs to Erna, and a new invoice does not repeat the name ('… für … für …')
    assert (rep["visits"], rep["lines"]) == (1, 6)
    (group,) = billing.unbilled_groups(conn)
    assert group["customer"]["last_name"] == "Brandt"
    (iid,) = billing.issue_invoices(conn, [group["customer"]["id"]], "2026-11-30", data_dir)
    texts = [l["description"] for l in conn.execute("SELECT description FROM invoice_lines WHERE invoice_id=?", (iid,))]
    assert texts == ["Behandlung für Frau Erna Brandt"]
    # the combobox offers the imported names
    assert {n["name"] for n in billing.patient_suggestions(conn)} == {"Frau Erna Brandt", "Herr Karl Brandt", "Frau Dr. Ilse Roth"}


def test_title_without_name_falls_back_to_the_customer(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_workbook(xl)                                            # its 'Leistung' is just "Behandlung"
    rep = import_excel.import_workbook(conn, xl, data_dir)
    assert conn.execute("SELECT COUNT(*) FROM visits WHERE patient_name<>''").fetchone()[0] == 0
    assert rep["patients"] == 0 and "keinen Patientennamen" in "\n".join(rep["review"])


@pytest.mark.parametrize("text, expected", [
    ("Behandlung für Frau Anne Musterfrau", ("Behandlung", "Frau", "Anne", "Musterfrau", [])),
    ("Sonderleistung für Herrn Karl-Heinz von der Heide", ("Sonderleistung", "Herr", "Karl-Heinz", "von der Heide", ["mehrere Namensteile"])),
    ("Behandlung für Frau Müller", ("Behandlung", "Frau", "", "Müller", [])),
    ("Behandlung für Anne Müller", ("Behandlung", "", "Anne", "Müller", ["ohne Anrede"])),
    ("Behandlung für Diabetiker für Frau Eva Roth", ("Behandlung für Diabetiker", "Frau", "Eva", "Roth", [])),
    ("Behandlung", ("Behandlung", "", "", "", [])),
    # the real data: 'Nachname, Vorname' (the comma separates last and first name)
    ("Behandlung für Frau Zeisig, Gerda", ("Behandlung", "Frau", "Gerda", "Zeisig", [])),
    ("Behandlung für Herrn Drossel, Adolf Josef", ("Behandlung", "Herr", "Adolf Josef", "Drossel", [])),
    ("Behandlung für  Frau Meise, Christa", ("Behandlung", "Frau", "Christa", "Meise", [])),
    ("Behandlung für Kleiber, Emmi", ("Behandlung", "", "Emmi", "Kleiber", ["ohne Anrede"])),
    ("Behandlung für Frau von der Heide, Karl", ("Behandlung", "Frau", "Karl", "von der Heide", [])),
    ("Behandlung für Frau Dr. Roth, Ilse", ("Behandlung", "Frau", "Ilse", "Dr. Roth", ["Titel"])),
])
def test_parse_leistung(text, expected):
    p = import_excel.parse_leistung(text)
    assert (p["service"], p["salutation"], p["first"], p["last"], p["flags"]) == expected


# ------------------------------------------------------------------ the real data uses 'Nachname, Vorname'
def build_comma_workbook(path):
    wb = openpyxl.Workbook()
    k = wb.active
    k.title = "Kunden"
    k.append(["ID", "Anrede", "Nachname", "Vorname", "Strasse", "PLZ", "Stadt", "Tel", "Handy", "Email"])
    for last, first, sal in [("Zeisig", "Wolfgang", "Herr"), ("Marc", "Hauptmann", "Herr"),       # Marc/Hauptmann: swapped in the list
                             ("Lerch", "Jürgen", "Herr"), ("Kranich", "Benjamin", "Herr"), ("Fink", "Rainer", "Herr")]:
        k.append([f"{last}, {first}", sal, last, first, "Weg 1", "12345", "Musterstadt", None, None, None])
    r = wb.create_sheet("Rechnungen")
    r.append([])
    r.append(["Datum", "Empfaenger", "Leistungsdatum", "Leistung", "Betrag", "Rechnung erzeugt", "Bezahlt", "Nummer"])
    d = datetime
    n = iter(range(1, 99))

    def row(who, text, paid="X"):
        r.append([d(2025, 3, 5), who, d(2025, 3, 1), text, 30, "X", paid, f"250305{next(n):02d}"])

    row("Zeisig, Wolfgang", "Behandlung für Frau Zeisig, Gerda")
    row("Zeisig, Wolfgang", "Behandlung für Herrn Zeisig, Günter")      # her husband: NOT a duplicate of Gerda
    row("Marc, Hauptmann", "Behandlung für Herr Hauptmann, Marc")             # = the customer, customer list has the names swapped
    row("Marc, Hauptmann", "Behandlung für Herr Hauptman, Marc")
    row("Lerch , Jürgen", "Behandlung für Frau Lerch, Gertrud")           # stray blank before the comma
    row("Kranich, Benjamin", "Behandlung für Frau Kranich, Christine")
    row("Kranich, Benjamin", "Behandlung für Frau Kranich, Christina")        # typo twin
    row("Fink, Rainer", "Behandlung für Frau Fink, Waltraud Helene")    # two first names are fine
    wb.create_sheet("Zahlungen")
    wb.save(path)


def test_comma_names_swapped_customer_blanks_and_typo_twins(conn, data_dir, tmp_path):
    xl = tmp_path / "alt.xlsx"
    build_comma_workbook(xl)
    rep = import_excel.import_workbook(conn, xl, data_dir)
    review = "\n".join(rep["review"])

    def pats(last):
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT v.patient_name FROM visits v JOIN customers c ON c.id=v.customer_id WHERE c.last_name=? "
            "ORDER BY v.id", (last,))]

    # 'Nachname, Vorname' is read the right way round (the bug was: first='Zeisig,' last='Gerda')
    assert pats("Zeisig") == ["Frau Gerda Zeisig", "Herr Günter Zeisig"]
    assert pats("Fink") == ["Frau Waltraud Helene Fink"]
    assert "Sonderzeichen" not in review and "mehrere Namensteile" not in review     # the comma is no longer 'special'

    # 'Lerch , Jürgen' finds the customer 'Lerch, Jürgen' instead of creating a second one
    assert conn.execute("SELECT COUNT(*) FROM customers WHERE last_name='Lerch'").fetchone()[0] == 1
    assert "stand nicht in der Kundenliste" not in review

    # customer 'Marc, Hauptmann' has the names swapped; the invoice text shows who is meant -> patient = customer, reported
    marc = pats("Marc")
    assert marc[0] == "" and len(marc) == 2
    assert "vertauscht" in review and "Marc, Hauptmann" in review

    # typo twins under one customer are listed; a married couple (Gerda/Günter) is not
    assert "'Frau Christine Kranich' und 'Frau Christina Kranich'" in review
    assert "Hauptman" in review and "Gerda Zeisig' und" not in review
    assert review.count("Tippfehler oder Dublette") == 2
