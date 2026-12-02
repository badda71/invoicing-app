"""Start the invoicing app and open it in the browser:  python run.py"""
import os
import socket
import sys
import threading
import webbrowser

sys.dont_write_bytecode = True       # .pyc files only get locked by OneDrive / virus scanners and make updates fail

from rechnungen.web import create_app

HOST = "127.0.0.1"          # only reachable from this computer
PORT = int(os.environ.get("RECHNUNGEN_PORT", "5000"))


def already_running(port: int = 0) -> bool:
    try:
        with socket.create_connection((HOST, port or PORT), timeout=0.5):
            return True
    except OSError:
        return False


def main() -> None:
    url = f"http://{HOST}:{PORT}/"
    if already_running():                # a second start must not start a second program (or fail with a cryptic message)
        print(f"Rechnungen läuft schon in einem anderen Fenster - es wird dort geöffnet: {url}")
        print("(Gehört der Port zu einem anderen Programm, dieses beenden oder die Umgebungsvariable RECHNUNGEN_PORT ändern.)")
        webbrowser.open(url)
        return
    app = create_app()
    threading.Timer(1.0, webbrowser.open, args=[url]).start()
    print(f"Rechnungen läuft auf {url}  -  dieses Fenster offen lassen, zum Beenden schließen (Strg+C).")
    print(f"Daten liegen in: {app.config['DATA_DIR']}")
    app.run(host=HOST, port=PORT, debug=False)


if __name__ == "__main__":
    main()
