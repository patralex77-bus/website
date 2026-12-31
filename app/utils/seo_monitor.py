from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
from ..extensions import db
from ..models import SeoInspection, SeoSitemapSnapshot, GoogleReportingCredential, SeoChange
from .google_reporting import configured, cipher, token_request
from .seo_control import SITE, API, inventory

def access_token():
    item = db.session.get(GoogleReportingCredential, 1)
    if not configured() or not item:
        raise ValueError("Google-Verbindung fehlt")
    return token_request(grant_type="refresh_token", refresh_token=cipher().decrypt(item.encrypted_token.encode()).decode())["access_token"]

def call(token, url, body=None):
    try:
        headers = {"Authorization":"Bearer "+token}
        response = requests.get(url, headers=headers, timeout=(4,12)) if body is None else requests.post(url, headers=headers, json=body, timeout=(4,12))
        response.raise_for_status()
        return response.json(), None
    except requests.HTTPError as exc:
        return {}, "HTTP "+str(exc.response.status_code)
    except Exception as exc:
        return {}, type(exc).__name__

def inspect(url, token):
    data, error = call(token, "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect", {"inspectionUrl":url,"siteUrl":SITE,"languageCode":"de-DE"})
    payload = data.get("inspectionResult",{}).get("indexStatusResult",{})
    if not payload.get("verdict"):
        error = error or "Kein Indexstatus"
    db.session.add(SeoInspection(url=url,payload=payload,error=error))
    db.session.commit()
    return error

def sitemap(token):
    data,error = call(token, API+"/sitemaps")
    db.session.add(SeoSitemapSnapshot(payload=data,error=error))
    db.session.commit()
    return error

def overview():
    urls = inventory()
    rows = []
    counts = dict(indexed=0,not_indexed=0,unknown=0)
    for url in urls:
        latest = SeoInspection.query.filter_by(url=url).order_by(SeoInspection.id.desc()).first()
        good = SeoInspection.query.filter_by(url=url,error=None).order_by(SeoInspection.id.desc()).limit(2).all()
        p = good[0].payload if good else {}
        verdict = p.get("verdict")
        state = "indexed" if verdict=="PASS" else "not_indexed" if verdict in ("FAIL","NEUTRAL") else "unknown"
        counts[state] += 1
        warnings = []
        if len(good)>1 and good[1].payload.get("verdict")=="PASS" and state=="not_indexed":
            warnings.append("Index verloren")
        if p.get("googleCanonical") and p["googleCanonical"]!=url:
            warnings.append("Google Canonical abweichend")
        if p.get("robotsTxtState")=="DISALLOWED":
            warnings.append("Robots blockiert")
        rows.append(dict(url=url,state=state,p=p,latest=latest,good=good[0] if good else None,warnings=warnings))
    return dict(rows=rows,counts=counts,trend=trend(urls),local=local,changes=SeoChange.query.order_by(SeoChange.id.desc()).limit(200).all(),history=SeoInspection.query.order_by(SeoInspection.id.desc()).limit(200).all(),sitemaps=SeoSitemapSnapshot.query.order_by(SeoSitemapSnapshot.id.desc()).limit(30).all())

def daily():
    now = datetime.now(ZoneInfo("Europe/Vienna"))
    if now.hour < 6:
        return
    cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    urls = inventory()
    pending = [url for url in urls if not SeoInspection.query.filter(SeoInspection.url==url, SeoInspection.checked_at>=cutoff, SeoInspection.error.is_(None)).first()]
    needs_sitemap = not SeoSitemapSnapshot.query.filter(SeoSitemapSnapshot.checked_at>=cutoff, SeoSitemapSnapshot.error.is_(None)).first()
    if not pending and not needs_sitemap:
        return
    token=access_token()
    for url in pending:
        inspect(url,token)
    if needs_sitemap:
        sitemap(token)

def local(value):
    if not value:
        return "—"
    if isinstance(value,str):
        try:
            value=datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None:
        value=value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo("Europe/Vienna")).strftime("%d.%m.%Y %H:%M:%S")

def trend(urls):
    zone=ZoneInfo("Europe/Vienna")
    cutoff=datetime.now(timezone.utc)-timedelta(days=90)
    q=SeoInspection.query.filter(SeoInspection.url.in_(urls),SeoInspection.error.is_(None))
    states={}
    for url in urls:
        old=q.filter(SeoInspection.url==url,SeoInspection.checked_at<cutoff).order_by(SeoInspection.checked_at.desc(),SeoInspection.id.desc()).first()
        if old:
            states[url]=old.payload.get("verdict")
    days={}
    for row in q.filter(SeoInspection.checked_at>=cutoff).order_by(SeoInspection.checked_at,SeoInspection.id).yield_per(500):
        stamp=row.checked_at
        if stamp.tzinfo is None:
            stamp=stamp.replace(tzinfo=timezone.utc)
        day=stamp.astimezone(zone).date().isoformat()
        states[row.url]=row.payload.get("verdict")
        days[day]={"day":day,"indexed":sum(v=="PASS" for v in states.values()),"total":len(urls),"known":sum(v in ("PASS","FAIL","NEUTRAL") for v in states.values())}
    return list(days.values())


def start_worker_monitor(app):
    import threading
    import time
    from sqlalchemy import text
    def loop():
        time.sleep(60)
        while True:
            try:
                with app.test_request_context("/", base_url=SITE):
                    if configured() and db.engine.dialect.name == "postgresql":
                        with db.engine.connect() as conn:
                            acquired = conn.execute(text("SELECT pg_try_advisory_lock(20830523)")).scalar()
                            try:
                                if acquired:
                                    daily()
                                    app.logger.warning("SEO index monitoring cycle completed")
                                    if datetime.now(ZoneInfo("Europe/Vienna")).hour >= 6:
                                        from .seo_history import collect
                                        count = collect(access_token())
                                        app.logger.warning("SEO keyword history saved: %s snapshots", count)
                            finally:
                                if acquired:
                                    conn.execute(text("SELECT pg_advisory_unlock(20830523)"))
            except Exception as exc:
                app.logger.warning("SEO monitoring deferred: %s", type(exc).__name__)
            time.sleep(3600)
    threading.Thread(target=loop, name="seo-monitor", daemon=True).start()
