from __future__ import annotations

from functools import wraps
from decimal import Decimal
from urllib.parse import quote
from pathlib import Path

from flask import (
    Blueprint, current_app, flash, redirect, render_template, request, session, url_for, abort, send_file
)
from werkzeug.security import check_password_hash

from ..extensions import db
from ..models import (
    AdminUser, BlogPost, CustomerReview, ContactRequest, MediaFile, SchoolDestination, DestinationImage, SchoolDestinationPricing,
    FleetVehicle, VehicleImage, BusRentalRequest, PricingProfile, PricingCalculation, utcnow
)
from ..utils.csrf import validate_csrf_token
from ..utils.slug import slugify
from ..utils.uploads import save_uploaded_image, media_exists, r2_enabled, r2_client, bucket
from ..utils.pricing import calculate_price
from ..utils.email_notifications import get_email_settings, send_test_notification, send_email
from ..utils.inquiry_confirmation import get_record, reference_for, build_pdf, dispatch, lang, templates, DEFAULTS, mail_text
from ..models import InquiryConfirmationTemplate
from io import BytesIO


admin_bp = Blueprint("admin", __name__)


def current_admin():
    admin_id = session.get("admin_id")
    if not admin_id:
        return None
    return AdminUser.query.get(admin_id)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_admin():
            return redirect(url_for("admin.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def require_csrf() -> bool:
    if not validate_csrf_token(request.form.get("_csrf_token")):
        flash("Sicherheitsprüfung fehlgeschlagen. Bitte erneut versuchen.", "error")
        return False
    return True


def form_bool(name: str) -> bool:
    return bool(request.form.get(name))


def to_int(value, default=None):
    try:
        if value in (None, ""):
            return default
        return int(value)
    except ValueError:
        return default


def to_float(value, default=0):
    try:
        if value in (None, ""):
            return default
        return float(str(value).replace(",", "."))
    except ValueError:
        return default


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if not require_csrf():
            return redirect(url_for("admin.login"))

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        admin = AdminUser.query.filter_by(username=username, is_active=True).first()

        if admin and check_password_hash(admin.password_hash, password):
            session["admin_id"] = admin.id
            flash("Erfolgreich angemeldet.", "success")
            return redirect(request.args.get("next") or url_for("admin.dashboard"))

        flash("Login fehlgeschlagen.", "error")

    return render_template("admin/login.html")


@admin_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    if not require_csrf():
        return redirect(url_for("admin.dashboard"))
    session.pop("admin_id", None)
    flash("Abgemeldet.", "success")
    return redirect(url_for("admin.login"))


@admin_bp.route("/")
@login_required
def dashboard():
    counts = {
        "posts": BlogPost.query.count(),
        "reviews pending": CustomerReview.query.filter_by(status="pending").count(),
        "destinations": SchoolDestination.query.count(),
        "vehicles": FleetVehicle.query.count(),
        "bus requests": BusRentalRequest.query.filter_by(status="new").count(),
        "calculations": PricingCalculation.query.filter(~PricingCalculation.request.has(BusRentalRequest.status == "spam")).count(),
    }
    return render_template("admin/dashboard.html", counts=counts)


# ---------- Blog ----------
@admin_bp.route("/posts")
@login_required
def posts_list():
    status = request.args.get("status", "all")
    query = BlogPost.query
    if status != "all":
        query = query.filter_by(status=status)
    posts = query.order_by(BlogPost.sort_order.asc(), BlogPost.created_at.desc()).all()
    return render_template("admin/posts_list.html", posts=posts, selected_status=status)


@admin_bp.route("/posts/new", methods=["GET", "POST"])
@login_required
def post_new():
    if request.method == "POST":
        return save_post()
    return render_template("admin/post_form.html", post=None)


@admin_bp.route("/posts/<int:post_id>/edit", methods=["GET", "POST"])
@login_required
def post_edit(post_id: int):
    post = BlogPost.query.get_or_404(post_id)
    if request.method == "POST":
        return save_post(post)
    return render_template("admin/post_form.html", post=post)


def save_post(post: BlogPost | None = None):
    if not require_csrf():
        return redirect(url_for("admin.posts_list"))

    title = request.form.get("title", "").strip()
    slug = request.form.get("slug", "").strip() or slugify(title)
    body = request.form.get("body", "").strip()
    status = request.form.get("status", "draft")
    if status not in {"draft", "published", "archived"}:
        status = "draft"

    if not title or not body:
        flash("Titel und Text sind Pflichtfelder.", "error")
        return render_template("admin/post_form.html", post=post)

    duplicate = BlogPost.query.filter(BlogPost.slug == slug)
    if post:
        duplicate = duplicate.filter(BlogPost.id != post.id)
    if duplicate.first():
        flash("Slug existiert bereits.", "error")
        return render_template("admin/post_form.html", post=post)

    if post is None:
        post = BlogPost(title=title, slug=slug, body=body)
        db.session.add(post)

    post.title = title
    post.slug = slug
    post.category = request.form.get("category", "Allgemein").strip() or "Allgemein"
    post.excerpt = request.form.get("excerpt", "").strip() or None
    post.body = body
    post.status = status
    post.seo_title = request.form.get("seo_title", "").strip() or None
    post.seo_description = request.form.get("seo_description", "").strip() or None
    post.alt_text = request.form.get("alt_text", "").strip() or None
    post.sort_order = to_int(request.form.get("sort_order"), 100)

    if status == "published" and not post.published_at:
        post.published_at = utcnow()

    try:
        image_path, original_name = save_uploaded_image(request.files.get("main_image"))
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("admin/post_form.html", post=post)

    if image_path:
        post.main_image = image_path
        db.session.add(MediaFile(file_name=image_path.split("/")[-1], original_name=original_name or image_path, file_path=image_path, alt_text=post.alt_text or post.title))

    db.session.commit()
    flash("Beitrag gespeichert.", "success")
    return redirect(url_for("admin.posts_list"))


@admin_bp.post("/posts/<int:post_id>/delete")
@login_required
def post_delete(post_id: int):
    if not require_csrf():
        return redirect(url_for("admin.posts_list"))
    db.session.delete(BlogPost.query.get_or_404(post_id))
    db.session.commit()
    flash("Beitrag gelöscht.", "success")
    return redirect(url_for("admin.posts_list"))


# ---------- Reviews ----------
@admin_bp.route("/reviews")
@login_required
def reviews_list():
    status = request.args.get("status", "pending")
    query = CustomerReview.query
    if status != "all":
        query = query.filter_by(status=status)
    reviews = query.order_by(CustomerReview.created_at.desc()).all()
    return render_template("admin/reviews_list.html", reviews=reviews, selected_status=status)


@admin_bp.route("/reviews/<int:review_id>", methods=["GET", "POST"])
@login_required
def review_detail(review_id: int):
    review = CustomerReview.query.get_or_404(review_id)
    if request.method == "POST":
        if not require_csrf():
            return redirect(url_for("admin.review_detail", review_id=review.id))
        action = request.form.get("action", "pending")
        if action not in {"pending", "approved", "rejected", "archived"}:
            action = "pending"
        review.public_display_name = request.form.get("public_display_name", "").strip() or None
        review.trip_type = request.form.get("trip_type", "").strip() or review.trip_type
        review.text = request.form.get("text", "").strip() or review.text
        review.rating = max(1, min(5, to_int(request.form.get("rating"), review.rating)))
        review.status = action
        if action == "approved":
            review.approved_at = utcnow()
            admin = current_admin()
            if admin:
                review.approved_by_id = admin.id
        db.session.commit()
        flash("Bewertung aktualisiert.", "success")
        return redirect(url_for("admin.reviews_list", status=action))
    return render_template("admin/review_detail.html", review=review)


# ---------- School pricing helpers ----------
def profile_to_dict(profile: PricingProfile | None) -> dict:
    if not profile:
        return {}
    return {
        "id": profile.id,
        "name": profile.name or f"Preisprofil {profile.id}",
        "bus_category": profile.bus_category or "",
        "price_per_km": float(profile.price_per_km or 0),
        "hourly_rate": float(profile.hourly_rate or 0),
        "waiting_hourly_rate": float(profile.waiting_hourly_rate or 0),
        "minimum_day_rate": float(profile.minimum_day_rate or 0),
        "vat_percent": float(profile.vat_percent or 0),
    }


def default_school_profile(seat_hint: str):
    profiles = PricingProfile.query.filter_by(is_active=True).order_by(PricingProfile.name.asc()).all()
    hint = seat_hint.lower()

    for profile in profiles:
        haystack = f"{profile.name} {profile.bus_category}".lower()
        if hint in haystack:
            return profile

    if hint in {"77", "75", "doppeldecker"}:
        for profile in profiles:
            haystack = f"{profile.name} {profile.bus_category}".lower()
            if "doppel" in haystack or "77" in haystack or "75" in haystack:
                return profile

    return profiles[0] if profiles else None


def calculate_school_destination_price(profile: PricingProfile | None, distance_km_one_way, drive_hours_one_way, stay_hours):
    """Calculate the public school day-trip Richtpreis.

    All profile values are treated as final customer prices incl. 10% USt.
    VAT is not added again here.

    Formula:
    (Hin + Retour km) * km price
    + (Hin + Retour Fahrtzeit) * driver hour price
    + Wartezeit/Aufenthalt * waiting hour price
    = final customer price incl. USt.

    If this value is below the profile minimum day rate, the minimum day rate is used.
    """
    if not profile:
        return None
    if distance_km_one_way in (None, "") or drive_hours_one_way in (None, ""):
        return None

    distance = Decimal(str(distance_km_one_way or 0))
    drive_hours = Decimal(str(drive_hours_one_way or 0))
    waiting_hours = Decimal(str(stay_hours or 0))

    if distance <= 0 or drive_hours <= 0:
        return None

    total_km = distance * Decimal("2")
    total_drive_hours = drive_hours * Decimal("2")

    km_cost = total_km * Decimal(profile.price_per_km or 0)
    driver_time_cost = total_drive_hours * Decimal(profile.hourly_rate or 0)
    waiting_cost = waiting_hours * Decimal(profile.waiting_hourly_rate or 0)

    calculated_total = km_cost + driver_time_cost + waiting_cost
    minimum = Decimal(profile.minimum_day_rate or 0)

    final_total = calculated_total
    if final_total < minimum:
        final_total = minimum

    return final_total.quantize(Decimal("1"))


def school_profile_price_matrix(destination: SchoolDestination, profiles: list[PricingProfile]) -> list[dict]:
    pricing = destination.pricing
    drive_minutes = pricing.drive_minutes_one_way if pricing else None
    stay_minutes = pricing.stay_minutes if pricing else 240

    drive_hours_one_way = (Decimal(drive_minutes) / Decimal("60")) if drive_minutes is not None else None
    stay_hours = (Decimal(stay_minutes) / Decimal("60")) if stay_minutes is not None else Decimal("4")

    prices = []
    for profile in profiles:
        price = calculate_school_destination_price(profile, destination.distance_km, drive_hours_one_way, stay_hours)
        prices.append({
            "profile": profile,
            "profile_id": profile.id,
            "price": price,
        })
    return prices


def school_pricing_row(destination: SchoolDestination, profiles: list[PricingProfile]) -> dict:
    pricing = destination.pricing

    drive_minutes = pricing.drive_minutes_one_way if pricing else None
    stay_minutes = pricing.stay_minutes if pricing else 240

    drive_hours_one_way = (Decimal(drive_minutes) / Decimal("60")) if drive_minutes is not None else None
    stay_hours = (Decimal(stay_minutes) / Decimal("60")) if stay_minutes is not None else Decimal("4")

    return {
        "item": destination,
        "pricing": pricing,
        "distance_km": destination.distance_km,
        "drive_hours_one_way": drive_hours_one_way,
        "stay_hours": stay_hours,
        "profile_prices": school_profile_price_matrix(destination, profiles),
    }


# ---------- Schools ----------
@admin_bp.route("/school-destinations")
@login_required
def school_destinations_list():
    items = SchoolDestination.query.order_by(SchoolDestination.zone.asc(), SchoolDestination.sort_order.asc()).all()
    return render_template("admin/school_destinations_list.html", items=items)


@admin_bp.route("/school-pricing", methods=["GET", "POST"])
@login_required
def school_pricing_bulk():
    profiles = PricingProfile.query.filter_by(is_active=True).order_by(PricingProfile.name.asc()).all()

    if request.method == "POST":
        if not require_csrf():
            return redirect(url_for("admin.school_pricing_bulk"))

        items = SchoolDestination.query.order_by(
            SchoolDestination.zone.asc(),
            SchoolDestination.sort_order.asc(),
            SchoolDestination.title.asc(),
        ).all()

        updated = 0
        calculated = 0

        legacy_profile_53 = default_school_profile("53")
        legacy_profile_75 = default_school_profile("doppeldecker")

        for item in items:
            prefix = f"row_{item.id}_"
            if not request.form.get(prefix + "present"):
                continue

            item.distance_km = to_float(request.form.get(prefix + "distance_km"), None)
            drive_hours_one_way = to_float(request.form.get(prefix + "drive_hours_one_way"), None)
            stay_hours = to_float(request.form.get(prefix + "stay_hours"), 4)

            pricing = item.pricing
            if pricing is None:
                pricing = SchoolDestinationPricing(destination=item)
                db.session.add(pricing)

            pricing.drive_minutes_one_way = int(round(drive_hours_one_way * 60)) if drive_hours_one_way is not None else None
            pricing.stay_minutes = int(round((stay_hours if stay_hours is not None else 0) * 60))

            # Legacy fields remain filled so older templates and admin lists keep working.
            price_53 = calculate_school_destination_price(legacy_profile_53, item.distance_km, drive_hours_one_way, stay_hours)
            price_75 = calculate_school_destination_price(legacy_profile_75, item.distance_km, drive_hours_one_way, stay_hours)

            if price_53 is not None:
                item.price_53 = price_53
            if price_75 is not None:
                item.price_75 = price_75

            for profile in profiles:
                if calculate_school_destination_price(profile, item.distance_km, drive_hours_one_way, stay_hours) is not None:
                    calculated += 1

            updated += 1

        db.session.commit()
        flash(f"Schulpreise gespeichert. {updated} Destinationen aktualisiert, {calculated} Preise für aktive Profile berechnet.", "success")
        return redirect(url_for("admin.school_pricing_bulk"))

    items = SchoolDestination.query.order_by(
        SchoolDestination.zone.asc(),
        SchoolDestination.sort_order.asc(),
        SchoolDestination.title.asc(),
    ).all()

    rows = [school_pricing_row(item, profiles) for item in items]

    return render_template(
        "admin/school_pricing_bulk.html",
        rows=rows,
        profiles=profiles,
        profiles_data=[profile_to_dict(profile) for profile in profiles],
    )


@admin_bp.route("/school-destinations/new", methods=["GET", "POST"])
@login_required
def school_destination_new():
    if request.method == "POST":
        return save_school_destination()
    return render_template("admin/school_destination_form.html", item=None)


@admin_bp.route("/school-destinations/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def school_destination_edit(item_id: int):
    item = SchoolDestination.query.get_or_404(item_id)
    if request.method == "POST":
        return save_school_destination(item)
    return render_template("admin/school_destination_form.html", item=item)


def save_school_destination(item: SchoolDestination | None = None):
    if not require_csrf():
        return redirect(url_for("admin.school_destinations_list"))

    title = request.form.get("title", "").strip()
    slug = request.form.get("slug", "").strip() or slugify(title)
    short_description = request.form.get("short_description", "").strip()

    if not title or not short_description:
        flash("Titel und Kurzbeschreibung sind Pflichtfelder.", "error")
        return render_template("admin/school_destination_form.html", item=item)

    duplicate = SchoolDestination.query.filter(SchoolDestination.slug == slug)
    if item:
        duplicate = duplicate.filter(SchoolDestination.id != item.id)
    if duplicate.first():
        flash("Slug existiert bereits.", "error")
        return render_template("admin/school_destination_form.html", item=item)

    if item is None:
        item = SchoolDestination(title=title, slug=slug, short_description=short_description, zone="A", category="Allgemein")
        db.session.add(item)

    item.title = title
    item.slug = slug
    item.zone = request.form.get("zone", "A").strip() or "A"
    item.category = request.form.get("category", "Allgemein").strip() or "Allgemein"
    item.tags = request.form.get("tags", "").strip() or None
    item.short_description = short_description
    item.full_description = request.form.get("full_description", "").strip() or None
    item.age_group = request.form.get("age_group", "").strip() or None
    item.distance_km = to_float(request.form.get("distance_km"), None)
    item.travel_time = request.form.get("travel_time", "").strip() or None
    item.latitude = to_float(request.form.get("latitude"), None)
    item.longitude = to_float(request.form.get("longitude"), None)
    item.price_53 = Decimal(str(to_float(request.form.get("price_53"), 0))) if request.form.get("price_53") else None
    item.price_75 = Decimal(str(to_float(request.form.get("price_75"), 0))) if request.form.get("price_75") else None
    item.alt_text = request.form.get("alt_text", "").strip() or None
    item.is_active = form_bool("is_active")
    item.sort_order = to_int(request.form.get("sort_order"), 100)

    try:
        image_path, original_name = save_uploaded_image(request.files.get("main_image"))
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("admin/school_destination_form.html", item=item)

    if image_path:
        item.main_image = image_path
        db.session.add(MediaFile(file_name=image_path.split("/")[-1], original_name=original_name or image_path, file_path=image_path, alt_text=item.alt_text or item.title))

    db.session.commit()
    flash("Destination gespeichert.", "success")
    return redirect(url_for("admin.school_destinations_list"))


@admin_bp.post("/school-destinations/<int:item_id>/delete")
@login_required
def school_destination_delete(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.school_destinations_list"))
    db.session.delete(SchoolDestination.query.get_or_404(item_id))
    db.session.commit()
    flash("Destination gelöscht.", "success")
    return redirect(url_for("admin.school_destinations_list"))




# ---------- Fleet gallery helpers ----------
def fleet_image_url(image_path: str | None) -> str:
    return image_path or ""


def normalize_vehicle_gallery_order(vehicle: FleetVehicle):
    images = sorted(vehicle.images or [], key=lambda img: (img.sort_order or 100, img.id or 0))
    for index, image in enumerate(images):
        image.sort_order = (index + 1) * 10


def first_vehicle_gallery_image(vehicle: FleetVehicle):
    images = sorted(vehicle.images or [], key=lambda img: (img.sort_order or 100, img.id or 0))
    return images[0] if images else None


# ---------- Fleet ----------
@admin_bp.route("/fleet")
@login_required
def fleet_list():
    items = FleetVehicle.query.order_by(FleetVehicle.sort_order.asc()).all()
    return render_template("admin/fleet_list.html", items=items)


@admin_bp.route("/fleet/new", methods=["GET", "POST"])
@login_required
def fleet_new():
    if request.method == "POST":
        return save_vehicle()
    return render_template("admin/fleet_form.html", item=None)


@admin_bp.route("/fleet/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def fleet_edit(item_id: int):
    item = FleetVehicle.query.get_or_404(item_id)
    if request.method == "POST":
        return save_vehicle(item)
    return render_template("admin/fleet_form.html", item=item)


def save_vehicle(item: FleetVehicle | None = None):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))

    name = request.form.get("name", "").strip()
    slug = request.form.get("slug", "").strip() or slugify(name)

    if not name:
        flash("Name ist Pflichtfeld.", "error")
        return render_template("admin/fleet_form.html", item=item)

    duplicate = FleetVehicle.query.filter(FleetVehicle.slug == slug)
    if item:
        duplicate = duplicate.filter(FleetVehicle.id != item.id)
    if duplicate.first():
        flash("Slug existiert bereits.", "error")
        return render_template("admin/fleet_form.html", item=item)

    if item is None:
        item = FleetVehicle(name=name, slug=slug, seats=53, category="Reisebus")
        db.session.add(item)

    item.name = name
    item.slug = slug
    item.model = request.form.get("model", "").strip() or None
    item.seats = to_int(request.form.get("seats"), 53)
    item.quantity = to_int(request.form.get("quantity"), 1)
    item.category = request.form.get("category", "Reisebus").strip() or "Reisebus"
    item.star_rating = request.form.get("star_rating", "4★").strip() or None
    item.description = request.form.get("description", "").strip() or None
    item.suitable_for = request.form.get("suitable_for", "").strip() or None
    item.alt_text = request.form.get("alt_text", "").strip() or None
    item.is_active = form_bool("is_active")
    item.sort_order = to_int(request.form.get("sort_order"), 100)

    for feature in ["ac", "wc", "usb", "power_220", "euro6", "wifi", "tv", "dvd", "monitors_2", "kitchen", "coffee_machine", "fridge", "kettle", "tables", "leather_seats", "folding_tables", "adjustable_seats", "sleeping_seats"]:
        setattr(item, feature, form_bool(feature))

    try:
        image_path, original_name = save_uploaded_image(request.files.get("main_image"))
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("admin/fleet_form.html", item=item)

    if image_path:
        item.main_image = image_path
        db.session.add(MediaFile(file_name=image_path.split("/")[-1], original_name=original_name or image_path, file_path=image_path, alt_text=item.alt_text or item.name))

    db.session.commit()
    flash("Fahrzeug gespeichert.", "success")
    return redirect(url_for("admin.fleet_list"))


@admin_bp.post("/fleet/<int:item_id>/delete")
@login_required
def fleet_delete(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))
    db.session.delete(FleetVehicle.query.get_or_404(item_id))
    db.session.commit()
    flash("Fahrzeug gelöscht.", "success")
    return redirect(url_for("admin.fleet_list"))




@admin_bp.route("/fleet/<int:item_id>/gallery/upload", methods=["POST"])
@login_required
def fleet_gallery_upload(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))

    vehicle = FleetVehicle.query.get_or_404(item_id)
    uploads = request.files.getlist("gallery_images")
    created = 0

    for upload in uploads:
        try:
            image_path, original_name = save_uploaded_image(upload)
        except ValueError as exc:
            flash(str(exc), "error")
            continue

        if not image_path:
            continue

        max_sort = db.session.query(db.func.max(VehicleImage.sort_order)).filter_by(vehicle_id=vehicle.id).scalar() or 0
        image = VehicleImage(
            vehicle=vehicle,
            image_path=image_path,
            alt_text=vehicle.alt_text or vehicle.name,
            sort_order=max_sort + 10,
        )
        db.session.add(image)
        db.session.add(MediaFile(
            file_name=image_path.split("/")[-1],
            original_name=original_name or image_path,
            file_path=image_path,
            alt_text=vehicle.alt_text or vehicle.name,
        ))
        created += 1

    if created and not vehicle.main_image:
        db.session.flush()
        first_image = first_vehicle_gallery_image(vehicle)
        if first_image:
            vehicle.main_image = first_image.image_path

    db.session.commit()

    if created:
        flash(f"{created} Bild(er) zur Galerie hinzugefügt.", "success")
    else:
        flash("Keine gültigen Bilder hochgeladen.", "error")

    return redirect(url_for("admin.fleet_edit", item_id=vehicle.id))


@admin_bp.route("/fleet/gallery/<int:image_id>/first", methods=["POST"])
@login_required
def fleet_gallery_make_first(image_id: int):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))

    image = VehicleImage.query.get_or_404(image_id)
    vehicle = image.vehicle

    image.sort_order = 0
    vehicle.main_image = image.image_path
    normalize_vehicle_gallery_order(vehicle)

    db.session.commit()
    flash("Galerie-Titelbild gespeichert.", "success")
    return redirect(url_for("admin.fleet_edit", item_id=vehicle.id))


