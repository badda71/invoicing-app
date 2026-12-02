"""Bank retrieval through the FinTS service: client, error texts, history, hand-over to the bank import review, and the pages.
A stand-in service (fake_fints.py) answers on 127.0.0.1; nothing here reaches a bank or the internet."""
import io
import re
from datetime import date

import pytest

from conftest import TODAY, add_visits, make_customer, post
from fake_fints import IBAN, FakeService
from rechnungen import bank, billing, fints
from rechnungen.db import connect

B = "/zahlungen/import/fints"
PIN = "pin-9Zq7Xw"


# ------------------------------------------------------------------ helpers
@pytest.fixture
def svc():
    s = FakeService()
    yield s
    s.stop()


@pytest.fixture
def wconn(app):
    c = connect(app.config["DATA_DIR"] / "rechnungen.db")
    yield c
    c.close()


def booking(day, amount, name="", purpose="", **kw):
    return {"booking_date": day, "value_date": day, "amount": amount, "storno": False, "name": name, "iban": "DE00",
            "bic": "", "purpose": purpose, "booking_text": "Gutschrift", **kw}


def invoice(app, wconn, last="Sammler", cents=3000, day="2026-10-05"):
    cid = make_customer(wconn, last, "Sabine")
    add_visits(wconn, cid, [day], cents=cents)
    (iid,) = billing.issue_invoices(wconn, [cid], "2026-10-12", app.config["DATA_DIR"])
    billing.mark_sent(wconn, iid, "email")
    return iid, billing.get_invoice(wconn, iid)["number"]


def connect_service(client, svc):
    r = post(client, B + "/dienst", {"url": svc.url, "key": svc.key})
    assert r.status_code == 302


def add_connection(client, svc):
    connect_service(client, svc)
    r = post(client, B + "/verbindung/0", {"name": "Girokonto Praxis", "bank_code": "12030000", "user_id": "nutzer1",
                                           "url": "https://fints.example.org/hbci"})
    assert r.status_code == 302 and r.headers["Location"].endswith(B)


def run_page(client, r):
    assert r.status_code == 302 and "/lauf/" in r.headers["Location"], r.get_data(as_text=True)
    return r.headers["Location"], client.get(r.headers["Location"]).get_data(as_text=True)


def ready_connection(client, svc, wconn):
    """A connection whose test has passed (TAN method known) and whose account is chosen for import."""
    add_connection(client, svc)
    run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    post(client, B + "/verbindung/1/konten", {"on": IBAN, f"label_{IBAN}": "Praxiskonto"})
    assert wconn.execute("SELECT tan_mode FROM fints_conn").fetchone()["tan_mode"] == 900


def fetch(client, **form):
    return post(client, B + "/verbindung/1/abruf", {"pin": PIN, **form})


def review_token(r):
    assert r.status_code == 302 and "/zahlungen/import/pruefen/" in r.headers["Location"], r.headers.get("Location")
    return r.headers["Location"].rsplit("/", 1)[1]


def flashes(client):
    with client.session_transaction() as s:
        return [m for _, m in s.get("_flashes", [])]


# ------------------------------------------------------------------ pure functions
def test_service_address_must_be_https_except_for_this_computer():
    assert fints.ready(None) != ""
    assert fints.ready({"url": "https://fints.example.org", "key": "k"}) == ""
    assert fints.ready({"url": "http://127.0.0.1:8099", "key": "k"}) == ""
    assert fints.ready({"url": "http://localhost", "key": "k"}) == ""
    assert fints.ready({"url": "http://[::1]:80", "key": "k"}) == ""
    for bad in ("http://example.org", "http://127.0.0.1.evil.org", "ftp://example.org", "fints.example.org"):
        assert "https://" in fints.ready({"url": bad, "key": "k"}), bad


def test_bank_code_from_code_or_iban():
    assert fints.blz_of("12030000") == "12030000"
    assert fints.blz_of("de02 1203 0000 0000 2020 51") == "12030000"
    assert fints.blz_of("1203") == "" and fints.blz_of("Testbank") == ""


