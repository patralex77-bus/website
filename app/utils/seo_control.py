"""Read-only Search Console control center."""
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree
from concurrent.futures import ThreadPoolExecutor
import requests
from flask import current_app
from .google_reporting import configured, cipher, token_request
from ..models import GoogleReportingCredential

SITE = "https://austria-express.eu/"
API = "https://www.googleapis.com/webmasters/v3/sites/" + quote(SITE, safe="")
TARGETS = {"bus mieten wien":"bus-mieten-wien","busvermietung wien":"bus-mieten-wien","reisebus mieten wien":"reisebus-mieten-wien","busunternehmen wien":"busunternehmen-wien","schulfahrten wien":"schulfahrten-wien","schulausflug":"schulausflug-wien","flughafentransfer wien":"flughafentransfer-wien-gruppen","mannschaftsbus mieten":"mannschaftsbus-mieten-wien","doppeldecker bus mieten":"doppeldecker-bus-mieten-wien","betriebsausflug ideen":"firmenausflug-bus-wien","bus mieten mit fahrer":"bus-rental","schulausflug wien":"schulausflug-wien","schulausflug bus":"schulausflug-wien","vereinsausflug bus":"vereinsausflug-bus-wien","vereinsfahrt planen bus":"vereinsausflug-bus-wien","reisebus für vereine":"vereinsausflug-bus-wien","bus für firmenausflug":"firmenausflug-bus-wien","kindertransport wien":"kindertransport-wien","gruppentransport wien":"transportservice-wien"}
KEYWORDS = list(TARGETS)

def inventory():
    from ..routes.public import sitemap_xml
    response = current_app.make_response(sitemap_xml())
    root = ElementTree.fromstring(response.get_data())
    return sorted({n.text for n in root.findall(".//{*}loc") if n.text and n.text.startswith(SITE) and urlsplit(n.text).netloc == "austria-express.eu"})

def control(selected, period):
    result = {"urls": inventory(), "keywords": KEYWORDS, "targets": TARGETS}
    credential = GoogleReportingCredential.query.get(1)
    if not configured() or not credential:
        result["error"] = "Google-Verbindung fehlt."
        return result
    try:
        token = token_request(grant_type="refresh_token", refresh_token=cipher().decrypt(credential.encrypted_token.encode()).decode())["access_token"]
    except Exception:
        result["error"] = "Google-Verbindung fehlgeschlagen. Bitte erneut verbinden."
        return result
    headers = {"Authorization": "Bearer " + token}
    end = datetime.utcnow().date() - timedelta(days=3)
    start = end - timedelta(days=int(period)-1)
    result["range"] = f"{start} bis {end}"
    body = {"startDate":str(start), "endDate":str(end), "dataState":"final"}
    def call(method, url, payload=None):
        try:
            response = requests.request(method, url, headers=headers, json=payload, timeout=(4,12))
            response.raise_for_status()
            return response.json(), None
        except requests.HTTPError as exc:
            status = exc.response.status_code
            hints = {400:"Anfrage oder Property prüfen",401:"Google erneut verbinden",403:"API-Freigabe und Property-Berechtigung prüfen",429:"API-Kontingent erreicht"}
            return {}, f"Google API: HTTP {status} – {hints.get(status, 'Google-Dienstfehler')}"
        except requests.Timeout:
            return {}, "Google API: Zeitüberschreitung (Timeout). Bitte erneut versuchen."
        except requests.ConnectionError:
            return {}, "Google API: Netzwerkverbindung fehlgeschlagen."
        except ValueError:
            return {}, "Google API: Ungültiges Antwortformat."
        except Exception as exc:
            return {}, "Google API: " + type(exc).__name__
    jobs = {
        "sitemaps": ("GET", API+"/sitemaps", None),
        "pages": ("POST", API+"/searchAnalytics/query", dict(body, dimensions=["page"], rowLimit=250)),
        "queries": ("POST", API+"/searchAnalytics/query", dict(body, dimensions=["query"], rowLimit=250)),
    }
    for keyword in KEYWORDS:
        jobs["keyword:"+keyword] = ("POST", API+"/searchAnalytics/query", dict(body, dimensions=["page"], dimensionFilterGroups=[{"filters":[{"dimension":"query","operator":"equals","expression":keyword}]}], rowLimit=25))
    if selected in result["urls"]:
        jobs["inspection"] = ("POST", "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect", {"inspectionUrl":selected,"siteUrl":SITE,"languageCode":"de-DE"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {k:pool.submit(call,*v) for k,v in jobs.items()}
        for k,f in futures.items():
            result[k], result[k+"_error"] = f.result()
    result["keyword_status"] = {}
    for keyword, target in TARGETS.items():
        key = "keyword:"+keyword
        rows = result.get(key, {}).get("rows", [])
        if result.get(key+"_error"):
            status = "API-Fehler"
        elif not rows:
            status = "Keine Daten"
        else:
            leading = max(rows, key=lambda row: row.get("impressions", 0))
            status = "Zielseite führend" if urlsplit(leading["keys"][0]).path.rstrip("/") == "/"+target else "Andere Seite führend"
        result["keyword_status"][keyword] = status
    from .seo_history import history
    result["history"] = history(period)
    result["selected"] = selected if selected in result["urls"] else ""
    return result
