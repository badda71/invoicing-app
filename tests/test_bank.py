import pytest

from rechnungen import bank

SPARKASSE = (
    "Auftragskonto;Buchungstag;Valutadatum;Buchungstext;Verwendungszweck;Beguenstigter/Zahlungspflichtiger;"
    "Kontonummer/IBAN;BIC (SWIFT-Code);Betrag;Waehrung;Info\r\n"
    "DE00;30.11.26;30.11.26;GUTSCHR. UEBERWEISUNG;Rechnung Nr. 26113001 Behandlung;Max Mustermann;DE11;BIC;60,00;EUR;Umsatz gebucht\r\n"
    "DE00;29.11.26;29.11.26;GUTSCHR. UEBERWEISUNG;Danke;Berta Beispiel;DE22;BIC;15,00;EUR;Umsatz gebucht\r\n"
    "DE00;28.11.26;28.11.26;LASTSCHRIFT;Miete;Vermieter GmbH;DE33;BIC;-650,00;EUR;Umsatz gebucht\r\n"
).encode("cp1252")

ING = (
    "Umsatzanzeige;Datei erstellt am: 30.11.2026\n\nIBAN;DE00\nKontoname;Giro\n\n"
    "Buchung;Valuta;Auftraggeber/Empfänger;Buchungstext;Verwendungszweck;Saldo;Währung;Betrag;Währung\n"
    "30.11.2026;30.11.2026;Erna Brandt;Gutschrift;2611 3002 Behandlung Okt;1.234,56;EUR;1.050,00;EUR\n"
).encode("utf-8")

SOLL_HABEN = (
    "Buchungstag,Name,Verwendungszweck,Soll,Haben\n"
    "2026-11-30,Max Mustermann,26113001,,60.00\n"
    "2026-11-29,Strom AG,Abschlag,45.10,\n"
    "Kontostand,,,,\n"
).encode("utf-8")


def inv(i, number, outstanding, last, cust=None):
    return {"id": i, "number": number, "outstanding": outstanding, "recipient_last": last, "customer_id": cust or i}


def test_parse_sparkasse_cp1252_semicolon():
    rows = bank.parse_bank_csv(SPARKASSE)
    assert [(r["date"], r["amount_cents"]) for r in rows] == [("2026-11-30", 6000), ("2026-11-29", 1500), ("2026-11-28", -65000)]
    assert rows[0]["payer"] == "Max Mustermann" and "26113001" in rows[0]["reference"]


def test_parse_ing_with_preamble_and_thousands():
    (r,) = bank.parse_bank_csv(ING)
    assert r["amount_cents"] == 105000 and r["date"] == "2026-11-30" and r["payer"] == "Erna Brandt"


def test_parse_soll_haben_and_footer_ignored():
    rows = bank.parse_bank_csv(SOLL_HABEN)
    assert [r["amount_cents"] for r in rows] == [6000, -4510]


def test_unknown_format_gives_clear_error():
    with pytest.raises(bank.BankCsvError):
        bank.parse_bank_csv(b"a;b;c\n1;2;3\n")


def test_identical_rows_get_distinct_hashes_but_are_stable():
    csv = ("Buchungstag;Betrag;Verwendungszweck;Name\n"
           "01.11.2026;30,00;Behandlung;Max\n01.11.2026;30,00;Behandlung;Max\n").encode()
    a, b = bank.parse_bank_csv(csv), bank.parse_bank_csv(csv)
    assert a[0]["hash"] != a[1]["hash"]
    assert [r["hash"] for r in a] == [r["hash"] for r in b]


def test_matching_by_invoice_number():
    rows = bank.parse_bank_csv(SPARKASSE)
    res = bank.suggest_matches(rows, [inv(1, "26113001", 6000, "Mustermann"), inv(2, "26113002", 1500, "Beispiel")], set())
    assert (res[0]["invoice_id"], res[0]["confidence"]) == (1, "sicher")
    assert (res[1]["invoice_id"], res[1]["confidence"]) == (2, "wahrscheinlich")      # amount + name, no number
    assert res[2]["kind"] == "debit"


def test_number_with_spaces_and_wrong_amount():
    (row,) = bank.parse_bank_csv(ING)
    res = bank.suggest_matches([row], [inv(7, "26113002", 98000, "Brandt")], set())
    assert res[0]["invoice_id"] == 7 and res[0]["confidence"] == "pruefen" and "weicht ab" in res[0]["note"]


def test_amount_only_is_just_a_hint_and_ambiguity_gives_nothing():
    row = {"date": "2026-11-30", "amount_cents": 3000, "payer": "Unbekannt", "reference": "Danke", "hash": "h"}
    one = bank.suggest_matches([row], [inv(1, "26113001", 3000, "Mustermann")], set())
    assert (one[0]["invoice_id"], one[0]["confidence"]) == (1, "pruefen")
    two = bank.suggest_matches([row], [inv(1, "26113001", 3000, "A"), inv(2, "26113002", 3000, "B")], set())
    assert two[0]["invoice_id"] is None


def test_paid_invoice_number_is_not_matched_and_known_rows_are_duplicates():
    rows = bank.parse_bank_csv(SPARKASSE)
    res = bank.suggest_matches(rows, [], {rows[0]["hash"]})
    assert res[0]["kind"] == "duplicate"
    res = bank.suggest_matches(rows[:1], [], set())
    assert res[0]["invoice_id"] is None and "keiner offenen Rechnung" in res[0]["note"]


def test_name_match_uses_patient_last_names():
    row = {"date": "2026-11-30", "amount_cents": 3000, "payer": "Karl Meier", "reference": "", "hash": "h"}
    open_inv = [inv(1, "26113001", 3000, "Brandt", cust=10), inv(2, "26113002", 3000, "Schulz", cust=11)]
    res = bank.suggest_matches([row], open_inv, set(), {10: ["Brandt", "Meier"], 11: ["Schulz"]})
    assert (res[0]["invoice_id"], res[0]["confidence"]) == (1, "wahrscheinlich")
