"""SQLite schema, connection and default settings."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .util import norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Invoice recipients (customers): the patient themself or a legal guardian / relative.
CREATE TABLE IF NOT EXISTS customers (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  salutation TEXT NOT NULL DEFAULT '',
  first_name TEXT NOT NULL DEFAULT '',
  last_name  TEXT NOT NULL DEFAULT '',
  street     TEXT NOT NULL DEFAULT '',
  zip        TEXT NOT NULL DEFAULT '',
  city       TEXT NOT NULL DEFAULT '',
  email      TEXT NOT NULL DEFAULT '',
  phone      TEXT NOT NULL DEFAULT '',
  mobile     TEXT NOT NULL DEFAULT '',
  note       TEXT NOT NULL DEFAULT '',
  active     INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS services (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL UNIQUE,
  price_cents INTEGER NOT NULL DEFAULT 0,
  active      INTEGER NOT NULL DEFAULT 1
);

-- Invoices are snapshots: recipient data is copied so later address changes never alter old invoices.
CREATE TABLE IF NOT EXISTS invoices (
  id                   INTEGER PRIMARY KEY AUTOINCREMENT,
  number               TEXT NOT NULL UNIQUE,
  customer_id          INTEGER NOT NULL REFERENCES customers(id),
  invoice_date         TEXT NOT NULL,
  due_date             TEXT NOT NULL,
  recipient_salutation TEXT NOT NULL DEFAULT '',
  recipient_first      TEXT NOT NULL DEFAULT '',
  recipient_last       TEXT NOT NULL DEFAULT '',
  recipient_street     TEXT NOT NULL DEFAULT '',
  recipient_zip        TEXT NOT NULL DEFAULT '',
  recipient_city       TEXT NOT NULL DEFAULT '',
  recipient_email      TEXT NOT NULL DEFAULT '',
  delivery             TEXT NOT NULL DEFAULT 'post' CHECK (delivery IN ('email','post')),
  total_cents          INTEGER NOT NULL DEFAULT 0,
  pdf_path             TEXT,            -- relative to the data folder
  pdf_sha256           TEXT,
  draft_opened_at      TEXT,            -- e-mail draft was opened (not yet confirmed as sent)
  sent_at              TEXT,            -- user confirmed: invoice has left the house
  sent_via             TEXT,
  paid_at              TEXT,            -- set automatically when payments cover the total
  cancelled_at         TEXT,
  cancel_reason        TEXT,
  written_off_at       TEXT,            -- uneinbringlich ausgebucht (reversible)
  write_off_reason     TEXT,
  imported             INTEGER NOT NULL DEFAULT 0,
  created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id  INTEGER NOT NULL REFERENCES customers(id),  -- who receives the invoice for this visit
  patient_name TEXT NOT NULL DEFAULT '',                   -- who was treated; empty = the customer himself
  visit_date   TEXT NOT NULL,
  service_id   INTEGER REFERENCES services(id),
  description  TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  invoice_id   INTEGER REFERENCES invoices(id),            -- NULL = not billed yet
  note         TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoice_lines (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  invoice_id   INTEGER NOT NULL REFERENCES invoices(id),
  pos          INTEGER NOT NULL,
  service_date TEXT NOT NULL,
  description  TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  visit_id     INTEGER REFERENCES visits(id)
);

CREATE TABLE IF NOT EXISTS payments (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  invoice_id   INTEGER REFERENCES invoices(id),  -- NULL: bank row deliberately ignored
  pay_date     TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  source       TEXT NOT NULL,                    -- manual | bank | import
  payer        TEXT NOT NULL DEFAULT '',
  reference    TEXT NOT NULL DEFAULT '',
  bank_hash    TEXT UNIQUE,                      -- prevents importing the same bank row twice
  note         TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL,
  group_id     INTEGER                           -- one transfer that settles several invoices: all its parts share this id
);

-- Bank connections for the FinTS retrieval of bookings. Never holds a PIN or TAN: those are typed for every fetch.
CREATE TABLE IF NOT EXISTS fints_conn (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  bank_code  TEXT NOT NULL,
  url        TEXT NOT NULL,                      -- FinTS address of the bank
  user_id    TEXT NOT NULL,                      -- login name of the online banking
  remote_id  INTEGER,                            -- id of the connection at the FinTS service (created there on first use)
  tan_mode   INTEGER, tan_medium TEXT, tan_name TEXT,
  accounts   TEXT NOT NULL DEFAULT '[]'          -- JSON: the accounts the bank lists, the chosen ones, labels and fetch history
);

CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         TEXT NOT NULL,
  invoice_id INTEGER REFERENCES invoices(id),
  kind       TEXT NOT NULL,
  detail     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_visits_invoice  ON visits(invoice_id);
CREATE INDEX IF NOT EXISTS idx_lines_invoice   ON invoice_lines(invoice_id);
CREATE INDEX IF NOT EXISTS idx_payments_inv    ON payments(invoice_id);
CREATE INDEX IF NOT EXISTS idx_visits_customer ON visits(customer_id);
"""

