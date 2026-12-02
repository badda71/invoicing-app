"""Kontoumsätze per FinTS abrufen (Client für den separaten FinTS-Dienst).

Dieses Programm spricht nicht selbst mit der Bank. Es nutzt den „FinTS-Dienst“ (github.com/badda71/FinTS-service-api-wrapper),
einen kleinen eigenen Webdienst, der die FinTS-Bibliothek enthält und die Bankverbindungen verwaltet. Hier werden nur seine
Adresse und der API-Schlüssel gebraucht (Einstellung, nie im Programm-Repository).

Die Bank-PIN wird nirgends gespeichert und nirgends protokolliert: sie wird bei jedem Test/Abruf (und noch einmal bei der TAN)
eingegeben und nur für diese eine Anfrage an den Dienst gereicht. Der Dienst ist nur lesend (Konten und Umsätze).

Gespeichert wird hier: die Verbindungen (Name, Bankleitzahl, Benutzerkennung), die gewählten Konten und der Verlauf der Abrufe.
Die abgerufenen Umsätze werden als CSV im selben Format wie ein Online-Banking-Export abgelegt und gehen durch dieselbe Prüfung
(Zuordnung zu Rechnungen, Sammelzahlungen, Doppelte erkennen) wie ein CSV-Import. Gebucht wird erst nach der Bestätigung.
"""
from __future__ import annotations

import csv
import io
import json
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlsplit

from . import bank

TEST_DAYS = 30        # so weit zurück fragt der Test nach Umsätzen
MAX_TEST_ACCOUNTS = 6
TEST_ROWS = 15        # Umsätze je Konto, die der Test anzeigt
WAIT = 900            # Sekunden, die eine offene TAN gültig bleibt
FIRST_DAYS = 30       # erster Abruf eines Kontos: so viele Tage zurück
OVERLAP = 7           # spätere Abrufe beginnen so viele Tage vor dem letzten (bekannte Umsätze werden übersprungen)
MAX_KNOWN = 30        # gemerkte Konten je Verbindung
HIST = 20             # gemerkte Abrufe je Konto
RETRY = 90            # nicht gebuchte Zeilen eines Abrufs werden höchstens so lange erneut abgerufen
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
RUN_TTL = 3600        # so lange bleibt ein Ablauf (TAN-Schritt, Ergebnis) im Speicher


# ====================================================================== der Dienst

def service_cfg(settings: dict):
    """Adresse und API-Schlüssel aus den Einstellungen, oder None."""
    url = (settings.get("fints_url") or "").strip().rstrip("/")
    key = (settings.get("fints_key") or "").strip()
    return {"url": url, "key": key} if url and key else None


