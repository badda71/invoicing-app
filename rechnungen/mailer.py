"""E-mail drafts with the invoice PDF attached. The user always reviews and sends manually.

Two ways, chosen by the setting `mail_method`:
  outlook - Outlook desktop via COM (needs `pywin32`), same as the old macro: opens a draft window.
  eml     - writes a .eml file flagged as unsent (X-Unsent: 1) and opens it with the default mail
            program; Outlook shows it as an editable draft. Needs no extra package.
  auto    - Outlook if pywin32 is installed on Windows, otherwise eml.
Errors are raised, never swallowed (the old macro used On Error Resume Next).
"""
from __future__ import annotations

import os
import sys
from email.message import EmailMessage
from pathlib import Path

from .util import de_date, eur, fill, geehrte_r


class MailError(Exception):
    pass


def template_values(inv) -> dict:
    return {
        "Nummer": inv["number"],
        "Anrede": inv["recipient_salutation"],
        "Vorname": inv["recipient_first"],
        "Nachname": inv["recipient_last"],
        "geehrte_r": geehrte_r(inv["recipient_salutation"]),
        "Betrag": eur(inv["total_cents"]),
        "Faellig": de_date(inv["due_date"]),
        "Datum": de_date(inv["invoice_date"]),
    }


def compose(inv, settings: dict):
    values = template_values(inv)
    subject = fill(settings["mail_subject"], values)
    body = fill(settings["mail_body"], values)
    body = body.replace("geehrte/r  ", "geehrte/r ")      # no salutation set: avoid a double space
    return subject, body


def build_eml(inv, pdf_path: Path, settings: dict, out_dir: Path) -> Path:
    subject, body = compose(inv, settings)
    msg = EmailMessage()
    msg["To"] = inv["recipient_email"]
    msg["Subject"] = subject
    msg["X-Unsent"] = "1"
    msg.set_content(body)
    pdf_path = Path(pdf_path)
    msg.add_attachment(pdf_path.read_bytes(), maintype="application", subtype="pdf", filename=pdf_path.name)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{inv['number']}.eml"
    out.write_bytes(bytes(msg))
    return out


def _outlook_draft(to: str, subject: str, body: str, attachment: Path) -> None:
    try:
        import win32com.client  # type: ignore
    except ImportError as e:
        raise MailError("Für Outlook wird das Paket 'pywin32' benötigt (pip install pywin32).") from e
    try:
        app = win32com.client.Dispatch("Outlook.Application")
        mail = app.CreateItem(0)
        mail.To = to
        mail.Subject = subject
        mail.BodyFormat = 1          # plain text, like the old macro
        mail.Body = body
        mail.Attachments.Add(str(attachment))
        mail.Display()
    except Exception as e:           # surface COM errors to the user
        raise MailError(f"Outlook konnte den Entwurf nicht öffnen: {e}") from e


def _open_file(path: Path) -> bool:
    if hasattr(os, "startfile"):     # Windows
        os.startfile(str(path))      # type: ignore[attr-defined]
        return True
    return False


def open_draft(inv, pdf_path: Path, settings: dict, data_dir: Path) -> str:
    """Open an e-mail draft for the invoice. Returns the method used ('outlook' or 'eml')."""
    if not inv["recipient_email"].strip():
        raise MailError("Diese Rechnung hat keine E-Mail-Adresse.")
    if not Path(pdf_path).exists():
        raise MailError("Die PDF-Datei der Rechnung wurde nicht gefunden.")
    method = settings.get("mail_method", "auto")
    if method == "auto":
        method = "eml"
        if sys.platform == "win32":
            try:
                import win32com.client  # type: ignore  # noqa: F401
                method = "outlook"
            except ImportError:
                pass
    if method == "outlook":
        subject, body = compose(inv, settings)
        _outlook_draft(inv["recipient_email"], subject, body, Path(pdf_path))
        return "outlook"
    eml = build_eml(inv, pdf_path, settings, Path(data_dir) / "mail")
    if not _open_file(eml):
        raise MailError(f"Der Entwurf wurde als Datei gespeichert, konnte aber nicht automatisch geöffnet werden: {eml}")
    return "eml"
