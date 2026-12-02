"""A small stand-in for the FinTS service (FinTS-service-api-wrapper) for tests: speaks the same JSON API on 127.0.0.1,
answers scripted situations (TAN, app confirmation, wrong PIN, ...) and records what it was asked."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

IBAN = "DE02120300000000202051"


class FakeService:
    def __init__(self, key="fsk_testkey"):
        self.key, self.pin, self.tan = key, "pin-9Zq7Xw", "654321"
        self.scenario = "plain"          # plain | tan | decoupled | bad_pin | locked | unreachable
        self.modes = []                  # [{id, name, decoupled}]: when set, a connection without a TAN method asks for one first
        self.media = []                  # device names: when set, the chosen method asks for a device
        self.requests = []               # (method, path, authorization, body)
        self.connections, self.next_id = {}, 1
        self.polls = 0
        self.redirect_to = None
        self.bookings = []
        self.banks = [{"blz": "12030000", "bic": "", "name": "Testbank Musterstadt", "city": "Berlin", "url": "https://fints.example.org/hbci"}]
        self.n_banks = 2
        self.session = None
        svc = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                u = urlsplit(self.path)
                svc.requests.append((method, u.path, self.headers.get("Authorization"), body))
                code, out = svc.route(method, u.path, parse_qs(u.query), body, self.headers.get("Authorization"))
                if code in (301, 302, 307):
                    self.send_response(code)
                    self.send_header("Location", out)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = lambda self: self._go("GET")
            do_POST = lambda self: self._go("POST")
            do_PUT = lambda self: self._go("PUT")
            do_PATCH = lambda self: self._go("PATCH")
            do_DELETE = lambda self: self._go("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # ------------------------------------------------------------------
    def calls(self, method, prefix):
        return [r for r in self.requests if r[0] == method and r[1].startswith(prefix)]

    def error(self, code, status, message, **extra):
        return status, {"error": {"code": code, "message": message, **extra}}

    def route(self, method, path, q, body, auth):
        if path == "/v1/health":
            return 200, {"ok": True}
        if auth != "Bearer " + self.key:
            return self.error("unauthorized", 401, "A valid API key is needed")
        if self.redirect_to and path == "/v1/status":
            return 302, self.redirect_to
        if path == "/v1/status":
            return 200, {"version": "1.0.0", "problems": [], "banks": {"count": self.n_banks, "date": "2026-12-01", "file": "banks.json"},
                         "client": {"name": "Rechnungen", "admin": False}}
        if path == "/v1/banks":
            term = (q.get("q") or [""])[0].lower()
            rows = [b for b in self.banks if term in b["name"].lower() or term == b["blz"] or term in b["city"].lower()]
            return 200, {"q": term, "exact": term.isdigit() and len(term) == 8, "banks": rows}
        if path == "/v1/connections" and method == "GET":
            return 200, {"connections": [{"id": i, **c} for i, c in self.connections.items() if c.get("blocked_until")]}
        if path == "/v1/connections" and method == "POST":
            if not (body or {}).get("name"):
                return self.error("invalid", 422, "name", reason="name_required")
            i = self.next_id
            self.next_id += 1
            self.connections[i] = {"name": body["name"], "bank_code": body["bank_code"], "url": body["url"], "user_id": body["user_id"],
                                   "tan_mode": body.get("tan_mode"), "tan_medium": body.get("tan_medium"), "tan_name": body.get("tan_name"),
                                   "blocked_until": None, "blocked_reason": None}
            return 201, {"id": i, **self.connections[i]}
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[1] == "connections":
            cid = int(parts[2])
            c = self.connections.get(cid)
            if c is None:
                return self.error("not_found", 404, "no such connection")
            if len(parts) == 3:
                if method == "GET":
                    return 200, {"id": cid, **c}
                if method == "PATCH":
                    c.update({k: v for k, v in (body or {}).items() if k in c})
                    return 200, {"id": cid, **c}
                if method == "DELETE":
                    del self.connections[cid]
                    return 200, {"deleted": True}
            if parts[3] == "ping":
                return 200, {"reachable": True, "http_status": 200}
            if parts[3] == "block" and method == "DELETE":
                c["blocked_until"] = None
                return 200, {"ok": True}
            if parts[3] == "sessions" and method == "POST":
                return 200, self.start(cid, c, body or {})
        if len(parts) >= 3 and parts[1] == "sessions":
            if method == "DELETE":
                self.session = None
                return 200, {"ok": True}
            if not self.session:
                return self.error("session_not_found", 404, "no such session")
            if parts[3] == "tan":
                if body.get("pin") != self.pin:
                    return 200, self.bad_pin()
                if body.get("tan") != self.tan:
                    return 200, {"status": "error", "error": {"code": "bad_tan", "headline": "x", "detail": "", "hint_code": "bad_tan"}}
                return 200, self.done(self.session)
            if parts[3] == "poll":
                self.polls += 1
                if self.polls < 2:
                    return 200, self.challenge_answer("decoupled", confirmed=False)
                return 200, self.done(self.session)
        return self.error("not_found", 404, "unknown path " + path)

    def bad_pin(self):
        out = {"status": "error", "error": {"code": "bad_login", "headline": "x", "detail": "PIN falsch", "hint_code": "bad_login", "class": "Fhp\\X"}}
        if self.scenario == "locked":
            out["blocked_until"] = int(time.time()) + 900
        return out

    def challenge_answer(self, kind, confirmed=None):
        ch = {"text": "Bitte TAN eingeben" if kind == "tan" else "Bitte in der App bestätigen", "medium": "Handy", "max_length": 6,
              "numeric": True, "label": "TAN", "decoupled": kind == "decoupled"}
        out = {"status": kind, "session": "s1", "expires": int(time.time()) + 900, "what": {"step": "login"}, "challenge": ch}
        if confirmed is not None:
            out["confirmed"] = confirmed
        return out

    def start(self, cid, c, body):
        if self.scenario == "unreachable":
            return {"status": "error", "error": {"code": "unreachable", "headline": "x", "detail": "CONNECT tunnel failed", "hint_code": "connect"}}
        if body.get("pin") != self.pin:
            return self.bad_pin()
        if c["tan_mode"] is None:
            if "tan_mode" not in body and not self.modes:          # a bank with a single method: the service takes it
                c.update(tan_mode=900, tan_name="pushTAN")
            elif "tan_mode" not in body:
                return {"status": "choose_tan_mode", "tan_modes": self.modes}
            if "tan_mode" in body:
                if self.media and "tan_medium" not in body:
                    return {"status": "choose_tan_medium", "tan_mode": {"id": body["tan_mode"], "name": "pushTAN"}, "tan_media": self.media}
                c.update(tan_mode=int(body["tan_mode"]), tan_medium=body.get("tan_medium"), tan_name="pushTAN")
        self.session = {"conn": cid, "body": body}
        self.polls = 0
        if self.scenario == "tan":
            return self.challenge_answer("tan")
        if self.scenario == "decoupled":
            return self.challenge_answer("decoupled", confirmed=False)
        return self.done(self.session)

    def done(self, sess):
        body = sess["body"]
        accounts = [{"key": IBAN, "iban": IBAN, "bic": "TESTDEFF", "name": "Girokonto", "number": "2020"}]
        out = {"status": "done", "bank": "Testbank", "tan_mode": {"id": 900, "name": "pushTAN"}, "accounts": accounts,
               "tans": [{"step": "login"}] if self.scenario in ("tan", "decoupled") else [], "log": ["Anmeldung ***", "Konten gelesen"]}
        if body.get("operation") == "statements":
            wanted = accounts if body.get("accounts") == "all" else [a for a in accounts if a["key"] in {x["key"] for x in body["accounts"]}]
            stm = []
            for a in wanted:
                frm = body["from"] if body.get("accounts") == "all" else next(x["from"] for x in body["accounts"] if x["key"] == a["key"])
                stm.append({"key": a["key"], "iban": a["iban"], "from": frm, "to": body["to"], "error": None,
                            "bookings": [b for b in self.bookings if b["booking_date"] >= frm]})
            out["statements"] = stm
        return out
