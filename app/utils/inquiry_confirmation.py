"""CRM-001: receipt confirmation, immutable PDF copy, explicit admin retry."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

from flask import current_app
from ..extensions import db
from ..models import BusRentalRequest, ContactRequest, InquiryConfirmation, InquiryConfirmationTemplate, utcnow
from .email_notifications import send_email

VIENNA = ZoneInfo("Europe/Vienna")
COMPANY = "AUSTRIAN INCENTIVE SERVICE GmbH"
CONTACT = "office@austria-express.eu | +43 676 849 113 200 | austria-express.eu"
ADDRESS = "Landstraßer Hauptstraße 2, Büro M2.01.27, 1030 Wien, Österreich"
REGISTER = "FN 296632 z · HG Wien · UID ATU 63609848"
DEFAULTS = {
    "bus-de": ("Bestätigung Ihrer Busanfrage", "Guten Tag,\n\nvielen Dank für Ihre Anfrage und Ihr Interesse an Austria Express. Wir haben Ihre Anfrage erhalten und prüfen Ihre Angaben. Unser Team meldet sich mit einem individuellen Angebot.\n\nEine Zusammenfassung Ihrer Anfrage finden Sie im beigefügten PDF-Dokument."),
    "bus-en": ("Confirmation of your coach enquiry", "Hello,\n\nThank you for your enquiry and interest in Austria Express. We have received your enquiry and are reviewing your details. Our team will be in touch with an individual quotation.\n\nA summary of your enquiry is attached as a PDF."),
    "contact-de": ("Bestätigung Ihrer Kontaktanfrage", "Guten Tag,\n\nvielen Dank für Ihre Nachricht. Wir haben Ihre Anfrage erhalten und werden uns so bald wie möglich bei Ihnen melden."),
    "contact-en": ("Confirmation of your contact enquiry", "Hello,\n\nThank you for your message. We have received your enquiry and will get back to you as soon as possible."),
}
DISCLAIMER = {
    "de": "Diese Eingangsbestätigung ist keine verbindliche Buchungsbestätigung, kein Vertrag und kein verbindliches Angebot. Etwaige angezeigte Richtpreise sind unverbindlich.",
    "en": "This acknowledgement is not a binding booking confirmation, contract or binding quotation. Any indicative prices shown are non-binding.",
}


def lang(value):
    return "en" if value == "en" else "de"


def kind_for(item):
    return "bus" if isinstance(item, BusRentalRequest) else "contact"


def local_time(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(VIENNA)


def reference_for(item):
    year = local_time(item.created_at).year
    prefix = "AE" if kind_for(item) == "bus" else "AE-K"
    return f"{prefix}-{year}-{item.id:05d}"


def get_record(item):
    key = "bus_id" if kind_for(item) == "bus" else "contact_id"
    return InquiryConfirmation.query.filter_by(**{key: item.id}).first()


def create_record(item, language):
    """Call after flush while the original insert is still in the transaction."""
    key = "bus_id" if kind_for(item) == "bus" else "contact_id"
    record = InquiryConfirmation(**{key: item.id}, reference=reference_for(item), language=lang(language))
    db.session.add(record)
    return record


def templates():
    result = {key: {"subject": value[0], "body": value[1]} for key, value in DEFAULTS.items()}
    for row in InquiryConfirmationTemplate.query.all():
        if row.key in result:
            result[row.key] = {"subject": row.subject, "body": row.body}
    return result


def recipient_address(value):
    """Disallow address lists, display names, injection and unsafe SMTP envelopes."""
    if not value or any(c in value for c in "\r\n\x00,;<>"):
        raise ValueError("invalid recipient")
    address = Address(addr_spec=value)
    if not address.username or not address.domain or "." not in address.domain:
        raise ValueError("invalid recipient")
    return address.addr_spec


def mail_text(item, language, ref):
    language = lang(language)
    key = f"{kind_for(item)}-{language}"
    template = templates()[key]
    label = "Ihre Anfragenummer" if language == "de" else "Your enquiry reference"
    regards = "Mit freundlichen Grüßen\nIhr Austria Express Team" if language == "de" else "Kind regards\nYour Austria Express team"
    return (f"{template['subject']} – {ref}",
            f"{template['body']}\n\n{label}: {ref}\n\n{DISCLAIMER[language]}\n\n{regards}\n{COMPANY}\n{ADDRESS}\n{CONTACT}\n{REGISTER}")


def _date(value, language):
    if value:
        try:
            d = datetime.fromisoformat(value)
            return d.strftime("%d.%m.%Y") if language == "de" else d.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return value


def pdf_fields(item, language):
    """Only submitted/customer-visible details, never internal CRM notes or prices."""
    de = language == "de"
    choose = lambda a, b: a if de else b
    req = [choose("WC", "WC") if item.req_wc else "", "USB" if item.req_usb else "",
           "220V" if item.req_power else "", "WLAN" if item.req_wifi and de else ("Wi-Fi" if item.req_wifi else ""),
           choose("Doppeldecker", "Double-decker") if item.req_doubledecker else "",
           choose("Bordküche", "Onboard kitchen") if item.req_kitchen else ""]
    # The school route summary may contain public indicative prices. Reproduce the
    # actual submitted itinerary and notes, with the non-binding disclaimer on every PDF.
    return [
        (choose("Kontakt", "Contact"), item.contact_name),
        (choose("Firma / Schule", "Company / school"), item.organisation),
        ("E-Mail", item.email),
        (choose("Telefon", "Phone"), item.phone),
        (choose("Kundentyp", "Customer type"), item.customer_type),
        (choose("Reiseart", "Trip type"), item.trip_type),
        (choose("Abfahrtsort", "Departure location"), item.departure_place),
        (choose("Reiseziel", "Destination"), item.destination),
        (choose("Abreisedatum", "Departure date"), _date(item.date_start, language)),
        (choose("Rückreisedatum", "Return date"), _date(item.date_end, language)),
        (choose("Abfahrtszeit", "Departure time"), item.time_departure),
        (choose("Rückfahrt / Ende", "Return / end time"), item.time_return),
        (choose("Tage", "Days"), item.days),
        (choose("Passagiere", "Passengers"), item.passengers),
        (choose("Fahrzeugwunsch", "Requested vehicle"), item.bus_size),
        (choose("Anzahl Busse", "Number of coaches"), item.bus_count),
        (choose("Ausstattung", "Equipment"), ", ".join(filter(None, req))),
        (choose("Route / Programm", "Route / itinerary"), item.route_description),
        (choose("Gruppenhinweise", "Group notes"), item.group_notes),
        (choose("Besondere Anforderungen", "Special requirements"), item.special_needs),
    ]


def _fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    # Prefer the bundled Unicode font; regular/bold system alternatives are
    # available on Debian, and ReportLab's own Vera is a final fallback.
    import reportlab
    root = Path(current_app.root_path) / "static" / "fonts"
    candidates = [(root / "CRM-DejaVuSans.ttf", root / "CRM-DejaVuSans-Bold.ttf"),
                  (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
                  (Path(reportlab.__file__).parent / "fonts" / "Vera.ttf", Path(reportlab.__file__).parent / "fonts" / "VeraBd.ttf")]
    for regular, bold in candidates:
        if regular.is_file() and bold.is_file():
            if "CRMRegular" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("CRMRegular", str(regular)))
                pdfmetrics.registerFont(TTFont("CRMBold", str(bold)))
            return "CRMRegular", "CRMBold"
    return "Helvetica", "Helvetica-Bold"


def build_pdf(item, language, ref):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.utils import ImageReader
    language = lang(language)
    de = language == "de"
    regular, bold = _fonts()
    title = "Anfragebestätigung" if de else "Enquiry acknowledgement"
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=42, leftMargin=42,
                            topMargin=100, bottomMargin=78, title=f"{title} {ref}", author=COMPANY)
    red = colors.HexColor("#BE123C")
    ink = colors.HexColor("#142030")
    muted = colors.HexColor("#526072")
    heading = ParagraphStyle("crmTitle", fontName=bold, fontSize=25, leading=31, textColor=ink, spaceAfter=12)
    sub = ParagraphStyle("crmSub", fontName=bold, fontSize=12, leading=17, textColor=red, spaceAfter=8)
    label = ParagraphStyle("crmLabel", fontName=bold, fontSize=8.5, leading=12, textColor=muted, spaceBefore=8, keepWithNext=True)
    normal = ParagraphStyle("crmNormal", fontName=regular, fontSize=10.5, leading=15, textColor=ink, splitLongWords=True)
    note = ParagraphStyle("crmNote", fontName=regular, fontSize=9, leading=13, textColor=muted, spaceAfter=12)
    def para(text, style):
        # Escape all user content, including malicious ReportLab markup.
        value = "".join(c if c in "\n\t" or ord(c) >= 32 else " " for c in str(text))
        return Paragraph(escape(value).replace("\n", "<br/>"), style)
    issued = local_time(item.created_at).strftime("%d.%m.%Y %H:%M" if de else "%Y-%m-%d %H:%M")
    story = [para(title, heading), para(ref, sub),
             para(("Eingang am " if de else "Received on ") + issued + " (Europe/Vienna)", normal),
             Spacer(1, 5), para("Status: Anfrage eingegangen" if de else "Status: Enquiry received", sub),
             para(DISCLAIMER[language], note)]
    fields = pdf_fields(item, language)
    short_label = ParagraphStyle("crmTableLabel", parent=label, spaceBefore=0, keepWithNext=False)
    rows = [[para(name, short_label), para(value, normal)] for name, value in fields[:-3] if value is not None and value != ""]
    if rows:
        table = Table(rows, colWidths=[155, doc.width-155], hAlign="LEFT", splitByRow=True)
        table.setStyle(TableStyle([
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("ROWBACKGROUNDS", (0,0), (-1,-1), [colors.HexColor("#F3F6F9"), colors.white]),
            ("LEFTPADDING", (0,0), (-1,-1), 8),
            ("RIGHTPADDING", (0,0), (-1,-1), 8),
            ("TOPPADDING", (0,0), (-1,-1), 4),
            ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ]))
        story.extend([table, Spacer(1, 7)])
    for name, value in fields[-3:]:
        if value is not None and value != "":
            story.append(para(name, label))
            story.append(para(value, normal))
    logo = Path(current_app.root_path) / "static" / "images" / "austria-express-logo-v1.png"
    logo_image = None
    if logo.is_file():
        from PIL import Image
        with Image.open(logo) as source:
            source = source.convert("RGBA")
            source.thumbnail((650, 220), Image.Resampling.LANCZOS)
            white = Image.new("RGB", source.size, "white")
            white.paste(source, mask=source.getchannel("A"))
            logo_image = ImageReader(white)
    def decorate(canvas, doc):
        w,h = A4
        if logo_image is not None:
            canvas.drawImage(logo_image, 42, h-79, width=208, height=69, preserveAspectRatio=True, anchor="c", mask="auto")
        else:
            canvas.setFont(bold, 18)
            canvas.setFillColor(red)
            canvas.drawString(42, h-46, "Austria Express")
        canvas.setStrokeColor(colors.HexColor("#E2E8F0"))
        canvas.line(42, h-88, w-42, h-88)
        canvas.line(42, 64, w-42, 64)
        canvas.setFont(regular, 8)
        canvas.setFillColor(muted)
        canvas.drawString(42, 51, COMPANY + " | " + ADDRESS)
        canvas.drawString(42, 39, CONTACT)
        canvas.drawString(42, 27, REGISTER)
        canvas.drawRightString(w-42, 27, f"{doc.page}")
    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return buffer.getvalue()


def dispatch(item, *, manual=False, language=None):
    """Claim the attempt in DB before SMTP. No background replay of old mail.

    A worker interruption leaves a visible 'sending' status; explicit retries are
    possible after 5 minutes. Do not retry an uncertain SMTP delivery automatically.
    """
    model, item_id = type(item), item.id
    item = model.query.filter_by(id=item_id).with_for_update().populate_existing().first()
    if not item or item.status == "spam":
        db.session.rollback()
        return False, "Spam oder nicht vorhandene Anfrage."
    row = get_record(item)
    if row is None:
        if not manual:
            db.session.rollback()
            return False, "Keine Bestätigungsdaten vorhanden."
        row = create_record(item, language or "de")
        db.session.flush()
    if not manual and row.attempts:
        db.session.rollback()
        return False, "Bestätigung wurde bereits verarbeitet."
    if row.status == "sending" and row.attempted_at and utcnow() - local_time(row.attempted_at).astimezone(timezone.utc) < timedelta(minutes=5):
        db.session.rollback()
        return False, "Bestätigung wird gerade gesendet. Bitte warten."
    # Language of existing original PDF is immutable, even for retries.
    if manual and not row.pdf and not row.attempts and language:
        row.language = lang(language)
    row.status = "sending"
    row.attempts += 1
    row.attempted_at = utcnow()
    row.last_error = None
    attempt = row.attempts
    row_id = row.id
    db.session.commit()
    try:
        # Store PDF before attempting SMTP, so failed deliveries also have a copy.
        if kind_for(item) == "bus" and row.pdf is None:
            row.pdf = build_pdf(item, row.language, row.reference)
            db.session.commit()
        recipient = recipient_address(item.email)
        subject, body = mail_text(item, row.language, row.reference)
        attachment = (f"Anfrage_{row.reference}.pdf", row.pdf) if row.pdf else None
        ok, _detail = send_email(subject, body, to_email=recipient,
                                 reply_to="office@austria-express.eu", attachment=attachment)
        error = None if ok else "SMTP-Zustellung fehlgeschlagen oder deaktiviert."
    except Exception:
        current_app.logger.exception("CRM confirmation failed (reference %s)", row.reference)
        db.session.rollback()
        ok, error = False, "Bestätigung konnte nicht erstellt oder gesendet werden."
    row = db.session.get(InquiryConfirmation, row_id)
    if row and row.attempts == attempt:
        row.status = "sent" if ok else "failed"
        row.last_error = error
        if ok:
            row.sent_at = utcnow()
        db.session.commit()
    return ok, "Bestätigung gesendet." if ok else error


def dispatch_safely(item):
    try:
        return dispatch(item)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("CRM confirmation dispatch could not complete")
        return False, "Bestätigung konnte nicht gesendet werden."
