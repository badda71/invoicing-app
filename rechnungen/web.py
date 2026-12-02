"""Flask app: German UI for visits, invoice run, sending, payments, customers and settings."""
from __future__ import annotations

import io
import re
import secrets
import sqlite3
import time
from datetime import date
from pathlib import Path

from flask import (Flask, abort, flash, g, redirect, render_template, request, send_file,
                   session, url_for)
from markupsafe import Markup

from . import backup, bank, billing, config, fints, fints_web, mailer
from . import pdf as pdfmod
from .billing import BillingError
from .db import connect, get_settings, init_db, set_settings, settings_problems
from .util import de_date, eur, norm, parse_date, parse_eur

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
SETTING_KEYS = ["business_title", "business_subtitle", "sender_line", "contact_lines", "intro_text",
                "thanks_text", "payment_text", "iban", "reference_text", "closing_text", "signature",
                "note_text", "payment_days", "mail_subject", "mail_body", "mail_method"]


def create_app(data_dir=None, today_fn=None) -> Flask:
    app = Flask(__name__)
    data = Path(data_dir) if data_dir else config.data_dir()
    data.mkdir(parents=True, exist_ok=True)
    app.config.update(DATA_DIR=data, TODAY=today_fn or date.today)

    secret_file = data / "secret.key"
    if not secret_file.exists():
        secret_file.write_text(secrets.token_hex(32))
    app.secret_key = secret_file.read_text().strip()

    boot = connect(data / "rechnungen.db")
    init_db(boot, data)
    backup.daily_backup(boot, data)
    boot.close()

    # ------------------------------------------------------------------ plumbing
    def db():
        if "db" not in g:
            g.db = connect(app.config["DATA_DIR"] / "rechnungen.db")
        return g.db

    def today() -> str:
        return app.config["TODAY"]().isoformat()

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.before_request
    def guard():
        host = request.host
        host = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
        if host not in ALLOWED_HOSTS:          # protects against DNS-rebinding
            abort(400)
        if request.method == "POST":           # protects against other web pages posting to localhost
            token = session.get("csrf")
            if not token or request.form.get("csrf") != token:
                abort(400, "Die Sitzung ist abgelaufen - bitte die Seite neu laden.")

    @app.errorhandler(400)
    def bad_request(e):
        return render_template("error.html", message=getattr(e, "description", "Ungültige Anfrage")), 400

    def csrf_field():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return Markup(f'<input type="hidden" name="csrf" value="{session["csrf"]}">')

    app.jinja_env.globals["csrf_field"] = csrf_field
    app.add_template_filter(eur, "eur")
    app.add_template_filter(de_date, "de")

    @app.context_processor
    def inject_counts():
        try:
            conn = db()
            to_send = conn.execute(
                "SELECT COUNT(*) FROM invoices WHERE sent_at IS NULL AND cancelled_at IS NULL").fetchone()[0]
            unbilled = conn.execute("SELECT COUNT(*) FROM visits WHERE invoice_id IS NULL").fetchone()[0]
        except sqlite3.Error:
            to_send = unbilled = 0
        try:
            setup_todo = settings_problems(get_settings(db()))
        except sqlite3.Error:
            setup_todo = []
        return {"nav_to_send": to_send, "nav_unbilled": unbilled, "today_iso": today(),
                "has_logo": logo_file().exists(), "setup_todo": setup_todo, "app_version": program_version()}

    def program_version() -> str:
        """Short commit id written by update.py, or 'lokal' for a copy that was not installed by the updater."""
        try:
            return (config.APP_DIR.parent / ".version").read_text(encoding="utf-8").split()[0][:7]
        except (OSError, IndexError):
            return "lokal"

    def logo_file() -> Path:
        return app.config["DATA_DIR"] / pdfmod.LOGO_NAME

    def safe_next(default: str) -> str:
        n = request.form.get("next") or request.args.get("next") or ""
        return n if n.startswith("/") and not n.startswith("//") else default

    def pdf_abs(inv) -> Path:
        if not inv["pdf_path"]:
            abort(404)
        p = (app.config["DATA_DIR"] / inv["pdf_path"]).resolve()
        if app.config["DATA_DIR"].resolve() not in p.parents or not p.exists():
            abort(404)
        return p

    def money(field: str) -> int:
        try:
            return parse_eur(request.form.get(field, ""))
        except ValueError as e:
            raise BillingError(str(e))

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.ico")

    # ------------------------------------------------------------------ dashboard
    @app.get("/")
    def index():
        return render_template("dashboard.html", **billing.dashboard(db(), today()))

    # ------------------------------------------------------------------ visits
    PAGE = 50                                           # rows per page of the long lists (the rest loads while scrolling)

    def page_of(template, rows_template, rows, offset, **ctx):
        """The full page for the first 50 rows, only the table rows (+ header X-Next-Offset) for '?teil=1&offset=N'."""
        next_offset = offset + PAGE if len(rows) > PAGE else ""
        rows = rows[:PAGE]
        if request.args.get("teil"):
            resp = app.response_class(render_template(rows_template, rows=rows, **ctx))
            resp.headers["X-Next-Offset"] = str(next_offset)
            return resp
        return render_template(template, rows=rows, next_offset=next_offset, **ctx)

    def list_page(template, rows_template, sql, params, **ctx):
        """A long list straight from the database, one page at a time."""
        offset = max(request.args.get("offset", 0, type=int), 0)
        rows = db().execute(sql + " LIMIT ? OFFSET ?", (*params, PAGE + 1, offset)).fetchall()
        return page_of(template, rows_template, rows, offset, **ctx)

    def search_sql(expr: str, text: str):
        """Every word of the search text must occur (umlaut-insensitive, any order): (' AND ... ', params)."""
        words = [w for w in (norm(x) for x in text.split()) if w]
        return "".join(f" AND norm({expr}) LIKE '%' || ? || '%'" for _ in words), tuple(words)

    @app.get("/besuche")
    def visits():
        show_all = request.args.get("alle") == "1"
        cond, words = search_sql("v.patient_name || ' ' || c.first_name || ' ' || c.last_name || ' ' || v.description || ' ' "
                                 "|| COALESCE(i.number, '')", request.args.get("q", ""))
        sql = f"""SELECT v.*, c.first_name AS c_first, c.last_name AS c_last, i.number AS inv_number
                  FROM visits v JOIN customers c ON c.id = v.customer_id LEFT JOIN invoices i ON i.id = v.invoice_id
                  WHERE (? = 1 OR v.invoice_id IS NULL){cond}
                  ORDER BY v.visit_date DESC, v.id DESC"""
        return list_page("visits.html", "_visit_rows.html", sql, (1 if show_all else 0, *words),
                         show_all=show_all, q=request.args.get("q", ""))

    def customer_label(c) -> str:
        name = f"{c['last_name']}, {c['first_name']}" if c["first_name"] else c["last_name"]
        return name + (f" ({c['city']})" if c["city"] else "")

    def visit_form_context(keep_customer=0):
        """Lists for the visit form. keep_customer: the customer of the visit being edited, even if deactivated meanwhile."""
        conn = db()
        labels, customers = set(), []
        for c in conn.execute("SELECT id, first_name, last_name, city FROM customers WHERE active=1 OR id=? "
                              "ORDER BY lower(last_name), lower(first_name), id", (keep_customer,)):
            label = customer_label(c)
            if label in labels:                          # two customers that look the same in the list: tell them apart
                label += f" #{c['id']}"
            labels.add(label)
            customers.append({"id": c["id"], "label": label})
        return dict(customers=customers, names=billing.patient_suggestions(conn),
                    services=conn.execute("SELECT * FROM services WHERE active=1 ORDER BY name").fetchall())

    @app.get("/besuche/neu")
    def visit_new():
        return render_template("visit_new.html", default_date=request.args.get("date") or today(),
                               selected_customer=request.args.get("customer", ""), patient=request.args.get("patient", ""),
                               **visit_form_context())

    @app.post("/besuche")
    def visit_create():
        f = request.form
        again = dict(date=f.get("date", ""), customer=f.get("customer", ""), patient=f.get("patient", ""))
        try:
            billing.add_visit(db(), int(f.get("customer") or 0), f.get("patient", ""), f.get("date", ""),
                              int(f["service"]) if f.get("service") else None, money("amount"), f.get("description", ""))
        except (BillingError, ValueError) as e:
            flash(str(e), "error")
            return redirect(url_for("visit_new", **again))
        flash("Besuch gespeichert.", "ok")
        if f.get("again"):
            return redirect(url_for("visit_new", **again))
        return redirect(url_for("visits"))

    @app.route("/besuche/<int:vid>", methods=["GET", "POST"])
    def visit_edit(vid):
        conn = db()
        v = conn.execute("""SELECT v.*, c.first_name AS c_first, c.last_name AS c_last, i.number AS inv_number FROM visits v
                            JOIN customers c ON c.id=v.customer_id LEFT JOIN invoices i ON i.id=v.invoice_id
                            WHERE v.id=?""", (vid,)).fetchone()
        if not v:
            abort(404)
        if request.method == "POST":
            f = request.form
            try:
                billing.update_visit(conn, vid, f.get("date", ""), money("amount"), f.get("description", ""),
                                     customer_id=int(f.get("customer") or 0), patient_name=f.get("patient", ""),
                                     service_id=int(f["service"]) if f.get("service") else None)
                flash("Besuch geändert.", "ok")
                return redirect(url_for("visits"))
            except (BillingError, ValueError) as e:
                flash(str(e), "error")
        return render_template("visit_edit.html", v=v, **visit_form_context(v["customer_id"]))

    @app.post("/besuche/<int:vid>/loeschen")
    def visit_delete(vid):
        try:
            billing.delete_visit(db(), vid)
            flash("Besuch gelöscht.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("visits"))

    # ------------------------------------------------------------------ customers
    @app.get("/kunden")
    def customers():
        conn = db()
        show_all = request.args.get("alle") == "1"
        q = norm(request.args.get("q", ""))
        rows = []
        for c in conn.execute("SELECT * FROM customers ORDER BY lower(last_name), lower(first_name)"):
            if not c["active"] and not show_all:
                continue
            pats = billing.customer_patients(conn, c["id"])
            if q and q not in norm(" ".join([c["first_name"], c["last_name"], c["city"]] + [p[0] for p in pats])):
                continue
            rows.append({"c": c, "patients": pats, "blocker": billing.customer_blocker(conn, c["id"]),
                         "n_inv": conn.execute("SELECT COUNT(*) FROM invoices WHERE customer_id=?", (c["id"],)).fetchone()[0]})
        return render_template("customers.html", rows=rows, q=request.args.get("q", ""), show_all=show_all)

    @app.route("/kunden/neu", methods=["GET", "POST"])
    def customer_new():
        if request.method == "POST":
            try:
                cid = billing.save_customer(db(), None, request.form)
                flash("Kunde gespeichert.", "ok")
                return redirect(url_for("customer_edit", cid=cid))
            except BillingError as e:
                flash(str(e), "error")
        return render_template("customer_form.html", c=request.form if request.method == "POST" else {}, new=True)

    @app.route("/kunden/<int:cid>", methods=["GET", "POST"])
    def customer_edit(cid):
        conn = db()
        c = conn.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if not c:
            abort(404)
        c = dict(c)
        if request.method == "POST":
            try:
                billing.save_customer(conn, cid, request.form)
                flash("Änderungen gespeichert.", "ok")
                return redirect(url_for("customers"))
            except BillingError as e:
                flash(str(e), "error")
                c = dict(request.form, id=cid, active=c["active"])
        invoices = [d for d in billing.invoice_overview(conn, today()) if d["customer_id"] == cid]
        return render_template("customer_form.html", c=c, cid=cid, patients=billing.customer_patients(conn, cid),
                               invoices=invoices, new=False, blocker=billing.customer_blocker(conn, cid))

    @app.post("/kunden/<int:cid>/archivieren")
    def customer_archive(cid):
        conn = db()
        with conn:
            cur = conn.execute("SELECT active FROM customers WHERE id=?", (cid,)).fetchone()
            if cur:
                conn.execute("UPDATE customers SET active=? WHERE id=?", (0 if cur["active"] else 1, cid))
        flash("Kunde deaktiviert." if cur and cur["active"] else "Kunde wieder aktiviert.", "ok")
        return redirect(safe_next(url_for("customers")))

    @app.post("/kunden/<int:cid>/loeschen")
    def customer_delete(cid):
        try:
            billing.delete_customer(db(), cid)
            flash("Kunde gelöscht.", "ok")
            return redirect(url_for("customers"))
        except BillingError as e:
            flash(str(e), "error")
            return redirect(safe_next(url_for("customer_edit", cid=cid)))

    # ------------------------------------------------------------------ invoice run
    @app.route("/rechnungslauf", methods=["GET", "POST"])
    def invoice_run():
        conn = db()
        if request.method == "POST":
            ids = [int(x) for x in request.form.getlist("customer")]
            if not ids:
                flash("Bitte mindestens einen Kunden auswählen.", "error")
                return redirect(url_for("invoice_run"))
            try:
                created = billing.issue_invoices(conn, ids, request.form.get("invoice_date") or today(),
                                                 app.config["DATA_DIR"])
            except (BillingError, ValueError) as e:
                flash(str(e), "error")
                return redirect(url_for("invoice_run"))
            flash(f"{len(created)} Rechnung(en) erstellt.", "ok")
            return redirect(url_for("sending"))
        return render_template("run.html", groups=billing.unbilled_groups(conn), default_date=today())

    # ------------------------------------------------------------------ invoices
    @app.get("/rechnungen")
    def invoices():
        flt = request.args.get("status", "offen")
        words = [w for w in (norm(x) for x in request.args.get("q", "").split()) if w]
        rows = billing.invoice_overview(db(), today())
        counts = {k: sum(1 for d in rows if d["state"] == k) for k in
                  ("zu_versenden", "offen", "ueberfaellig", "bezahlt", "abgeschrieben", "storniert")}
        if flt == "offen":
            rows = [d for d in rows if d["state"] in ("offen", "ueberfaellig")]
        elif flt != "alle":
            rows = [d for d in rows if d["state"] == flt]
        if words:                                           # every word must occur, in any order
            hay = lambda d: norm(" ".join([d["recipient"], d["number"], *d["patients"]]))
            rows = [d for d in rows if all(w in hay(d) for w in words)]
        # the state of an invoice depends on today's date and its payments, so the list is filtered here and then cut into pages
        offset = max(request.args.get("offset", 0, type=int), 0)
        return page_of("invoices.html", "_invoice_rows.html", rows[offset:offset + PAGE + 1], offset,
                       status=flt, q=request.args.get("q", ""), counts=counts)

    @app.get("/rechnungen/<int:iid>")
    def invoice(iid):
        conn = db()
        row = billing.get_overview_row(conn, iid, today())
        if not row:
            abort(404)
        return render_template(
            "invoice.html", inv=row, lines=billing.get_lines(conn, iid),
            payments=conn.execute("""SELECT p.*, (SELECT SUM(g.amount_cents) FROM payments g WHERE g.group_id = p.group_id) AS group_total,
                         (SELECT COUNT(*) FROM payments g WHERE g.group_id = p.group_id) AS group_n
                                     FROM payments p WHERE p.invoice_id=? ORDER BY p.pay_date, p.id""", (iid,)).fetchall(),
            events=conn.execute("SELECT * FROM events WHERE invoice_id=? ORDER BY id DESC", (iid,)).fetchall())

    @app.get("/rechnungen/<int:iid>/pdf")
    def invoice_pdf(iid):
        inv = billing.get_invoice(db(), iid)
        if not inv:
            abort(404)
        return send_file(pdf_abs(inv), mimetype="application/pdf", download_name=Path(inv["pdf_path"]).name)

    @app.post("/rechnungen/<int:iid>/mail")
    def invoice_mail(iid):
        conn = db()
        inv = billing.get_invoice(conn, iid)
        if not inv:
            abort(404)
        try:
            mailer.open_draft(inv, pdf_abs(inv), get_settings(conn), app.config["DATA_DIR"])
            billing.mark_draft_opened(conn, iid)
            flash("E-Mail-Entwurf geöffnet. Bitte abschicken und danach hier „Versendet“ bestätigen.", "ok")
        except mailer.MailError as e:
            flash(str(e), "error")
        return redirect(safe_next(url_for("invoice", iid=iid)))

    @app.post("/rechnungen/<int:iid>/versendet")
    def invoice_sent(iid):
        try:
            conn = db()
            inv = billing.get_invoice(conn, iid)
            billing.mark_sent(conn, iid, request.form.get("via") or inv["delivery"])
            flash("Als versendet gespeichert.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(safe_next(url_for("invoice", iid=iid)))

    @app.post("/rechnungen/<int:iid>/zustellung")
    def invoice_delivery(iid):
        try:
            billing.set_delivery(db(), iid, request.form.get("delivery", "post"), request.form.get("email", ""))
            flash("Versandweg geändert.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("invoice", iid=iid))

    @app.post("/rechnungen/<int:iid>/stornieren")
    def invoice_cancel(iid):
        try:
            billing.cancel_invoice(db(), iid, request.form.get("reason", ""))
            flash("Rechnung storniert. Die Besuche sind wieder frei und können neu abgerechnet werden.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("invoice", iid=iid))

    @app.post("/rechnungen/<int:iid>/ausbuchen")
    def invoice_write_off(iid):
        try:
            billing.write_off(db(), iid, request.form.get("reason", ""))
            flash("Die Forderung wurde ausgebucht. Sie zählt nicht mehr als offen; geht später doch noch Geld ein, "
                  "wird die Rechnung beim Buchen der Zahlung wieder als bezahlt geführt.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("invoice", iid=iid))

    @app.post("/rechnungen/<int:iid>/ausbuchen/zurueck")
    def invoice_undo_write_off(iid):
        try:
            billing.undo_write_off(db(), iid)
            flash("Ausbuchung zurückgenommen - die Rechnung ist wieder offen.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("invoice", iid=iid))

    @app.post("/rechnungen/<int:iid>/notiz")
    def invoice_note(iid):
        try:
            billing.add_note(db(), iid, request.form.get("text", ""))
            flash("Notiz gespeichert.", "ok")
        except BillingError as e:
            flash(str(e), "error")
        return redirect(url_for("invoice", iid=iid))

    @app.post("/zahlungen/<int:pid>/loeschen")
    def payment_delete(pid):
        billing.delete_payment(db(), pid)
        flash("Zahlung entfernt.", "ok")
        return redirect(safe_next(url_for("payments")))

    # ------------------------------------------------------------------ sending
    @app.get("/versand")
    def sending():
        rows = [d for d in billing.invoice_overview(db(), today()) if d["state"] == "zu_versenden"]
        rows.sort(key=lambda d: d["number"])
        return render_template("send.html", emails=[d for d in rows if d["delivery"] == "email"],
                               letters=[d for d in rows if d["delivery"] == "post"])

    @app.post("/versand/briefe")
    def print_letters():
        conn = db()
        ids = [int(x) for x in request.form.getlist("invoice")]
        invs = [billing.get_invoice(conn, i) for i in ids]
        invs = sorted([i for i in invs if i], key=lambda i: i["number"])
        if not invs:
            flash("Bitte mindestens einen Brief auswählen.", "error")
            return redirect(url_for("sending"))
        data_bytes = pdfmod.merge_pdfs([pdf_abs(i) for i in invs])
        return send_file(io.BytesIO(data_bytes), mimetype="application/pdf",
                         download_name=f"Briefe-{today()}.pdf")

    @app.post("/versand/markieren")
    def mark_many():
        conn = db()
        n = 0
        for raw in request.form.getlist("invoice"):
            try:
                inv = billing.get_invoice(conn, int(raw))
                billing.mark_sent(conn, inv["id"], inv["delivery"])
                n += 1
            except (BillingError, TypeError, ValueError):
                continue
        flash(f"{n} Rechnung(en) als versendet gespeichert." if n else "Nichts ausgewählt.", "ok" if n else "error")
        return redirect(url_for("sending"))

    # ------------------------------------------------------------------ payments & bank import
    @app.get("/zahlungen")
    def payments():
        cond, words = search_sql("i.number || ' ' || i.recipient_first || ' ' || i.recipient_last || ' ' || p.payer || ' ' || "
                                 "p.reference || ' ' || p.note", request.args.get("q", ""))
        sql = f"""SELECT p.*, i.number, i.id AS inv_id, i.recipient_last, i.recipient_first,
                         (SELECT SUM(g.amount_cents) FROM payments g WHERE g.group_id = p.group_id) AS group_total,
                         (SELECT COUNT(*) FROM payments g WHERE g.group_id = p.group_id) AS group_n
                  FROM payments p JOIN invoices i ON i.id = p.invoice_id
                  WHERE 1 = 1{cond}
                  ORDER BY p.pay_date DESC, p.id DESC"""
        return list_page("payments.html", "_payment_rows.html", sql, words, q=request.args.get("q", ""))

    @app.route("/zahlungen/neu", methods=["GET", "POST"])
    def payment_new():
        conn = db()
        f = request.form if request.method == "POST" else {}
        if request.method == "POST":
            try:
                iid = int(f.get("invoice") or 0)
                if not iid:
                    raise BillingError("Bitte wählen Sie die Rechnung aus.")
                billing.add_payment(conn, iid, f.get("date") or today(), money("amount"), "manual", note=f.get("note", ""))
                flash("Zahlung gebucht.", "ok")
                return redirect(url_for("payments"))
            except (BillingError, ValueError) as e:
                flash(str(e), "error")
        open_ = [d for d in billing.invoice_overview(conn, today()) if d["state"] in ("zu_versenden", "offen", "ueberfaellig", "abgeschrieben")]
        open_.sort(key=lambda d: d["number"], reverse=True)
        return render_template("payment_new.html", f=f, invoices=open_, default_date=today(),
                               selected=f.get("invoice") or request.args.get("rechnung", ""))

    @app.route("/zahlungen/sammel", methods=["GET", "POST"])
    def payment_split():
        """One transfer for several invoices: pick the invoices and say how much goes to each (also for a CSV bank row)."""
        conn = db()
        f = request.form if request.method == "POST" else request.args
        token = f.get("token", "")
        row = None
        if token:
            if not re.fullmatch(r"[0-9a-f]{16}", token):
                abort(400)
            tmp = app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv"
            try:
                row = bank.parse_bank_csv(tmp.read_bytes())[f.get("zeile", type=int)]
            except (OSError, IndexError, TypeError, bank.BankCsvError):
                flash("Die Importdaten sind abgelaufen - bitte die CSV-Datei erneut hochladen.", "error")
                return redirect(url_for("bank_import"))
        pending = [int(x) for x in (f.get("weitere") or "").split(",") if x.strip().isdigit()]

        def after_booking():
            """Next bank row that waits for its distribution, else back to the list."""
            if pending:
                return redirect(url_for("payment_split", token=token, zeile=pending[0],
                                        weitere=",".join(str(x) for x in pending[1:]) or None))
            if token:
                (app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv").unlink(missing_ok=True)
            return redirect(url_for("payments"))

        if row and conn.execute("SELECT 1 FROM payments WHERE bank_hash=?", (row["hash"],)).fetchone():
            flash("Dieser Zahlungseingang ist schon gebucht.", "info")
            return after_booking()
        entered = {}                                    # what was typed, so an error does not lose it
        if request.method == "POST":
            try:
                parts, rest = [], []
                for key in request.form:
                    if key.startswith("use_"):
                        iid = int(key[4:])
                        entered[iid] = request.form.get(f"amt_{iid}", "")
                        parts.append((iid, parse_eur(entered[iid]) if entered[iid].strip() else 0))
                        if request.form.get(f"rest_{iid}"):
                            rest.append(iid)
                total = row["amount_cents"] if row else money("total")
                billing.add_split_payment(conn, parts, total, request.form.get("date") or today(),
                                          "bank" if row else "manual", row["payer"] if row else "", row["reference"] if row else "",
                                          row["hash"] if row else None, request.form.get("note", ""), write_off_rest=rest)
                flash(f"Zahlung über {eur(total)} auf {len(parts)} Rechnung(en) verteilt.", "ok")
                return after_booking()
            except sqlite3.IntegrityError:
                flash("Dieser Zahlungseingang ist schon gebucht.", "info")
                return after_booking()
            except (BillingError, ValueError) as e:
                flash(str(e), "error")
        open_ = [d for d in billing.invoice_overview(conn, today()) if d["state"] in ("zu_versenden", "offen", "ueberfaellig", "abgeschrieben")]
        suggested = []
        if request.method == "GET":
            suggested = [int(x) for x in (f.get("rechnungen") or "").split(",") if x.strip().isdigit()]
            if row and not suggested:
                items, _ = _bank_items([row])
                suggested = items[0].get("split_ids") or []
        checked = set(entered) if entered else set(suggested)
        for d in open_:
            d["search"] = norm(" ".join([d["number"], d["recipient"], *d["patients"]]))
        open_.sort(key=lambda d: (d["id"] not in checked, d["number"]))                    # the chosen ones first, then oldest first
        return render_template("payment_split.html", invoices=open_, row=row, token=token, pending=pending, checked=checked,
                               entered=entered, f=request.form if request.method == "POST" else {}, default_date=today(),
                               zeile=f.get("zeile", ""))

    @app.route("/zahlungen/<int:pid>", methods=["GET", "POST"])
    def payment_edit(pid):
        conn = db()
        p = conn.execute("""SELECT p.*, i.number, i.id AS inv_id, i.recipient_last, i.recipient_first
                            FROM payments p JOIN invoices i ON i.id = p.invoice_id WHERE p.id=?""", (pid,)).fetchone()
        if not p:
            abort(404)
        if request.method == "POST":
            try:
                billing.update_payment(conn, pid, request.form.get("date", ""), money("amount"), request.form.get("note", ""))
                flash("Zahlung geändert.", "ok")
                return redirect(url_for("payments"))
            except (BillingError, ValueError) as e:
                flash(str(e), "error")
        return render_template("payment_edit.html", p=p, group=billing.group_parts(conn, p["group_id"]))

    def _bank_items(rows: list):
        """(items, open invoices): every bank row classified, with a suggested invoice or set of invoices."""
        conn = db()
        known = {r["bank_hash"] for r in conn.execute("SELECT bank_hash FROM payments WHERE bank_hash IS NOT NULL")}
        open_inv = billing.open_invoices(conn, today())
        names = {}
        for r in conn.execute("SELECT DISTINCT customer_id, patient_name FROM visits WHERE patient_name <> ''"):
            names.setdefault(r["customer_id"], []).append(r["patient_name"].split()[-1])        # last word = family name
        for r in conn.execute("SELECT id, last_name FROM customers"):
            names.setdefault(r["id"], []).append(r["last_name"])
        items = bank.suggest_matches(rows, open_inv, known, names)
        fints.flag_possible_duplicates(items, [dict(r) for r in conn.execute(
            """SELECT p.pay_date, p.amount_cents, p.payer || ' ' || p.reference || ' ' || p.note AS text, i.number
               FROM payments p LEFT JOIN invoices i ON i.id = p.invoice_id WHERE p.amount_cents > 0""")])
        for n, it in enumerate(items):
            it["idx"] = n          # position in the file: the form field 'sel_<idx>' refers to it
        return items, open_inv

    def _review(token: str, rows: list):
        items, open_inv = _bank_items(rows)
        return render_template(
            "bank_review.html", token=token, items=items, open_invoices=open_inv,
            n_dup=sum(1 for i in items if i["kind"] == "duplicate"),
            n_debit=sum(1 for i in items if i["kind"] == "debit"))

    @app.route("/zahlungen/import", methods=["GET", "POST"])
    def bank_import():
        if request.method == "POST":
            f = request.files.get("csv")
            if not f or not f.filename:
                flash("Bitte eine CSV-Datei auswählen.", "error")
                return redirect(url_for("bank_import"))
            raw = f.read()
            try:
                rows = bank.parse_bank_csv(raw)
            except bank.BankCsvError as e:
                flash(str(e), "error")
                return redirect(url_for("bank_import"))
            token = secrets.token_hex(8)
            tmp = app.config["DATA_DIR"] / "tmp"
            tmp.mkdir(exist_ok=True)
            fints.cleanup_tmp(tmp, time.time())                  # imports that were never confirmed
            (tmp / f"bank-{token}.csv").write_bytes(raw)
            return _review(token, rows)
        return render_template("bank_import.html", fetch=fints_web.fetch_card(db(), get_settings(db()), date.fromisoformat(today())))

    @app.get("/zahlungen/import/pruefen/<token>")
    def bank_review(token):
        """The review of a stored import (an uploaded CSV or the bookings fetched from the bank)."""
        if not re.fullmatch(r"[0-9a-f]{16}", token):
            abort(400)
        tmp = app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv"
        try:
            rows = bank.parse_bank_csv(tmp.read_bytes())
        except (OSError, bank.BankCsvError):
            flash("Die Importdaten sind abgelaufen - bitte erneut abrufen oder die CSV-Datei hochladen.", "error")
            return redirect(url_for("bank_import"))
        return _review(token, rows)

    @app.post("/zahlungen/import/buchen")
    def bank_book():
        conn = db()
        token = request.form.get("token", "")
        if not re.fullmatch(r"[0-9a-f]{16}", token):
            abort(400)
        tmp = app.config["DATA_DIR"] / "tmp" / f"bank-{token}.csv"
        if not tmp.exists():
            flash("Die Importdaten sind abgelaufen - bitte die CSV-Datei erneut hochladen.", "error")
            return redirect(url_for("bank_import"))
        rows = bank.parse_bank_csv(tmp.read_bytes())
        booked = ignored = 0
        split_rows = []
        for i, r in enumerate(rows):
            sel = request.form.get(f"sel_{i}", "")
            if not sel:
                continue
            try:
                if sel == "ignore":
                    billing.add_payment(conn, None, r["date"], r["amount_cents"], "bank", r["payer"], r["reference"],
                                        r["hash"], note="ignoriert")
                    ignored += 1
                elif sel == "split":                    # one transfer for several invoices: distributed on the next page
                    split_rows.append(i)
                else:
                    billing.add_payment(conn, int(sel), r["date"], r["amount_cents"], "bank", r["payer"],
                                        r["reference"], r["hash"])
                    booked += 1
            except sqlite3.IntegrityError:
                continue          # same bank row already imported
            except (BillingError, ValueError) as e:
                flash(f"Zeile {i + 1}: {e}", "error")
        known = {r["bank_hash"] for r in conn.execute("SELECT bank_hash FROM payments WHERE bank_hash IS NOT NULL")}
        left = [r["date"] for i, r in enumerate(rows)        # incoming rows left on "nicht buchen": a later fetch asks for them again
                if r["amount_cents"] > 0 and not request.form.get(f"sel_{i}") and r["hash"] not in known]
        fints.mark_done(conn, token, min(left) if left else "")
        if booked or ignored or not split_rows:
            flash(f"{booked} Zahlung(en) gebucht, {ignored} Zeile(n) ignoriert.", "ok")
        if split_rows:                                  # the file stays until the last of these rows is distributed
            return redirect(url_for("payment_split", token=token, zeile=split_rows[0],
                                    weitere=",".join(str(x) for x in split_rows[1:]) or None))
        tmp.unlink(missing_ok=True)
        return redirect(url_for("payments"))

    fints_web.register(app, db, today)

    # ------------------------------------------------------------------ settings & backup
    @app.route("/einstellungen", methods=["GET", "POST"])
    def settings():
        conn = db()
        if request.method == "POST":
            values = {k: request.form.get(k, "") for k in SETTING_KEYS}
            if not values["payment_days"].strip().isdigit():
                flash("Zahlungsfrist muss eine Zahl sein.", "error")
            else:
                set_settings(conn, values)
                flash("Einstellungen gespeichert.", "ok")
                return redirect(url_for("settings"))
        return render_template(
            "settings.html", s=get_settings(conn),
            services=conn.execute("SELECT * FROM services ORDER BY active DESC, name").fetchall(),
            data_dir=str(app.config["DATA_DIR"]),
            backups=sorted((app.config["DATA_DIR"] / "backups").glob("*"), reverse=True)[:5])

    @app.post("/einstellungen/leistung")
    def service_save():
        conn = db()
        f = request.form
        try:
            name, price = f.get("name", "").strip(), parse_eur(f.get("price") or "0")
            if not name:
                raise BillingError("Name fehlt.")
            with conn:
                if f.get("id"):
                    conn.execute("UPDATE services SET name=?, price_cents=?, active=? WHERE id=?",
                                 (name, price, 1 if f.get("active") else 0, int(f["id"])))
                else:
                    conn.execute("INSERT INTO services(name, price_cents) VALUES (?,?)", (name, price))
            flash("Leistung gespeichert.", "ok")
        except (BillingError, ValueError, sqlite3.IntegrityError) as e:
            flash(str(e) if not isinstance(e, sqlite3.IntegrityError) else "Diese Leistung gibt es schon.", "error")
        return redirect(url_for("settings"))

    @app.get("/logo")
    def logo():
        if not logo_file().exists():
            abort(404)
        return send_file(logo_file(), mimetype="image/png", max_age=0)

    @app.post("/einstellungen/logo")
    def logo_upload():
        f = request.files.get("logo")
        data = f.read(3 * 1024 * 1024 + 1) if f else b""
        try:
            if not data:
                raise ValueError("Bitte eine Datei auswählen.")
            if len(data) > 3 * 1024 * 1024:
                raise ValueError("Die Datei ist zu groß (höchstens 3 MB).")
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Bitte eine PNG-Datei auswählen (am besten mit transparentem Hintergrund).")
            from PIL import Image                          # reportlab needs Pillow anyway
            Image.open(io.BytesIO(data)).verify()
        except Exception as e:                             # not a readable picture
            flash(str(e) if isinstance(e, ValueError) else "Diese Datei ist kein gültiges PNG-Bild.", "error")
            return redirect(url_for("settings"))
        tmp = logo_file().with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(logo_file())
        flash("Logo gespeichert. Es erscheint ab der nächsten Rechnung auf dem Briefkopf.", "ok")
        return redirect(url_for("settings"))

    @app.post("/einstellungen/logo/entfernen")
    def logo_remove():
        logo_file().unlink(missing_ok=True)
        flash("Logo entfernt.", "ok")
        return redirect(url_for("settings"))

    @app.post("/einstellungen/backup")
    def make_backup():
        path = backup.full_backup(db(), app.config["DATA_DIR"])
        flash(f"Sicherung erstellt: {path}", "ok")
        return redirect(url_for("settings"))

    return app
