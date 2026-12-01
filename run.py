"""Start the invoicing app and open it in the browser:  python run.py"""
import os
import threading
import webbrowser

from rechnungen.web import create_app

HOST = "127.0.0.1"          # only reachable from this computer
PORT = int(os.environ.get("RECHNUNGEN_PORT", "5000"))


def main() -> None:
    app = create_app()
    url = f"http://{HOST}:{PORT}/"
    threading.Timer(1.0, webbrowser.open, args=[url]).start()
    print(f"Rechnungen läuft auf {url}  -  dieses Fenster offen lassen, zum Beenden schließen (Strg+C).")
    print(f"Daten liegen in: {app.config['DATA_DIR']}")
    app.run(host=HOST, port=PORT, debug=False)


if __name__ == "__main__":
    main()
