r"""Self-update: fetches the newest version of the program from GitHub (public repository, no password needed).

Called by start.bat before the program starts:   .venv\Scripts\python update.py

* Only program files are replaced. The folders  data  (database, PDFs, backups, logo)  and  .venv  are never touched.
* Without internet, or on any problem, the version that is already installed simply starts (nothing is changed).
* The previous version is kept in  .vorherige-version  (one generation) and restored if the new one does not start.
* Switch off:  set RECHNUNGEN_NO_UPDATE=1
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPO = os.environ.get("RECHNUNGEN_UPDATE_REPO", "badda71/invoicing-app")      # owner/name of the public repository
PORT = int(os.environ.get("RECHNUNGEN_PORT", "5000"))
BRANCH = "main"
ROOT = Path(__file__).resolve().parent
KEEP = {"data", ".venv", ".git", ".version", ".vorherige-version", "__pycache__", ".pytest_cache", "start.bat"}
MUST_HAVE = ("rechnungen/web.py", "rechnungen/__init__.py", "run.py", "requirements.txt")


def app_running(port: int = 0) -> bool:
    """True if something already answers on the app's port - i.e. the app is running in another window."""
    try:
        with socket.create_connection(("127.0.0.1", port or PORT), timeout=0.5):
            return True
    except OSError:
        return False


def fetch(url: str, accept: str | None = None, timeout: int = 10) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "invoicing-app-updater", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:          # https only: certificates are checked by Python
        return r.read()


def verify_start(root: Path) -> bool:
    """Does the new program at least import? (run in a separate process, so nothing stays loaded here)"""
    r = subprocess.run([sys.executable, "-c", "import rechnungen.web"], cwd=str(root), capture_output=True, timeout=120)
    return r.returncode == 0


def _read_version(root: Path) -> dict:
    try:
        sha, _, req = (root / ".version").read_text(encoding="utf-8").strip().partition(" ")
        return {"sha": sha, "req": req}
    except OSError:
        return {"sha": "", "req": ""}


def installed_version(root: Path = ROOT) -> str:
    return _read_version(root)["sha"][:7] or "lokal"


def _mirror(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def check_and_update(root: Path = ROOT, repo: str = REPO, fetch=fetch, verify=verify_start, install_requirements=None) -> str:
    """Returns a short German message for the user. Never raises."""
    try:
        return _update(Path(root), repo, fetch, verify, install_requirements)
    except Exception as e:                                           # no internet, GitHub down, broken zip, disk full ...
        why = str(e) if isinstance(e, (ValueError, RuntimeError)) else type(e).__name__      # our own messages are readable
        return f"Update nicht möglich ({why}) - es wird die vorhandene Version {installed_version(Path(root))} gestartet."


def _update(root: Path, repo: str, fetch, verify, install_requirements) -> str:
    current = _read_version(root)
    latest = fetch(f"https://api.github.com/repos/{repo}/commits/{BRANCH}", accept="application/vnd.github.sha").decode().strip()
    if len(latest) != 40 or any(c not in "0123456789abcdef" for c in latest):
        raise ValueError("unerwartete Antwort von GitHub")
    if latest == current["sha"]:
        return f"Programm ist aktuell (Version {latest[:7]})."

    blob = fetch(f"https://codeload.github.com/{repo}/zip/refs/heads/{BRANCH}", timeout=120)
    z = zipfile.ZipFile(io.BytesIO(blob))
    names = z.namelist()
    top = names[0].split("/")[0] + "/"
    if not all(n.startswith(top) and ".." not in n.split("/") and not n.startswith("/") for n in names):
        raise ValueError("unerwarteter Inhalt der Update-Datei")
    for must in MUST_HAVE:
        if top + must not in names:
            raise ValueError(f"Update-Datei unvollständig ({must} fehlt)")

    staging = root / ".update-tmp"
    if staging.exists():
        shutil.rmtree(staging)
    try:
        z.extractall(staging)
        new = staging / top.rstrip("/")
        backup = root / ".vorherige-version"
        if backup.exists():
            shutil.rmtree(backup)
        backup.mkdir()
        replaced = []
        for item in sorted(new.iterdir()):                           # copy the old program aside, then put the new one in place
            if item.name in KEEP:
                continue
            target = root / item.name
            if target.exists():
                (shutil.copytree if target.is_dir() else shutil.copy2)(target, backup / item.name)
            replaced.append(item.name)
            if item.is_dir():
                _mirror(item, target)
            else:
                shutil.copy2(item, target)
        news = new / "start.bat"
        note = ""
        if news.exists() and (not (root / "start.bat").exists() or news.read_bytes() != (root / "start.bat").read_bytes()):
            shutil.copy2(news, root / "start.bat.neu")               # start.bat is running right now: never overwrite it
            note = " Es gibt auch eine neue start.bat.neu - bei Gelegenheit start.bat damit ersetzen."

        req_hash = hashlib.sha256((new / "requirements.txt").read_bytes()).hexdigest()[:16]
        if req_hash != current["req"]:
            (install_requirements or _pip_install)(root)
        if not verify(root):                                         # the new version does not start -> back to the old one
            for name in replaced:
                target = root / name
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                if (backup / name).exists():
                    (shutil.copytree if (backup / name).is_dir() else shutil.copy2)(backup / name, target)
            raise RuntimeError("die neue Version startet nicht, die alte wurde wiederhergestellt")
        (root / ".version").write_text(f"{latest} {req_hash}\n", encoding="utf-8")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return f"Neue Version {latest[:7]} installiert (vorher: {current['sha'][:7] or 'lokal'}).{note}"


def _pip_install(root: Path) -> None:
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "-r", str(root / "requirements.txt")], check=True, timeout=600)


def main() -> str:
    if os.environ.get("RECHNUNGEN_NO_UPDATE") == "1":
        return "Automatisches Update ist ausgeschaltet."
    if app_running():                    # replacing files under a running program would mix old and new versions
        return "Das Programm läuft schon in einem anderen Fenster - Update wird übersprungen (nach dem Schließen beim nächsten Start)."
    return check_and_update()


if __name__ == "__main__":
    print("Suche nach Updates ...")
    print(main())
