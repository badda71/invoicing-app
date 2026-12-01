"""Renders invoice PDFs that follow the layout of the old Word template (Rechnungsvorlage.docx)."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from xml.sax.saxutils import escape

from pypdf import PdfWriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, NextPageTemplate,
                                PageTemplate, Paragraph, Spacer, Table, TableStyle)

from .util import de_date, eur, fill, full_name, greeting

W, H = A4
LM = RM = 25 * mm
LOGO_NAME = "logo.png"        # optional: <data>/logo.png is printed above the letterhead (upload under Einstellungen)

_FONTS = None


def _fonts():
    """Prefer Calibri (as in the Word template); fall back to metric-compatible/open fonts."""
    global _FONTS
    if _FONTS:
        return _FONTS
    candidates = [
        ("Calibri", r"C:\Windows\Fonts\calibri.ttf", r"C:\Windows\Fonts\calibrib.ttf"),
        ("Carlito", "/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf",
         "/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf"),
        ("LiberationSans", "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
        ("DejaVuSans", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]
    for name, regular, bold in candidates:
        if os.path.exists(regular) and os.path.exists(bold):
            pdfmetrics.registerFont(TTFont(name, regular))
            pdfmetrics.registerFont(TTFont(name + "-Bold", bold))
            pdfmetrics.registerFontFamily(name, normal=name, bold=name + "-Bold",
                                          italic=name, boldItalic=name + "-Bold")
            _FONTS = (name, name + "-Bold")
            return _FONTS
    _FONTS = ("Helvetica", "Helvetica-Bold")   # built in; handles ä ö ü ß €
    return _FONTS


def _para(text: str) -> str:
    return escape(text).replace("\n", "<br/>")


def address_lines(inv) -> list:
    lines = [
        inv["recipient_salutation"],
        full_name(inv["recipient_first"], inv["recipient_last"]),
        inv["recipient_street"],
        full_name(inv["recipient_zip"], inv["recipient_city"]),
    ]
    return [x for x in lines if x]


def render_invoice(inv, lines, settings: dict, out_path, logo=None) -> None:
    regular, bold = _fonts()
    number = inv["number"]
    values = {"Nummer": number, "Tage": settings.get("payment_days", "14"),
              "Faellig": de_date(inv["due_date"]), "Betrag": eur(inv["total_cents"])}

    body = ParagraphStyle("body", fontName=regular, fontSize=11, leading=14.5, spaceAfter=0)
    right = ParagraphStyle("right", parent=body, alignment=TA_RIGHT)
    cell = ParagraphStyle("cell", parent=body, leading=13.5)

    doc = BaseDocTemplate(
        str(out_path), pagesize=A4, leftMargin=LM, rightMargin=RM, topMargin=25 * mm, bottomMargin=20 * mm,
        title=f"Rechnung Nr. {number}", author=settings.get("signature", ""), creator="Rechnungen-App",
    )
    body_w = W - LM - RM
    frame_kw = dict(leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    first = Frame(LM, 20 * mm, body_w, H - 118 * mm - 20 * mm, id="first", **frame_kw)
    later = Frame(LM, 20 * mm, body_w, H - 30 * mm - 20 * mm, id="later", **frame_kw)

    def draw_first(c, d):
        c.saveState()
        title_y = 28 * mm
        if logo and Path(logo).exists():                   # centred logo, title and subtitle move down a little
            iw, ih = ImageReader(str(logo)).getSize()
            lh = 20 * mm
            lw = min(lh * iw / ih, 60 * mm)
            lh = lw * ih / iw
            c.drawImage(str(logo), (W - lw) / 2, H - 8 * mm - lh, width=lw, height=lh, mask="auto")
            title_y = 8 * mm + lh + 7 * mm
        c.setFont(bold, 16)
        c.drawCentredString(W / 2, H - title_y, settings.get("business_title", ""))
        c.setFont(regular, 11)
        c.drawCentredString(W / 2, H - title_y - 7 * mm, settings.get("business_subtitle", ""))
        # small sender line above the address (visible in window envelopes)
        sender = settings.get("sender_line", "")
        c.setFont(regular, 8)
        c.drawString(LM, H - 53 * mm, sender)
        c.setLineWidth(0.4)
        c.line(LM, H - 53 * mm - 1.6, LM + pdfmetrics.stringWidth(sender, regular, 8), H - 53 * mm - 1.6)
        # address block
        c.setFont(regular, 11)
        y = H - 61 * mm
        for line in address_lines(inv):
            c.drawString(LM, y, line)
            y -= 14
        # contact lines (right aligned) and date
        y = H - 92 * mm
        for line in [l for l in settings.get("contact_lines", "").splitlines() if l.strip()]:
            c.drawRightString(W - RM, y, line)
            y -= 14
        c.drawRightString(W - RM, H - 110 * mm, de_date(inv["invoice_date"]))
        c.restoreState()

    def draw_later(c, d):
        c.saveState()
        c.setFont(regular, 9)
        c.drawRightString(W - RM, H - 15 * mm, f"Rechnung Nr. {number} – Seite {d.page}")
        c.restoreState()

    doc.addPageTemplates([PageTemplate("first", [first], onPage=draw_first),
                          PageTemplate("later", [later], onPage=draw_later)])

    # --- table: Datum | Bezeichnung | EUR, wrapped by a "Rechnung Nr." heading row and a total row
    rows = [[Paragraph(f"<b>Rechnung Nr. {escape(number)}</b>", cell), "", ""],
            [Paragraph("Datum", cell), Paragraph("Bezeichnung", cell), Paragraph("EUR", ParagraphStyle("h", parent=cell, alignment=TA_RIGHT))]]
    for ln in lines:
        rows.append([Paragraph(de_date(ln["service_date"]), cell),
                     Paragraph(_para(ln["description"]), cell),
                     Paragraph(eur(ln["amount_cents"]), ParagraphStyle("a", parent=cell, alignment=TA_RIGHT))])
    last = len(rows)
    rows.append([Paragraph("<b>Rechnungsbetrag</b>", cell), "",
                 Paragraph(f"<b>{eur(inv['total_cents'])}</b>", ParagraphStyle("t", parent=cell, alignment=TA_RIGHT))])
    table = Table(rows, colWidths=[36.2 * mm, 96.9 * mm, 26.9 * mm], repeatRows=2)
    table.setStyle(TableStyle([
        ("SPAN", (0, 0), (-1, 0)),
        ("LINEABOVE", (0, 0), (-1, 0), 0.8, colors.black),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
        ("LINEBELOW", (0, 1), (-1, 1), 0.5, colors.black),
        ("LINEABOVE", (0, last), (-1, last), 0.5, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 2), (-1, 2), 9), ("TOPPADDING", (0, last), (-1, last), 9),
        ("LEFTPADDING", (0, 0), (0, -1), 2), ("RIGHTPADDING", (-1, 0), (-1, -1), 2),
    ]))

    closing = [
        Spacer(1, 16),
        Paragraph(_para(settings.get("thanks_text", "")), body),
        Paragraph(_para(fill(settings.get("payment_text", ""), values)), body),
        Paragraph(_para("IBAN: " + settings.get("iban", "")), body),
        Paragraph(_para(fill(settings.get("reference_text", ""), values)), body),
        Spacer(1, 20),
        Paragraph(_para(settings.get("closing_text", "")), body),
        Spacer(1, 26),
        Paragraph(_para(settings.get("signature", "")), body),
        Spacer(1, 14),
        Paragraph(_para(settings.get("note_text", "")), ParagraphStyle("note", parent=body, fontSize=10, leading=13)),
    ]
    story = [
        NextPageTemplate("later"),
        Paragraph(_para(greeting(inv["recipient_salutation"], inv["recipient_last"])), body),
        Spacer(1, 12),
        Paragraph(_para(settings.get("intro_text", "")), body),
        Spacer(1, 10),
        table,
        KeepTogether(closing),
    ]
    doc.build(story)


def safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def render_invoice_file(inv, lines, settings: dict, data_dir: Path):
    """Write the invoice PDF below <data>/invoices/<year>/ and make it read-only.
    Returns (path relative to data_dir, sha256)."""
    year = inv["invoice_date"][:4]
    name = safe_filename(f"{inv['number']} - {inv['recipient_last']}, {inv['recipient_first']}".rstrip(", ")) + ".pdf"
    folder = Path(data_dir) / "invoices" / year
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    if path.exists():
        raise FileExistsError(f"PDF existiert bereits: {path}")
    render_invoice(inv, lines, settings, path, logo=Path(data_dir) / LOGO_NAME)
    digest = sha256_file(path)
    os.chmod(path, stat.S_IREAD)   # discourage accidental edits (read-only flag also works on Windows)
    return str(path.relative_to(data_dir)), digest


def remove_file(path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
    except FileNotFoundError:
        pass


def merge_pdfs(paths) -> bytes:
    """Combine several PDFs into one (used for the print run of letter invoices)."""
    import io
    writer = PdfWriter()
    for p in paths:
        writer.append(str(p))
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