def ready(cfg) -> str:
    """Leer, wenn der Dienst eingerichtet ist, sonst was fehlt. Die PIN geht an den Dienst, also nur https (oder derselbe Rechner)."""
    if not cfg:
        return "Der FinTS-Dienst ist noch nicht eingerichtet. Tragen Sie seine Adresse und Ihren API-Schlüssel ein."
    u = urlsplit(cfg["url"])
    if (u.scheme == "https" and u.hostname) or (u.scheme == "http" and u.hostname in LOOPBACK):
        return ""
    return ("Die Adresse des FinTS-Dienstes muss mit https:// beginnen (http:// ist nur für denselben Rechner erlaubt), "
            "weil Ihre Bank-PIN an ihn gesendet wird.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Umleitungen werden nie verfolgt: sonst ginge der API-Schlüssel (und die PIN) an eine andere Adresse."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _contexts():
    ctx = ssl.create_default_context()
    yield ctx
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict and ctx.verify_flags & strict:      # manche Windows-Installationen lehnen sonst gültige Zertifikate ab
        loose = ssl.create_default_context()
        loose.verify_flags &= ~strict
        yield loose


def _why(e) -> str:
    r = getattr(e, "reason", e)
    if isinstance(r, ssl.SSLCertVerificationError):
        return f"Das HTTPS-Zertifikat des Dienstes wird nicht anerkannt ({getattr(r, 'verify_message', '') or r})."
    if isinstance(r, ssl.SSLError):
        return f"TLS-Fehler: {r}"
    if isinstance(r, socket.gaierror):
        return "Der Rechnername in der Adresse konnte nicht aufgelöst werden."
    if isinstance(r, (socket.timeout, TimeoutError)):
        return "Zeitüberschreitung: der Dienst hat nicht rechtzeitig geantwortet."
    if isinstance(r, ConnectionRefusedError):
        return "Verbindung abgelehnt: unter dieser Adresse läuft kein Dienst."
    return f"{type(r).__name__}: {r}"


def api(cfg, method: str, path: str, body=None, timeout: int = 25, raw: bytes = None, headers: dict = None) -> dict:
    """Ruft den Dienst auf. {'status': HTTP-Status (0 = keine Antwort), 'json': Antwort oder None, 'error': Grund ohne Antwort}.
    Von einer Anfrage wird nie etwas protokolliert: sie kann die PIN enthalten."""
    if not cfg or ready(cfg):
        return {"status": 0, "json": None, "error": "nicht eingerichtet"}
    h = {"Authorization": "Bearer " + cfg["key"], "Accept": "application/json", "User-Agent": "Rechnungen"}
    data = None
    if raw is not None:
        data, h["Content-Type"] = raw, "application/octet-stream"
    elif body is not None:
        data, h["Content-Type"] = json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json"
    h.update(headers or {})
    url = cfg["url"] + path
    host = urlsplit(url).hostname
    last = "keine Antwort"
    for ctx in (_contexts() if url.startswith("https") else [None]):
        handlers = [_NoRedirect()]
        if host in LOOPBACK:
            handlers.append(urllib.request.ProxyHandler({}))        # der eigene Rechner geht nie über einen Proxy
        if ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as resp:
                status, out = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, out = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            last = _why(e)
            if isinstance(getattr(e, "reason", None), ssl.SSLError):
                continue                                              # mit dem nächsten Zertifikats-Kontext noch einmal
            break
        try:
            j = json.loads(out.decode("utf-8", "replace"))
        except ValueError:
            j = None
        return {"status": status, "json": j if isinstance(j, dict) else None, "error": ""}
    return {"status": 0, "json": None, "error": last}


def status(cfg) -> dict:
    """Was der Dienst über sich sagt: bereit?, Bankenliste, Version."""
    c = {"ok": False, "error": "", "problems": [], "n": 0, "date": "", "file": "", "admin": False, "version": ""}
    why = ready(cfg)
    if why:
        c["error"] = why
        return c
    r = api(cfg, "GET", "/v1/status", None, 8)
    if r["status"] != 200 or not r["json"]:
        c["error"] = api_text(r)
        return c
    j = r["json"]
    banks = j.get("banks") or {}
    c.update(ok=True, problems=[str(p) for p in j.get("problems") or []], version=str(j.get("version") or ""),
             n=int(banks.get("count") or 0), date=str(banks.get("date") or ""), file=str(banks.get("file") or ""),
             admin=bool((j.get("client") or {}).get("admin")))
    return c


def blocks(cfg) -> dict:
    """Gesperrte Verbindungen des Dienstes (nach falschen PINs): {remote_id: {'until': Zeitstempel, 'reason': …}}."""
    r = api(cfg, "GET", "/v1/connections", None, 8)
    out = {}
    if r["status"] == 200:
        for c in (r["json"] or {}).get("connections") or []:
            if c.get("blocked_until"):
                out[int(c["id"])] = {"until": int(c["blocked_until"]), "reason": str(c.get("blocked_reason") or "")}
    return out


def blz_of(q: str) -> str:
    """Die 8-stellige Bankleitzahl, für die eine Eingabe steht: sie selbst oder Stelle 5 bis 12 einer deutschen IBAN, sonst ''."""
    q = re.sub(r"\s+", "", q or "").upper()
    if re.fullmatch(r"\d{8}", q):
        return q
    if re.fullmatch(r"DE\d{20}", q):
        return q[4:12]
    return ""


def url_for_blz(cfg, blz: str) -> str:
    """Die FinTS-Adresse zu einer Bankleitzahl, wenn die Bankenliste genau eine kennt, sonst ''."""
    r = api(cfg, "GET", "/v1/banks?limit=50&q=" + blz, None, 8)
    banks = (r["json"] or {}).get("banks") if r["status"] == 200 else None
    urls = {str(b.get("url")) for b in banks or [] if b.get("url")}
    return urls.pop() if len(urls) == 1 else ""


# ====================================================================== Texte zu dem, was Dienst und Bank melden

def invalid_text(e: dict, blz: str = "") -> str:
    reason = str(e.get("reason") or "")
    return {
        "name_required": "Geben Sie einen Namen für diese Verbindung ein.",
        "bank_code_invalid": "Die Bankleitzahl hat 8 Ziffern.",
        "url_required": "Geben Sie die FinTS-Adresse Ihrer Bank ein.",
        "url_not_found": f"Die Bankenliste enthält für die Bankleitzahl {blz} keine FinTS-Adresse. Geben Sie die Adresse selbst ein.",
        "url_invalid": "Der FinTS-Dienst akzeptiert diese FinTS-Adresse nicht. Sie muss eine öffentliche https://-Adresse sein.",
        "user_id_required": "Geben Sie die Benutzerkennung Ihres Online-Bankings ein.",
    }.get(reason, str(e.get("message") or "Die Angaben wurden nicht akzeptiert."))


def api_error(r: dict):
    """(Überschrift, Einzelheiten, Hinweis) zu einer Antwort des Dienstes, die kein normales Ergebnis ist."""
    e = (r.get("json") or {}).get("error") if isinstance((r.get("json") or {}).get("error"), dict) else {}
    code, msg = str(e.get("code") or ""), str(e.get("message") or "")
    if r["status"] == 0:
        return ("Der FinTS-Dienst ist nicht erreichbar.", str(r.get("error") or ""),
                "Prüfen Sie Adresse und API-Schlüssel des Dienstes und ob der Dienst läuft.")
    if code == "unauthorized":
        return ("Der FinTS-Dienst akzeptiert den API-Schlüssel nicht.", "",
                "Prüfen Sie den Schlüssel. Ausgegeben werden Schlüssel von dem, der den Dienst betreibt.")
    if code == "https_required":
        return ("Der FinTS-Dienst hat die Anfrage abgelehnt.", "", "Verwenden Sie die https://-Adresse des Dienstes.")
    if code == "not_ready":
        return ("Der FinTS-Dienst ist noch nicht bereit.", "\n".join(str(p) for p in e.get("problems") or []),
                "Das muss am Dienst behoben werden (php admin.php check zeigt, was fehlt).")
    if code == "blocked":
        until = time.strftime("%H:%M", time.localtime(time.time() + int(e["retry_after"]))) if int(e.get("retry_after") or 0) > 0 else ""
        hint = ("Die Bank hat diesen Online-Banking-Zugang gesperrt. Lassen Sie ihn von der Bank entsperren und heben Sie die Sperre dann auf der Verbindungsseite auf."
                if e.get("reason") == "locked" else
                "Diese Verbindung ist nach falschen PINs gesperrt, damit die Bank Ihren Online-Zugang nicht sperrt. Prüfen Sie die PIN und heben Sie die Sperre dann auf der Verbindungsseite auf."
                + (f" Sonst löst sie sich um {until} Uhr von selbst." if until else ""))
        return ("Diese Verbindung ist gesperrt.", "", hint)
    if code == "invalid":
        return ("Der FinTS-Dienst akzeptiert diese Verbindung nicht.", invalid_text(e, str(e.get("bank_code") or "")), "")
    if code == "rate_limited":
        mins = max(1, -(-int(e.get("retry_after") or 60) // 60))
        return ("Zu viele Abrufe in kurzer Zeit.", "", f"Versuchen Sie es in {mins} Minute{'n' if mins != 1 else ''} noch einmal.")
    if code == "busy":
        return ("Ein anderer Abruf nutzt diese Verbindung.", "", "Warten Sie eine Minute und versuchen Sie es noch einmal.")
    return ("Der FinTS-Dienst hat mit einem Fehler geantwortet.", ((code + ": ") if code else "") + msg or f"HTTP {r['status']}", "")


def api_text(r: dict) -> str:
    head, msg, hint = api_error(r)
    return (head + (" " + hint if hint else "") + ("\n" + msg if msg else "")).strip()


def error_text(e: dict, conn_url: str = ""):
    """(Überschrift, Einzelheiten, Hinweis) zu einem Problem, das die Bank gemeldet hat (das error-Objekt des Dienstes)."""
    code, hc, msg = str(e.get("code") or "error"), str(e.get("hint_code") or ""), str(e.get("detail") or "")
    head = "Die Verbindung hat nicht funktioniert."
    if code == "unreachable":
        head = "Der Bankserver war nicht erreichbar."
    elif code == "bad_response":
        head = "Der Bankserver hat mit einem Fehler geantwortet."
        m = re.fullmatch(r"HTTP status (\d+)", msg)
        if m:
            msg = f"HTTP-Status {m.group(1)}"
    elif code == "locked":
        head = "Die Bank hat Ihren Online-Banking-Zugang gesperrt."
    elif code == "not_activated":
        head = "Die Bank hat die Anmeldung nicht akzeptiert."
    elif code == "bad_login":
        head = "Die Bank akzeptiert Benutzerkennung oder PIN nicht."
    elif code == "bad_tan":
        head = "Die Bank hat die TAN nicht akzeptiert."
    elif code == "rejected":
        head = "Die Bank hat die Anfrage abgelehnt."
    elif code == "unexpected_response":
        head = "Die Bank hat so geantwortet, dass die FinTS-Bibliothek es nicht versteht."
    elif code == "account_not_found":
        head, msg = "Die Bank kennt dieses Konto nicht.", ""
    elif code == "unsupported":
        if e.get("class") != "FsUnsupported":
            head = "Die Bank nutzt etwas, das die FinTS-Bibliothek noch nicht unterstützt."
        elif "any TAN method" in msg:
            msg = "Die Bank hat kein TAN-Verfahren angeboten."
        elif "any device" in msg:
            msg = "Die Bank hat für dieses TAN-Verfahren kein Gerät angeboten."
        elif "payee verification" in msg:
            msg = "Die Bank hat eine Bestätigung verlangt, die hier noch nicht unterstützt wird (Empfängerüberprüfung)."
    hint = {
        "url": "Die FinTS-Adresse (URL) ist wahrscheinlich falsch. Vergleichen Sie sie mit der Angabe Ihrer Bank.",
        "certificate": "Der Server, auf dem der FinTS-Dienst läuft, kann das HTTPS-Zertifikat der Bank nicht prüfen. Setzen Sie dort curl.cainfo in der php.ini auf ein Zertifikatspaket und starten Sie den Webserver neu.",
        "dns": "Die Adresse konnte nicht aufgelöst werden. Prüfen Sie die URL und die Internetverbindung des Servers, auf dem der FinTS-Dienst läuft.",
        "connect": "Keine Verbindung zum Bankserver. Prüfen Sie die URL, die Internetverbindung und eine eventuelle Firewall des Servers, auf dem der FinTS-Dienst läuft.",
        "locked": "Das passiert meist nach zu vielen falschen PIN-Eingaben. Lassen Sie den Zugang von der Bank entsperren (im Online-Banking, in der App der Bank oder telefonisch). Ein erneuter Versuch hilft erst, wenn er entsperrt ist.",
        "not_activated": "Wahrscheinlich ist der FinTS-Zugang für Ihr Online-Banking noch nicht freigeschaltet. Viele Banken verlangen, dass Sie ihn zuerst beantragen (im Online-Banking oder telefonisch), und brauchen ein bis zwei Tage dafür. Prüfen Sie auch, ob die Benutzerkennung die ist, die Ihre Bank für FinTS verwendet; sie kann vom Login auf der Webseite abweichen. Ein erneuter Versuch hilft erst, wenn die Bank ihn freigeschaltet hat.",
        "bad_login": "Prüfen Sie Benutzerkennung und PIN. Jeder Fehlversuch zählt für die Sperrung Ihres Online-Bankings, schauen Sie also genau hin, bevor Sie es erneut versuchen.",
        "bad_tan": "Die TAN ist möglicherweise falsch, schon benutzt oder zu alt. Starten Sie den Test neu und geben Sie die neue TAN gleich ein.",
        "product": "Wenn die Bank ein unbekanntes Produkt oder Institut meldet: Die Registrierungsnummer des FinTS-Produkts ist bei dieser Bank vielleicht noch nicht aktiv (das kann Wochen dauern), oder die Bankleitzahl passt nicht zur Adresse.",
    }.get(hc, "")
    if hc == "not_activated" and "commerzbank" in (conn_url or "").lower():
        hint += ("\n\nCommerzbank: Beantragen Sie im Online-Banking die Freischaltung von HBCI/FinTS für Ihr Authentifizierungsverfahren "
                 "(photoTAN) und warten Sie auf die Bestätigung. Die Benutzerkennung ist Ihre Teilnehmernummer.")
    return head, msg, hint


def err_text(e: dict, conn_url: str = "") -> str:
    """Dasselbe als ein Text, für ein Problem mit einem einzelnen Konto."""
    head, msg, hint = error_text(e, conn_url)
    return ((msg or head) + ("\n" + hint if hint else "")).strip()


def challenge(c: dict) -> dict:
    """Was bei einer TAN-Anforderung anzuzeigen ist: Text der Bank, Gerät, Grafik (photoTAN, Flickercode)."""
    img = str(c.get("image") or "")
    if not re.fullmatch(r"data:image/(png|jpeg|gif);base64,[A-Za-z0-9+/=]+", img):
        img = ""
    svg = str(c.get("svg") or "")
    if re.match(r"\s*<svg\b", svg, re.I):          # nur als Bild angezeigt (ein <img> führt keine Skripte aus)
        import base64
        svg = "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode()
    else:
        svg = ""
    return {"text": str(c.get("text") or ""), "medium": str(c.get("medium") or ""), "img": img, "svg": svg,
            "len": int(c.get("max_length") or 0), "numeric": bool(c.get("numeric")), "label": str(c.get("label") or ""),
            "decoupled": bool(c.get("decoupled"))}


def what(w: dict) -> str:
    """Der Schritt, für den eine TAN verlangt wird, in Worten."""
    step = str((w or {}).get("step") or "")
    if step == "login":
        return "Anmeldung"
    if step == "accounts":
        return "Kontoliste"
    return f"Umsätze von {(w or {}).get('account') or ''}".strip()


# ====================================================================== Verbindungen und Konten (Datenbank)

def get_conn(db, cid: int):
    return db.execute("SELECT * FROM fints_conn WHERE id=?", (cid,)).fetchone()


def all_conns(db) -> list:
    return db.execute("SELECT * FROM fints_conn ORDER BY name COLLATE NOCASE").fetchall()


def conn_fields(c) -> dict:
    """Die Felder einer Verbindung, wie der Dienst sie nimmt (mit dem TAN-Verfahren, wenn es hier bekannt ist)."""
    o = {"name": c["name"], "bank_code": c["bank_code"], "url": c["url"], "user_id": c["user_id"]}
    if c["tan_mode"] is not None:
        o.update(tan_mode=int(c["tan_mode"]), tan_medium=c["tan_medium"] or "", tan_name=c["tan_name"] or "")
    return o


def remote(db, cfg, c: dict):
    """Legt die Verbindung beim Dienst an, wenn es sie dort noch nicht gibt (setzt c['remote_id']). None = alles gut, sonst die Antwort."""
    if c.get("remote_id"):
        return None
    r = api(cfg, "POST", "/v1/connections", conn_fields(c), 15)
    if r["status"] != 201 or not r["json"] or "id" not in r["json"]:
        return r
    c["remote_id"] = int(r["json"]["id"])
    with db:
        db.execute("UPDATE fints_conn SET remote_id=? WHERE id=?", (c["remote_id"], c["id"]))
    return None


def forget_remote(db, c: dict) -> None:
    """Der Dienst kennt die Verbindung nicht mehr (seine Datenbank wurde zurückgesetzt): beim nächsten Mal neu anlegen."""
    c["remote_id"] = None
    with db:
        db.execute("UPDATE fints_conn SET remote_id=NULL WHERE id=?", (c["id"],))


def sync_tan(db, cfg, c: dict) -> None:
    """Nach dem ersten erfolgreichen Gebrauch: das TAN-Verfahren übernehmen, das der Dienst für die Verbindung gespeichert hat."""
    if c.get("tan_mode") is not None or not c.get("remote_id"):
        return
    r = api(cfg, "GET", f"/v1/connections/{int(c['remote_id'])}", None, 8)
    j = r["json"] or {}
    if r["status"] != 200 or j.get("tan_mode") is None:
        return
    with db:
        db.execute("UPDATE fints_conn SET tan_mode=?, tan_medium=?, tan_name=? WHERE id=?",
                   (int(j["tan_mode"]), j.get("tan_medium"), j.get("tan_name"), c["id"]))
    c.update(tan_mode=int(j["tan_mode"]), tan_medium=j.get("tan_medium"), tan_name=j.get("tan_name"))


def stored(c) -> list:
    """Die gemerkten Konten: [{key, iban, name, label, on, hist}]."""
    try:
        a = json.loads(c["accounts"] or "[]")
    except (ValueError, TypeError):
        return []
    return a if isinstance(a, list) else []


def save_stored(db, cid: int, accounts: list) -> None:
    with db:
        db.execute("UPDATE fints_conn SET accounts=? WHERE id=?", (json.dumps(accounts, ensure_ascii=False), cid))


def remember(db, c, found: list) -> list:
    """Merkt sich die Konten, die die Bank nennt, und behält die früheren Entscheidungen (gewählt, Bezeichnung, Verlauf)."""
    old = {a["key"]: a for a in stored(c)}
    found = found[:MAX_KNOWN]
    out = []
    for f in found:
        o = old.get(f["key"]) or {}
        label = c["name"] if len(found) == 1 else f"{c['name']} · {f['name'] or '…' + f['key'][-4:]}"
        out.append({"key": f["key"], "iban": f["iban"], "name": f["name"], "label": o.get("label") or label,
                    "on": bool(o.get("on")), "hist": o.get("hist") or []})
    save_stored(db, c["id"], out)
    return out


def history(a: dict) -> list:
    """Die Abrufe eines Kontos, älteste zuerst: [{d: Tag des Abrufs, f: erster abgefragter Tag, tok, done, open}]."""
    ok = lambda d: isinstance(d, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", d) is not None
    out = []
    for e in a.get("hist") or []:
        if isinstance(e, dict) and ok(e.get("d")):
            out.append({"d": e["d"], "f": e["f"] if ok(e.get("f")) else e["d"], "tok": str(e.get("tok") or ""),
                        "done": bool(e.get("done")), "open": e["open"] if ok(e.get("open")) else ""})
    return out


def since(a: dict, today: date) -> dict:
    """Was die Abrufe eines Kontos ergeben. Es zählt, was gebucht wurde (oder nichts Neues enthielt):
    'last' = Tag des letzten solchen Abrufs ('' = noch keiner); 'from' = erster Tag des nächsten Abrufs ('' = erstmalig):
    einige Tage vor 'last', oder früher, wenn eine Zeile eines Abrufs offen blieb („nicht buchen“), damit sie wiederkommt."""
    done = [e for e in history(a) if e["done"]]
    if not done:
        return {"last": "", "from": ""}
    last = max(e["d"] for e in done)
    frm = date.fromisoformat(last) - timedelta(days=OVERLAP)
    limit = (today - timedelta(days=RETRY)).isoformat()
    for i, e in enumerate(done):
        if e["open"] and e["open"] >= limit and not any(later["f"] <= e["open"] for later in done[i + 1:]):
            frm = min(frm, date.fromisoformat(e["open"]))          # (a later fetch that covered that day has dealt with it)
    return {"last": last, "from": frm.isoformat()}


def mark_done(db, token: str, open_date: str = "") -> bool:
    """Der Abruf mit diesem Token wurde gebucht. open_date: der älteste Eingang, den man offen gelassen hat (soll wiederkommen)."""
    hit = False
    for c in all_conns(db):
        acc = stored(c)
        changed = False
        for a in acc:
            for e in a.get("hist") or []:
                if isinstance(e, dict) and e.get("tok") == token and not e.get("done"):
                    e["done"], e["open"], changed = True, open_date or "", True
        if changed:
            save_stored(db, c["id"], acc)
            hit = True
    return hit


# ====================================================================== Abruf: Anfrage, Ablauf, Übergabe an die Prüfung

def request_body(mode: str, pin: str, sel: list, meta: dict, user_from: str, today: date) -> dict:
    """Was der Dienst tun soll: ein Test listet die Konten und die letzten Umsätze, ein Abruf fragt die gewählten Konten seit dem letzten Mal ab."""
    b = {"pin": pin, "log": True, "to": today.isoformat()}
    if mode == "fetch":
        if not sel:
            return {**b, "operation": "accounts"}                     # erster Abruf: erst nur die Konten nachsehen
        accounts = []
        for k in sel:
            frm = user_from or (meta.get(k) or {}).get("from") or (today - timedelta(days=FIRST_DAYS)).isoformat()
            accounts.append({"key": k, "from": frm})
        return {**b, "operation": "statements", "accounts": accounts}
    return {**b, "operation": "statements", "accounts": "all", "limit": MAX_TEST_ACCOUNTS,
            "from": (today - timedelta(days=TEST_DAYS)).isoformat()}


def start(db, cfg, c: dict, body: dict):
    """Startet beim Dienst einen Ablauf für diese Verbindung (legt sie dort bei Bedarf zuerst an). Antwort des Dienstes."""
    tries = 0
    while True:
        bad = remote(db, cfg, c)
        if bad:
            return bad
        r = api(cfg, "POST", f"/v1/connections/{int(c['remote_id'])}/sessions", body, 270)
        if r["status"] == 404 and ((r["json"] or {}).get("error") or {}).get("code") == "not_found" and tries == 0:
            forget_remote(db, c)                                      # der Dienst hat sie verloren: neu anlegen
            tries += 1
            continue
        return r


def _cents(x) -> int:
    return int((Decimal(str(x)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _squash(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def bookings_csv(bookings: list) -> bytes:
    """Die Umsätze als CSV im Format eines Online-Banking-Exports, damit sie durch dieselbe Prüfung gehen. Der Dienst liefert
    den Betrag mit Vorzeichen (Eingang positiv, Ausgang negativ, eine Rückbuchung schon gewendet)."""
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\r\n")
    w.writerow(["Buchungstag", "Betrag", "Name", "IBAN", "Verwendungszweck", "Buchungstext"])
    for b in bookings:
        day = str(b.get("booking_date") or b.get("value_date") or "")[:10]
        try:
            d = date.fromisoformat(day)
            cents = _cents(b.get("amount"))
        except (ValueError, ArithmeticError, TypeError):
            continue
        purpose = _squash(b.get("purpose") or f"{b.get('description1') or ''} {b.get('description2') or ''}")
        sign = "-" if cents < 0 else ""
        w.writerow([d.strftime("%d.%m.%Y"), f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}", _squash(b.get("name")),
                    _squash(b.get("iban")), purpose, _squash(b.get("booking_text"))])
    return out.getvalue().encode("utf-8")


# --- Abläufe im Speicher: ein TAN-Schritt dauert länger als eine Anfrage; Zustand und Ergebnis liegen hier, nie auf der Platte.
_RUNS: dict = {}
_LOCK = threading.Lock()


def run_new(view: dict, run: dict = None) -> str:
    rid = secrets.token_hex(8)
    with _LOCK:
        now = time.time()
        for k in [k for k, v in _RUNS.items() if now - v["t"] > RUN_TTL]:
            del _RUNS[k]
        _RUNS[rid] = {"t": now, "view": view, "run": run}
    return rid


def run_get(rid: str):
    with _LOCK:
        return _RUNS.get(rid)


def run_drop(rid: str) -> None:
    with _LOCK:
        _RUNS.pop(rid, None)


def fail_api(c: dict, S: dict, r: dict) -> dict:
    head, msg, hint = api_error(r)
    return {"kind": "error", "conn": c["id"], "name": c["name"], "mode": S["mode"], "head": head, "msg": msg, "hint": hint, "cls": ""}


def fail_bank(c: dict, S: dict, j: dict) -> dict:
    e = j.get("error") if isinstance(j.get("error"), dict) else {}
    head, msg, hint = error_text(e, c["url"])
    v = {"kind": "error", "conn": c["id"], "name": c["name"], "mode": S["mode"], "head": head, "msg": msg, "hint": hint,
         "cls": str(e.get("class") or "")}
    if j.get("blocked_until"):
        v["blocked"] = int(j["blocked_until"])
    return v


def handle(db, cfg, c: dict, S: dict, r: dict, data_dir, today: date) -> tuple:
    """Was mit einer Antwort des Dienstes zu geschehen ist (Start, TAN oder Bestätigung). Gibt (Ansicht, Ablauf) zurück:
    die Ansicht ist, was die Seite zeigt; der Ablauf (oder None) das, was für den nächsten Schritt gemerkt werden muss."""
    j = r["json"]
    if r["status"] != 200 or not j or "status" not in j:
        return fail_api(c, S, r), None
    log = [str(x) for x in j.get("log") or []]
    st, mode = str(j["status"]), S["mode"]
    base = {"conn": c["id"], "name": c["name"], "mode": mode, "log": log}
    if st == "choose_tan_mode":
        return {**base, "kind": "modes", "modes": [{"id": int(m["id"]), "name": str(m["name"]), "dec": bool(m.get("decoupled"))}
                                                  for m in j.get("tan_modes") or []]}, None
    if st == "choose_tan_medium":
        tm = j.get("tan_mode") or {}
        return {**base, "kind": "media", "tmode": int(tm.get("id") or 0), "mname": str(tm.get("name") or ""),
                "media": [str(m) for m in j.get("tan_media") or []]}, None
    sync_tan(db, cfg, c)                                              # die Bank wurde gefragt: das TAN-Verfahren steht fest
    if st == "error":
        return {**fail_bank(c, S, j), "log": log}, None
    if st in ("tan", "decoupled"):
        ch = challenge(j.get("challenge") or {})
        run = {"sid": str(j["session"]), "S": S, "expires": int(j.get("expires") or time.time() + WAIT), "decoupled": ch["decoupled"]}
        return {**base, "kind": "decoupled" if ch["decoupled"] else "tan", "what": what(j.get("what") or {}), "ch": ch,
                "wait": j.get("confirmed") is False}, run
    if st == "done":
        return done(db, c, S, j, log, data_dir, today), None
    return fail_api(c, S, {"status": 502, "json": None, "error": ""}), None


def done(db, c: dict, S: dict, j: dict, log: list, data_dir, today: date) -> dict:
    """Der Ablauf ist fertig. Ein Abruf legt die Umsätze zur Prüfung ab, ein Test zeigt, was er gefunden hat."""
    acc, found = {}, []
    for x in j.get("accounts") or []:
        acc[str(x["key"])] = x
        found.append({"key": str(x["key"]), "iban": str(x.get("iban") or ""), "name": str(x.get("name") or "")})
    fetch = S["mode"] == "fetch"
    res = []
    for s in j.get("statements") or []:
        key = str(s["key"])
        a = acc.get(key) or {"iban": str(s.get("iban") or ""), "bic": "", "name": "", "number": ""}
        err = err_text(s["error"], c["url"]) if s.get("error") and isinstance(s["error"], dict) else ""
        if fetch:
            res.append({"key": key, "from": str(s.get("from") or ""), "err": err, "bookings": [] if err else list(s.get("bookings") or [])})
            continue
        r = {"iban": str(a.get("iban") or ""), "bic": str(a.get("bic") or ""), "name": str(a.get("name") or ""),
             "number": str(a.get("number") or ""), "err": err, "n": 0, "in": 0, "out": 0, "rows": []}
        if not err:
            rows = []
            for b in s.get("bookings") or []:
                try:
                    cents = _cents(b.get("amount"))
                except (ArithmeticError, TypeError):
                    continue
                txt = _squash(b.get("purpose") or f"{b.get('description1') or ''} {b.get('description2') or ''}")
                rows.append({"d": str(b.get("booking_date") or b.get("value_date") or "")[:10], "a": cents,
                             "n": str(b.get("name") or ""), "p": txt[:200], "s": bool(b.get("storno"))})
            rows.sort(key=lambda x: x["d"], reverse=True)
            r["n"] = len(rows)
            r["in"] = sum(x["a"] for x in rows if x["a"] >= 0)
            r["out"] = -sum(x["a"] for x in rows if x["a"] < 0)
            r["rows"] = rows[:TEST_ROWS]
        res.append(r)
    base = {"conn": c["id"], "name": c["name"], "mode": S["mode"], "log": log}
    if fetch:
        return {**base, **stage(db, c, S, found, res, data_dir, today)}
    if found:
        remember(db, c, found)                                        # ein Test lernt auch die Konten der Bank kennen
    tans = [what(w) for w in j.get("tans") or []]
    return {**base, "kind": "done", "bank": str(j.get("bank") or ""), "tan_name": str((j.get("tan_mode") or {}).get("name") or ""),
            "tan": tans, "res": res, "days": TEST_DAYS}


def _known_hashes(db) -> set:
    return {r["bank_hash"] for r in db.execute("SELECT bank_hash FROM payments WHERE bank_hash IS NOT NULL")}


def stage(db, c: dict, S: dict, found: list, res: list, data_dir, today: date) -> dict:
    """Nach einem Abruf: legt die Umsätze der gewählten Konten als CSV zur Prüfung ab. Ergebnis: {'kind': 'staged', 'token', 'msgs', 'errs'}
    ('accounts' beim ersten Abruf, der nur die Konten nachgesehen hat)."""
    accounts = remember(db, c, found) if found else stored(c)
    if not S["sel"]:
        return {"kind": "accounts", "n": len(found)}
    msgs, errs, all_bookings, taken = [], [], [], []
    for r in res:
        label = (S["meta"].get(r["key"]) or {}).get("label") or c["name"]
        if r["err"]:
            errs.append(f"{label}: {r['err']}")
            continue
        taken.append(r)
        all_bookings.extend(r["bookings"])
        n = len(r["bookings"])
        if n == 0:
            msgs.append(f"{label}: keine Buchungen in diesem Zeitraum.")
    token, new = "", 0
    if all_bookings:
        data = bookings_csv(all_bookings)
        try:
            rows = bank.parse_bank_csv(data)
        except bank.BankCsvError:
            rows = []
        known = _known_hashes(db)
        new = sum(1 for x in rows if x["hash"] not in known)
        msgs.append(f"{len(rows)} Buchung{'en' if len(rows) != 1 else ''} abgerufen, {new} neu"
                    + (f", {len(rows) - new} schon bekannt (übersprungen)." if len(rows) > new else "."))
        if new:
            token = secrets.token_hex(8)
            tmp = data_dir / "tmp"
            tmp.mkdir(exist_ok=True)
            cleanup_tmp(tmp, time.time())
            (tmp / f"bank-{token}.csv").write_bytes(data)
    for a in accounts:                                                # der nächste Abruf setzt hier an (minus Überlappung), sobald dieser gebucht ist
        r = next((x for x in taken if x["key"] == a["key"]), None)
        if r is None:
            continue
        a["hist"] = (history(a) + [{"d": today.isoformat(), "f": r["from"] or today.isoformat(), "tok": token,
                                    "done": not token, "open": ""}])[-HIST:]
    save_stored(db, c["id"], accounts)
    return {"kind": "staged", "token": token, "msgs": msgs, "errs": errs}


def cleanup_tmp(tmp, now: float, days: int = 7) -> None:
    """Liegengebliebene Importdateien (Prüfung nie abgeschlossen) nach ein paar Tagen wegräumen."""
    for f in tmp.glob("bank-*.csv"):
        try:
            if now - f.stat().st_mtime > days * 86400:
                f.unlink()
        except OSError:
            pass


# ====================================================================== mögliche Doppelte (Zahlung schon anders gebucht)

def _words(s: str) -> set:
    s = (s or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) >= 3}


def flag_possible_duplicates(items: list, payments: list, number_re=bank.NUMBER_RE) -> None:
    """Markiert Eingänge, die aussehen wie eine Zahlung, die schon gebucht ist (typisch: früher von Hand oder per CSV erfasst,
    jetzt per FinTS noch einmal abgerufen): gleicher Betrag innerhalb von 3 Tagen und überwiegend dieselben Wörter.
    payments: [{pay_date, amount_cents, text, number}]. Sichere Treffer und Sammelzahlungen bleiben unberührt."""
    for it in items:
        r = it["row"]
        if it["kind"] != "credit" or it["confidence"] == "sicher" or it.get("split_ids"):
            continue
        d0 = date.fromisoformat(r["date"])
        mine = _words(f"{r['payer']} {r['reference']}")
        nums = set(number_re.findall(r["reference"]))
        for p in payments:
            if p["amount_cents"] != r["amount_cents"] or abs((date.fromisoformat(p["pay_date"]) - d0).days) > 3:
                continue
            num = p.get("number") or ""
            if num and nums and num not in nums:
                continue                                              # der Zweck nennt andere Rechnungen: eine andere Zahlung
            theirs = _words(p["text"])
            if (num and num in nums) or (theirs and len(theirs & mine) / len(theirs) >= 0.6):
                msg = f"Möglicherweise schon gebucht: Zahlung über {r['amount_cents'] / 100:.2f} € vom {p['pay_date'][8:]}.{p['pay_date'][5:7]}.{p['pay_date'][:4]}"
                msg += f" (Rechnung {p['number']})" if p.get("number") else ""
                it["note"] = msg + ". Ist es dieselbe Zahlung, „ignorieren“ wählen."
                it["confidence"], it["invoice_id"], it["possible_duplicate"] = "pruefen", None, True
                break