@admin_bp.route("/fleet/gallery/<int:image_id>/delete", methods=["POST"])
@login_required
def fleet_gallery_delete(image_id: int):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))

    image = VehicleImage.query.get_or_404(image_id)
    vehicle = image.vehicle
    deleted_main = vehicle.main_image == image.image_path

    db.session.delete(image)
    db.session.flush()

    if deleted_main:
        first_image = first_vehicle_gallery_image(vehicle)
        vehicle.main_image = first_image.image_path if first_image else None

    normalize_vehicle_gallery_order(vehicle)
    db.session.commit()

    flash("Bild aus der Galerie gelöscht.", "success")
    return redirect(url_for("admin.fleet_edit", item_id=vehicle.id))


@admin_bp.route("/fleet/<int:item_id>/gallery/update", methods=["POST"])
@login_required
def fleet_gallery_update(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.fleet_list"))

    vehicle = FleetVehicle.query.get_or_404(item_id)

    for image in vehicle.images:
        prefix = f"image_{image.id}_"
        image.alt_text = request.form.get(prefix + "alt_text", "").strip() or vehicle.alt_text or vehicle.name
        image.sort_order = to_int(request.form.get(prefix + "sort_order"), image.sort_order or 100)

    normalize_vehicle_gallery_order(vehicle)
    db.session.commit()

    flash("Galerie gespeichert.", "success")
    return redirect(url_for("admin.fleet_edit", item_id=vehicle.id))



# ---------- SEC-001 Spam management ----------
def spam_locked(item):
    if not isinstance(item, BusRentalRequest):
        return False
    from ..models import AE1OrderSync, MarketingOrderValue
    return (item.status == "accepted" or
            db.session.get(AE1OrderSync, item.id) is not None or
            db.session.get(MarketingOrderValue, item.id) is not None)

@admin_bp.post("/<any('bus-rental-requests','contact-requests'):kind>/spam")
@login_required
def spam_action(kind):
    model = BusRentalRequest if kind == "bus-rental-requests" else ContactRequest
    endpoint = "admin.bus_requests_list" if model is BusRentalRequest else "admin.contact_requests_list"
    action = request.form.get("action")
    target = url_for(endpoint, status="spam" if action in {"restore","delete"} else "all")
    if not require_csrf():
        return redirect(target)
    ids = request.form.getlist("ids", type=int)
    if action not in {"mark","restore","delete"} or not ids or len(ids)>500:
        flash("Bitte wählen Sie gültige Anfragen aus.", "error")
        return redirect(target)
    if action == "delete" and request.form.get("confirm_delete") != "yes":
        flash("Bitte bestätigen Sie die endgültige Löschung.", "error")
        return redirect(target)
    items = model.query.filter(model.id.in_(ids)).order_by(model.id).with_for_update().all()
    changed = 0
    for item in items:
        if spam_locked(item):
            continue
        if action == "mark" and item.status != "spam":
            item.spam_previous_status = item.status
            item.status = "spam"
            item.spam_reason = item.spam_reason or "Manuell markiert"
        elif action == "restore" and item.status == "spam":
            item.status = item.spam_previous_status or "new"
            item.spam_previous_status = None
        elif action == "delete" and item.status == "spam":
            confirmation = get_record(item)
            if confirmation:
                db.session.delete(confirmation)
                db.session.flush()
            db.session.delete(item)
        else:
            continue
        changed += 1
    db.session.commit()
    flash(f"{changed} Anfrage(n) bearbeitet. Geschützte oder nicht passende Einträge bleiben unverändert.", "success")
    return redirect(target)

# ---------- Bus Rental Requests ----------
@admin_bp.route("/bus-rental-requests")
@login_required
def bus_requests_list():
    status = request.args.get("status", "all")
    query = BusRentalRequest.query
    if status == "all":
        query = query.filter(BusRentalRequest.status != "spam")
    else:
        query = query.filter_by(status=status)
    items = query.order_by(BusRentalRequest.created_at.desc()).all()
    return render_template("admin/bus_requests_list.html", items=items, selected_status=status, spam_count=BusRentalRequest.query.filter_by(status="spam").count())


@admin_bp.route("/bus-rental-requests/<int:item_id>", methods=["GET", "POST"])
@login_required
def bus_request_detail(item_id: int):
    item = BusRentalRequest.query.filter_by(id=item_id).with_for_update().first_or_404() if request.method == "POST" else BusRentalRequest.query.get_or_404(item_id)
    allowed_statuses = {
        "new", "reviewed", "offer_in_preparation", "offer_sent",
        "accepted", "declined", "archived"
    }

    if request.method == "POST":
        if item.status == "spam" or not require_csrf():
            return redirect(url_for("admin.bus_request_detail", item_id=item.id))

        status = request.form.get("status", item.status)
        if status not in allowed_statuses:
            status = item.status

        item.status = status
        item.internal_notes = request.form.get("internal_notes", "").strip() or None
        _commit_ae1_change(item.id)
        flash("Anfrage aktualisiert.", "success")
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))

    profiles = PricingProfile.query.filter_by(is_active=True).order_by(PricingProfile.name.asc()).all()
    attach_calculation_display_values(item)
    from ..models import MarketingOrderValue, AE1OrderSync
    return render_template("admin/bus_request_detail.html", item=item, profiles=profiles,
                           school_pricing_mode=is_school_request(item),
                           confirmed_value=db.session.get(MarketingOrderValue,item.id),
                           ae1_sync_row=db.session.get(AE1OrderSync,item.id), spam_protected=spam_locked(item),
                           confirmation=get_record(item), confirmation_reference=reference_for(item), confirmation_kind="bus-rental-requests")