def test_bookings_become_a_csv_the_normal_import_reads():
    data = fints.bookings_csv([
        booking("2026-11-12", 30.0, "Sabine Sammler", "Rechnung 26100001\nDanke"),
        booking("2026-11-13", -12.5, "Strom AG", "Abschlag"),
        booking("2026-11-14", 1234.56, "Müller; Söhne", 'Zweck "A" ß'),
        booking("2026-11-15", 0.1 + 0.2, "Rundung", "x"),                    # 0.30000000000000004
        booking("", 5.0, "ohne Datum", "x"),
        {"booking_date": "2026-11-16", "amount": "kaputt"},
        booking("2026-11-17", 7.0, "Nur Beschreibung", description1="Teil 1", description2="Teil 2"),
    ])
    rows = bank.parse_bank_csv(data)
    assert [(r["date"], r["amount_cents"]) for r in rows] == [("2026-11-12", 3000), ("2026-11-13", -1250), ("2026-11-14", 123456),
                                                              ("2026-11-15", 30), ("2026-11-17", 700)]
    assert rows[0]["payer"] == "Sabine Sammler" and rows[0]["reference"] == "Rechnung 26100001 Danke"
    assert rows[2]["payer"] == "Müller; Söhne" and rows[2]["reference"] == 'Zweck "A" ß'
    assert rows[4]["reference"] == "Teil 1 Teil 2"
    assert [r["hash"] for r in rows] == [r["hash"] for r in bank.parse_bank_csv(data)]       # the same bookings are recognised again


def test_two_identical_bookings_on_one_day_stay_two_rows():
    same = booking("2026-11-12", 30.0, "Sabine Sammler", "Behandlung")
    rows = bank.parse_bank_csv(fints.bookings_csv([same, dict(same)]))
    assert len(rows) == 2 and rows[0]["hash"] != rows[1]["hash"]


def test_error_texts_name_the_problem_and_the_way_out():
    head, msg, hint = fints.error_text({"code": "bad_login", "hint_code": "bad_login"})
    assert "PIN" in head and "Fehlversuch" in hint
    head, msg, hint = fints.error_text({"code": "not_activated", "hint_code": "not_activated"}, "https://fints.commerzbank.de/fints")
    assert "freigeschaltet" in hint and "Commerzbank" in hint
    assert "Commerzbank" not in fints.error_text({"code": "not_activated", "hint_code": "not_activated"}, "https://x.example")[2]
    assert fints.error_text({"code": "bad_response", "detail": "HTTP status 503"})[1] == "HTTP-Status 503"
    assert "TAN-Verfahren" in fints.error_text({"code": "unsupported", "class": "FsUnsupported", "detail": "no any TAN method"})[1]
    head, msg, hint = fints.api_error({"status": 401, "json": {"error": {"code": "unauthorized"}}})
    assert "API-Schlüssel" in head
    head, msg, hint = fints.api_error({"status": 429, "json": {"error": {"code": "rate_limited", "retry_after": 125}}})
    assert "3 Minuten" in hint
    head, msg, hint = fints.api_error({"status": 0, "json": None, "error": "Verbindung abgelehnt"})
    assert "nicht erreichbar" in head and msg == "Verbindung abgelehnt"
    assert "gesperrt" in fints.api_error({"status": 423, "json": {"error": {"code": "blocked", "reason": "pin", "retry_after": 600}}})[0]


def test_tan_picture_is_only_shown_when_it_is_a_picture():
    png = "data:image/png;base64,iVBORw0KGgo="
    assert fints.challenge({"image": png})["img"] == png
    assert fints.challenge({"image": "javascript:alert(1)"})["img"] == ""
    assert fints.challenge({"image": 'data:image/png;base64,AAA" onerror="x'})["img"] == ""
    assert fints.challenge({"svg": "<script>alert(1)</script>"})["svg"] == ""
    assert fints.challenge({"svg": "<svg xmlns='http://www.w3.org/2000/svg'></svg>"})["svg"].startswith("data:image/svg+xml;base64,")


def test_request_for_a_test_and_for_a_fetch():
    t = date(2026, 11, 30)
    b = fints.request_body("test", "PIN", [], {}, "", t)
    assert b["accounts"] == "all" and b["from"] == "2026-10-31" and b["to"] == "2026-11-30" and b["pin"] == "PIN"
    assert fints.request_body("fetch", "PIN", [], {}, "", t)["operation"] == "accounts"          # first fetch: accounts only
    b = fints.request_body("fetch", "PIN", ["A", "B"], {"A": {"from": "2026-11-20"}, "B": {"from": ""}}, "", t)
    assert b["accounts"] == [{"key": "A", "from": "2026-11-20"}, {"key": "B", "from": "2026-10-31"}]
    assert fints.request_body("fetch", "PIN", ["A"], {"A": {"from": "2026-11-20"}}, "2026-09-01", t)["accounts"][0]["from"] == "2026-09-01"


