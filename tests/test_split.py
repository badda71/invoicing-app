"""One transfer that settles several invoices (Sammelzahlung): split into one payment per invoice, tied by group_id."""
import pytest

from conftest import add_visits, make_customer
from rechnungen import billing
from rechnungen.billing import BillingError
from rechnungen.db import connect, init_db

TODAY = "2026-11-30"


def invoices(conn, data_dir, n=3, cents=3000, sent=True):
    """n invoices of 'cents' for one customer, issued on different days; returns [invoice ids] (oldest first)."""
    cid = make_customer(conn, "Sammler", "Sabine")
    ids = []
    for k in range(n):
        add_visits(conn, cid, [f"2026-10-0{k + 1}"], cents=cents)
        (iid,) = billing.issue_invoices(conn, [cid], f"2026-10-1{k}", data_dir)
        if sent:
            billing.mark_sent(conn, iid, "email")
        ids.append(iid)
    return ids


def state(conn, iid):
    return billing.get_overview_row(conn, iid, TODAY)["state"]


def rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM payments ORDER BY id")]


def test_split_payment_settles_all_invoices_in_one_step(conn, data_dir):
    a, b, c = invoices(conn, data_dir)
    ids = billing.add_split_payment(conn, [(a, 3000), (b, 3000), (c, 3000)], 9000, "2026-11-12", "bank", "Sabine Sammler",
                                    "RE 1 RE 2 RE 3", bank_hash="abc")
    assert [state(conn, i) for i in (a, b, c)] == ["bezahlt"] * 3
    pays = rows(conn)
    assert [p["id"] for p in pays] == ids and {p["group_id"] for p in pays} == {ids[0]}
    assert [p["bank_hash"] for p in pays] == ["abc", "abc#2", "abc#3"]              # the bank row is only imported once
    assert sum(p["amount_cents"] for p in pays) == 9000 and {p["pay_date"] for p in pays} == {"2026-11-12"}
    assert [x[2:] for x in billing.group_parts(conn, ids[0])] == [(billing.get_invoice(conn, a)["number"], 3000),
                                                                 (billing.get_invoice(conn, b)["number"], 3000),
                                                                 (billing.get_invoice(conn, c)["number"], 3000)]


def test_less_paid_by_agreement_leaves_the_rest_open_or_writes_it_off(conn, data_dir):
    a, b, c = invoices(conn, data_dir)
    billing.add_split_payment(conn, [(a, 3000), (b, 2000), (c, 2500)], 7500, "2026-11-12", write_off_rest=[c])
    assert state(conn, a) == "bezahlt"
    assert state(conn, b) == "ueberfaellig"                                         # 10 € still open
    assert billing.get_overview_row(conn, b, TODAY)["outstanding"] == 1000
    assert state(conn, c) == "abgeschrieben"                                        # the 5 € rest was waived
    assert billing.get_overview_row(conn, c, TODAY)["outstanding"] == 500


def test_a_tip_makes_the_invoice_paid_and_changes_nothing_else(conn, data_dir):
    a, b = invoices(conn, data_dir, n=2)
    billing.add_split_payment(conn, [(a, 3000), (b, 3500)], 6500, "2026-11-12")      # 5 € tip on the second
    assert state(conn, a) == state(conn, b) == "bezahlt"
    assert billing.get_overview_row(conn, b, TODAY)["outstanding"] == 0


@pytest.mark.parametrize("parts, total, message", [
    ([("A", 3000), ("B", 3000)], 7000, "noch 10,00 € zu verteilen"),
    ([("A", 3000), ("B", 3000)], 5000, "10,00 € zu viel"),
    ([("A", 3000), ("A", 3000)], 6000, "mehrfach"),
    ([("A", 3000), ("B", 0)], 3000, "größer als 0"),
    ([], 0, "mindestens eine"),
])
def test_wrong_distributions_are_refused_and_book_nothing(conn, data_dir, parts, total, message):
    a, b = invoices(conn, data_dir, n=2)
    ids = {"A": a, "B": b}
    with pytest.raises(BillingError, match=message):
        billing.add_split_payment(conn, [(ids[k], c) for k, c in parts], total, "2026-11-12")
    assert rows(conn) == []


def test_a_cancelled_invoice_stops_the_whole_booking(conn, data_dir):
    a, b = invoices(conn, data_dir, n=2)
    billing.cancel_invoice(conn, b, "Test")
    with pytest.raises(BillingError, match="storniert"):
        billing.add_split_payment(conn, [(a, 3000), (b, 3000)], 6000, "2026-11-12")
    assert rows(conn) == [] and state(conn, a) == "ueberfaellig"


