"""The self-update (update.py): replaces program files, never touches data, survives every kind of failure."""
import io
import sys
import zipfile
from pathlib import Path
from urllib.error import URLError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import update  # noqa: E402

SHA_A, SHA_B = "a" * 40, "b" * 40


def make_zip(files: dict, top="invoicing-app-main") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(f"{top}/{name}" if top else name, content)
    return buf.getvalue()


NEW = {"rechnungen/__init__.py": "", "rechnungen/web.py": "NEW web", "rechnungen/templates/neu.html": "neu", "run.py": "NEW run",
       "requirements.txt": "Flask>=3.0\n", "start.bat": "@echo NEW\r\n", "README.md": "new readme"}


class Net:
    """A fake GitHub: answers the commit lookup and the zip download, and remembers what was asked."""
    def __init__(self, sha=SHA_B, blob=None, error=None):
        self.sha, self.blob, self.error, self.calls = sha, blob if blob is not None else make_zip(NEW), error, []

    def __call__(self, url, accept=None, timeout=10):
        self.calls.append(url)
        if self.error:
            raise self.error
        return self.sha.encode() if "/commits/" in url else self.blob


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "app"
    (r / "rechnungen" / "templates").mkdir(parents=True)
    (r / "rechnungen" / "web.py").write_text("OLD web"); (r / "rechnungen" / "alt.html").write_text("stale")
    (r / "rechnungen" / "templates" / "alt.html").write_text("stale"); (r / "run.py").write_text("OLD run")
    (r / "requirements.txt").write_text("Flask>=2\n"); (r / "start.bat").write_bytes(b"@echo OLD\r\n")
    (r / "data").mkdir(); (r / "data" / "rechnungen.db").write_text("DATABASE"); (r / ".venv").mkdir(); (r / ".venv" / "marker").write_text("v")
    (r / ".version").write_text(f"{SHA_A} oldreq\n")
    return r


def run(root, net, verify=lambda r: True, pip=None):
    calls = []
    msg = update.check_and_update(root, "o/r", fetch=net, verify=verify, install_requirements=pip or (lambda r: calls.append(r)))
    return msg, calls


def test_new_version_replaces_program_files_but_never_the_data(root):
    msg, pip_calls = run(root, Net())
    assert "Neue Version bbbbbbb installiert" in msg and "aaaaaaa" in msg
    assert (root / "rechnungen" / "web.py").read_text() == "NEW web" and (root / "run.py").read_text() == "NEW run"
    assert (root / "rechnungen" / "templates" / "neu.html").read_text() == "neu"
    assert not (root / "rechnungen" / "alt.html").exists() and not (root / "rechnungen" / "templates" / "alt.html").exists()   # stale files are gone
    assert (root / "data" / "rechnungen.db").read_text() == "DATABASE" and (root / ".venv" / "marker").exists()                  # untouched
    assert (root / ".version").read_text().startswith(SHA_B) and update.installed_version(root) == "bbbbbbb"
    assert (root / ".vorherige-version" / "rechnungen" / "web.py").read_text() == "OLD web"                                     # one generation back
    assert (root / "start.bat").read_bytes() == b"@echo OLD\r\n" and (root / "start.bat.neu").read_bytes() == b"@echo NEW\r\n"   # never overwritten while running
    assert "start.bat.neu" in msg and not (root / ".update-tmp").exists() and len(pip_calls) == 1                                # requirements changed


def test_up_to_date_does_not_download_anything(root):
    net = Net(sha=SHA_A)
    msg, pip_calls = run(root, net)
    assert "aktuell" in msg and len(net.calls) == 1 and "/commits/" in net.calls[0]
    assert (root / "rechnungen" / "web.py").read_text() == "OLD web" and not pip_calls


def test_packages_are_only_reinstalled_when_requirements_changed(root):
    run(root, Net())                                                       # first update: requirements differ from "oldreq"
    msg, pip_calls = run(root, Net(sha="c" * 40, blob=make_zip({**NEW, "rechnungen/web.py": "NEWER"})))
    assert "ccccccc" in msg and (root / "rechnungen" / "web.py").read_text() == "NEWER" and pip_calls == []


@pytest.mark.parametrize("error", [URLError("kein Internet"), TimeoutError(), OSError("disk")])
def test_no_internet_or_github_error_changes_nothing(root, error):
    msg, _ = run(root, Net(error=error))
    assert "Update nicht möglich" in msg and "aaaaaaa" in msg
    assert (root / "rechnungen" / "web.py").read_text() == "OLD web" and (root / ".version").read_text().startswith(SHA_A)


def test_new_version_that_does_not_start_is_rolled_back(root):
    msg, _ = run(root, Net(), verify=lambda r: False)
    assert "Update nicht möglich" in msg and "wiederhergestellt" in msg
    assert (root / "rechnungen" / "web.py").read_text() == "OLD web" and (root / "run.py").read_text() == "OLD run"
    assert (root / "rechnungen" / "templates" / "alt.html").exists() and not (root / "rechnungen" / "templates" / "neu.html").exists()
    assert (root / ".version").read_text().startswith(SHA_A) and (root / "data" / "rechnungen.db").read_text() == "DATABASE"
    assert not (root / ".update-tmp").exists()