# ------------------------------------------------------------------ history of the fetches
def test_next_fetch_starts_a_week_before_the_last_booked_one():
    t = date(2026, 11, 30)
    assert fints.since({}, t) == {"last": "", "from": ""}
    a = {"hist": [{"d": "2026-11-10", "f": "2026-10-11", "tok": "t1", "done": True},
                  {"d": "2026-11-20", "f": "2026-11-03", "tok": "t2", "done": False}]}      # never booked: does not count
    assert fints.since(a, t) == {"last": "2026-11-10", "from": "2026-11-03"}
    a["hist"][1]["done"] = True
    assert fints.since(a, t) == {"last": "2026-11-20", "from": "2026-11-13"}


def test_a_row_left_open_comes_back_but_not_forever():
    t = date(2026, 11, 30)
    a = {"hist": [{"d": "2026-11-28", "f": "2026-10-31", "tok": "t", "done": True, "open": "2026-11-05"}]}
    assert fints.since(a, t)["from"] == "2026-11-05"
    a["hist"][0]["open"] = "2026-06-01"                                                     # older than 90 days: let it go
    assert fints.since(a, t)["from"] == "2026-11-21"


def test_mark_done_finds_the_fetch_by_its_token(wconn):
    acc = [{"key": "K", "hist": [{"d": "2026-11-20", "f": "2026-11-01", "tok": "abc", "done": False}]}]
    wconn.execute("INSERT INTO fints_conn(name, bank_code, url, user_id, accounts) VALUES ('B','12030000','https://x','u', ?)",
                  (__import__("json").dumps(acc),))
    wconn.commit()
    assert fints.mark_done(wconn, "nope") is False
    assert fints.mark_done(wconn, "abc", "2026-11-18") is True
    e = fints.history(fints.stored(fints.all_conns(wconn)[0])[0])[0]
    assert e["done"] and e["open"] == "2026-11-18"


# ------------------------------------------------------------------ payments that look booked already
def _item(day, cents, payer, ref, conf=None, **kw):
    return {"row": {"date": day, "amount_cents": cents, "payer": payer, "reference": ref}, "kind": "credit", "invoice_id": None,
            "split_ids": None, "confidence": conf, "note": "", **kw}


def test_possible_duplicates_are_flagged_but_new_payments_are_not():
    paid = [{"pay_date": "2026-11-11", "amount_cents": 3000, "text": "Sabine Sammler Rechnung 26100001 Behandlung", "number": "26100001"},
            {"pay_date": "2026-11-12", "amount_cents": 4500, "text": "Hans Meier", "number": ""}]
    same = _item("2026-11-12", 3000, "SAMMLER SABINE", "Rechnung 26100001", conf="wahrscheinlich")
    other_invoice = _item("2026-11-12", 3000, "Sabine Sammler", "Rechnung 26100002")
    other_day = _item("2026-11-20", 3000, "Sabine Sammler", "Rechnung 26100001")
    words = _item("2026-11-13", 4500, "Meier Hans", "")
    sure = _item("2026-11-12", 3000, "Sabine Sammler", "Rechnung 26100001", conf="sicher")
    fints.flag_possible_duplicates([same, other_invoice, other_day, words, sure], paid)
    assert same["possible_duplicate"] and "Möglicherweise schon gebucht" in same["note"] and same["confidence"] == "pruefen"
    assert "(Rechnung 26100001)" in same["note"] and "11.11.2026" in same["note"]
    assert not other_invoice.get("possible_duplicate")          # names another invoice: a different payment
    assert not other_day.get("possible_duplicate")
    assert words.get("possible_duplicate")                      # same amount, nearly the same name
    assert not sure.get("possible_duplicate")                   # an open invoice with number and amount: genuinely new


# ------------------------------------------------------------------ talking to the service
def test_every_request_carries_the_key_and_a_redirect_is_never_followed(svc):
    other = FakeService()
    try:
        svc.redirect_to = other.url + "/v1/status"
        r = fints.api({"url": svc.url, "key": svc.key}, "GET", "/v1/status", None, 5)
        assert r["status"] == 302 and r["json"] is None
        assert other.requests == []                                  # the key (and a PIN) never reach another address
        assert svc.requests[-1][2] == "Bearer " + svc.key
    finally:
        other.stop()


def test_the_service_can_be_down_or_refuse_the_key(svc):
    assert "Verbindung abgelehnt" in fints.api({"url": "http://127.0.0.1:9", "key": "k"}, "GET", "/v1/status", None, 3)["error"]
    st = fints.status({"url": svc.url, "key": "fsk_wrong"})
    assert not st["ok"] and "API-Schlüssel" in st["error"]
    st = fints.status({"url": svc.url, "key": svc.key})
    assert st["ok"] and st["n"] == 2 and st["version"] == "1.0.0"