def test_a_single_part_is_just_an_ordinary_payment(conn, data_dir):
    (a,) = invoices(conn, data_dir, n=1)
    billing.add_split_payment(conn, [(a, 3000)], 3000, "2026-11-12", bank_hash="h1")
    (p,) = rows(conn)
    assert p["group_id"] is None and p["bank_hash"] == "h1" and state(conn, a) == "bezahlt"


def test_deleting_one_part_removes_the_whole_transfer(conn, data_dir):
    a, b, c = invoices(conn, data_dir)
    ids = billing.add_split_payment(conn, [(a, 3000), (b, 3000), (c, 3000)], 9000, "2026-11-12")
    billing.delete_payment(conn, ids[1])
    assert rows(conn) == []
    assert [state(conn, i) for i in (a, b, c)] == ["ueberfaellig"] * 3
    billing.delete_payment(conn, 999)                                               # unknown: nothing happens


def test_changing_a_part_changes_date_and_note_for_all_but_the_amount_only_for_itself(conn, data_dir):
    a, b = invoices(conn, data_dir, n=2)
    ids = billing.add_split_payment(conn, [(a, 3000), (b, 3000)], 6000, "2026-11-12")
    billing.update_payment(conn, ids[1], "13.11.2026", 2500, "nach Absprache")
    first, second = rows(conn)
    assert (first["pay_date"], first["note"], first["amount_cents"]) == ("2026-11-13", "nach Absprache", 3000)
    assert (second["pay_date"], second["note"], second["amount_cents"]) == ("2026-11-13", "nach Absprache", 2500)
    assert state(conn, a) == "bezahlt" and state(conn, b) == "ueberfaellig"


def test_a_database_from_before_split_payments_gets_the_new_column(tmp_path):
    c = connect(tmp_path / "alt.db")
    c.executescript("""CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, invoice_id INTEGER, pay_date TEXT NOT NULL,
                       amount_cents INTEGER NOT NULL, source TEXT NOT NULL, payer TEXT NOT NULL DEFAULT '',
                       reference TEXT NOT NULL DEFAULT '', bank_hash TEXT UNIQUE, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
                       INSERT INTO payments(invoice_id, pay_date, amount_cents, source, created_at) VALUES (NULL, '2026-01-01', 100, 'manual', 'x');""")
    init_db(c, tmp_path)
    assert "group_id" in {r["name"] for r in c.execute("PRAGMA table_info(payments)")}
    assert c.execute("SELECT group_id FROM payments").fetchone()["group_id"] is None
    init_db(c, tmp_path)                                                             # and a second start is harmless


# ------------------------------------------------------------------ web: manual distribution
import io
import re

from rechnungen import bank
from rechnungen.db import connect as _connect

from conftest import post


@pytest.fixture
def wconn(app):
    c = _connect(app.config["DATA_DIR"] / "rechnungen.db")
    yield c
    c.close()


def web_invoices(app, wconn, n=3, cents=3000):
    return invoices(wconn, app.config["DATA_DIR"], n=n, cents=cents)


def numbers(wconn, ids):
    return [billing.get_invoice(wconn, i)["number"] for i in ids]


def test_distribution_page_lists_open_invoices_and_is_linked(client, app, wconn):
    a, b, c = web_invoices(app, wconn)
    page = client.get("/zahlungen/sammel").get_data(as_text=True)
    assert "split.js" in page and 'name="total"' in page
    for i in (a, b, c):
        assert f'name="use_{i}"' in page and f'name="amt_{i}"' in page
    assert page.index(f'name="use_{a}"') < page.index(f'name="use_{c}"')            # oldest first
    assert "Sammelzahlung verteilen" in client.get("/zahlungen").get_data(as_text=True)
    assert "/zahlungen/sammel" in client.get("/zahlungen/neu").get_data(as_text=True)
    assert f'name="use_{b}" checked' in client.get(f"/zahlungen/sammel?rechnungen={b}").get_data(as_text=True)