@admin_bp.post("/bus-rental-requests/<int:item_id>/status")
@login_required
def bus_request_status(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.bus_request_detail", item_id=item_id))

    item = BusRentalRequest.query.filter_by(id=item_id).with_for_update().first_or_404()
    if item.status == "spam":
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))
    allowed_statuses = {
        "new", "reviewed", "offer_in_preparation", "offer_sent",
        "accepted", "declined", "archived"
    }
    status = request.form.get("status", item.status)
    if status not in allowed_statuses:
        flash("Ungültiger Status.", "error")
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))

    item.status = status
    _commit_ae1_change(item.id)
    flash("Status aktualisiert.", "success")
    return redirect(url_for("admin.bus_request_detail", item_id=item.id))


@admin_bp.route("/bus-rental-requests/<int:item_id>/offer")
@login_required
def bus_request_offer(item_id: int):
    item = BusRentalRequest.query.get_or_404(item_id)
    if item.status == "spam":
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))
    calculation = None

    calculation_id = request.args.get("calculation_id", type=int)
    if calculation_id:
        calculation = PricingCalculation.query.filter_by(id=calculation_id, request_id=item.id).first()

    if calculation is None:
        calculation = (
            PricingCalculation.query
            .filter_by(request_id=item.id)
            .order_by(PricingCalculation.created_at.desc(), PricingCalculation.id.desc())
            .first()
        )

    offer = build_offer_context(item, calculation)
    return render_template("admin/bus_request_offer.html", item=item, calculation=calculation, offer=offer)


