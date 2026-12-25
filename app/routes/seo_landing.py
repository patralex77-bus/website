from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from flask import Blueprint, abort, render_template, request

seo_landing_bp = Blueprint("seo_landing", __name__)

_CONTENT_PATH = Path(__file__).with_name("seo_landing_content.json")


def _load_pages() -> list[dict]:
    return json.loads(_CONTENT_PATH.read_text(encoding="utf-8"))


LANDING_PAGES = _load_pages()
LANDING_URLS = ["/" + page["slug"] for page in LANDING_PAGES]


def _site_url(path: str) -> str:
    return request.url_root.rstrip("/") + "/" + path.lstrip("/")


def _render(slug: str):
    page = next((item for item in LANDING_PAGES if item["slug"] == slug), None)
    if not page:
        abort(404)

    prepared = deepcopy(page)
    prepared["canonical"] = _site_url(prepared["slug"])

    return render_template(
        "public/seo_landing.html",
        page=prepared,
        landing_pages=LANDING_PAGES,
    )


for _page in LANDING_PAGES:
    _slug = _page["slug"]
    seo_landing_bp.add_url_rule(
        "/" + _slug,
        endpoint=_slug.replace("-", "_"),
        view_func=(lambda slug=_slug: _render(slug)),
    )
