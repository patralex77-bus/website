"""Public structured data. No visitor or request-form data is included."""
import os
from flask import request

PAGES = {
    "/": "Austria Express",
    "/bus-rental": "Bus Rental",
    "/schulen": "Schulfahrten",
    "/ausflugsziele": "Ausflugsziele für Gruppen",
    "/fuhrpark": "Fuhrpark",
    "/anfrage": "Anfrage",
    "/kontakt": "Kontakt",
    "/aktuelles": "Aktuelles",
    "/impressum": "Impressum",
    "/datenschutz": "Datenschutz",
    "/agb": "AGB",
}

def site_schema(page=None, post=None):
    if request.method not in {"GET", "HEAD"} or request.blueprint not in {"public", "seo_landing"}:
        return None
    path = request.path
    if path not in PAGES and page is None and post is None:
        return None
    base = os.getenv("PUBLIC_BASE_URL", "https://austria-express.eu").strip().rstrip("/") or "https://austria-express.eu"
    url = base + path
    org_id = base + "/#organization"
    site_id = base + "/#website"
    name = page["h1"] if page else (post.title if post else PAGES[path])
    org = {
        "@type": ["LocalBusiness", "Organization"], "@id": org_id,
        "name": "Austria Express", "legalName": "AUSTRIAN INCENTIVE SERVICE GmbH",
        "url": base + "/", "logo": base + "/static/images/austria-express-logo-v1.png",
        "telephone": "+43 676 849 113 200", "email": "office@austria-express.eu",
        "address": {"@type": "PostalAddress", "streetAddress": "Landstraßer Hauptstraße 2, Büro Top Nr. M2.01.27", "postalCode": "1030", "addressLocality": "Wien", "addressCountry": "AT"},
        "areaServed": ["Wien", "Niederösterreich", "Österreich", "Europa"],
    }
    graph = [org, {"@type": "WebSite", "@id": site_id, "url": base + "/", "name": "Austria Express", "publisher": {"@id": org_id}, "inLanguage": "de-AT"}]
    web = {"@type": "WebPage", "@id": url + "#webpage", "url": url, "name": name, "isPartOf": {"@id": site_id}, "inLanguage": "de-AT"}
    graph.append(web)
    if path != "/":
        crumbs = [{"@type": "ListItem", "position": 1, "name": "Startseite", "item": base + "/"}]
        if post:
            crumbs.append({"@type": "ListItem", "position": 2, "name": "Aktuelles", "item": base + "/aktuelles"})
        crumbs.append({"@type": "ListItem", "position": len(crumbs) + 1, "name": name, "item": url})
        graph.append({"@type": "BreadcrumbList", "@id": url + "#breadcrumb", "itemListElement": crumbs})
        web["breadcrumb"] = {"@id": url + "#breadcrumb"}
    if page or path in ("/bus-rental", "/schulen"):
        graph.append({"@type": "Service", "@id": url + "#service", "name": name, "url": url, "provider": {"@id": org_id}, "areaServed": ["Wien", "Österreich", "Europa"]})
        if page:
            graph[-1]["description"] = page["meta_description"]
    if post:
        article = {"@type": "BlogPosting", "@id": url + "#article", "headline": post.title, "mainEntityOfPage": {"@id": web["@id"]}, "publisher": {"@id": org_id}, "author": {"@id": org_id}, "inLanguage": "de-AT"}
        if post.published_at:
            article["datePublished"] = post.published_at.isoformat()
        if post.excerpt:
            article["description"] = post.excerpt
        graph.append(article)
    return {"@context": "https://schema.org", "@graph": graph}