@admin_bp.post("/bus-rental-requests/<int:item_id>/mark-offer-sent")
@login_required
def bus_request_mark_offer_sent(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.bus_request_offer", item_id=item_id))

    item = BusRentalRequest.query.filter_by(id=item_id).with_for_update().first_or_404()
    if item.status == "spam":
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))
    item.status = "offer_sent"
    _commit_ae1_change(item.id)
    flash("Anfrage wurde als Angebot gesendet markiert.", "success")
    return redirect(url_for("admin.bus_request_detail", item_id=item.id))


def offer_money(value):
    if value is None:
        return "-"
    try:
        return f"{Decimal(value).quantize(Decimal('0.01'))} €"
    except Exception:
        return f"{value} €"


def offer_date(value):
    if not value:
        return "-"
    return str(value)



SCHOOL_INCLUDED_VAT_MARKER = "[Schulpreis: Endpreis inkl. USt.]"


def is_school_request(item) -> bool:
    haystack = " ".join([
        str(getattr(item, "trip_type", "") or ""),
        str(getattr(item, "customer_type", "") or ""),
        str(getattr(item, "organisation", "") or ""),
        str(getattr(item, "route_description", "") or ""),
    ]).lower()
    return "schul" in haystack


def money_decimal(value, fallback="0.00") -> Decimal:
    try:
        return Decimal(str(value if value is not None else fallback)).quantize(Decimal("0.01"))
    except Exception:
        return Decimal(str(fallback)).quantize(Decimal("0.01"))


def included_vat_breakdown(gross_total, vat_percent):
    gross_total = money_decimal(gross_total)
    vat_percent = Decimal(str(vat_percent or 0))

    if vat_percent <= 0:
        return gross_total, Decimal("0.00"), gross_total

    divisor = Decimal("1.00") + (vat_percent / Decimal("100"))
    net_total = (gross_total / divisor).quantize(Decimal("0.01"))
    vat_amount = (gross_total - net_total).quantize(Decimal("0.01"))
    return net_total, vat_amount, gross_total


def calculation_display_values(item, calculation):
    if not calculation:
        return None

    vat_percent = calculation.profile.vat_percent if calculation.profile else 10

    if is_school_request(item):
        # Legacy school calculations were saved as:
        # net_total = customer-facing final price, gross_total = net_total + VAT.
        # New calculations carry SCHOOL_INCLUDED_VAT_MARKER and are saved as:
        # gross_total = customer-facing final price, net_total/VAT extracted from gross.
        note = calculation.manual_note or ""
        if SCHOOL_INCLUDED_VAT_MARKER in note:
            gross_basis = calculation.gross_total
        else:
            gross_basis = calculation.manual_override_net or calculation.net_total or calculation.gross_total

        net_total, vat_amount, gross_total = included_vat_breakdown(gross_basis, vat_percent)
        return {
            "gross_total": gross_total,
            "net_total": net_total,
            "vat_amount": vat_amount,
            "vat_percent": vat_percent,
            "is_school_price": True,
        }

    return {
        "gross_total": money_decimal(calculation.gross_total),
        "net_total": money_decimal(calculation.net_total),
        "vat_amount": money_decimal(calculation.vat_amount),
        "vat_percent": vat_percent,
        "is_school_price": False,
    }


def attach_calculation_display_values(item):
    for calculation in list(getattr(item, "calculations", []) or []):
        values = calculation_display_values(item, calculation)
        if not values:
            continue
        calculation.display_gross_total = values["gross_total"]
        calculation.display_net_total = values["net_total"]
        calculation.display_vat_amount = values["vat_amount"]
        calculation.display_vat_percent = values["vat_percent"]
        calculation.display_is_school_price = values["is_school_price"]


def build_offer_context(item: BusRentalRequest, calculation: PricingCalculation | None):
    display_values = calculation_display_values(item, calculation) if calculation else None

    price_gross = display_values["gross_total"] if display_values else None
    price_net = display_values["net_total"] if display_values else None
    vat_amount = display_values["vat_amount"] if display_values else None
    vat_percent = display_values["vat_percent"] if display_values else (calculation.profile.vat_percent if calculation and calculation.profile else 10)
    is_school_price = bool(display_values and display_values.get("is_school_price"))

    subject = f"Angebot Austria Express – {item.departure_place} → {item.destination}"

    route_line = f"{item.departure_place} → {item.destination}"
    date_line = offer_date(item.date_start)
    if item.date_end:
        date_line = f"{date_line} – {item.date_end}"

    time_line = item.time_departure or "-"
    if item.time_return:
        time_line = f"{time_line} / Rückfahrt {item.time_return}"

    pax_line = f"{item.passengers} Personen" if item.passengers else "laut Anfrage"
    bus_line = item.bus_size or "passender Reisebus"

    if calculation and is_school_price:
        price_lines = (
            f"{offer_money(price_gross)} inkl. gesetzlicher USt.\\n"
            f"Enthaltene USt. ({vat_percent}%): {offer_money(vat_amount)}; Nettoanteil: {offer_money(price_net)}."
        )
    elif calculation:
        price_lines = (
            f"{offer_money(price_gross)} brutto\\n"
            f"Netto {offer_money(price_net)} zzgl. {vat_percent}% USt. ({offer_money(vat_amount)})"
        )
    else:
        price_lines = "Preis vorbehaltlich finaler Kalkulation."

    plain_text = f"""Sehr geehrte Damen und Herren,

vielen Dank für Ihre Anfrage. Gerne unterbreiten wir Ihnen folgendes Angebot:

Route:
{route_line}

Datum:
{date_line}

Zeit:
{time_line}

Gruppe:
{pax_line}

Fahrzeug:
{bus_line}

Leistung:
Bereitstellung eines passenden Reisebusses inkl. Fahrer für die angefragte Fahrt laut Programm und Angaben in Ihrer Anfrage.

Preis:
{price_lines}

Hinweise:
- Angebot freibleibend bis zur schriftlichen Bestätigung.
- Änderungen der Route, Zeiten, Gruppengröße oder Zusatzleistungen können zu einer Preisanpassung führen.
- Parkgebühren, Mauten, Einfahrtsgebühren oder Unterkunftskosten für Fahrer sind nur enthalten, wenn ausdrücklich angegeben.
- Stornobedingungen laut unseren AGB bzw. individueller Auftragsbestätigung.

Mit freundlichen Grüßen
Austria Express
AUSTRIAN INCENTIVE SERVICE GmbH
office@austria-express.eu
+43 676 849 113 200
"""

    mailto_body = quote(plain_text)
    mailto_subject = quote(subject)

    return {
        "subject": subject,
        "route_line": route_line,
        "date_line": date_line,
        "time_line": time_line,
        "pax_line": pax_line,
        "bus_line": bus_line,
        "price_gross": price_gross,
        "price_net": price_net,
        "vat_amount": vat_amount,
        "vat_percent": vat_percent,
        "is_school_price": is_school_price,
        "plain_text": plain_text,
        "mailto_subject": mailto_subject,
        "mailto_body": mailto_body,
    }