@pytest.mark.parametrize("blob, why", [
    (make_zip({k: v for k, v in NEW.items() if k != "run.py"}), "unvollständig"),
    (b"das ist kein zip", "BadZipFile"),
    (make_zip({"../boese.txt": "x", **NEW}), "unerwarteter Inhalt"),
], ids=["file-missing", "not-a-zip", "path-traversal"])
def test_broken_or_suspicious_downloads_are_ignored(root, blob, why):
    msg, _ = run(root, Net(blob=blob))
    assert "Update nicht möglich" in msg and why in msg
    assert (root / "rechnungen" / "web.py").read_text() == "OLD web" and not (root.parent / "boese.txt").exists()


def test_strange_answer_from_the_commit_lookup_is_ignored(root):
    msg, _ = run(root, Net(sha="<html>rate limit</html>"))
    assert "Update nicht möglich" in msg and (root / "rechnungen" / "web.py").read_text() == "OLD web"


def test_installed_version_without_version_file(tmp_path):
    assert update.installed_version(tmp_path) == "lokal"


# ------------------------------------------------------------------ never update under a running program
def test_app_running_sees_a_listening_port_only():
    import socket
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert update.app_running(port) is True
    finally:
        srv.close()
    assert update.app_running(port) is False                                         # nobody listens any more


def test_no_update_while_the_app_runs(monkeypatch, root):
    monkeypatch.delenv("RECHNUNGEN_NO_UPDATE", raising=False)
    monkeypatch.setattr(update, "repair_if_broken", lambda *a, **k: "")
    monkeypatch.setattr(update, "app_running", lambda port=0: True)
    monkeypatch.setattr(update, "check_and_update", lambda *a, **k: pytest.fail("must not update a running program"))
    assert "läuft schon" in update.main()
    monkeypatch.setattr(update, "app_running", lambda port=0: False)
    monkeypatch.setattr(update, "check_and_update", lambda *a, **k: "ok")
    assert update.main() == "ok"
    monkeypatch.setenv("RECHNUNGEN_NO_UPDATE", "1")
    assert "ausgeschaltet" in update.main()


def test_a_second_start_only_opens_the_browser(monkeypatch):
    import socket
    import run
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert run.already_running(port) is True
        opened = []
        monkeypatch.setattr(run, "PORT", port)
        monkeypatch.setattr(run.webbrowser, "open", opened.append)
        monkeypatch.setattr(run, "create_app", lambda: pytest.fail("a second program must not be started"))
        run.main()                                                                     # returns at once instead of starting again
    finally:
        srv.close()
    assert opened == [f"http://127.0.0.1:{port}/"] and run.already_running(port) is False


# ------------------------------------------------------------------ certificate trouble on a PC (browser works, Python does not)
import ssl
from urllib.error import HTTPError


class FakeResponse:
    def __init__(self, data): self.data = data
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self.data


def test_fetch_tries_other_tls_settings_when_the_certificate_check_fails():
    seen = []

    def opener(req, timeout, context):
        seen.append(context)
        if len(seen) < 2:                                                            # the first (Windows store) context fails
            raise URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate"))
        return FakeResponse(b"ok")

    assert update.fetch("https://example.org", _open=opener) == b"ok"
    assert len(seen) == 2 and seen[0].verify_mode == seen[1].verify_mode == ssl.CERT_REQUIRED     # still verifies, never disabled
    assert seen[1].check_hostname is True and not (seen[1].verify_flags & getattr(ssl, "VERIFY_X509_STRICT", 0))


def test_fetch_does_not_retry_when_the_problem_is_not_the_certificate():
    calls = []

    def opener(req, timeout, context):
        calls.append(1)
        raise URLError(OSError("getaddrinfo failed"))

    with pytest.raises(URLError):
        update.fetch("https://example.org", _open=opener)
    assert len(calls) == 1


def test_fetch_gives_up_after_all_settings_failed():
    def opener(req, timeout, context):
        raise URLError(ssl.SSLCertVerificationError("certificate verify failed"))

    with pytest.raises(URLError, match="certificate verify failed"):
        update.fetch("https://example.org", _open=opener)


@pytest.mark.parametrize("error, expected", [
    (URLError(ssl.SSLCertVerificationError("certificate verify failed")), "SSLCertVerificationError"),
    (URLError(OSError("getaddrinfo failed")), "OSError: getaddrinfo failed"),
    (HTTPError("https://x", 403, "rate limit", {}, None), "Fehler 403"),
    (TimeoutError(), "TimeoutError"),
])
def test_the_message_names_the_real_reason(root, error, expected):
    msg, _ = run(root, Net(error=error))
    assert "Update nicht möglich" in msg and expected in msg and "OpenSSL" in msg and "aaaaaaa" in msg
    if "SSL" in expected:
        assert "certificate verify failed" in msg


