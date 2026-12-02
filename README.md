# Rechnungen-App

A small local invoicing tool for a one-person service business (invoices by e-mail or letter, payment by bank transfer,
no VAT under §19 UStG). It replaces an Excel sheet + Word template + VBA macro.
It runs **on one Windows PC**, opens in the browser (`http://127.0.0.1:5000`), keeps everything in one SQLite
file and creates the invoice PDFs itself (no Word, no macros). The UI is German.

**No business data is part of this repository.** Name, address, tax number, IBAN, mail texts and the logo are entered on the
computer that uses the program (see *First start*) and stay in its `data` folder. Names in the tests are invented.

## Start

1. Install Python 3.9+ from python.org (tick *Add python.exe to PATH*).
2. Double-click **`start.bat`**. The first start installs the packages (1-2 min), later starts take a second.
   The browser opens by itself. Keep the black window open while working; closing it stops the app.
3. Tip: right-click `start.bat` → *Send to → Desktop (create shortcut)*. A desktop icon of your own: right-click the shortcut →
   *Properties → Shortcut → Change Icon… → Browse…* and pick an `.ico` file.

**First start:** the program starts with neutral placeholders and refuses to write invoices until the business data is entered
(a red notice on every page says what is missing). Two ways:
* under **Einstellungen** (letterhead, sender line, IBAN, signature, mail texts, services with prices, **Logo**), or
* before the very first start, put a file **`einstellungen.json`** into the `data` folder (see `einstellungen.beispiel.json`);
  it is read once when the database is created. Later changes are made under Einstellungen.

The **logo** (PNG, preferably transparent) is uploaded under *Einstellungen → Logo*. It is stored as `data/logo.png`, shown in the menu bar
and printed centred above the letterhead of **new** invoices (already issued PDFs never change). Without a logo a neutral icon is shown.

## Updates

`start.bat` runs `update.py` before the program starts: it asks GitHub whether the public repository has a newer version and,
if so, installs it (program files only; the `data` and `.venv` folders are never touched; packages are reinstalled only when
`requirements.txt` changed). The old version stays in `.vorherige-version` and is restored automatically if the new one does not
start or if anything goes wrong while the files are replaced. Files are replaced one by one (on Windows, OneDrive and virus scanners lock
files for a moment, so they are retried), and if an update was ever cut off, the next start repairs the installation from the backup.
No `.pyc` files are written (they only get locked). Without internet the installed version simply starts. While the program is running in another window, no update is installed (it would mix old and new files), and a second double-click on `start.bat` just opens the browser again. The installed version is shown at the bottom of *Einstellungen*.
Set the environment variable `RECHNUNGEN_NO_UPDATE=1` to switch updating off, `RECHNUNGEN_UPDATE_REPO=owner/name` to use another repository.
If a new `start.bat` is part of an update, it is saved as `start.bat.neu` (a running batch file must not be overwritten) - rename it when convenient.

Data lives in `data/` next to the app (change with the environment variable `RECHNUNGEN_DATA`):
`rechnungen.db`, `invoices/<year>/*.pdf`, `backups/`, `mail/` (e-mail drafts), `secret.key`.
It contains patient data - treat the folder accordingly and keep backups somewhere safe.

## Daily use

The menu follows the data: **Besuche · Kunden · Rechnungen · Zahlungen**. Every one of these four pages works the same way:
an overview table (with a search that updates while you type; several words in any order are fine - on the invoice list the patients are searched too), a **+ Neu** button, **Ändern** per row, and **Löschen** - or **Deaktivieren** where deleting would
destroy history (a customer with invoices or visits). Behind a thin divider are the three actions
**Rechnungslauf**, **Versand** and **Bankimport**, with a badge for what is waiting. *Einstellungen* is on the far right; the logo leads
to the start page, which shows what is left to do.

