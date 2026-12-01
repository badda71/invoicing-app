"""Where the app keeps its data (database, invoice PDFs, backups)."""
from __future__ import annotations

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent


def data_dir() -> Path:
    """Default: a 'data' folder next to the app. Override with the RECHNUNGEN_DATA environment variable."""
    p = Path(os.environ.get("RECHNUNGEN_DATA") or APP_DIR.parent / "data")
    p.mkdir(parents=True, exist_ok=True)
    return p