# ------------------------------------------------------------------ OneDrive / virus scanner locks files: never leave a half-replaced program
def test_any_error_while_replacing_puts_the_old_version_back(root, monkeypatch):
    real = update._copy_file

    def flaky(src, dst):
        if dst.name == "neu.html":                                                   # fails in the middle of the new templates
            raise PermissionError(5, "Zugriff verweigert")
        real(src, dst)

    monkeypatch.setattr(update, "_copy_file", flaky)
    monkeypatch.setattr(update.time, "sleep", lambda s: None)
    msg, _ = run(root, Net())
    assert "Update nicht möglich" in msg and "Zugriff verweigert" in msg and "wiederhergestellt" in msg
    assert (root / "rechnungen" / "web.py").read_text() == "OLD web" and (root / "run.py").read_text() == "OLD run"
    assert (root / "rechnungen" / "templates" / "alt.html").read_text() == "stale"           # every old file is back ...
    assert not (root / "rechnungen" / "templates" / "neu.html").exists() and not (root / "README.md").exists()   # ... new ones are gone
    assert (root / "requirements.txt").read_text() == "Flask>=2\n"
    assert (root / ".version").read_text().startswith(SHA_A) and (root / "data" / "rechnungen.db").read_text() == "DATABASE"


def test_folders_are_never_deleted_so_a_locked_pycache_cannot_break_the_update(root, monkeypatch):
    cache = root / "rechnungen" / "__pycache__"
    cache.mkdir(); (cache / "web.cpython-313.pyc").write_bytes(b"locked")
    real_rmtree = update.shutil.rmtree

    def rmtree(path, *a, **k):
        if "rechnungen" in Path(path).parts and ".update-tmp" not in Path(path).parts and ".vorherige-version" not in Path(path).parts:
            raise PermissionError(5, "Zugriff verweigert", str(path))                        # what OneDrive did on Hazel's PC
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(update.shutil, "rmtree", rmtree)
    msg, _ = run(root, Net())
    assert "Neue Version bbbbbbb installiert" in msg
    assert (root / "rechnungen" / "web.py").read_text() == "NEW web" and (cache / "web.cpython-313.pyc").exists()
    assert not (root / "rechnungen" / "templates" / "alt.html").exists()                        # stale file still removed


def test_a_stale_file_that_cannot_be_removed_does_not_stop_the_update(root, monkeypatch):
    real = Path.unlink

    def unlink(self, *a, **k):
        if self.name == "alt.html":
            raise PermissionError(5, "Zugriff verweigert")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(update.time, "sleep", lambda s: None)
    msg, _ = run(root, Net())
    assert "Neue Version bbbbbbb installiert" in msg and (root / "rechnungen" / "web.py").read_text() == "NEW web"


def test_a_short_lock_is_waited_out(tmp_path, monkeypatch):
    monkeypatch.setattr(update.time, "sleep", lambda s: None)
    attempts = []

    def action():
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(5, "Zugriff verweigert")
        return "ok"

    assert update._retry(action, tmp_path / "x") == "ok" and len(attempts) == 3
    with pytest.raises(PermissionError):
        update._retry(lambda: (_ for _ in ()).throw(PermissionError(5, "x")), tmp_path / "x", tries=2)


def full_program(r: Path, text: str) -> None:
    for name in update.MUST_HAVE:
        (r / name).parent.mkdir(parents=True, exist_ok=True); (r / name).write_text(text)
    (r / "rechnungen" / "templates").mkdir(exist_ok=True); (r / "rechnungen" / "templates" / "dashboard.html").write_text(text)


def test_a_broken_installation_repairs_itself_from_the_backup(tmp_path):
    r = tmp_path / "app"
    full_program(r, "NEW")
    full_program(r / ".vorherige-version", "OLD")
    assert update.repair_if_broken(r) == ""                                                # intact: nothing to do
    import shutil
    shutil.rmtree(r / "rechnungen" / "templates")                                           # what the cut-off update left behind
    msg = update.repair_if_broken(r)
    assert "wiederhergestellt" in msg and (r / "rechnungen" / "templates" / "dashboard.html").read_text() == "OLD"
    assert (r / "rechnungen" / "web.py").read_text() == "OLD" and update.repair_if_broken(r) == ""


def test_a_broken_installation_without_backup_says_what_to_do(tmp_path):
    r = tmp_path / "app"
    full_program(r, "X")
    (r / "rechnungen" / "templates" / "dashboard.html").unlink()
    assert "ZIP neu entpacken" in update.repair_if_broken(r)


def test_start_repairs_first_and_then_updates(tmp_path, monkeypatch):
    monkeypatch.delenv("RECHNUNGEN_NO_UPDATE", raising=False)
    monkeypatch.setattr(update, "app_running", lambda port=0: False)
    monkeypatch.setattr(update, "repair_if_broken", lambda *a, **k: "repariert")
    monkeypatch.setattr(update, "check_and_update", lambda *a, **k: "aktualisiert")
    assert update.main() == "repariert\naktualisiert"