# ------------------------------------------------------------------ pages: setup
def test_setting_up_the_service_checks_the_address(client, svc, wconn):
    r = post(client, B + "/dienst", {"url": "http://example.org", "key": "fsk_x"})
    assert "https://" in flashes(client)[-1]
    assert wconn.execute("SELECT * FROM settings WHERE key='fints_url' AND value<>''").fetchone() is None
    connect_service(client, svc)
    page = client.get(B).get_data(as_text=True)
    assert "verbunden" in page and "Bankenliste mit 2 Banken" in page and svc.url in page
    assert "fsk_testkey" not in page and "fsk_…tkey" in page                  # the key is only shown masked
    post(client, B + "/dienst", {"url": svc.url, "key": ""})                    # empty = keep the key
    assert wconn.execute("SELECT value FROM settings WHERE key='fints_key'").fetchone()["value"] == "fsk_testkey"
    post(client, B + "/dienst", {"url": "", "key": ""})
    assert wconn.execute("SELECT value FROM settings WHERE key='fints_url'").fetchone()["value"] == ""


def test_overview_explains_a_wrong_key_and_a_missing_service(client, svc):
    assert "noch nicht eingerichtet" in client.get(B).get_data(as_text=True)
    post(client, B + "/dienst", {"url": svc.url, "key": "fsk_wrong"})
    assert "akzeptiert den API-Schlüssel nicht" in client.get(B).get_data(as_text=True)


def test_service_address_and_key_can_come_from_the_local_settings_file(data_dir):
    import json
    from conftest import write_business_file
    from rechnungen.web import create_app
    write_business_file(data_dir)
    f = data_dir / "einstellungen.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    d["fints"] = {"url": "https://fints.example.org", "key": "fsk_abc"}
    f.write_text(json.dumps(d), encoding="utf-8")
    app = create_app(data_dir, today_fn=lambda: TODAY)
    c = connect(data_dir / "rechnungen.db")
    s = {r["key"]: r["value"] for r in c.execute("SELECT * FROM settings")}
    assert fints.service_cfg(s) == {"url": "https://fints.example.org", "key": "fsk_abc"}


def test_connection_is_kept_here_and_at_the_service(client, svc, wconn):
    add_connection(client, svc)
    row = wconn.execute("SELECT * FROM fints_conn").fetchone()
    assert (row["name"], row["bank_code"], row["user_id"], row["remote_id"]) == ("Girokonto Praxis", "12030000", "nutzer1", 1)
    assert svc.connections[1]["user_id"] == "nutzer1"
    post(client, B + "/verbindung/1", {"name": "Umbenannt", "bank_code": "DE02 1203 0000 0000 2020 51", "user_id": "nutzer2",
                                        "url": "https://fints.example.org/hbci"})
    assert wconn.execute("SELECT name, bank_code FROM fints_conn").fetchone()[:] == ("Umbenannt", "12030000")     # an IBAN is accepted
    assert svc.connections[1]["name"] == "Umbenannt" and svc.connections[1]["user_id"] == "nutzer2"


def test_connection_form_rejects_bad_input_and_finds_the_address_by_bank_code(client, svc, wconn):
    connect_service(client, svc)
    for form, text in (({"name": "", "bank_code": "12030000", "user_id": "u", "url": "https://x.example"}, "Namen"),
                       ({"name": "A", "bank_code": "123", "user_id": "u", "url": "https://x.example"}, "8 Ziffern"),
                       ({"name": "A", "bank_code": "12030000", "user_id": "u", "url": "http://x.example"}, "https://"),
                       ({"name": "A", "bank_code": "12030000", "user_id": "", "url": "https://x.example"}, "Benutzerkennung"),
                       ({"name": "A", "bank_code": "99999999", "user_id": "u", "url": ""}, "keine FinTS-Adresse")):
        r = post(client, B + "/verbindung/0", form)
        assert text in flashes(client)[-1], form
    assert wconn.execute("SELECT COUNT(*) c FROM fints_conn").fetchone()["c"] == 0
    post(client, B + "/verbindung/0", {"name": "A", "bank_code": "12030000", "user_id": "u", "url": ""})     # address from the bank list
    assert wconn.execute("SELECT url FROM fints_conn").fetchone()["url"] == "https://fints.example.org/hbci"


def test_bank_search_goes_through_the_service(client, svc):
    connect_service(client, svc)
    j = client.get(B + "/banksuche?q=muster").get_json()
    assert j["rows"][0] == {"blz": "12030000", "name": "Testbank Musterstadt", "city": "Berlin", "url": "https://fints.example.org/hbci"}
    assert client.get(B + "/banksuche?q=12030000").get_json()["exact"] is True
    assert 'id="fsearch"' in client.get(B + "/verbindung/0").get_data(as_text=True)


