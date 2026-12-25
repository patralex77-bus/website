import re
from flask import request
from ..models import LeadAttribution

def attach_attribution(item, kind):
    source = request.form.get("_ae_source", "")
    landing = request.form.get("_ae_landing", "")
    device = request.form.get("_ae_device", "")
    if source not in {"Google Organic", "Paid Search", "Social", "Campaign", "Referral", "Direct / Unknown"}:
        return
    if not re.fullmatch(r"/[a-zA-Z0-9/_-]{0,239}", landing):
        return
    if device not in {"Mobile", "Desktop / Tablet"}:
        return
    item.attribution = LeadAttribution(source=source, landing=landing, device=device, form_kind=kind)
