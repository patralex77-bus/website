"""SEC-001: conservative form validation, shared rate limits and quarantine."""
import hashlib
import hmac
import ipaddress
import re
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo
import requests
from flask import current_app, request
from sqlalchemy import text
from ..extensions import db

LIMITS = {
    "contact": {"name":160,"organisation":200,"email":255,"phone":80,"request_type":120,"preferred_contact":80,"preferred_contact_method":80,"subject":255,"message":12000},
    "bus": {"contact_name":160,"organisation":180,"email":255,"phone":80,"customer_type":100,"trip_type":100,"departure_place":255,"destination":255,"date_start":40,"date_end":40,"time_departure":40,"time_return":40,"bus_size":100,"route_description":12000,"group_notes":4000,"special_needs":4000,"school_destination_slug":255},
    "review":{"customer_name":160,"organisation":160,"email":255,"phone":80,"trip_type":80,"review_text":12000},
}

def client_ip():
    # Trust only the final proxy-appended address on Render, never arbitrary
    # client-supplied leftmost X-Forwarded-For values.
    raw = request.remote_addr or "unknown"
    if current_app.config.get("SEC_RENDER_PROXY"):
        raw = request.headers.get("X-Forwarded-For", raw).split(",")[-1].strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return request.remote_addr or "unknown"

def _digest(value):
    return hmac.new(str(current_app.secret_key).encode(), value.encode(), hashlib.sha256).hexdigest()

def rate_allowed(email):
    # Shared atomic counters across Gunicorn workers and instances, 10-minute
    # fixed windows, with bounded retention. No raw address/email stored.
    now = int(time.time()) // 600
    keys = [("ip:" + client_ip(), 60)]
    if email:
        keys.append(("email:" + email.casefold(), 8))
    allowed = True
    for value, maximum in sorted(keys):
        count = db.session.execute(text(
            "INSERT INTO sec_form_rate (key, bucket, hits) VALUES (:key,:bucket,1) "
            "ON CONFLICT (key,bucket) DO UPDATE SET hits=sec_form_rate.hits+1 RETURNING hits"
        ), {"key":_digest(value),"bucket":now}).scalar_one()
        allowed = allowed and count <= maximum
    db.session.execute(text("DELETE FROM sec_form_rate WHERE bucket < :old"), {"old":now-144})
    db.session.commit()
    return allowed

def verify_turnstile():
    site = current_app.config.get("TURNSTILE_SITE_KEY")
    secret = current_app.config.get("TURNSTILE_SECRET_KEY")
    if not site and not secret:
        return True
    token = request.form.get("cf-turnstile-response","")
    if not site or not secret or not token or len(token)>2048:
        return False
    try:
        result = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret":secret,"response":token}, timeout=(3,5)).json()
        return result.get("success") is True and result.get("hostname") in current_app.config["TURNSTILE_HOSTNAMES"] and result.get("action") == "public_form"
    except (requests.RequestException, ValueError, AttributeError):
        return False

def protect(kind):
    f = request.form
    if not rate_allowed(f.get("email","")[:255].strip()):
        return ["Zu viele Anfragen. Bitte versuchen Sie es in einigen Minuten erneut."]
    if f.get("website_url","").strip() or not verify_turnstile():
        return ["Sicherheitsprüfung fehlgeschlagen. Bitte versuchen Sie es erneut."]
    errors = []
    for field, cap in LIMITS[kind].items():
        value = f.get(field,"").strip()
        if len(value)>cap or "\x00" in value:
            errors.append("Bitte prüfen Sie die Länge und Zeichen Ihrer Angaben.")
            break
    email = f.get("email","").strip()
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+",email):
        errors.append("Bitte geben Sie eine gültige E-Mail-Adresse ein.")
    if kind == "bus":
        dates = {}
        today = datetime.now(ZoneInfo("Europe/Vienna")).date()
        for field in (("date_start",) if f.get("request_kind")=="school" else ("date_start","date_end")):
            value = f.get(field,"").strip()
            if value:
                try:
                    d = date.fromisoformat(value)
                    if d < today or d.isoformat() != value:
                        raise ValueError()
                    dates[field] = d
                except ValueError:
                    errors.append("Bitte geben Sie ein gültiges Reisedatum ab heute ein.")
        if len(dates)==2 and dates["date_end"] < dates["date_start"]:
            errors.append("Das Rückreisedatum darf nicht vor dem Abreisedatum liegen.")
        for field in (("passengers","bus_count") if f.get("request_kind")=="school" else ("days","passengers","bus_count")):
            value = f.get(field,"").strip()
            if value and (not re.fullmatch(r"[0-9]{1,6}",value) or not 1<=int(value)<=100000):
                errors.append("Bitte geben Sie positive, gültige Anzahlen ein.")
        for field in ("time_departure","time_return"):
            value = f.get(field,"").strip()
            if value and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",value):
                errors.append("Bitte geben Sie eine gültige Uhrzeit ein.")
    if kind == "review" and f.get("rating","5") not in {"1","2","3","4","5"}:
        errors.append("Bitte wählen Sie eine Bewertung von 1 bis 5.")
    return errors

def score(kind, form):
    # Multiple signals; never classify by language, nationality, or free email domain.
    fields = {"contact":("subject","message"),"bus":("departure_place","destination","route_description","group_notes","special_needs"),"review":("review_text",)}[kind]
    content = " ".join(form.get(k,"") for k in fields).casefold()
    points, reasons = 0, []
    def add(n, reason):
        nonlocal points
        points += n
        reasons.append(reason)
    links = len(re.findall(r"https?://|www\.",content))
    if links >= 3: add(30,"Mehrere Weblinks")
    if re.search(r"\b(unsubscribe|opt out|abmelden)\b",content): add(35,"Abmeldewerbung")
    if re.search(r"\b(lead gen|lead generation|ai voice agent|seo services|buy backlinks|marketing agency|new leads)\b",content): add(35,"Werbliche Dienstleistungen")
    if re.search(r"\b(free trial|days are free|no card is needed|test it yourself)\b",content): add(25,"Werbliches Testangebot")
    if kind=="bus" and form.get("departure_place","").strip().isdigit(): add(40,"Numerischer Abfahrtsort")
    gibberish = sum(bool(re.fullmatch(r"[A-Za-z]{18,}",form.get(k,"").strip()) and re.search(r"[a-z][A-Z]",form.get(k,""))) for k in fields)
    if gibberish >= 2: add(40,"Ungewöhnliche Zeichenfolgen")
    if kind == "bus" and form.get("request_kind") != "school":
        try:
            days = int(form.get("days",""))
            duration = (date.fromisoformat(form.get("date_end","")) - date.fromisoformat(form.get("date_start",""))).days + 1
            if abs(days-duration)>2: add(35,"Reisedauer und Datumsangaben weichen ab")
        except ValueError:
            pass
    return min(points,100), "; ".join(reasons)

def migrate():
    """Idempotent additive migration; preserve every existing row."""
    from sqlalchemy import inspect
    with db.engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(20830523)"))
        for table in ("bus_rental_requests","contact_requests"):
            cols = {c["name"] for c in inspect(conn).get_columns(table)}
            for name, ddl in (("spam_previous_status","VARCHAR(40)"),("spam_score","INTEGER"),("spam_reason","TEXT")):
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
