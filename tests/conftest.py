import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rechnungen import billing, db as dbmod  # noqa: E402
from rechnungen.web import create_app  # noqa: E402

TODAY = date(2026, 11, 30)

# invented business data (the program itself ships with neutral placeholders only)
BUSINESS = {
    "einstellungen": {
        "business_title": "Praxis Musterfrau", "business_subtitle": "Erika Musterfrau | Musterweg 1 | 12345 Musterstadt",
        "sender_line": "Erika Musterfrau, Musterweg 1, 12345 Musterstadt",
        "contact_lines": "Tel: 01234 / 567890\nSteuernummer: 123/456/78901\nEmail: praxis@example.org",
        "iban": "DE02 1203 0000 0000 2020 51", "signature": "Erika Musterfrau",
        "mail_subject": "Praxis Musterfrau: Ihre Rechnung $Nummer%",
    },
    "leistungen": [["Behandlung", 3000], ["Sonderleistung", 0]],
}


def write_business_file(data_dir):
    """What a user puts into <data>/einstellungen.json before the first start."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "einstellungen.json").write_text(json.dumps(BUSINESS), encoding="utf-8")


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def conn(data_dir):
    write_business_file(data_dir)
    c = dbmod.connect(data_dir / "r.db")
    dbmod.init_db(c, data_dir)
    yield c
    c.close()


@pytest.fixture
def app(data_dir):
    write_business_file(data_dir)
    return create_app(data_dir, today_fn=lambda: TODAY)


@pytest.fixture
def client(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "testtoken"
    return c


def post(client, url, data=None, **kw):
    """POST with a valid CSRF token."""
    data = dict(data or {})
    data["csrf"] = "testtoken"
    return client.post(url, data=data, **kw)


def make_customer(conn, last="Mustermann", first="Max", sal="Herr", email="max@example.de", **extra):
    return billing.save_customer(conn, None, dict(salutation=sal, first_name=first, last_name=last, street="Irgendwo 2",
                                                  zip="12345", city="Musterstadt", email=email, **extra))


def service_id(conn, name="Behandlung"):
    return conn.execute("SELECT id FROM services WHERE name=?", (name,)).fetchone()["id"]


def add_visits(conn, customer_id, dates, cents=3000, patient=""):
    """One visit per date for this customer; patient '' = the customer himself."""
    sid = service_id(conn)
    return [billing.add_visit(conn, customer_id, patient, d, sid, cents) for d in dates]
