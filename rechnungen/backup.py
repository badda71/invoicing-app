"""Backups: a daily copy of the database on start, and on-demand full backups (db + invoice PDFs)."""
from __future__ import annotations

import sqlite3
import zipfile
from datetime import date, datetime
from pathlib import Path

KEEP_DAILY = 30


def daily_backup(conn: sqlite3.Connection, data_dir: Path) -> Path | None:
    folder = Path(data_dir) / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"rechnungen-{date.today().isoformat()}.db"
    if target.exists():
        return None
    dest = sqlite3.connect(str(target))
    try:
        conn.backup(dest)          # consistent copy even while the app is running
    finally:
        dest.close()
    old = sorted(folder.glob("rechnungen-*.db"))[:-KEEP_DAILY]
    for f in old:
        f.unlink()
    return target


def full_backup(conn: sqlite3.Connection, data_dir: Path) -> Path:
    """Zip with a consistent database copy plus all invoice PDFs."""
    data_dir = Path(data_dir)
    folder = data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    tmp_db = folder / f".tmp-{stamp}.db"
    dest = sqlite3.connect(str(tmp_db))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    zip_path = folder / f"komplett-{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(tmp_db, "rechnungen.db")
        for pdf in (data_dir / "invoices").rglob("*.pdf"):
            z.write(pdf, str(pdf.relative_to(data_dir)))
    tmp_db.unlink()
    return zip_path