@admin_bp.post("/bus-rental-requests/<int:item_id>/calculate")
@login_required
def bus_request_calculate(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.bus_request_detail", item_id=item_id))

    item = BusRentalRequest.query.filter_by(id=item_id).with_for_update().first_or_404()
    if item.status == "spam":
        return redirect(url_for("admin.bus_request_detail", item_id=item.id))
    profile = PricingProfile.query.get_or_404(to_int(request.form.get("profile_id"), 0))

    total_km = to_float(request.form.get("total_km"), 0)
    operating_hours = to_float(request.form.get("operating_hours"), 0)
    waiting_hours = to_float(request.form.get("waiting_hours"), 0)
    days = to_int(request.form.get("days"), item.days or 1)
    tolls = Decimal(str(to_float(request.form.get("tolls"), 0)))
    parking = Decimal(str(to_float(request.form.get("parking"), 0)))
    driver_hotel_cost = Decimal(str(to_float(request.form.get("driver_hotel_cost"), 0)))

    result = calculate_price(
        profile,
        total_km=total_km,
        operating_hours=operating_hours,
        waiting_hours=waiting_hours,
        days=days,
        tolls=tolls,
        parking=parking,
        driver_hotel_cost=driver_hotel_cost,
        is_international=form_bool("is_international"),
        is_weekend=form_bool("is_weekend"),
        is_holiday=form_bool("is_holiday"),
        is_night=form_bool("is_night"),
    )

    manual_override_net = (
        Decimal(str(to_float(request.form.get("manual_override_net"), 0)))
        if request.form.get("manual_override_net")
        else None
    )

    manual_note = request.form.get("manual_note", "").strip() or None

    # For school inquiries the public frontend prices are already customer-facing
    # final prices incl. statutory VAT. Therefore the admin must not add VAT again.
    if is_school_request(item):
        final_customer_total = manual_override_net if manual_override_net is not None else result.net_total
        final_net_total, final_vat_amount, final_gross_total = included_vat_breakdown(final_customer_total, profile.vat_percent or 10)

        marker_note = SCHOOL_INCLUDED_VAT_MARKER + " Keine zusätzliche USt. auf Schulpreise aufschlagen."
        manual_note = (manual_note + "\n\n" + marker_note) if manual_note else marker_note
    else:
        # Standard bus rental calculations: profile rates are treated as net values,
        # VAT is added on top.
        final_net_total = manual_override_net if manual_override_net is not None else result.net_total
        final_vat_amount = Decimal(str(final_net_total * Decimal(str(profile.vat_percent or 0)) / Decimal("100"))).quantize(Decimal("0.01"))
        final_gross_total = Decimal(str(final_net_total + final_vat_amount)).quantize(Decimal("0.01"))

    calc = PricingCalculation(
        request=item,
        profile=profile,
        total_km=total_km,
        operating_hours=operating_hours,
        waiting_hours=waiting_hours,
        days=days,
        tolls=tolls,
        parking=parking,
        driver_hotel_cost=driver_hotel_cost,
        is_international=form_bool("is_international"),
        is_weekend=form_bool("is_weekend"),
        is_holiday=form_bool("is_holiday"),
        is_night=form_bool("is_night"),
        km_cost=result.km_cost,
        time_cost=result.time_cost,
        waiting_cost=result.waiting_cost,
        direct_cost=result.direct_cost,
        minimum_total=result.minimum_total,
        surcharge_total=result.surcharge_total,
        net_total=final_net_total,
        vat_amount=final_vat_amount,
        gross_total=final_gross_total,
        manual_override_net=manual_override_net,
        manual_note=manual_note,
    )
    db.session.add(calc)
    item.status = "offer_in_preparation"
    _commit_ae1_change(item.id)
    flash("Preisberechnung gespeichert.", "success")
    return redirect(url_for("admin.bus_request_detail", item_id=item.id))


# ---------- Pricing Profiles ----------
@admin_bp.route("/pricing")
@login_required
def pricing_profiles():
    status = request.args.get("status", "active")
    query = PricingProfile.query
    if status == "active":
        query = query.filter_by(is_active=True)
    elif status == "inactive":
        query = query.filter_by(is_active=False)

    profiles = query.order_by(PricingProfile.bus_category.asc(), PricingProfile.name.asc()).all()

    usage_counts = {
        profile_id: count for profile_id, count in
        db.session.query(PricingCalculation.profile_id, db.func.count(PricingCalculation.id))
        .group_by(PricingCalculation.profile_id)
        .all()
    }

    return render_template(
        "admin/pricing_profiles.html",
        profiles=profiles,
        selected_status=status,
        usage_counts=usage_counts,
    )


@admin_bp.route("/pricing/new", methods=["GET", "POST"])
@login_required
def pricing_profile_new():
    if request.method == "POST":
        return save_pricing_profile()
    return render_template("admin/pricing_profile_form.html", profile=None)


@admin_bp.route("/pricing/<int:profile_id>/edit", methods=["GET", "POST"])
@login_required
def pricing_profile_edit(profile_id: int):
    profile = PricingProfile.query.get_or_404(profile_id)
    if request.method == "POST":
        return save_pricing_profile(profile)
    return render_template("admin/pricing_profile_form.html", profile=profile)


@admin_bp.post("/pricing/<int:profile_id>/duplicate")
@login_required
def pricing_profile_duplicate(profile_id: int):
    if not require_csrf():
        return redirect(url_for("admin.pricing_profiles"))

    profile = PricingProfile.query.get_or_404(profile_id)
    base_name = f"{profile.name} Kopie"
    name = base_name
    counter = 2
    while PricingProfile.query.filter_by(name=name).first():
        name = f"{base_name} {counter}"
        counter += 1

    clone = PricingProfile(
        name=name,
        bus_category=profile.bus_category,
        price_per_km=profile.price_per_km,
        hourly_rate=profile.hourly_rate,
        waiting_hourly_rate=profile.waiting_hourly_rate,
        minimum_day_rate=profile.minimum_day_rate,
        international_surcharge_pct=profile.international_surcharge_pct,
        weekend_surcharge_pct=profile.weekend_surcharge_pct,
        holiday_surcharge_pct=profile.holiday_surcharge_pct,
        night_surcharge_pct=profile.night_surcharge_pct,
        vat_percent=profile.vat_percent,
        is_active=False,
    )
    db.session.add(clone)
    db.session.commit()
    flash("Profil wurde kopiert. Die Kopie ist zunächst inaktiv.", "success")
    return redirect(url_for("admin.pricing_profile_edit", profile_id=clone.id))


@admin_bp.post("/pricing/<int:profile_id>/delete")
@login_required
def pricing_profile_delete(profile_id: int):
    if not require_csrf():
        return redirect(url_for("admin.pricing_profiles"))

    profile = PricingProfile.query.get_or_404(profile_id)
    usage_count = PricingCalculation.query.filter_by(profile_id=profile.id).count()

    if usage_count:
        profile.is_active = False
        db.session.commit()
        flash("Profil wird bereits in Kalkulationen verwendet und wurde daher nur deaktiviert.", "success")
        return redirect(url_for("admin.pricing_profiles", status="inactive"))

    db.session.delete(profile)
    db.session.commit()
    flash("Profil gelöscht.", "success")
    return redirect(url_for("admin.pricing_profiles"))


def pricing_decimal(name: str, default=None, minimum=None):
    raw = request.form.get(name, "")
    if raw in (None, ""):
        return default
    value = Decimal(str(to_float(raw, 0))).quantize(Decimal("0.01"))
    if minimum is not None and value < Decimal(str(minimum)):
        raise ValueError(name)
    return value


def save_pricing_profile(profile: PricingProfile | None = None):
    if not require_csrf():
        return redirect(url_for("admin.pricing_profiles"))

    name = request.form.get("name", "").strip()
    bus_category = request.form.get("bus_category", "").strip()

    if not name or not bus_category:
        flash("Name und Bus-Kategorie sind Pflichtfelder.", "error")
        return render_template("admin/pricing_profile_form.html", profile=profile)

    duplicate = PricingProfile.query.filter(PricingProfile.name == name)
    if profile:
        duplicate = duplicate.filter(PricingProfile.id != profile.id)
    if duplicate.first():
        flash("Ein Pricing Profil mit diesem Namen existiert bereits.", "error")
        return render_template("admin/pricing_profile_form.html", profile=profile)

    try:
        price_per_km = pricing_decimal("price_per_km", minimum=0)
        hourly_rate = pricing_decimal("hourly_rate", minimum=0)
        waiting_hourly_rate = pricing_decimal("waiting_hourly_rate", minimum=0)
        minimum_day_rate = pricing_decimal("minimum_day_rate", minimum=0)
        international_surcharge_pct = pricing_decimal("international_surcharge_pct", default=Decimal("0"), minimum=0)
        weekend_surcharge_pct = pricing_decimal("weekend_surcharge_pct", default=Decimal("0"), minimum=0)
        holiday_surcharge_pct = pricing_decimal("holiday_surcharge_pct", default=Decimal("0"), minimum=0)
        night_surcharge_pct = pricing_decimal("night_surcharge_pct", default=Decimal("0"), minimum=0)
        vat_percent = pricing_decimal("vat_percent", default=Decimal("10"), minimum=0)
    except ValueError:
        flash("Bitte geben Sie gültige positive Zahlen ein.", "error")
        return render_template("admin/pricing_profile_form.html", profile=profile)

    required_values = [price_per_km, hourly_rate, waiting_hourly_rate, minimum_day_rate]
    if any(value is None for value in required_values):
        flash("€/km, €/h, Wartezeit €/h und Minimum/Tag sind Pflichtfelder.", "error")
        return render_template("admin/pricing_profile_form.html", profile=profile)

    if profile is None:
        profile = PricingProfile(
            name=name,
            bus_category=bus_category,
            price_per_km=price_per_km,
            hourly_rate=hourly_rate,
            waiting_hourly_rate=waiting_hourly_rate,
            minimum_day_rate=minimum_day_rate,
        )
        db.session.add(profile)

    profile.name = name
    profile.bus_category = bus_category
    profile.price_per_km = price_per_km
    profile.hourly_rate = hourly_rate
    profile.waiting_hourly_rate = waiting_hourly_rate
    profile.minimum_day_rate = minimum_day_rate
    profile.international_surcharge_pct = international_surcharge_pct
    profile.weekend_surcharge_pct = weekend_surcharge_pct
    profile.holiday_surcharge_pct = holiday_surcharge_pct
    profile.night_surcharge_pct = night_surcharge_pct
    profile.vat_percent = vat_percent
    profile.is_active = form_bool("is_active")

    db.session.commit()
    flash("Pricing Profil gespeichert.", "success")
    return redirect(url_for("admin.pricing_profiles", status="all"))


# ---------- Contact Requests ----------
@admin_bp.route("/contact-requests")
@login_required
def contact_requests_list():
    status = request.args.get("status", "new")
    query = ContactRequest.query

    if status == "all":
        query = query.filter(ContactRequest.status != "spam")
    else:
        query = query.filter_by(status=status)

    items = query.order_by(ContactRequest.created_at.desc(), ContactRequest.id.desc()).all()

    counts = {
        row[0]: row[1] for row in
        db.session.query(ContactRequest.status, db.func.count(ContactRequest.id))
        .group_by(ContactRequest.status)
        .all()
    }

    return render_template(
        "admin/contact_requests_list.html",
        items=items,
        selected_status=status,
        counts=counts, spam_count=counts.get("spam",0),
    )


@admin_bp.route("/contact-requests/<int:item_id>", methods=["GET", "POST"])
@login_required
def contact_request_detail(item_id: int):
    item = ContactRequest.query.filter_by(id=item_id).with_for_update().first_or_404() if request.method == "POST" else ContactRequest.query.get_or_404(item_id)
    allowed_statuses = {"new", "read", "answered", "archived"}

    if request.method == "POST":
        if item.status == "spam" or not require_csrf():
            return redirect(url_for("admin.contact_request_detail", item_id=item.id))

        status = request.form.get("status", item.status)
        if status not in allowed_statuses:
            status = item.status

        item.status = status
        item.internal_notes = request.form.get("internal_notes", "").strip() or None
        db.session.commit()

        flash("Kontaktanfrage aktualisiert.", "success")
        return redirect(url_for("admin.contact_request_detail", item_id=item.id))

    return render_template("admin/contact_request_detail.html", item=item, confirmation=get_record(item),
                           confirmation_reference=reference_for(item), confirmation_kind="contact-requests")


@admin_bp.post("/contact-requests/<int:item_id>/status")
@login_required
def contact_request_status(item_id: int):
    if not require_csrf():
        return redirect(url_for("admin.contact_request_detail", item_id=item_id))

    item = ContactRequest.query.filter_by(id=item_id).with_for_update().first_or_404()
    if item.status == "spam":
        return redirect(url_for("admin.contact_request_detail", item_id=item.id))
    allowed_statuses = {"new", "read", "answered", "archived"}
    status = request.form.get("status", item.status)

    if status not in allowed_statuses:
        flash("Ungültiger Status.", "error")
        return redirect(url_for("admin.contact_request_detail", item_id=item.id))

    item.status = status
    db.session.commit()
    flash("Status aktualisiert.", "success")
    return redirect(url_for("admin.contact_request_detail", item_id=item.id))


@admin_bp.post("/contact-requests/<int:item_id>/delete")
@login_required
def contact_request_delete(item_id: int):
    flash("Bitte markieren Sie die Anfrage als Spam und verwenden Sie die bestätigte Löschung im Spam-Ordner.", "warning")
    return redirect(url_for("admin.contact_request_detail", item_id=item_id))


# ---------- CRM-001 customer acknowledgements ----------
@admin_bp.get("/bus-rental-requests/<int:item_id>/confirmation.pdf")
@login_required
def confirmation_pdf(item_id):
    item = BusRentalRequest.query.get_or_404(item_id)
    if item.status == "spam":
        abort(404)
    record = get_record(item)
    ref = record.reference if record else reference_for(item)
    data = record.pdf if record and record.pdf else build_pdf(item, record.language if record else "de", ref)
    response = send_file(BytesIO(data), mimetype="application/pdf", as_attachment=True, download_name=f"Anfrage_{ref}.pdf", max_age=0)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@admin_bp.post("/<any('bus-rental-requests','contact-requests'):kind>/<int:item_id>/confirmation/resend")
@login_required
def confirmation_resend(kind, item_id):
    model = BusRentalRequest if kind == "bus-rental-requests" else ContactRequest
    endpoint = "admin.bus_request_detail" if model is BusRentalRequest else "admin.contact_request_detail"
    target = url_for(endpoint, item_id=item_id)
    if not require_csrf() or request.form.get("confirm_send") != "yes":
        flash("Bitte bestätigen Sie den Versand.", "error")
        return redirect(target)
    item = model.query.get_or_404(item_id)
    if item.status == "spam":
        flash("Keine Bestätigung für Spam-Anfragen.", "error")
        return redirect(target)
    try:
        ok, message = dispatch(item, manual=True, language=lang(request.form.get("confirmation_language")))
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Admin CRM resend failed")
        ok, message = False, "Bestätigung konnte nicht gesendet werden."
    flash(message, "success" if ok else "error")
    return redirect(target)


@admin_bp.post("/email-settings/confirmation-test")
@login_required
def confirmation_test_email():
    """Office-only synthetic SMTP preview; never creates a business enquiry."""
    target = url_for("admin.email_settings")
    if not require_csrf() or request.form.get("confirm_send") != "yes":
        return redirect(target)
    key = request.form.get("template_key")
    if key not in DEFAULTS:
        return redirect(target)
    kind, language = key.split("-")
    ref = "AE-TEST" if kind == "bus" else "AE-K-TEST"
    if kind == "bus":
        item = BusRentalRequest(contact_name="Test Kunde / Test customer", organisation="Austria Express – TEST",
                                email="test@example.invalid", customer_type="Firma", trip_type="Transfer",
                                departure_place="Wien", destination="Salzburg", passengers=50,
                                created_at=utcnow(), req_wc=True, req_wifi=True,
                                route_description="TEST – keine echte Anfrage / not a real enquiry")
    else:
        item = ContactRequest(name="Test Kunde / Test customer", email="test@example.invalid", message="TEST", created_at=utcnow())
    try:
        subject, body = mail_text(item, language, ref)
        attachment = (f"Anfrage_{ref}.pdf", build_pdf(item, language, ref)) if kind == "bus" else None
        ok, _ = send_email("[TEST – CRM-001] " + subject, body, attachment=attachment)
    except Exception:
        current_app.logger.exception("CRM test email failed")
        ok = False
    flash("CRM-Test-E-Mail an die konfigurierte Büroadresse gesendet." if ok else "CRM-Test-E-Mail konnte nicht gesendet werden.", "success" if ok else "error")
    return redirect(target)


@admin_bp.post("/email-settings/confirmation-templates")
@login_required
def confirmation_templates_save():
    target = url_for("admin.email_settings")
    if not require_csrf():
        return redirect(target)
    key = request.form.get("template_key")
    subject = request.form.get("subject", "").strip()
    body = request.form.get("body", "").strip()
    if key not in DEFAULTS or not subject or len(subject) > 180 or any(c in subject for c in "\r\n\x00") or not body or len(body) > 6000 or "\x00" in body:
        flash("Bitte prüfen Sie Betreff und Text.", "error")
        return redirect(target)
    row = db.session.get(InquiryConfirmationTemplate, key)
    if not row:
        row = InquiryConfirmationTemplate(key=key)
        db.session.add(row)
    row.subject = subject
    row.body = body
    db.session.commit()
    flash("Bestätigungsvorlage gespeichert.", "success")
    return redirect(target)


# ---------- Email Notifications ----------
@admin_bp.route("/email-settings", methods=["GET", "POST"])
@login_required
def email_settings():
    settings = get_email_settings()

    if request.method == "POST":
        if not require_csrf():
            return redirect(url_for("admin.email_settings"))

        ok, message = send_test_notification()
        if ok:
            flash("Test-E-Mail wurde erfolgreich gesendet.", "success")
        else:
            flash(f"Test-E-Mail konnte nicht gesendet werden: {message}", "error")

        return redirect(url_for("admin.email_settings"))

    return render_template("admin/email_settings.html", settings=settings, confirmation_templates=templates())




# ---------- Media helpers ----------
def _static_media_path(file_path: str | None) -> Path | None:
    if not file_path:
        return None
    normalized = file_path.lstrip("/")
    if normalized.startswith("static/"):
        normalized = normalized[len("static/"):]
    return Path(current_app.static_folder) / normalized


def _media_file_exists(media: MediaFile) -> bool:
    path = _static_media_path(media.file_path)
    return bool(path and path.exists()) or media_exists(media.file_path)


def _media_references(media: MediaFile) -> list[str]:
    file_path = media.file_path
    if not file_path:
        return []

    refs: list[str] = []

    if BlogPost.query.filter_by(main_image=file_path).first():
        refs.append("Aktuelles / Blog")
    if SchoolDestination.query.filter_by(main_image=file_path).first():
        refs.append("Schulziele")
    if DestinationImage.query.filter_by(image_path=file_path).first():
        refs.append("Schulziel-Galerie")
    if FleetVehicle.query.filter_by(main_image=file_path).first():
        refs.append("Fuhrpark-Hauptbild")
    if VehicleImage.query.filter_by(image_path=file_path).first():
        refs.append("Fuhrpark-Galerie")

    return refs


def _decorate_media_files(media_files: list[MediaFile]) -> list[MediaFile]:
    for media in media_files:
        media.file_exists = _media_file_exists(media)
        media.references = _media_references(media)
    return media_files

# ---------- Media ----------
@admin_bp.route("/media", methods=["GET", "POST"])
@login_required
def media_list():
    if request.method == "POST":
        if not require_csrf():
            return redirect(url_for("admin.media_list"))
        try:
            image_path, original_name = save_uploaded_image(request.files.get("file"))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin.media_list"))
        if not image_path:
            flash("Bitte wählen Sie eine Datei.", "error")
            return redirect(url_for("admin.media_list"))
        db.session.add(MediaFile(
            file_name=image_path.split("/")[-1],
            original_name=original_name or image_path,
            file_path=image_path,
            alt_text=request.form.get("alt_text", "").strip() or None,
        ))
        db.session.commit()
        flash("Datei hochgeladen.", "success")
        return redirect(url_for("admin.media_list"))

    media_files = MediaFile.query.order_by(MediaFile.uploaded_at.desc()).all()
    media_files = _decorate_media_files(media_files)
    missing_count = sum(1 for media in media_files if not media.file_exists)
    return render_template("admin/media_list.html", media_files=media_files, missing_count=missing_count)

@admin_bp.route("/media/<int:media_id>/delete", methods=["POST"])
@login_required
def media_delete(media_id: int):
    if not require_csrf():
        return redirect(url_for("admin.media_list"))

    media = MediaFile.query.get_or_404(media_id)
    file_path = media.file_path
    absolute_path = _static_media_path(file_path)
    exists = _media_file_exists(media)
    references = _media_references(media)

    db.session.delete(media)

    removed_physical_file = False
    if exists and absolute_path and not references:
        try:
            if r2_enabled() and file_path.startswith("uploads/"):
                r2_client().delete_object(Bucket=bucket(), Key=file_path)
            if absolute_path.exists():
                absolute_path.unlink()
            removed_physical_file = True
        except Exception:
            current_app.logger.exception("Media deletion failed")
            removed_physical_file = False

    db.session.commit()

    if references:
        flash("Archiv-Eintrag gelöscht. Die Bilddatei wurde nicht gelöscht, weil sie noch verwendet wird: " + ", ".join(references), "success")
    elif removed_physical_file:
        flash("Bild und Archiv-Eintrag gelöscht.", "success")
    elif not exists:
        flash("Defekten Archiv-Eintrag gelöscht. Die Bilddatei war nicht mehr vorhanden.", "success")
    else:
        flash("Archiv-Eintrag gelöscht. Die Datei konnte nicht automatisch entfernt werden.", "success")

    return redirect(url_for("admin.media_list"))


@admin_bp.route("/media/cleanup-missing", methods=["POST"])
@login_required
def media_cleanup_missing():
    if not require_csrf():
        return redirect(url_for("admin.media_list"))

    media_files = MediaFile.query.order_by(MediaFile.uploaded_at.desc()).all()
    removed = 0

    for media in media_files:
        if not _media_file_exists(media):
            db.session.delete(media)
            removed += 1

    db.session.commit()
    flash(f"{removed} defekte Medien-Einträge bereinigt.", "success")
    return redirect(url_for("admin.media_list"))


@admin_bp.get("/marketing")
@login_required
def marketing_dashboard():
    from datetime import datetime, timedelta, timezone
    from collections import Counter
    from zoneinfo import ZoneInfo
    from sqlalchemy.orm import selectinload
    tz = ZoneInfo("Europe/Vienna")
    today = datetime.now(tz).date()
    period = request.args.get("period", "30")
    if period not in {"7", "30", "90", "365", "all"}:
        period = "30"
    start = None if period == "all" else datetime.combine(today - timedelta(days=int(period)-1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    busq = BusRentalRequest.query.options(selectinload(BusRentalRequest.attribution), selectinload(BusRentalRequest.calculations).selectinload(PricingCalculation.profile))
    contactq = ContactRequest.query.options(selectinload(ContactRequest.attribution))
    busq = busq.filter(BusRentalRequest.status != "spam", BusRentalRequest.created_at < end)
    contactq = contactq.filter(ContactRequest.status != "spam", ContactRequest.created_at < end.replace(tzinfo=None))
    if start:
        busq = busq.filter(BusRentalRequest.created_at >= start)
        contactq = contactq.filter(ContactRequest.created_at >= start.replace(tzinfo=None))
    rows = []
    for item in busq.all():
        rows.append((item, "school" if is_school_request(item) else "bus_rental"))
    rows.extend((item, "contact") for item in contactq.all())
    def attr(item, field):
        return getattr(item.attribution, field, None) or "Nicht erfasst"
    sources = sorted({attr(i, "source") for i,k in rows})
    landings = sorted({attr(i, "landing") for i,k in rows})
    devices = sorted({attr(i, "device") for i,k in rows})
    filters = {k: request.args.get(k, "all") for k in ("source", "landing", "device", "kind")}
    rows = [(i,k) for i,k in rows if all(filters[field]=="all" or filters[field]==(k if field=="kind" else attr(i,field)) for field in filters)]
    bus = [i for i,k in rows if k!="contact"]
    offered = sum(i.status=="offer_sent" for i in bus)
    accepted = [i for i in bus if i.status=="accepted"]
    declined = sum(i.status=="declined" for i in bus)
    value = Decimal("0")
    valued = 0
    for i in accepted:
        if i.calculations:
            calc = max(i.calculations, key=lambda c: c.id)
            value += calculation_display_values(i, calc)["gross_total"]
            valued += 1
    from ..models import MarketingOrderValue
    confirmed = {v.request_id: v for v in MarketingOrderValue.query.filter(MarketingOrderValue.request_id.in_([i.id for i in accepted])).all()}
    confirmed_total = sum((v.gross for v in confirmed.values()), Decimal("0"))
    from ..models import AE1OrderSync
    from ..ae1_sync import enabled as ae1_enabled
    sync_records = {r.request_id: r for r in AE1OrderSync.query.filter(AE1OrderSync.request_id.in_([i.id for i in bus])).all()}
    sync_rows = [(i, sync_records[i.id]) for i in bus if i.id in sync_records]

    counts = Counter(attr(i,"source") for i,k in rows)
    by_landing = Counter(attr(i,"landing") for i,k in rows)
    by_device = Counter(attr(i,"device") for i,k in rows)
    by_kind = Counter(k for i,k in rows)
    source_rows = []
    for source,n in counts.most_common():
        subset = [i for i in bus if attr(i,"source")==source]
        source_rows.append(dict(source=source,total=n,bus=len(subset),offered=sum(i.status=="offer_sent" for i in subset),accepted=sum(i.status=="accepted" for i in subset), gross=sum((confirmed[i.id].gross for i in subset if i.id in confirmed), Decimal("0"))))
    return render_template("admin/marketing.html", period=period, filters=filters, sources=sources, landings=landings, devices=devices, total=len(rows), bus_total=len(bus), offered=offered, accepted=len(accepted), declined=declined, value=value, valued=valued, confirmed=confirmed, confirmed_total=confirmed_total, accepted_rows=accepted, sync_records=sync_records, sync_rows=sync_rows, ae1_enabled=ae1_enabled(), source_rows=source_rows, by_landing=by_landing.most_common(), by_device=by_device.most_common(), by_kind=by_kind.most_common())

@admin_bp.post("/marketing/google/connect")
@login_required
def marketing_google_connect():
    import os, secrets, hashlib, base64, time
    from urllib.parse import urlencode
    from ..utils.google_reporting import configured, SCOPES, REDIRECT
    if not require_csrf() or not configured():
        return redirect(url_for("admin.marketing_google"))
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    session["google_reporting_oauth"] = {"state":state,"verifier":verifier,"time":time.time(),"admin":session.get("admin_id")}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(dict(client_id=os.environ["GOOGLE_OAUTH_CLIENT_ID"],redirect_uri=REDIRECT,response_type="code",scope=" ".join(SCOPES),access_type="offline",prompt="consent",state=state,code_challenge=challenge,code_challenge_method="S256")))

@admin_bp.get("/marketing/google/callback")
@login_required
def marketing_google_callback():
    import secrets, time
    from ..utils.google_reporting import token_request, cipher, REDIRECT, SCOPES
    from ..models import GoogleReportingCredential
    pending = session.pop("google_reporting_oauth", None)
    if not pending or pending["admin"] != session.get("admin_id") or time.time()-pending["time"]>600 or not secrets.compare_digest(pending["state"],request.args.get("state","")) or not request.args.get("code"):
        flash("Google-Autorisierung ungültig oder abgebrochen.", "error")
        return redirect(url_for("admin.marketing_google"))
    try:
        data = token_request(grant_type="authorization_code",code=request.args["code"],redirect_uri=REDIRECT,code_verifier=pending["verifier"])
        if not set(SCOPES).issubset(set(data.get("scope","").split())) or not data.get("refresh_token"):
            raise ValueError("Missing permissions or refresh token")
        item = GoogleReportingCredential.query.get(1) or GoogleReportingCredential(id=1)
        item.encrypted_token = cipher().encrypt(data["refresh_token"].encode()).decode()
        db.session.add(item)
        db.session.commit()
        flash("Google-Verbindung gespeichert.", "success")
    except Exception:
        db.session.rollback()
        flash("Google-Verbindung konnte nicht gespeichert werden.", "error")
    return redirect(url_for("admin.marketing_google"))

@admin_bp.get("/marketing/google")
@login_required
def marketing_google():
    from ..utils.google_reporting import report
    period = request.args.get("period","30")
    if period not in {"7","28","30","90","365"}:
        period = "30"
    return render_template("admin/marketing_google.html", period=period, report=report(period)), 200, {"Cache-Control":"no-store"}

@admin_bp.post("/marketing/google/disconnect")
@login_required
def marketing_google_disconnect():
    from ..models import GoogleReportingCredential
    if require_csrf():
        item = GoogleReportingCredential.query.get(1)
        if item:
            db.session.delete(item)
            db.session.commit()
        flash("Lokale Google-Verbindung entfernt. Google-Zugriff kann im Google-Konto widerrufen werden.", "success")
    return redirect(url_for("admin.marketing_google"))

@admin_bp.get("/marketing/seo")
@login_required
def seo_control():
    from ..utils.seo_control import control
    period = request.args.get("period", "30")
    if period not in {"7","30","90","365"}:
        period = "30"
    data = control(request.args.get("url",""), period)
    return render_template("admin/seo_control.html", data=data, period=period), 200, {"Cache-Control":"no-store"}

@admin_bp.get("/marketing/seo/monitor")
@login_required
def seo_monitor():
    from ..utils.seo_monitor import overview
    return render_template("admin/seo_monitor.html", monitor=overview()), 200, {"Cache-Control":"no-store"}

@admin_bp.post("/marketing/seo/monitor/check")
@login_required
def seo_monitor_check():
    from flask import jsonify
    from ..utils.seo_monitor import access_token, inspect, sitemap
    from ..utils.seo_control import inventory
    if not require_csrf():
        return jsonify(error="CSRF"), 403
    url = request.form.get("url","")
    if url != "sitemap" and url not in inventory():
        return jsonify(error="Ungültige URL"), 400
    try:
        token=access_token()
        error=sitemap(token) if url=="sitemap" else inspect(url,token)
        return jsonify(error=error)
    except Exception:
        db.session.rollback()
        return jsonify(error="Google-Verbindung oder Datenbank fehlgeschlagen"), 503

@admin_bp.post("/marketing/seo/monitor/change")
@login_required
def seo_monitor_change():
    from ..models import SeoChange
    from ..utils.seo_control import inventory
    if require_csrf():
        url=request.form.get("url","")
        title=request.form.get("title","").strip()
        notes=request.form.get("notes","").strip()
        if url in inventory() + ["Website gesamt"] and title and len(title)<=160 and notes and len(notes)<=5000:
            db.session.add(SeoChange(url=url,title=title,notes=notes))
            db.session.commit()
            flash("SEO-Änderung gespeichert.","success")
        else:
            flash("Bitte gültige Angaben eingeben.","error")
    return redirect(url_for("admin.seo_monitor"))


def _commit_ae1_change(request_id, *, create=False, existing_order_id=None):
    from ..ae1_sync import mark_changed, sync_one
    row = mark_changed(request_id, create=create, existing_order_id=existing_order_id)
    queued = row is not None
    db.session.commit()
    if queued:
        try:
            state = sync_one(request_id)
            if state in {"error", "disabled", "review"}:
                flash("AE1: Übertragung offen oder manuelle Prüfung erforderlich. Status unter Marketing.", "warning")
        except Exception:
            db.session.rollback()
            # The pending row has already committed; no customer details in logs.
            current_app.logger.warning("AE1 sync deferred for request %s", request_id)
            flash("AE1: Übertragung zur Wiederholung vorgemerkt.", "warning")


@admin_bp.post("/marketing/ae1-sync/<int:request_id>")
@login_required
def marketing_ae1_sync(request_id):
    if not require_csrf():
        return redirect(url_for("admin.marketing_dashboard"))
    from ..ae1_sync import sync_one
    sync_one(request_id)
    return redirect(url_for("admin.marketing_dashboard", period=request.form.get("period","30")))


@admin_bp.post("/marketing/order-value/<int:request_id>")
@login_required
def marketing_order_value(request_id):
    from ..models import MarketingOrderValue
    if not require_csrf():
        return redirect(url_for("admin.marketing_dashboard"))
    item = BusRentalRequest.query.filter_by(id=request_id).with_for_update().first_or_404()
    existing = db.session.get(MarketingOrderValue, request_id)
    if request.form.get("remove") == "1":
        if existing:
            db.session.delete(existing)
            _commit_ae1_change(item.id)
        return redirect(url_for("admin.marketing_dashboard"))
    try:
        gross = Decimal(request.form.get("gross", "").replace(",", "."))
        reference = request.form.get("reference", "").strip()
        if item.status != "accepted" or not gross.is_finite() or gross <= 0 or gross > Decimal("9999999999.99") or not reference or len(reference) > 120:
            raise ValueError()
        existing_order_id = None
        link = request.form.get("existing_order_id", "").strip()
        if link:
            existing_order_id = int(link)
            if not 1 <= existing_order_id <= 2147483647:
                raise ValueError()
        gross = gross.quantize(Decimal("0.01"))
        if gross <= 0:
            raise ValueError()
    except (ValueError, ArithmeticError):
        flash("Bitte bestätigten Auftrag, gültigen Bruttobetrag und Auftragsreferenz angeben.", "error")
        return redirect(url_for("admin.marketing_dashboard"))
    if existing is None:
        existing = MarketingOrderValue(request_id=request_id)
        db.session.add(existing)
    existing.gross = gross
    existing.reference = reference
    # Historical manual values are not automatically imported until explicitly
    # approved via this form; operators may link an already existing AE1 order.
    from ..models import AE1OrderSync
    sync_row = db.session.get(AE1OrderSync, item.id)
    if sync_row and sync_row.remote_order_id and existing_order_id and existing_order_id != sync_row.remote_order_id:
        db.session.rollback()
        flash("AE1-Zuordnung darf nicht stillschweigend geändert werden.", "error")
        return redirect(url_for("admin.marketing_dashboard"))
    if sync_row and not sync_row.remote_order_id and existing_order_id:
        sync_row.existing_order_id = existing_order_id
    _commit_ae1_change(item.id, create=request.form.get("transfer_to_ae1") == "1",
                       existing_order_id=existing_order_id)
    flash("Auftragswert gespeichert.", "success")
    return redirect(url_for("admin.marketing_dashboard"))

