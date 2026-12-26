"""Website booking sync. No GA identifiers or contact data in logs/results.
New transfers only start on explicit confirmation of a final gross amount.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal
import requests

from .extensions import db
from .models import AE1OrderSync, BusRentalRequest, MarketingOrderValue

BASE_URL = "https://ae1.onrender.com/internal/website-orders"


def enabled():
    return len(os.environ.get("AE1_WEBSITE_BRIDGE_TOKEN", "")) >= 32


def mark_changed(request_id, *, create=False, existing_order_id=None):
    """Caller holds booking row lock. Commit this in the same transaction."""
    row = db.session.get(AE1OrderSync, request_id)
    if row is None and create:
        row = AE1OrderSync(request_id=request_id, existing_order_id=existing_order_id)
        db.session.add(row)
    if row is not None:
        row.state = "pending"
        row.last_error = None
    return row


def build_payload(item, value, row):
    if item.status != "accepted" or value is None:
        return {"state": "inactive"}
    payload = {
        "state": "confirmed", "reference": value.reference,
        "gross_eur": str(value.gross), "currency": "EUR", "price_basis": "gross",
        "start_date": item.date_start or "", "end_date": item.date_end or item.date_start or "",
        "start_time": item.time_departure or "", "end_time": item.time_return or "",
        "departure_place": item.departure_place, "destination": item.destination,
        "passengers": item.passengers, "bus_count": item.bus_count,
        "bus_size": item.bus_size, "trip_type": item.trip_type,
        "customer_type": item.customer_type, "organisation": item.organisation,
        "contact_name": item.contact_name, "email": item.email, "phone": item.phone,
        "route_description": item.route_description, "group_notes": item.group_notes,
        "special_needs": item.special_needs,
        "requirements": [label for field, label in [
            ("req_wc", "WC"), ("req_usb", "USB"), ("req_power", "220V"),
            ("req_wifi", "WLAN"), ("req_doubledecker", "Doppeldecker"), ("req_kitchen", "Bordküche")
        ] if getattr(item, field, False)],
        "existing_order_id": row.remote_order_id or row.existing_order_id,
    }
    attr = item.attribution
    if attr is not None:
        payload["attribution"] = {key: getattr(attr, key) for key in ("source", "landing", "device", "form_kind")}
    return payload


def sync_one(request_id):
    """Lock per booking during a bounded HTTPS request.

    AE1 is authoritative for dispatch, budget confirmations and cancellations.
    The committed retry record makes a response loss safe.
    """
    item = BusRentalRequest.query.filter_by(id=request_id).with_for_update().first()
    row = AE1OrderSync.query.filter_by(request_id=request_id).with_for_update().first()
    if not item or not row:
        db.session.rollback()
        return "not_queued"
    if not enabled():
        db.session.rollback()
        return "disabled"
    row.attempts = (row.attempts or 0) + 1
    row.checked_at = datetime.now(timezone.utc)
    payload = build_payload(item, db.session.get(MarketingOrderValue, item.id), row)
    # No automatic backfill of historical values without a queue record.
    try:
        response = requests.post(
            f"{BASE_URL}/{item.id}",
            json=payload, headers={"Authorization": "Bearer " + os.environ["AE1_WEBSITE_BRIDGE_TOKEN"]},
            timeout=(3, 5), allow_redirects=False,
        )
        if response.status_code != 200:
            row.state, row.last_error = "error", f"HTTP {response.status_code}"
        else:
            result = response.json()
            state = result.get("state")
            remote_id = result.get("order_id")
            if not result.get("ok") or state not in {"linked", "review", "inactive"} or (
                state != "inactive" and (type(remote_id) is not int or remote_id <= 0)
            ) or (row.remote_order_id and remote_id != row.remote_order_id):
                row.state, row.last_error = "error", "invalid_response"
            else:
                row.state, row.last_error = state, None
                if remote_id is not None:
                    row.remote_order_id = remote_id
                # Allowlisted operational fields only; no contact data.
                row.remote_summary = {k: result.get(k) for k in (
                    "operational_status", "order_status", "budget_review",
                    "expense_budget_eur", "staff_budget_eur", "planned_direct_eur",
                    "review_reason", "contract_gross_eur",
                )}
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        row.state, row.last_error = "error", "connection_or_response"
    db.session.commit()
    return row.state


def sync_batch(limit=100):
    if not enabled():
        return {}
    # Poll least recently checked first, including delivered rows, so budget
    # and lifecycle transitions become visible in the website dashboard.
    ids = [r[0] for r in db.session.query(AE1OrderSync.request_id)
           .order_by(AE1OrderSync.checked_at.asc().nullsfirst(), AE1OrderSync.request_id)
           .limit(limit).all()]
    db.session.rollback()
    counts = {}
    for request_id in ids:
        result = sync_one(request_id)
        counts[result] = counts.get(result, 0) + 1
    return counts


def start_worker_sync(app):
    """Run only after Gunicorn forks, never in the master/Flask dev server."""
    import threading
    import time
    from sqlalchemy import text
    if not enabled() or os.environ.get("AE1_AUTOSYNC_ENABLED", "true").lower() != "true":
        return

    def loop():
        time.sleep(20)
        while True:
            try:
                with app.app_context():
                    # In production the website uses PostgreSQL. No scheduler
                    # in local SQLite; CLI/manual sync remains available.
                    if db.engine.dialect.name == "postgresql":
                        with db.engine.connect() as conn:
                            acquired = conn.execute(text("SELECT pg_try_advisory_lock(20830522)")).scalar()
                            try:
                                if acquired:
                                    sync_batch(50)
                            finally:
                                if acquired:
                                    conn.execute(text("SELECT pg_advisory_unlock(20830522)"))
            except Exception:
                app.logger.warning("AE1 periodic sync deferred")
            time.sleep(300)

    app.logger.info("AE1 periodic synchronization enabled")
    threading.Thread(target=loop, name="ae1-sync", daemon=True).start()