| Object | New | Change | Delete / deactivate |
|---|---|---|---|
| **Besuche** | *+ Neuer Besuch*: date, **Kunde** (gets the invoice), **Patient**, service (price prefilled), optional text for the invoice; *Speichern und weiteren Besuch* keeps date, customer and patient | *Ändern* while not yet billed - the same form, so also service, amount and text | *Löschen* while not yet billed |
| **Kunden** | *+ Neuer Kunde* | address, e-mail, delivery by mail or letter | *Löschen* without invoices/visits, otherwise *Deaktivieren* |
| **Rechnungen** | created by the *Rechnungslauf*; the list opens on the tab **Offen**, the other tabs (Alle, Bezahlt, …) are one click away | only note and delivery - an issued invoice (and its PDF) never changes | *Stornieren* (the number stays used, visits become free again); *Ausbuchen* if it will never be paid |
| **Zahlungen** | *+ Neue Zahlung* (pick the invoice; amount prefilled), or the bank import | date, amount, note | *Löschen* |

The actions:
* **Rechnungslauf** - one invoice per customer from all unbilled visits; number assigned once; PDF frozen.
* **Versand** - e-mail: *E-Mail öffnen* → send in Outlook → *Abgeschickt ✓*. Letters: *Briefe drucken* (one combined PDF) → *Briefe sind verschickt ✓*.
  "Sent" is only set when she confirms it (the old sheet marked an invoice as done as soon as the file existed).
* **Bankimport** - fetch the new bookings straight from the bank (FinTS, see below) or upload the bank's CSV; invoices are matched by number/amount/name; she confirms; "paid" is set.

**Customer and patient:** the *customer* receives the invoice (the patient himself or e.g. a guardian). The *patient* is just a
**name on the visit**, not a separate object. Leave the field **empty** and the customer is the patient (a customer who pays for himself).
For somebody else, type the name once ("Frau Erna Brandt"); from then on it is offered in the **combobox** - the names already used
for the chosen customer first, then all other names from existing visits. A new name is simply typed in. The invoice line then reads
"Behandlung für Frau Erna Brandt". If the typed name is the customer's own (in any order, with or without Frau/Herr) it is stored as empty.
Different guardian for the same person? Just pick another customer on the next visit - old invoices stay untouched.
Because there is no list of patients, a typo creates a second name; correct it under *Besuche → Ändern* (only visits that are not yet billed).
The customer's page lists the patients found in his visits.

**Comboboxes:** *Kunde* (visit) and *Rechnung* (new payment) are text fields with a list: type a few letters of the name or the
invoice number, or open the list with the arrow, and pick an entry. Choosing a **known patient while the customer is still empty**
fills in the customer of that patient's latest visit (a customer that was already chosen is never overwritten). For a payment,
the open amount of the chosen invoice is filled in.

**One transfer for several invoices (Sammelzahlung):** *Zahlungen → Sammelzahlung verteilen* (or the link on *Neue Zahlung*): enter the total,
tick the invoices - the amount is spread from the oldest invoice on and can be changed by hand. Paying less (agreed by phone; the rest
stays open or can be waived with *Rest erlassen*) or more (tip) works too. The button only works when the amounts add up to the total.
In the bank import, a transfer that names several invoice numbers (or equals the sum of what one customer still owes) is preselected as
*auf mehrere Rechnungen verteilen*; after booking, a second page lets you confirm the amounts per invoice. Technically each part is a
normal payment on its invoice, tied together by `payments.group_id`; deleting one part removes the whole transfer, date and note
are shared, the amount of a part can be changed on its own.