# Neutral starting values. The real business data (name, address, tax number, IBAN, mail texts ...) is NOT part of the program:
# it is entered once under "Einstellungen" - or placed in <data>/einstellungen.json before the first start (see
# einstellungen.beispiel.json). Placeholders use the $Name% syntax.
PLACEHOLDER_NAME = "Name Ihres Betriebs"
PLACEHOLDER_PERSON = "Vorname Nachname"
DEFAULT_SETTINGS = {
    "business_title": PLACEHOLDER_NAME,
    "business_subtitle": f"{PLACEHOLDER_PERSON} | Straße Nr. | PLZ Ort",
    "sender_line": f"{PLACEHOLDER_PERSON}, Straße Nr., PLZ Ort",
    "contact_lines": "Tel: …\nSteuernummer: …\nEmail: …",
    "intro_text": "für geleistete Dienste erlaube ich mir, Ihnen wie folgt zu berechnen:",
    "thanks_text": "Ich danke Ihnen für Ihr Vertrauen und hoffe, dass Sie mich weiterempfehlen werden.",
    "payment_text": "Bitte überweisen Sie den Rechnungsbetrag innerhalb von $Tage% Tagen an",
    "iban": "",
    "reference_text": "Verwendungszweck: Rechnung Nr. $Nummer%",
    "closing_text": "Mit freundlichen Grüßen,",
    "signature": PLACEHOLDER_PERSON,
    "note_text": "Hinweis: Als Kleinunternehmer im Sinne von § 19 Abs. 1 UStG wird Umsatzsteuer nicht berechnet.",
    "payment_days": "14",
    "mail_subject": "Ihre Rechnung $Nummer%",
    "mail_body": (
        "Sehr $geehrte_r% $Anrede% $Nachname%,\n\n"
        "im Anhang finden Sie Ihre Rechnung Nr. $Nummer% für meine Leistungen. "
        "Ich bitte Sie, den offenen Betrag in den nächsten zwei Wochen zu begleichen.\n"
        "Sollten Sie Fragen zu dieser Rechnung haben, können Sie mich gerne jederzeit kontaktieren.\n\n"
        f"Mit freundlichen Grüßen,\n{PLACEHOLDER_PERSON}"
    ),
    "mail_method": "auto",   # auto | outlook | eml
}

DEFAULT_SERVICES = [("Behandlung", 0), ("Sonderleistung", 0)]  # price 0 = "type the price in each time"

LOCAL_SETTINGS_FILE = "einstellungen.json"


def _local_settings(data_dir) -> dict:
    """Optional <data>/einstellungen.json: {"einstellungen": {...}, "leistungen": [["Name", cents], ...], "fints": {"url": ..., "key": ...}}.
    Only used when the database is created; later changes are made under Einstellungen."""
    path = Path(data_dir) / LOCAL_SETTINGS_FILE if data_dir else None
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"{LOCAL_SETTINGS_FILE} ist keine gültige JSON-Datei ({e}).") from e
    return data if isinstance(data, dict) else {}


def connect(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.create_function("norm", 1, norm, deterministic=True)       # for the search boxes: norm(text) LIKE '%word%'
    return conn


def _drop_old_visit_layout(conn: sqlite3.Connection) -> None:
    """Earlier test versions had a separate patients table. An empty database of that kind is simply rebuilt;
    one with data is refused with a clear message (rename the data folder and import again)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(visits)")}
    if not cols or "patient_name" in cols:
        return
    if conn.execute("SELECT 1 FROM visits LIMIT 1").fetchone() or conn.execute("SELECT 1 FROM invoices LIMIT 1").fetchone():
        raise RuntimeError("Die Datenbank hat noch die alte Struktur (eigene Patienten-Tabelle) und enthält Daten. "
                           "Bitte den Ordner 'data' umbenennen und die Excel-Daten neu importieren.")
    with conn:
        conn.execute("DROP TABLE visits")
        conn.execute("DROP TABLE IF EXISTS patients")


def init_db(conn: sqlite3.Connection, data_dir=None) -> None:
    _drop_old_visit_layout(conn)
    conn.executescript(SCHEMA)
    if "group_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(payments)")}:
        with conn:                                      # database from before split payments existed
            conn.execute("ALTER TABLE payments ADD COLUMN group_id INTEGER")
    with conn:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_group ON payments(group_id)")
    local = _local_settings(data_dir)
    start = {**DEFAULT_SETTINGS, **{k: str(v) for k, v in (local.get("einstellungen") or {}).items() if k in DEFAULT_SETTINGS}}
    with conn:
        for k, v in start.items():                      # only keys that are still missing: an existing database keeps its values
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
        fints = local.get("fints") if isinstance(local.get("fints"), dict) else {}
        for k in ("url", "key"):                        # optional: address and API key of the FinTS service
            if str(fints.get(k) or "").strip():
                conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (f"fints_{k}", str(fints[k]).strip()))
        if conn.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0:
            services = [(str(n), int(c)) for n, c in (local.get("leistungen") or [])] or DEFAULT_SERVICES
            conn.executemany("INSERT INTO services(name, price_cents) VALUES (?, ?)", services)


def settings_problems(settings: dict) -> list:
    """What is still missing before real invoices can be written (empty list = fine)."""
    todo = []
    if settings.get("business_title", "").strip() in ("", PLACEHOLDER_NAME):
        todo.append("Name des Betriebs")
    if PLACEHOLDER_PERSON in settings.get("sender_line", "") or not settings.get("sender_line", "").strip():
        todo.append("Absenderzeile (Name und Anschrift)")
    if not settings.get("iban", "").strip():
        todo.append("IBAN")
    if settings.get("signature", "").strip() in ("", PLACEHOLDER_PERSON):
        todo.append("Unterschrift")
    return todo


def get_settings(conn: sqlite3.Connection) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}


def set_settings(conn: sqlite3.Connection, values: dict) -> None:
    with conn:
        for k, v in values.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