def test_delete_reset_unblock_and_ping(client, svc, wconn):
    ready_connection(client, svc, wconn)
    post(client, B + "/verbindung/1/pruefen")
    assert "erreichbar" in flashes(client)[-1]
    svc.connections[1]["blocked_until"] = 9999999999
    assert "Gesperrt bis" in client.get(B).get_data(as_text=True)
    post(client, B + "/verbindung/1/entsperren")
    assert svc.connections[1]["blocked_until"] is None
    post(client, B + "/verbindung/1/tan-neu")
    assert wconn.execute("SELECT tan_mode FROM fints_conn").fetchone()["tan_mode"] is None and svc.connections[1]["tan_mode"] is None
    post(client, B + "/verbindung/1/loeschen")
    assert wconn.execute("SELECT COUNT(*) c FROM fints_conn").fetchone()["c"] == 0 and svc.connections == {}


def test_a_connection_the_service_forgot_is_created_again(client, svc, wconn):
    add_connection(client, svc)
    svc.connections.clear()                                              # the service's database was reset
    page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[1]
    assert "Die Verbindung funktioniert" in page and len(svc.connections) == 1
    assert wconn.execute("SELECT remote_id FROM fints_conn").fetchone()["remote_id"] == next(iter(svc.connections))


# ------------------------------------------------------------------ pages: test and TAN steps
def test_the_test_lists_accounts_and_recent_bookings_and_imports_nothing(client, svc, wconn):
    svc.bookings = [booking("2026-11-12", 30.0, "Sabine Sammler", "Rechnung 26100001"), booking("2026-11-13", -9.99, "Strom AG", "Abschlag")]
    add_connection(client, svc)
    url, page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    assert "Die Verbindung funktioniert" in page and IBAN in page and "Sabine Sammler" in page and "30,00 €" in page and "9,99 €" in page
    assert "eingegangen 30,00 €, bezahlt 9,99 €" in page and "Anmeldung ***" in page          # the log of the exchange is shown folded
    assert "pushTAN" in page and "nichts importiert" in page
    assert wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 0
    acc = fints.stored(fints.all_conns(wconn)[0])
    assert acc[0]["key"] == IBAN and acc[0]["on"] is False and acc[0]["label"] == "Girokonto Praxis"
    assert wconn.execute("SELECT tan_mode, tan_name FROM fints_conn").fetchone()[:] == (900, "pushTAN")          # taken over from the service
    assert client.get(url).status_code == 200                                                # reloading the result page is fine


def test_first_use_asks_for_the_tan_method_then_the_device(client, svc, wconn):
    svc.modes = [{"id": 900, "name": "pushTAN", "decoupled": True}, {"id": 910, "name": "smsTAN", "decoupled": False}]
    svc.media = ["Handy privat", "Handy Praxis"]
    add_connection(client, svc)
    page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[1]
    assert 'name="tan_mode" value="900"' in page and "Bestätigung in einer App" in page and "smsTAN" in page
    page = run_page(client, post(client, B + "/lauf/1/weiter", {"mode": "test", "pin": PIN, "tan_mode": "900"}))[1]
    assert "Handy Praxis" in page and 'name="tan_medium"' in page
    page = run_page(client, post(client, B + "/lauf/1/weiter", {"mode": "test", "pin": PIN, "tan_mode": "900", "tan_medium": "Handy Praxis"}))[1]
    assert "Die Verbindung funktioniert" in page
    assert wconn.execute("SELECT tan_mode, tan_medium FROM fints_conn").fetchone()[:] == (900, "Handy Praxis")


def test_wrong_pin_shows_what_to_do_and_a_lock_is_reported(client, svc):
    add_connection(client, svc)
    page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": "falsch"}))[1]
    assert "akzeptiert Benutzerkennung oder PIN nicht" in page and "Fehlversuch" in page and "gesperrt bis" not in page
    svc.scenario = "locked"
    page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": "falsch"}))[1]
    assert "jetzt bis" in page and "gesperrt" in page


def test_unreachable_bank_and_pin_required(client, svc):
    add_connection(client, svc)
    post(client, B + "/verbindung/1/test", {"pin": ""})
    assert "PIN" in flashes(client)[-1]
    svc.scenario = "unreachable"
    page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[1]
    assert "Bankserver war nicht erreichbar" in page and "CONNECT tunnel failed" in page


def test_tan_step_shows_the_text_of_the_bank(client, svc):
    svc.scenario = "tan"
    add_connection(client, svc)
    url, page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    assert "Die Bank verlangt eine TAN" in page and "Bitte TAN eingeben" in page and "Handy" in page and 'maxlength="6"' in page
    assert 'inputmode="numeric"' in page and "Anmeldung" in page and 'type="password"' in page