def test_booking_a_distribution_by_hand(client, app, wconn):
    a, b, c = web_invoices(app, wconn)
    r = post(client, "/zahlungen/sammel", {"date": "2026-11-12", "total": "90,00", "note": "bar",
                                           f"use_{a}": "on", f"amt_{a}": "30,00", f"use_{b}": "on", f"amt_{b}": "30,00",
                                           f"use_{c}": "on", f"amt_{c}": "30,00"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/zahlungen")
    assert [billing.get_overview_row(wconn, i, "2026-11-30")["state"] for i in (a, b, c)] == ["bezahlt"] * 3
    page = client.get("/zahlungen").get_data(as_text=True)
    assert page.count("Sammelzahlung 90,00 € · 3 Rechnungen") == 3
    assert "ganze Sammelzahlung (3 Rechnungen, 90,00 €)" in page                      # the delete question says what goes
    assert "Sammelzahlung 90,00 €" in client.get(f"/rechnungen/{b}").get_data(as_text=True)
    edit = client.get(f"/zahlungen/{wconn.execute('SELECT id FROM payments ORDER BY id LIMIT 1').fetchone()['id']}").get_data(as_text=True)
    assert "Teil einer <b>Sammelzahlung</b> über 90,00 €" in edit and all(n in edit for n in numbers(wconn, (a, b, c)))
    post(client, f"/zahlungen/{wconn.execute('SELECT id FROM payments ORDER BY id DESC LIMIT 1').fetchone()['id']}/loeschen")
    assert wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 0


def test_a_wrong_sum_is_refused_and_keeps_what_was_typed(client, app, wconn):
    a, b, _ = web_invoices(app, wconn)
    r = post(client, "/zahlungen/sammel", {"date": "2026-11-12", "total": "70,00", f"use_{a}": "on", f"amt_{a}": "30,00",
                                           f"use_{b}": "on", f"amt_{b}": "30,00", "note": "wichtig"})
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "noch 10,00 € zu verteilen" in page
    assert f'name="use_{a}" checked' in page and 'value="wichtig"' in page and 'value="70,00"' in page
    assert wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 0


def test_less_paid_and_rest_written_off_through_the_page(client, app, wconn):
    a, b = web_invoices(app, wconn, n=2)
    post(client, "/zahlungen/sammel", {"total": "55,00", "date": "2026-11-12", f"use_{a}": "on", f"amt_{a}": "30,00",
                                       f"use_{b}": "on", f"amt_{b}": "25,00", f"rest_{b}": "on"})
    assert billing.get_overview_row(wconn, a, "2026-11-30")["state"] == "bezahlt"
    assert billing.get_overview_row(wconn, b, "2026-11-30")["state"] == "abgeschrieben"


# ------------------------------------------------------------------ bank import
def bank_csv(*rows):
    return ("Buchungstag;Betrag;Verwendungszweck;Name\n" + "".join(f"{d};{a};{ref};{who}\n" for d, a, ref, who in rows)).encode()


def upload(client, data):
    r = client.post("/zahlungen/import", data={"csrf": "testtoken", "csv": (io.BytesIO(data), "k.csv")}, content_type="multipart/form-data")
    body = r.get_data(as_text=True)
    return body, re.search(r'name="token" value="([0-9a-f]{16})"', body).group(1)


def test_bank_row_with_several_invoice_numbers_is_distributed_on_a_second_page(client, app, wconn):
    a, b, c = web_invoices(app, wconn)
    na, nb, nc = numbers(wconn, (a, b, c))
    body, token = upload(client, bank_csv(("02.12.2026", "90,00", f"Rechnungen {na}, {nb} und {nc}", "Sabine Sammler")))
    assert "3 Rechnungsnummern im Verwendungszweck" in body and "Summe passt" in body
    assert re.search(r'<option value="split"\s+selected', body)
    r = post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": "split"})
    assert r.status_code == 302 and f"/zahlungen/sammel?token={token}&zeile=0" in r.headers["Location"]
    assert wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 0            # nothing booked before the confirmation
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert all(f'name="use_{i}" checked' in page for i in (a, b, c)) and "readonly" in page and "Sabine Sammler" in page
    r = post(client, "/zahlungen/sammel", {"token": token, "zeile": "0", "date": "2026-12-02", f"use_{a}": "on", f"amt_{a}": "30,00",
                                           f"use_{b}": "on", f"amt_{b}": "30,00", f"use_{c}": "on", f"amt_{c}": "30,00",
                                           "total": "1,00"})                                       # the total of a bank row cannot be changed
    assert r.status_code == 302 and r.headers["Location"].endswith("/zahlungen")
    pays = [dict(x) for x in wconn.execute("SELECT * FROM payments ORDER BY id")]
    assert [p["source"] for p in pays] == ["bank"] * 3 and sum(p["amount_cents"] for p in pays) == 9000
    assert pays[0]["payer"] == "Sabine Sammler" and "Rechnungen" in pays[0]["reference"]
    assert not (app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv").exists()
    again, _ = upload(client, bank_csv(("02.12.2026", "90,00", f"Rechnungen {na}, {nb} und {nc}", "Sabine Sammler")))
    assert "schon früher importiert" in again                                              # the same bank row is not offered twice


def test_several_collective_rows_are_distributed_one_after_the_other(client, app, wconn):
    a, b, c, d = web_invoices(app, wconn, n=4)
    na, nb, nc, nd = numbers(wconn, (a, b, c, d))
    _, token = upload(client, bank_csv(("02.12.2026", "60,00", f"{na} {nb}", "Sabine Sammler"), ("03.12.2026", "60,00", f"{nc} {nd}", "Sabine Sammler")))
    r = post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": "split", "sel_1": "split"})
    assert r.headers["Location"].endswith(f"/zahlungen/sammel?token={token}&zeile=0&weitere=1")
    first = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "noch 1 weitere" in first
    r = post(client, "/zahlungen/sammel", {"token": token, "zeile": "0", "weitere": "1", f"use_{a}": "on", f"amt_{a}": "30,00", f"use_{b}": "on", f"amt_{b}": "30,00"})
    assert r.headers["Location"].endswith(f"/zahlungen/sammel?token={token}&zeile=1")
    assert (app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv").exists()                   # still needed for the second one
    r = post(client, "/zahlungen/sammel", {"token": token, "zeile": "1", f"use_{c}": "on", f"amt_{c}": "35,00", f"use_{d}": "on", f"amt_{d}": "25,00"})
    assert r.headers["Location"].endswith("/zahlungen") and wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 4
    assert not (app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv").exists()


def test_expired_or_invalid_import_data_for_the_distribution_page(client):
    assert client.get("/zahlungen/sammel?token=../../etc&zeile=0").status_code == 400
    r = client.get("/zahlungen/sammel?token=0123456789abcdef&zeile=0")
    assert r.status_code == 302 and r.headers["Location"].endswith("/zahlungen/import")


# ------------------------------------------------------------------ matching rules
def open_inv(i, number, cents, customer=1, last="Sammler"):
    return {"id": i, "number": number, "outstanding": cents, "customer_id": customer, "recipient_last": last}


def row(cents, ref, payer="X", h="h"):
    return {"date": "2026-12-02", "amount_cents": cents, "reference": ref, "payer": payer, "hash": h}


INV = [open_inv(1, "26100001", 3000), open_inv(2, "26100002", 3000), open_inv(3, "26100003", 3000), open_inv(4, "26100004", 5000, 2, "Anders")]


def test_two_numbers_that_add_up_are_a_sure_split():
    (it,) = bank.suggest_matches([row(6000, "Rechnung 26100001 und 26100002")], INV, set())
    assert it["split_ids"] == [1, 2] and it["confidence"] == "sicher" and it["invoice_id"] is None


def test_two_numbers_with_a_different_sum_need_a_look():
    (it,) = bank.suggest_matches([row(6500, "26100001 26100002")], INV, set())          # 5 € tip
    assert it["split_ids"] == [1, 2] and it["confidence"] == "pruefen" and "Trinkgeld" in it["note"]
    (it,) = bank.suggest_matches([row(5500, "26100001 26100002")], INV, set())          # agreed reduction
    assert it["split_ids"] == [1, 2] and it["confidence"] == "pruefen"


def test_the_sum_of_all_open_invoices_of_a_named_customer_is_a_probable_split():
    (it,) = bank.suggest_matches([row(9000, "Danke", payer="Sabine Sammler")], INV, set(), {1: ["Sammler"], 2: ["Anders"]})
    assert it["split_ids"] == [1, 2, 3] and it["confidence"] == "wahrscheinlich" and "Summe der 3 offenen" in it["note"]
    (it,) = bank.suggest_matches([row(9000, "Danke", payer="Fremder")], INV, set(), {1: ["Sammler"], 2: ["Anders"]})
    assert it["split_ids"] is None and it["confidence"] is None                          # the name does not fit: no guess


def test_one_number_and_plain_matches_behave_as_before():
    (it,) = bank.suggest_matches([row(3000, "RE 26100001")], INV, set())
    assert it["invoice_id"] == 1 and it["split_ids"] is None and it["confidence"] == "sicher"
    (it,) = bank.suggest_matches([row(5000, "ohne Nummer", payer="Herr Anders")], INV, set(), {2: ["Anders"]})
    assert it["invoice_id"] == 4 and it["split_ids"] is None
