import os
import time
import hashlib
import base64
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
import requests
from cryptography.fernet import Fernet
from flask import current_app
from ..models import GoogleReportingCredential

SCOPES = ["https://www.googleapis.com/auth/analytics.readonly", "https://www.googleapis.com/auth/webmasters.readonly"]
REDIRECT = "https://austria-express.eu/admin/marketing/google/callback"
TOKEN_URL = "https://oauth2.googleapis.com/token"
_cache = {}

def configured():
    return all(os.getenv(k, "").strip() for k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"))

def cipher():
    secret = current_app.secret_key
    if not secret or secret == "dev-secret-change-me":
        raise ValueError("Production secret required")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("google-reporting-v1:" + secret).encode()).digest()))

def token_request(**data):
    response = requests.post(TOKEN_URL, data=dict(data, client_id=os.environ["GOOGLE_OAUTH_CLIENT_ID"], client_secret=os.environ["GOOGLE_OAUTH_CLIENT_SECRET"]), timeout=8)
    response.raise_for_status()
    return response.json()

def report(period):
    credential = GoogleReportingCredential.query.get(1)
    if not configured() or not credential:
        return {"connected": False, "configured": configured()}
    key = (period, hashlib.sha256(credential.encrypted_token.encode()).hexdigest())
    cached = _cache.get(key)
    if cached and time.monotonic() - cached[0] < 900:
        return cached[1]
    result = {"connected": True, "configured": True}
    try:
        refresh = cipher().decrypt(credential.encrypted_token.encode()).decode()
        token = token_request(grant_type="refresh_token", refresh_token=refresh)["access_token"]
    except Exception:
        result["error"] = "Google-Verbindung fehlgeschlagen. Bitte erneut verbinden."
        return result
    headers = {"Authorization": "Bearer " + token}
    today = datetime.now(ZoneInfo("Europe/Vienna")).date()
    days = int(period) if period in ("7","30","90","365") else 365
    end = today - timedelta(days=1)
    start = end - timedelta(days=days-1)
    result["range"] = f"{start} bis {end}"
    result["days"] = days
    def post(url, body):
        r = requests.post(url, headers=headers, json=body, timeout=8)
        r.raise_for_status()
        return r.json()
    try:
        url = "https://analyticsdata.googleapis.com/v1beta/properties/571619542:runReport"
        dates = [{"startDate":str(start),"endDate":str(end)}]
        metrics = ["totalUsers","sessions","screenPageViews"]
        data = post(url, {"dateRanges":dates,"metrics":[{"name":m} for m in metrics]})
        vals = data.get("rows", [{}])[0].get("metricValues", []) if data.get("rows") else []
        ga = dict(zip(metrics,[int(v["value"]) for v in vals])) if vals else dict.fromkeys(metrics,0)
        events = ["generate_lead","phone_click","whatsapp_click","email_click"]
        data = post(url, {"dateRanges":dates,"dimensions":[{"name":"eventName"}],"metrics":[{"name":"eventCount"}],"dimensionFilter":{"filter":{"fieldName":"eventName","inListFilter":{"values":events}}}})
        ga.update(dict.fromkeys(events,0))
        for row in data.get("rows",[]):
            ga[row["dimensionValues"][0]["value"]] = int(row["metricValues"][0]["value"])
        result["ga"] = ga
    except Exception:
        result["ga_error"] = "GA4-Daten derzeit nicht verfügbar. Berechtigungen prüfen."
    try:
        site = quote("https://austria-express.eu/", safe="")
        url = f"https://www.googleapis.com/webmasters/v3/sites/{site}/searchAnalytics/query"
        seo_end = today - timedelta(days=3)
        seo_start = seo_end - timedelta(days=days-1)
        body = {"startDate":str(seo_start),"endDate":str(seo_end),"dataState":"final"}
        result["seo_range"] = f"{seo_start} bis {seo_end}"
        result["seo"] = (post(url,body).get("rows") or [{}])[0]
        result["queries"] = post(url,dict(body,dimensions=["query"],rowLimit=25)).get("rows",[])
        result["pages"] = post(url,dict(body,dimensions=["page"],rowLimit=25)).get("rows",[])
    except Exception:
        result["seo_error"] = "Search Console-Daten derzeit nicht verfügbar. Berechtigungen prüfen."
    if not result.get("ga_error") and not result.get("seo_error"):
        if len(_cache)>=20:
            _cache.clear()
        _cache[key] = (time.monotonic(),result)
    return result