**Fetching the payments from the bank (FinTS):** *Bankimport → Von der Bank abrufen*. The program does not talk to the bank itself; it uses
the small separate **FinTS service** ([FinTS-service-api-wrapper](https://github.com/badda71/FinTS-service-api-wrapper), PHP + SQLite, read-only: accounts and
bookings, never transfers). That service holds the FinTS library and the product registration number, and gives each application its own
API key. What this program stores: the service address and API key (*Bankimport → Bankverbindung einrichten*, kept in the local database -
or put `"fints": {"url": "https://…", "key": "fsk_…"}` into the private `einstellungen.json` before the first start), the connections
(name, bank code, user ID), the chosen accounts and the history of the fetches. **The bank PIN is never stored, logged or shown:** it is typed
for every test and fetch (and again with a TAN) and only handed to the service for that one request. The address must be `https://`
(`http://` is only accepted for the same computer, because the PIN travels to the service). Redirects are never followed.
1. *Bankverbindung einrichten*: enter service address and key; *Verbindung hinzufügen* (search the bank by name, bank code or IBAN when the
   service has a bank list, else enter its FinTS address; user ID = login name of the online banking; many banks need FinTS to be requested first).
2. *Testen* (PIN): logs in, lets you pick the **TAN method / device** (once; the service remembers it), asks for a TAN or the confirmation in the
   bank's app, lists the accounts and the last 30 days. Nothing is imported. Tick the accounts to import and give them a name.
3. *Bankimport → Neue Buchungen abrufen* (PIN, TAN or app confirmation): the bookings are turned into the same list as an uploaded CSV and go through
   the same review (matching, Sammelzahlung, *ignorieren*). **Nothing is booked before she confirms.** The first fetch goes back 30 days; later
   ones start 7 days before the last one that was booked (known bookings are skipped), and a row left on *nicht buchen* is asked for again;
   *Optionen → Startdatum* overrides this. A fetch whose review was never confirmed does not count as fetched.
4. Payments that look as if they were booked already (same amount within 3 days, same words or invoice number - e.g. entered by hand or from an
   earlier CSV) are marked *Möglicherweise schon gebucht* and not preselected; the CSV upload shows the same hint.
Errors of the bank and the service are explained in German (wrong PIN: the service blocks the connection after two wrong entries so the bank does
not lock the online banking; *Sperre aufheben* lifts it). The log of the exchange (PIN and user ID masked) is available folded under each result.

**Long lists:** *Besuche*, *Rechnungen* and *Zahlungen* show 50 rows and load the next ones while scrolling down (or with *Weitere anzeigen*);
search and the filters (*Alle anzeigen*, the invoice tabs) work across the whole list.

### Invoices that are never paid

*Ausbuchen* (write-off; on the invoice page under *Aktionen*) is for an invoice that was sent, is unpaid, and that the user has decided not to chase any further.
Nothing is deleted: the invoice, its number, the PDF and the visits stay. It simply stops counting as open or overdue
and moves to the tab **Ausgebucht** (the start page shows the total). It is reversible: *Ausbuchung zurücknehmen*, and if
money arrives later (booked by hand or found in a bank import) the invoice automatically becomes *Bezahlt* again.
A *Notiz* on the invoice keeps a record of reminders and calls. Not for mistakes: a wrong invoice is **cancelled**
(Stornieren), not written off. The app does not touch tax figures: it records money only when it is received,
so there is nothing to correct for a never-paid invoice in a simple income/expense calculation (ask the tax advisor if unsure).

## Moving the old Excel data over (once)

```
python -m rechnungen.import_excel "Kunden_Rechnungen_Zahlungen.xlsm" --old-pdf-dir "C:\path\to\PDF"
```
(use `.venv\Scripts\python` from the app folder). Start with an empty `data` folder: an older test database that still has data
in the former *Patienten* layout is not converted - the app then asks to rename the folder `data` and import the Excel file again
(an empty old database is rebuilt silently). Customers become customers. **The patient name is read from the invoice
titles**: a line "Behandlung für Frau Anne Musterfrau" or "Behandlung für Frau Musterfrau, Anne" (with a comma:
last name first) gives the visit the patient name *Frau Anne Musterfrau* (if the name equals the customer's own name,
also with first/last name swapped, the patient field stays empty = the customer). Every old invoice line also becomes
a billed visit, so the history is complete. Titles without a name ("Behandlung") are assigned to the customer
themself and listed in the report. Unusual names (title such as *Dr.*, no salutation, stray characters) are taken over but listed in the report, as are
customers whose first/last name look swapped and patient names of one customer that look like a typo twin of each other
(`Christine`/`Christina`) - fix those under *Besuche → Ändern* (billed visits keep their old text on the invoice).
Rows with the same invoice number become one invoice (history, marked *imported*); rows whose "Rechnung erzeugt" is
empty become **unbilled visits**.
"Bezahlt" is read as: `X` / a date / `Bezahlt` = paid, empty = open, anything else (`.`, `-`, `15Euro` …) = open **and listed
in `data/import-bericht.txt`**. If only *some* rows of one invoice are marked paid the invoice stays open and is listed
(`--partial paid` counts it as paid, `--partial sum` books only the marked amount). Go through the report once.

## Settings you can change in the UI (Einstellungen)

Letterhead texts, IBAN, payment term, the §19 note, the e-mail subject/body (same `$Name%` placeholders as before),
services and default prices, mail method. The invoice layout itself is in `rechnungen/pdf.py`.

**E-mail method** (`mail_method`): `outlook` opens a draft through Outlook (needs `pywin32`, installed by `start.bat`),
like the old macro. `eml` writes a `.eml` file flagged as unsent and opens it with the default mail program.
`auto` = Outlook if available, else `.eml`. Errors are shown on screen, never swallowed.

## Backups

On every start a copy of the database is placed in `data/backups/` (last 30 days kept). *Einstellungen → Komplette
Sicherung* creates a zip with the database and all PDFs. Copy `data/backups/` to a USB stick or cloud folder regularly.

## For the maintainer

```
rechnungen/db.py         schema + default settings/services        rechnungen/bank.py     CSV parsing + matching
rechnungen/billing.py    all business rules (no Flask in here)     rechnungen/mailer.py   Outlook COM / .eml drafts
rechnungen/pdf.py        invoice layout (reportlab)                rechnungen/import_excel.py  one-time import
rechnungen/web.py        routes (German UI)                        rechnungen/templates/  Jinja pages
rechnungen/fints.py      FinTS service client, history, texts      rechnungen/fints_web.py  pages of the bank retrieval
```
Tests: `pip install -r requirements-dev.txt && pytest` (211 tests: numbering, state machine, atomic invoice creation,
PDF text, mail drafts, bank CSV variants + matching, FinTS retrieval against a stand-in service, Excel import, the full web flow, CSRF/host checks).

Design notes
* Money is stored as integer cents; dates as ISO text.
* Invoices copy the recipient's data when issued; later address changes never alter old invoices.
* Invoice PDFs are written once, set read-only and their SHA-256 is stored. A wrong invoice is **cancelled**
  (number stays used, visits are released) and re-issued - never edited. This is good practice, but it is not a certified
  GoBD archive; ask the tax advisor if exact compliance matters.
* Numbers keep the old scheme `YYMMDDNN` (e.g. `26113001`), now assigned from the database instead of a formula.
* Databases from an earlier version are upgraded automatically on start (`db.migrate`: new columns only, no data touched).
* The app only listens on 127.0.0.1, rejects foreign `Host` headers and requires a CSRF token on every POST.

## Differences to the old Word template / macro

* One invoice per **recipient** (a guardian with two patients pays once); the old sheet made one per recipient+text.
* Added "Verwendungszweck: Rechnung Nr. …" under the IBAN so bank matching is reliable (edit in Einstellungen).
* The recipient's e-mail address is no longer printed in the address block.
* The e-mail text uses `$geehrte_r%`: the old text produced "Sehr geehrte Herr …".

## Not included yet / ideas

Payment reminders (Mahnung) letters, several users or phone access, DATEV/accounting export, one payment covering
several invoices (book it per invoice by hand), a custom bank-CSV column mapping screen (send a sample CSV and the
detection can be tuned).

## Tested vs. untested

Tested here (Linux): all logic, PDFs, bank parsing/matching, the Excel import (your sample + a synthetic workbook), the
web pages in a real browser, the FinTS client against the real service code (PHP) and a stand-in service. **Not tested here:** a real bank login over FinTS (needs her bank, the PIN and the service with a registered product number), Windows launcher `start.bat`, Outlook via COM / `.eml` opening on Windows,
and a real bank CSV from her bank - try each once with dummy data.