def test_a_tan_leads_to_the_result(client, svc):
    svc.scenario = "tan"
    add_connection(client, svc)
    url, _ = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    rid = url.rsplit("/", 1)[1]
    r = post(client, f"{B}/lauf/{rid}/tan", {"pin": PIN, "tan": "654321"})
    page = run_page(client, r)[1]
    assert "Die Verbindung funktioniert" in page and "Anmeldung" in page and "Eine TAN oder Bestätigung wurde verlangt" in page
    assert "Es wartet nichts" not in page


def test_wrong_tan_is_reported_by_the_bank(client, svc):
    svc.scenario = "tan"
    add_connection(client, svc)
    rid = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[0].rsplit("/", 1)[1]
    page = run_page(client, post(client, f"{B}/lauf/{rid}/tan", {"pin": PIN, "tan": "000000"}))[1]
    assert "Die Bank hat die TAN nicht akzeptiert" in page and "Starten Sie den Test neu" in page


def test_tan_and_pin_are_both_needed_and_an_old_step_is_gone(client, svc):
    svc.scenario = "tan"
    add_connection(client, svc)
    rid = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[0].rsplit("/", 1)[1]
    post(client, f"{B}/lauf/{rid}/tan", {"pin": PIN, "tan": ""})
    assert "PIN und die TAN" in flashes(client)[-1]
    assert not svc.calls("POST", "/v1/sessions/")                                   # nothing was sent without a TAN
    fints.run_get(rid)["run"]["expires"] = 0                                        # waited too long
    post(client, f"{B}/lauf/{rid}/tan", {"pin": PIN, "tan": "654321"})
    assert "Es wartet nichts mehr" in flashes(client)[-1]
    assert "nichts mehr anzuzeigen" in client.get(f"{B}/lauf/{rid}").get_data(as_text=True)
    assert "nichts mehr anzuzeigen" in client.get(f"{B}/lauf/doesnotexist").get_data(as_text=True)


def test_confirmation_in_the_app_waits_until_it_is_given(client, svc):
    svc.scenario = "decoupled"
    add_connection(client, svc)
    url, page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    assert "Bestätigung in Ihrer App" in page and 'name="tan"' not in page and "Ich habe bestätigt" in page
    rid = url.rsplit("/", 1)[1]
    url2, page = run_page(client, post(client, f"{B}/lauf/{rid}/freigabe", {"pin": PIN}))
    assert "Noch nicht bestätigt" in page and "Ich habe bestätigt" in page                # asked too early: keep waiting
    page = run_page(client, post(client, f"{B}/lauf/{url2.rsplit('/', 1)[1]}/freigabe", {"pin": PIN}))[1]
    assert "Die Verbindung funktioniert" in page


def test_cancelling_frees_the_connection_at_the_service(client, svc):
    svc.scenario = "tan"
    add_connection(client, svc)
    rid = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))[0].rsplit("/", 1)[1]
    r = post(client, f"{B}/lauf/{rid}/abbrechen")
    assert r.status_code == 302 and svc.calls("DELETE", "/v1/sessions/s1") and fints.run_get(rid) is None


# ------------------------------------------------------------------ fetching and the review
def test_a_fetch_needs_a_tested_connection_and_chosen_accounts(client, svc, wconn):
    add_connection(client, svc)
    r = fetch(client)
    assert "Test" in flashes(client)[-1] and not svc.calls("POST", "/v1/connections/1/sessions")
    run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    r = fetch(client)                                                               # tested, but no account chosen: only looks them up
    assert r.status_code == 302 and r.headers["Location"].endswith(B)
    assert "listet" not in flashes(client)[-1] and "Konto" in flashes(client)[-1]
    assert svc.calls("POST", "/v1/connections/1/sessions")[-1][3]["operation"] == "accounts"


