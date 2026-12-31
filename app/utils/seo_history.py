"""Property-level exact keyword snapshots, without page-level double counting."""
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from ..extensions import db
from ..models import SeoKeywordSnapshot
from .seo_control import KEYWORDS, API
from .seo_monitor import call

def collect(token):
    end = datetime.now(timezone.utc).date() - timedelta(days=3)
    jobs = []
    for period in (7, 28, 30, 90):
        for offset in (0, period):
            last = end - timedelta(days=offset)
            for keyword in KEYWORDS:
                if db.session.get(SeoKeywordSnapshot, (keyword, period, last)) is None:
                    jobs.append((keyword, period, last))
    db.session.rollback()
    def fetch(job):
        keyword, period, last = job
        body = {"startDate": str(last-timedelta(days=period-1)), "endDate": str(last),
                "dataState": "final", "aggregationType": "byProperty",
                "dimensionFilterGroups": [{"filters": [{"dimension": "query", "operator": "equals", "expression": keyword}]}]}
        data, error = call(token, API+"/searchAnalytics/query", body)
        return job, data, error
    saved = 0
    errors = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for (keyword, period, last), data, error in pool.map(fetch, jobs):
            if error:
                errors[error] = errors.get(error, 0) + 1
            else:
                rows = data.get("rows", [])
                db.session.merge(SeoKeywordSnapshot(keyword=keyword, period=period, end_date=last,
                    payload={"metrics": rows[0] if rows else None}))
                db.session.commit()
                saved += 1
    return {"saved": saved, "pending": len(jobs), "errors": errors, "total": SeoKeywordSnapshot.query.count()}

def history(period):
    period = int(period)
    end = datetime.now(timezone.utc).date()-timedelta(days=3)
    rows = SeoKeywordSnapshot.query.filter_by(period=period).filter(
        SeoKeywordSnapshot.end_date >= end-timedelta(days=max(90,period))).order_by(SeoKeywordSnapshot.end_date).all()
    result = {k: {"current": None, "previous": None, "points": []} for k in KEYWORDS}
    for row in rows:
        if row.keyword not in result:
            continue
        item = result[row.keyword]
        metrics = row.payload.get("metrics")
        if row.end_date == end:
            item["current"] = metrics
        if row.end_date == end-timedelta(days=period):
            item["previous"] = metrics
        if metrics and row.end_date >= end-timedelta(days=90):
            item["points"].append({"date": str(row.end_date), "position": metrics["position"]})
    return result
