"""Seiten für den Bankabruf per FinTS: Einrichtung, Test, Abruf mit PIN / TAN / Freigabe, Übergabe an die Prüfung der Zahlungen."""
from __future__ import annotations

import re
import time
from datetime import date
from urllib.parse import quote

from flask import flash, jsonify, redirect, render_template, request, url_for

from . import fints
from .db import get_settings, set_settings

BASE = "/zahlungen/import/fints"


def mask_key(key: str) -> str:
    key = (key or "").strip()
    return key[:4] + "…" + key[-4:] if len(key) >= 10 else ("…" if key else "")


def fetch_card(db, settings: dict, today: date) -> dict:
    """Was die Karte „Von der Bank abrufen“ auf der Bankimport-Seite zeigt."""
    cfg = fints.service_cfg(settings)
    out = {"configured": cfg is not None, "why": fints.ready(cfg) if cfg else "", "conns": []}
    for c in fints.all_conns(db):
        acc = fints.stored(c)
        on = [a for a in acc if a.get("on")]
        last = max((fints.since(a, today)["last"] for a in on), default="")
        out["conns"].append({"c": c, "known": bool(acc), "on": on, "last": last, "needs_test": c["tan_mode"] is None})
    return out


def register(app, db, today_fn):
    def cfg():
        return fints.service_cfg(get_settings(db()))

    def today() -> date:
        return date.fromisoformat(today_fn())

    def conn_or_404(cid: int):
        c = fints.get_conn(db(), cid)
        if not c:
            flash("Die Verbindung wurde nicht gefunden.", "error")
        return c

    def back():
        return redirect(url_for("fints_overview"))

    # ------------------------------------------------------------------ Übersicht und Dienst
    @app.get(BASE)
    def fints_overview():
        c = cfg()
        st = fints.status(c)
        why = "" if st["ok"] else st["error"]
        if st["ok"] and st["problems"]:
            why = "Der FinTS-Dienst ist noch nicht bereit: " + " ".join(st["problems"])
        blocks = fints.blocks(c) if st["ok"] else {}
        conns = [{"c": r, "acc": fints.stored(r), "blk": blocks.get(r["remote_id"]) if r["remote_id"] else None}
                 for r in fints.all_conns(db())]
        s = get_settings(db())
        return render_template("fints.html", days=fints.TEST_DAYS, st=st, why=why, conns=conns, url=s.get("fints_url", ""),
                               key_mask=mask_key(s.get("fints_key", "")), hhmm=lambda t: time.strftime("%H:%M", time.localtime(t)))

    @app.post(BASE + "/dienst")
    def fints_service_save():
        s = get_settings(db())
        url = request.form.get("url", "").strip().rstrip("/")
        key = request.form.get("key", "").strip() or s.get("fints_key", "")     # leer lassen = Schlüssel behalten
        if not url:
            set_settings(db(), {"fints_url": "", "fints_key": ""})
            flash("Der FinTS-Dienst wurde entfernt.", "ok")
            return back()
        why = fints.ready({"url": url, "key": key or "-"})
        if why:
            flash(why, "error")
            return back()
        if not key:
            flash("Geben Sie auch den API-Schlüssel ein.", "error")
            return back()
        set_settings(db(), {"fints_url": url, "fints_key": key})
        flash("Gespeichert.", "ok")
        return back()

    @app.get(BASE + "/banksuche")
    def fints_bank_search():
        q = request.args.get("q", "")[:100]
        r = fints.api(cfg(), "GET", "/v1/banks?q=" + quote(q), None, 8)
        if r["status"] != 200 or not r["json"]:
            return jsonify(error="service"), 502
        rows = [{"blz": str(b.get("blz") or ""), "name": str(b.get("name") or ""), "city": str(b.get("city") or ""),
                 "url": str(b.get("url") or "")} for b in r["json"].get("banks") or []]
        resp = jsonify(q=q, exact=bool(r["json"].get("exact")), rows=rows)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ------------------------------------------------------------------ Verbindungen
    @app.get(BASE + "/verbindung/<int:cid>")
    def fints_form(cid):
        c = fints.get_conn(db(), cid) if cid else None
        if cid and not c:
            flash("Die Verbindung wurde nicht gefunden.", "error")
            return back()
        st = fints.status(cfg())
        return render_template("fints_form.html", c=c or {"name": "", "bank_code": "", "url": "", "user_id": ""}, cid=cid,
                               has_list=st["ok"] and st["n"] > 0, f=request.args)

    @app.post(BASE + "/verbindung/<int:cid>")
    def fints_save(cid):
        old = fints.get_conn(db(), cid) if cid else None
        code = request.form.get("bank_code", "")
        blz = fints.blz_of(code)                                   # statt der Bankleitzahl geht auch eine IBAN
        v = {"name": request.form.get("name", "").strip(), "bank_code": blz or re.sub(r"\s+", "", code),
             "url": request.form.get("url", "").strip(), "user_id": request.form.get("user_id", "").strip()}
        c = cfg()
        ok = fints.ready(c) == ""
        why = ""
        if not v["name"]:
            why = "Geben Sie einen Namen für diese Verbindung ein."
        elif not re.fullmatch(r"\d{8}", v["bank_code"]):
            why = "Die Bankleitzahl hat 8 Ziffern."
        if not why and not v["url"]:                               # Adresse leer gelassen: über die Bankleitzahl suchen
            v["url"] = fints.url_for_blz(c, v["bank_code"]) if ok else ""
            if not v["url"]:
                why = (f"Die Bankenliste enthält für die Bankleitzahl {v['bank_code']} keine FinTS-Adresse. Geben Sie die Adresse selbst ein."
                       if ok and fints.status(c)["n"] > 0 else "Geben Sie die FinTS-Adresse Ihrer Bank ein.")
        if not why and not re.fullmatch(r"https://\S+", v["url"], re.I):
            why = "Die FinTS-Adresse muss mit https:// beginnen."
        if not why and not v["user_id"]:
            why = "Geben Sie die Benutzerkennung Ihres Online-Bankings ein."
        if why:
            flash(why, "error")
            return redirect(url_for("fints_form", cid=cid, **{k: x for k, x in v.items() if x}))
        rid = int(old["remote_id"]) if old and old["remote_id"] else 0
        if ok:                                                     # der Dienst prüft die Angaben ebenfalls und führt eine eigene Kopie
            if rid:
                r = fints.api(c, "PATCH", f"/v1/connections/{rid}", v, 15)
                if r["status"] == 404:
                    rid = 0
                elif r["status"] != 200:                           # die beiden Kopien dürfen nie auseinanderlaufen
                    flash(fints.invalid_text((r["json"] or {}).get("error") or {}, v["bank_code"]) if r["status"] == 422 else fints.api_text(r), "error")
                    return redirect(url_for("fints_form", cid=cid))
            if not rid:
                extra = {k: x for k, x in fints.conn_fields(old).items() if k not in v} if old else {}
                r = fints.api(c, "POST", "/v1/connections", {**v, **extra}, 15)
                if r["status"] == 201 and r["json"]:
                    rid = int(r["json"]["id"])
                elif r["status"] == 422:
                    flash(fints.invalid_text((r["json"] or {}).get("error") or {}, v["bank_code"]), "error")
                    return redirect(url_for("fints_form", cid=cid))
                # jede andere Störung: hier wird trotzdem gespeichert, beim ersten Gebrauch legt der Dienst sie an
        with db() as conn:
            if old:
                conn.execute("UPDATE fints_conn SET name=?, bank_code=?, url=?, user_id=?, remote_id=? WHERE id=?",
                             (v["name"], v["bank_code"], v["url"], v["user_id"], rid or None, cid))
            else:
                conn.execute("INSERT INTO fints_conn(name, bank_code, url, user_id, remote_id) VALUES (?,?,?,?,?)",
                             (v["name"], v["bank_code"], v["url"], v["user_id"], rid or None))
        flash("Verbindung gespeichert.", "ok")
        return back()

    @app.post(BASE + "/verbindung/<int:cid>/loeschen")
    def fints_delete(cid):
        c = fints.get_conn(db(), cid)
        if c and c["remote_id"] and fints.ready(cfg()) == "":
            fints.api(cfg(), "DELETE", f"/v1/connections/{int(c['remote_id'])}", None, 10)   # eine zurückbleibende Kopie ist harmlos
        with db() as conn:
            conn.execute("DELETE FROM fints_conn WHERE id=?", (cid,))
        flash("Verbindung gelöscht.", "ok")
        return back()

    @app.post(BASE + "/verbindung/<int:cid>/tan-neu")
    def fints_reset_tan(cid):
        c = conn_or_404(cid)
        if not c:
            return back()
        if c["remote_id"] and fints.ready(cfg()) == "":
            r = fints.api(cfg(), "PATCH", f"/v1/connections/{int(c['remote_id'])}", {"tan_mode": None}, 10)
            if r["status"] not in (200, 404):
                flash(fints.api_text(r), "error")
                return back()
        with db() as conn:
            conn.execute("UPDATE fints_conn SET tan_mode=NULL, tan_medium=NULL, tan_name=NULL WHERE id=?", (cid,))
        flash("Das TAN-Verfahren wird beim nächsten Test neu gewählt.", "ok")
        return back()

    @app.post(BASE + "/verbindung/<int:cid>/entsperren")
    def fints_unblock(cid):
        c = conn_or_404(cid)
        if not c:
            return back()
        why = fints.ready(cfg())
        if why:
            flash(why, "error")
            return back()
        if c["remote_id"]:
            r = fints.api(cfg(), "DELETE", f"/v1/connections/{int(c['remote_id'])}/block", None, 10)
            if r["status"] not in (200, 404):
                flash(fints.api_text(r), "error")
                return back()
        flash("Die Sperre wurde aufgehoben. Prüfen Sie die PIN sorgfältig, bevor Sie es noch einmal versuchen.", "ok")
        return back()

    @app.post(BASE + "/verbindung/<int:cid>/pruefen")
    def fints_ping(cid):
        c = conn_or_404(cid)
        if not c:
            return back()
        why = fints.ready(cfg())
        if why:
            flash(why, "error")
            return back()
        cd = dict(c)
        bad = fints.remote(db(), cfg(), cd)
        if bad:
            flash(fints.api_text(bad), "error")
            return back()
        r = fints.api(cfg(), "POST", f"/v1/connections/{int(cd['remote_id'])}/ping", None, 40)
        if r["status"] != 200 or not r["json"] or "reachable" not in r["json"]:
            flash(fints.api_text(r), "error")
        elif r["json"]["reachable"]:
            flash(f"Der Server hat geantwortet (HTTP-Status {int(r['json'].get('http_status') or 0)}) und sein Zertifikat ist vertrauenswürdig. Die Adresse ist erreichbar.", "ok")
        else:
            head, msg, hint = fints.error_text(r["json"].get("error") or {}, c["url"])
            flash(" ".join(x for x in (head, hint, msg) if x), "error")
        return back()

    @app.post(BASE + "/verbindung/<int:cid>/konten")
    def fints_accounts(cid):
        c = conn_or_404(cid)
        if not c:
            return back()
        on = set(request.form.getlist("on"))
        acc = fints.stored(c)
        for a in acc:
            a["on"] = a["key"] in on
            label = request.form.get("label_" + a["key"], "").strip()
            if label:
                a["label"] = label[:60]
        fints.save_stored(db(), cid, acc)
        flash("Konten gespeichert.", "ok")
        return back()

    # ------------------------------------------------------------------ Ablauf: Test und Abruf
    def show(view, run=None):
        return redirect(url_for("fints_run_page", rid=fints.run_new(view, run)))

    def finish(view, run=None):
        """Eine fertige Ansicht: ein fertiger Abruf geht gleich weiter zur Prüfung, alles andere wird als Seite gezeigt."""
        if view["kind"] == "accounts":
            flash((f"Die Bank nennt {view['n']} Konto{'en' if view['n'] != 1 else ''}. Setzen Sie unten bei den Konten, die importiert werden sollen, ein Häkchen und rufen Sie dann erneut ab."
                   if view["n"] else "Die Bank hat für diesen Benutzer keine Konten genannt."), "info" if view["n"] else "error")
            return back()
        if view["kind"] == "staged":
            for m in view["errs"]:
                flash(m, "error")
            for m in view["msgs"]:
                flash(m, "info")
            return redirect(url_for("bank_review", token=view["token"]) if view["token"] else url_for("bank_import"))
        return show(view, run)

    def start_run(cid: int, mode: str):
        c = fints.get_conn(db(), cid)
        fetch = mode == "fetch"
        target = url_for("bank_import") if fetch else url_for("fints_overview")
        if not c:
            flash("Die Verbindung wurde nicht gefunden.", "error")
            return redirect(target)
        key = cfg()
        why = fints.ready(key)
        if why:
            flash(why, "error")
            return redirect(target)
        pin = request.form.get("pin", "")
        if not pin:
            flash("Geben Sie Ihre Bank-PIN ein.", "error")
            return redirect(target)
        S = {"conn": cid, "mode": mode, "sel": [], "meta": {}, "from": ""}
        if fetch:
            if c["tan_mode"] is None:
                flash("Führen Sie zuerst den Test für diese Verbindung aus. Dabei wird auch das TAN-Verfahren gewählt.", "error")
                return redirect(url_for("fints_overview"))
            frm = request.form.get("from", "").strip()
            if frm:
                try:
                    ok = date.fromisoformat(frm) <= today()
                except ValueError:
                    ok = False
                if not ok:
                    flash("Geben Sie ein gültiges Startdatum ein, das nicht in der Zukunft liegt, oder lassen Sie das Feld leer.", "error")
                    return redirect(target)
                S["from"] = frm
            for a in fints.stored(c):
                if a.get("on"):
                    S["sel"].append(a["key"])
                    S["meta"][a["key"]] = {"label": a["label"], "from": fints.since(a, today())["from"]}
        body = fints.request_body(mode, pin, S["sel"], S["meta"], S["from"], today())
        cd = dict(c)
        tm, md = request.form.get("tan_mode", "").strip(), request.form.get("tan_medium", "").strip()
        if tm.isdigit():                                            # Verfahren (und Gerät) wählt man einmal, der Dienst merkt es sich
            body["tan_mode"] = int(tm)
        if md:
            body["tan_medium"] = md
        r = fints.start(db(), key, cd, body)
        view, run = fints.handle(db(), key, cd, S, r, app.config["DATA_DIR"], today())
        return finish(view, run)

    @app.post(BASE + "/verbindung/<int:cid>/test")
    def fints_test(cid):
        return start_run(cid, "test")

    @app.post(BASE + "/verbindung/<int:cid>/abruf")
    def fints_fetch(cid):
        return start_run(cid, "fetch")

    @app.post(BASE + "/lauf/<int:cid>/weiter")          # nach der Wahl von TAN-Verfahren / Gerät: derselbe Lauf noch einmal, jetzt mit Wahl
    def fints_again(cid):
        mode = "fetch" if request.form.get("mode") == "fetch" else "test"
        return start_run(cid, mode)

    @app.get(BASE + "/lauf/<rid>")
    def fints_run_page(rid):
        r = fints.run_get(rid)
        if not r:
            return render_template("fints_lauf.html", v=None, rid=rid)
        return render_template("fints_lauf.html", v=r["view"], rid=rid, hhmm=lambda t: time.strftime("%H:%M", time.localtime(t)),
                               money=lambda cents: f"{cents / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €")

    def step(rid: str, decoupled: bool):
        r = fints.run_get(rid)
        run = r["run"] if r else None
        gone = "Es wartet nichts mehr auf eine TAN. Beginnen Sie von vorn."
        if not run or time.time() > run["expires"]:
            fints.run_drop(rid)
            flash(gone, "error")
            return back()
        S = run["S"]
        c = fints.get_conn(db(), int(S["conn"]))
        key = cfg()
        if not c or fints.ready(key):
            flash(fints.ready(key) or "Die Verbindung wurde nicht gefunden.", "error")
            return back()
        pin, tan = request.form.get("pin", ""), request.form.get("tan", "").strip()
        if not pin or (not decoupled and not tan):
            flash("Geben Sie Ihre Bank-PIN ein." if decoupled else "Geben Sie Ihre Bank-PIN und die TAN ein.", "error")
            return redirect(url_for("fints_run_page", rid=rid))
        sid = quote(str(run["sid"]), safe="")
        resp = (fints.api(key, "POST", f"/v1/sessions/{sid}/poll", {"pin": pin}, 270) if decoupled
                else fints.api(key, "POST", f"/v1/sessions/{sid}/tan", {"pin": pin, "tan": tan}, 270))
        code = ((resp["json"] or {}).get("error") or {}).get("code")
        if (resp["status"] == 404 and code == "session_not_found") or (resp["status"] == 409 and code == "wrong_step"):
            fints.run_drop(rid)
            flash(gone, "error")
            return back()
        cd = dict(c)
        view, nxt = fints.handle(db(), key, cd, S, resp, app.config["DATA_DIR"], today())
        fints.run_drop(rid)
        return finish(view, nxt)

    @app.post(BASE + "/lauf/<rid>/tan")
    def fints_tan(rid):
        return step(rid, False)

    @app.post(BASE + "/lauf/<rid>/freigabe")
    def fints_confirm(rid):
        return step(rid, True)

    @app.post(BASE + "/lauf/<rid>/abbrechen")
    def fints_cancel(rid):
        r = fints.run_get(rid)
        run = r["run"] if r else None
        fetch = bool(r and r["view"].get("mode") == "fetch")
        if run and run.get("sid") and fints.ready(cfg()) == "":
            fints.api(cfg(), "DELETE", f"/v1/sessions/{quote(str(run['sid']), safe='')}", None, 10)    # gibt die Verbindung im Dienst frei
        fints.run_drop(rid)
        flash("Abruf abgebrochen." if fetch else "Test abgebrochen.", "ok")
        return redirect(url_for("bank_import") if fetch else url_for("fints_overview"))