def test_fetched_bookings_go_through_the_normal_review_and_book(client, app, svc, wconn):
    iid, number = invoice(app, wconn)
    svc.bookings = [booking("2026-11-12", 30.0, "Sabine Sammler", f"Rechnung {number}"),
                    booking("2026-11-13", 12.5, "Unbekannt", "Spende"),
                    booking("2026-11-14", -9.99, "Strom AG", "Abschlag"),
                    booking("2026-09-01", 99.0, "Zu alt", "vor dem Zeitraum")]
    ready_connection(client, svc, wconn)
    r = fetch(client)
    sent = svc.calls("POST", "/v1/connections/1/sessions")[-1][3]
    assert sent["accounts"] == [{"key": IBAN, "from": "2026-10-31"}] and sent["to"] == "2026-11-30" and sent["pin"] == PIN
    token = review_token(r)
    assert any("3 Buchungen abgerufen, 3 neu" in m for m in flashes(client))
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "Sabine Sammler" in page and f"Rechnungsnummer {number} im Verwendungszweck, Betrag passt" in page and "Spende" in page
    assert re.search(rf'<option value="{iid}"\s+selected', page)                    # sure match is preselected
    assert "1 Ausgaben übersprungen" in page and "Zu alt" not in page
    assert (app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv").exists()
    assert wconn.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"] == 0    # nothing is booked before the confirmation
    r = post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": str(iid), "sel_1": ""})
    assert r.status_code == 302
    p = wconn.execute("SELECT * FROM payments").fetchall()
    assert len(p) == 1 and p[0]["invoice_id"] == iid and p[0]["amount_cents"] == 3000 and p[0]["source"] == "bank"
    assert billing.get_overview_row(wconn, iid, "2026-11-30")["state"] == "bezahlt"


def test_the_next_fetch_overlaps_and_skips_what_is_known(client, app, svc, wconn):
    iid, number = invoice(app, wconn)
    svc.bookings = [booking("2026-11-26", 30.0, "Sabine Sammler", f"Rechnung {number}")]
    ready_connection(client, svc, wconn)
    token = review_token(fetch(client))
    post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": str(iid)})
    acc = fints.stored(fints.all_conns(wconn)[0])[0]
    assert fints.since(acc, date(2026, 11, 30)) == {"last": "2026-11-30", "from": "2026-11-23"}
    svc.bookings.append(booking("2026-11-28", 5.0, "Neu", "Trinkgeld"))
    r = fetch(client)
    assert svc.calls("POST", "/v1/connections/1/sessions")[-1][3]["accounts"][0]["from"] == "2026-11-23"
    review_token(r)
    assert "2 Buchungen abgerufen, 1 neu, 1 schon bekannt (übersprungen)." in flashes(client)
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "Trinkgeld" in page and "Sabine Sammler" not in page                                # the known booking is not offered again
    svc.bookings = svc.bookings[:1]                                                           # now only a known booking comes back
    r = fetch(client)
    assert r.headers["Location"].endswith("/zahlungen/import")
    assert "1 Buchung abgerufen, 0 neu, 1 schon bekannt (übersprungen)." in flashes(client)
    assert fints.since(fints.stored(fints.all_conns(wconn)[0])[0], date(2026, 11, 30))["last"] == "2026-11-30"   # nothing new counts as done


def test_a_review_that_was_never_booked_does_not_count_as_fetched(client, app, svc, wconn):
    svc.bookings = [booking("2026-11-12", 12.5, "Unbekannt", "Spende")]
    ready_connection(client, svc, wconn)
    review_token(fetch(client))                                                    # fetched, review closed without booking
    acc = fints.stored(fints.all_conns(wconn)[0])[0]
    assert fints.since(acc, date(2026, 11, 30)) == {"last": "", "from": ""}
    fetch(client)
    assert svc.calls("POST", "/v1/connections/1/sessions")[-1][3]["accounts"][0]["from"] == "2026-10-31"   # asks for the same period again


def test_a_row_left_on_do_not_book_is_fetched_again(client, app, svc, wconn):
    svc.bookings = [booking("2026-11-03", 12.5, "Unbekannt", "Spende")]
    ready_connection(client, svc, wconn)
    token = review_token(fetch(client))
    post(client, "/zahlungen/import/buchen", {"token": token, "sel_0": ""})
    acc = fints.stored(fints.all_conns(wconn)[0])[0]
    assert fints.since(acc, date(2026, 11, 30))["from"] == "2026-11-03"            # a week before the last fetch would be the 23rd
    post(client, "/zahlungen/import/buchen", {"token": review_token(fetch(client)), "sel_0": "ignore"})
    assert fints.since(fints.stored(fints.all_conns(wconn)[0])[0], date(2026, 11, 30))["from"] == "2026-11-23"   # ignored: it never comes back


def test_a_start_date_overrides_the_history(client, svc, wconn):
    svc.bookings = [booking("2026-09-10", 12.5, "Alt", "Spende")]
    ready_connection(client, svc, wconn)
    review_token(fetch(client, **{"from": "2026-09-01"}))
    assert svc.calls("POST", "/v1/connections/1/sessions")[-1][3]["accounts"][0]["from"] == "2026-09-01"
    fetch(client, **{"from": "2027-01-01"})
    assert "Startdatum" in flashes(client)[-1]
    fetch(client, **{"from": "gestern"})
    assert "Startdatum" in flashes(client)[-1]


def test_a_payment_that_was_booked_by_hand_is_flagged_in_the_review(client, app, svc, wconn):
    iid, number = invoice(app, wconn)
    billing.add_payment(wconn, iid, "2026-11-11", 3000, "manual", "", "", None)             # entered by hand, the day before
    svc.bookings = [booking("2026-11-12", 30.0, "Sabine Sammler", f"Rechnung {number}")]
    ready_connection(client, svc, wconn)
    page = client.get(fetch(client).headers["Location"]).get_data(as_text=True)
    assert "Möglicherweise schon gebucht" in page and f"(Rechnung {number})" in page


def test_the_csv_import_also_warns_about_possible_duplicates(client, app, wconn):
    iid, number = invoice(app, wconn)
    billing.add_payment(wconn, iid, "2026-11-11", 3000, "manual", "", "", None)
    csv = f"Buchungstag;Betrag;Verwendungszweck;Name\n12.11.2026;30,00;Rechnung {number};Sabine Sammler\n".encode()
    r = client.post("/zahlungen/import", data={"csrf": "testtoken", "csv": (io.BytesIO(csv), "k.csv")}, content_type="multipart/form-data")
    assert "Möglicherweise schon gebucht" in r.get_data(as_text=True)


def test_a_failed_account_is_reported_and_the_others_still_come(client, svc, wconn, monkeypatch):
    svc.bookings = [booking("2026-11-12", 12.5, "Unbekannt", "Spende")]
    ready_connection(client, svc, wconn)
    real = svc.done

    def with_error(sess):
        out = real(sess)
        out["statements"].append({"key": "DE99", "iban": "DE99", "from": "2026-11-01", "to": "2026-11-30", "bookings": [],
                                  "error": {"code": "account_not_found", "detail": ""}})
        return out
    monkeypatch.setattr(svc, "done", with_error)
    r = fetch(client)
    assert review_token(r)
    assert any("Konto" in m and "kennt dieses Konto nicht" in m for m in flashes(client)) or any("nicht" in m for m in flashes(client))


def test_import_page_shows_the_fetch_card_in_each_state(client, svc, wconn):
    page = client.get("/zahlungen/import").get_data(as_text=True)
    assert "Bankverbindung einrichten" in page and "CSV-Datei" in page
    add_connection(client, svc)
    assert "Zuerst den Test" in client.get("/zahlungen/import").get_data(as_text=True) or "zuerst den Test" in client.get("/zahlungen/import").get_data(as_text=True)
    run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    assert "noch kein Konto zum Import gewählt" in client.get("/zahlungen/import").get_data(as_text=True)
    post(client, B + "/verbindung/1/konten", {"on": IBAN, f"label_{IBAN}": "Praxiskonto"})
    page = client.get("/zahlungen/import").get_data(as_text=True)
    assert "Neue Buchungen abrufen" in page and "Praxiskonto" in page and "noch nicht abgerufen" in page and 'type="password"' in page
    post(client, B + "/dienst", {"url": "", "key": ""})
    assert "Bankverbindung einrichten" in client.get("/zahlungen/import").get_data(as_text=True)


# ------------------------------------------------------------------ the PIN stays out of everything that is kept
def test_the_pin_is_never_stored_logged_or_shown(client, app, svc, wconn, tmp_path, capfd):
    iid, number = invoice(app, wconn)
    svc.scenario = "tan"
    svc.bookings = [booking("2026-11-12", 30.0, "Sabine Sammler", f"Rechnung {number}")]
    add_connection(client, svc)
    pages = []
    url, page = run_page(client, post(client, B + "/verbindung/1/test", {"pin": PIN}))
    pages.append(page)
    rid = url.rsplit("/", 1)[1]
    url, page = run_page(client, post(client, f"{B}/lauf/{rid}/tan", {"pin": PIN, "tan": "654321"}))
    pages.append(page)
    svc.scenario = "plain"
    post(client, B + "/verbindung/1/konten", {"on": IBAN})
    r = fetch(client)
    pages += [client.get(B).get_data(as_text=True), client.get("/zahlungen/import").get_data(as_text=True),
              client.get(r.headers["Location"]).get_data(as_text=True)]
    post(client, "/zahlungen/import/buchen", {"token": review_token(r), "sel_0": str(iid)})
    assert all(PIN not in p and "654321" not in p for p in pages)
    wconn.commit()
    for f in app.config["DATA_DIR"].rglob("*"):
        if f.is_file():
            assert PIN.encode() not in f.read_bytes() and b"654321" not in f.read_bytes(), f
    out, err = capfd.readouterr()
    assert PIN not in out + err
