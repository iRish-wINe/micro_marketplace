"""BizHub Market - vendor storefront, sparks and promotions routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403
import core as _core
from flask import abort
from core import (  # noqa: F401
    _apply_cloudinary_video_trim,
    _business_hours_status,
    _cart_units,
    _cloudinary_upload_file,
    _cloudinary_video_duration,
    _delete_cloudinary_video_url,
    _is_cloudinary_video_url,
    _is_vendor_cloudinary_image_url,
    _is_vendor_cloudinary_video_url,
    _moderate_product_submission,
    _normalise_sold_days,
    _publish_product_response,
    _quarter_key,
    _resolve_paystack_bank_code,
    _save_bio_photo,
    _sparks_page_impl,
    _trimmed_duration,
    _validate_product_video,
    _validate_promo_video,
    _vendor_bio_payload,
    _vendor_earnings_summary,
    _vendor_listing_history,
    _vendor_listing_summary,
    _vendor_sales_rows,
    _vendor_weekly_breakdown,
)


@app.route("/publish-product", methods=["POST"])
def publish_product():
    """👑 BIZHUB DEDICATED ISOLATED PRODUCT CREATION SYSTEM: Fully supports Fast Food smart categories."""
    if "username" not in session or session.get("role") not in ["Vendor", "Fast Food"]:
        return _publish_product_response(error="Sign in as a vendor or kitchen to publish an item.", status=401)
        
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return _publish_product_response(error="Your vendor account could not be found.", status=401)
        
    subscription = subscription_status(vendor)
    listing_count_row = query_db("SELECT COUNT(*) AS count FROM products WHERE seller = ?", (session["username"],), one=True)
    listing_count = listing_count_row["count"] if listing_count_row else 0
    
    if not subscription["is_premium"] and listing_count >= 3:
        return _publish_product_response(session["username"], "Basic accounts can list up to 3 products. Upgrade to Premium for unlimited listings.", 403)
    price = request.form.get("price")
    is_fast_food = bool(vendor.get("role") == "Fast Food")
    
    title = request.form.get("meal_name" if is_fast_food else "title")
    description = request.form.get("meal_description" if is_fast_food else "description")
    
    # 🍟 FIXED INTAKES: Matches the form inputs 'menu_type' and 'accompaniments' perfectly
    menu_type = request.form.get("menu_type", "Main Dishes").strip() if is_fast_food else "General"
    accompaniments = html.escape(request.form.get("accompaniments", "").strip()) if is_fast_food else None
    
    category = "Fast Food" if is_fast_food else (request.form.get("category", "Other").strip() or "Other")
    stock_quantity = 0 if is_fast_food else int(request.form.get("stock_quantity", "1") or 1)
    # Issue 5: kitchens choose "Everyday" or specific days for each meal.
    sold_days = _normalise_sold_days(request.form) if is_fast_food else "Everyday"
    location = request.form.get("location", "").strip() or vendor.get("business_location") or "Accra"
    
    file = request.files.get("product_image")
    cloudinary_url = (request.form.get("cloudinary_image_url") or "").strip()
    video = request.files.get("product_video")
    cloudinary_video_url = (request.form.get("cloudinary_video_url") or "").strip()
    
    if cloudinary_url and not _is_vendor_cloudinary_image_url(cloudinary_url, vendor["id"]):
        return _publish_product_response(session["username"], "The uploaded image URL is invalid. Please upload the image again.")
    if cloudinary_url and file and file.filename:
        return _publish_product_response(session["username"], "Submit either a direct Cloudinary upload or a local image, not both.")
    if cloudinary_video_url and (not _is_vendor_cloudinary_video_url(cloudinary_video_url, vendor["id"]) or (video and video.filename)):
        return _publish_product_response(session["username"], "The uploaded video URL is invalid. Please upload the video again.")
    has_image = bool(cloudinary_url or (file and file.filename))
    has_video = bool(cloudinary_video_url or (video and video.filename))
    
    if not is_fast_food and has_image == has_video:
        return _publish_product_response(
           session["username"],
        "Choose exactly one media option: Image OR Showcase Video."
          )
    image_ext = None
    video_ext = None
    if has_image and not cloudinary_url:
        image_ext = os.path.splitext(secure_filename(file.filename))[1].lower()
        if image_ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            return _publish_product_response(session["username"], "Images must be PNG, JPG, JPEG, WEBP, or GIF.")
    filename = cloudinary_url or ""
    video_filename = cloudinary_video_url or None
    if has_video:
        if not subscription["is_premium"]:
            return _publish_product_response(session["username"], "Upgrade to Premium Store to attach showcase video ad loops.", 403)
        if not cloudinary_video_url:
            video_ext = os.path.splitext(secure_filename(video.filename))[1].lower()
            if video_ext not in VIDEO_EXTENSIONS:
                return _publish_product_response(session["username"], "Videos must be MP4, WebM, or MOV files.")
        video_error = _validate_product_video(
            video if (video and video.filename) else None,
            cloudinary_video_url,
            request.form.get("video_duration"),
            request.form.get("video_trim_start"),
            request.form.get("video_trim_end"),
        )
        if video_error:
            return _publish_product_response(session["username"], video_error)
        # Publish directly using the vendor's selected channel/category.
    # No AI call is required for item publishing.
    if not title or not price:
        return _publish_product_response(
            session["username"],
            "Enter a title and price for this listing."
        )

    # Keep regular vendors inside the existing approved product categories.
    if not is_fast_food and category not in VENDOR_CATEGORIES:
        return _publish_product_response(
            session["username"],
            "Please select a valid product category."
        )

    # Fast Food vendors always publish under the Fast Food channel.
    if is_fast_food:
        category = "Fast Food"

    # Fast Food descriptions are optional in the existing form.
    description = description or ""
    if has_image and not cloudinary_url:
        cloudinary_url = _cloudinary_upload_file(file, f"bizhub/products/{vendor['id']}", "image")
        if cloudinary_url:
            filename = cloudinary_url
        else:
            filename = f"product-{uuid.uuid4().hex}{image_ext}"
            file.save(os.path.join(app.config["UPLOAD_FOLDER"], filename))
    if has_video and not cloudinary_video_url:
        cloudinary_video_url = _cloudinary_upload_file(video, f"bizhub/products/{vendor['id']}", "video")
        if cloudinary_video_url:
            video_filename = cloudinary_video_url
        else:
            video_filename = f"video-{uuid.uuid4().hex}{video_ext}"
            video.save(os.path.join(app.config["UPLOAD_FOLDER"], video_filename))
    if has_video and video_filename:
        video_filename = _apply_cloudinary_video_trim(
            video_filename,
            request.form.get("video_trim_start"),
            request.form.get("video_trim_end"),
        )
    # A Fast Food meal may be published without a description. The old
    # `and description` test skipped the INSERT entirely for those, so the
    # response carried product_id=None and the sponsor step failed with
    # "The listing was published but could not be sponsored."
    if title and price:
        b_label = vendor.get("company_name") or vendor.get("username") or "Individual Vendor"
        
        query_db("""INSERT INTO products (
                title, price, description, image_file, video_file, stock_quantity, 
                initial_stock_quantity, sold_quantity, status, seller, seller_email, 
                seller_whatsapp, location, business_label, category, menu_type, served_with, ai_tags, sold_days
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Available', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, float(price), description or "", filename or "", video_filename,
             stock_quantity if stock_quantity is not None else 1,
             stock_quantity if stock_quantity is not None else 1,
             vendor["username"], vendor.get("email") or "",
             vendor.get("whatsapp_number") or "",
             location or "Accra", b_label, category, menu_type, accompaniments, json.dumps([]), sold_days)
        )
        
        notify_favorite_customers(vendor["id"], "product", f"{b_label} added a new item", title, url_for("vendor_profile", username=vendor["username"]))

    created_product = query_db(
        "SELECT id FROM products WHERE seller = ? ORDER BY id DESC LIMIT 1",
        (vendor["username"],), one=True,
    )
    if not created_product:
        # Never report success without a row: the sponsor step needs the id.
        return _publish_product_response(
            vendor["username"],
            "The listing could not be saved. Check the title, price and stock, then try again.",
            400,
        )
    # Every new listing goes in front of the admins, grouped under this vendor.
    try:
        _core.register_listing_for_review(created_product["id"], vendor, source="store")
    except Exception:
        logger.warning(
            "Listing #%s published but could not be queued for review",
            created_product["id"], exc_info=True,
        )
    return _publish_product_response(
        vendor["username"], product_id=created_product["id"]
    )


@app.route("/delete-item/<int:product_id>", methods=["POST"])
@app.route("/vendor/delete-product/<int:product_id>", methods=["POST"])
def delete_item(product_id):
    if "username" not in session:
        return jsonify({"success": False, "error": "Sign in to manage listings."}), 401
    if session.get("role") not in ("Vendor", "Fast Food"):
        return jsonify({"success": False, "error": "Only vendors can manage listings."}), 403
    product = query_db("SELECT * FROM products WHERE id = ?", (product_id,), one=True)
    if not product:
        return jsonify({"success": False, "error": "Listing not found."}), 404
    if product["seller"] != session["username"]:
        return jsonify({"success": False, "error": "You can only delete your own listings."}), 403
    seller = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if seller:
        query_db(
            "UPDATE promotions SET active = 0 WHERE product_id = ? AND vendor_id = ?",
            (product_id, seller["id"]),
        )
    for statement in (
        "DELETE FROM product_hearts WHERE product_id = ?",
        "DELETE FROM sponsored_listings WHERE product_id = ?",
    ):
        try:
            query_db(statement, (product_id,))
        except Exception:
            pass
    query_db("DELETE FROM products WHERE id = ?", (product_id,))
    return jsonify({"success": True, "product_id": product_id})


@app.route("/vendor/edit-product/<int:product_id>", methods=["POST"])
def edit_vendor_product(product_id):
    if "username" not in session or session.get("role") not in ("Vendor", "Fast Food"):
        return jsonify({"success": False, "error": "Sign in as a vendor to edit listings."}), 401
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    product = query_db(
        "SELECT * FROM products WHERE id = ? AND seller = ?",
        (product_id, session["username"]), one=True,
    )
    if not vendor or not product:
        return jsonify({"success": False, "error": "Listing not found."}), 404

    title = (request.form.get("title") or request.form.get("meal_name") or "").strip()[:160]
    description = (
        request.form.get("description") or request.form.get("meal_description") or ""
    ).strip()[:2000]
    location = (request.form.get("location") or "").strip()[:160]
    is_fast_food = vendor.get("role") == "Fast Food"
    category = "Fast Food" if is_fast_food else (request.form.get("category") or "").strip()
    menu_type = (request.form.get("menu_type") or "Main Dishes").strip()
    served_with = (
        request.form.get("served_with") or request.form.get("accompaniments") or ""
    ).strip()[:500]
    try:
        price = float(request.form.get("price") or "")
        stock_quantity = 0 if is_fast_food else int(request.form.get("stock_quantity") or "")
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Enter a valid price and stock quantity."}), 400
    if not title or not (0 <= price <= 1_000_000_000) or (not is_fast_food and stock_quantity < 0):
        return jsonify({"success": False, "error": "Check the listing title, price, and stock quantity."}), 400
    if not is_fast_food and category not in VENDOR_CATEGORIES:
        return jsonify({"success": False, "error": "Choose a valid product category."}), 400
    if is_fast_food and menu_type not in {"Main Dishes", "Sides", "Drinks", "Desserts"}:
        return jsonify({"success": False, "error": "Choose a valid menu section."}), 400

    sold_days = "Everyday"
    if is_fast_food:
        requested_days = (request.form.get("sold_days") or "Everyday").strip()
        if requested_days.lower() != "everyday":
            selected_days = {day.strip() for day in requested_days.split(",") if day.strip()}
            if not selected_days or not selected_days.issubset(set(SOLD_DAYS_ORDER)):
                return jsonify({"success": False, "error": "Choose valid days for this meal."}), 400
            sold_days = ",".join(day for day in SOLD_DAYS_ORDER if day in selected_days)

    image = request.files.get("product_image")
    video = request.files.get("product_video")
    has_image = bool(image and image.filename)
    has_video = bool(video and video.filename)
    if has_image and has_video and not is_fast_food:
        return jsonify({"success": False, "error": "Upload one media file at a time."}), 400

    image_file = product.get("image_file") or ""
    video_file = product.get("video_file")
    if request.form.get("remove_media") == "1":
        image_file, video_file = "", None
    if has_image:
        extension = os.path.splitext(secure_filename(image.filename))[1].lower()
        if extension not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            return jsonify({"success": False, "error": "Images must be PNG, JPG, JPEG, WEBP, or GIF."}), 400
        image_file = _cloudinary_upload_file(image, f"bizhub/products/{vendor['id']}", "image")
        if not image_file:
            image_file = f"product-{uuid.uuid4().hex}{extension}"
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            image.save(os.path.join(app.config["UPLOAD_FOLDER"], image_file))
        if not has_video:
            video_file = None
    if has_video:
        if not subscription_status(vendor).get("is_premium"):
            return jsonify({"success": False, "error": "Upgrade to Premium Store to attach showcase videos."}), 403
        extension = os.path.splitext(secure_filename(video.filename))[1].lower()
        if extension not in VIDEO_EXTENSIONS:
            return jsonify({"success": False, "error": "Videos must be MP4, WebM, or MOV files."}), 400
        video_error = _validate_product_video(
            video, "",
            request.form.get("video_duration"),
            request.form.get("video_trim_start"),
            request.form.get("video_trim_end"),
        )
        if video_error:
            return jsonify({"success": False, "error": video_error}), 400
        video_file = _cloudinary_upload_file(video, f"bizhub/products/{vendor['id']}", "video")
        if not video_file:
            video_file = f"video-{uuid.uuid4().hex}{extension}"
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            video.save(os.path.join(app.config["UPLOAD_FOLDER"], video_file))
        video_file = _apply_cloudinary_video_trim(
            video_file,
            request.form.get("video_trim_start"),
            request.form.get("video_trim_end"),
        )
        if not has_image:
            image_file = ""
    if not is_fast_food and not image_file and not video_file:
        return jsonify({"success": False, "error": "Add an image or video before saving this listing."}), 400

    if not location:
        location = vendor.get("business_location") or "Accra"
    # A listing that is under moderation keeps the visibility the admin gave it
    # when the vendor saves a fix. It only comes back once an admin approves it.
    review_state = ""
    try:
        review = _core.query_db(
            "SELECT state FROM listing_reviews WHERE product_id = ?", (product_id,), one=True
        )
        review_state = (review.get("state") or "") if review else ""
    except Exception:
        logger.warning("Could not read the review state for listing #%s", product_id, exc_info=True)
    if review_state in ("flagged", "hidden", "removed"):
        new_status = product.get("status", "Available")
    else:
        new_status = "Available" if is_fast_food or stock_quantity > 0 else product.get("status", "Available")
    query_db(
        """UPDATE products SET title = ?, price = ?, description = ?, category = ?,
        menu_type = ?, served_with = ?, stock_quantity = ?, location = ?, image_file = ?,
        video_file = ?, sold_days = ?, status = ? WHERE id = ? AND seller = ?""",
        (
            title, price, description, category, menu_type,
            html.escape(served_with) if served_with else None, stock_quantity,
            location, image_file, video_file, sold_days, new_status,
            product_id, session["username"],
        ),
    )
    # A listing that was sent back for changes goes straight back into the
    # review queue once the vendor saves the fix, so the admin sees the new
    # version instead of the old decision.
    if review_state in ("flagged", "hidden", "removed"):
        try:
            _core.register_listing_for_review(product_id, vendor, source="store")
        except Exception:
            logger.warning("Listing #%s edited but not re-queued for review", product_id, exc_info=True)
    return jsonify({"success": True, "product_id": product_id})


def _featured_spotlight_groups(items):
    """Group featured listings into ad-led rails, best deals first.

    Each group carries the copy for its spotlight banner so the template stays
    declarative. The banner is a plain sponsored advertisement — no AI label.
    """
    buckets = {}
    for item in items or []:
        label = (item.get("category") or "").strip() or "More to explore"
        buckets.setdefault(label, []).append(item)
    groups = []
    for label, entries in buckets.items():
        entries.sort(key=lambda entry: (
            0 if entry.get("is_own") else 1,
            0 if entry.get("has_discount") else 1,
            0 if entry.get("is_promo") else 1,
            0 if entry.get("is_super") else 1,
            -int(entry.get("id") or 0),
        ))
        best = max((int(entry.get("discount_pct") or 0) for entry in entries), default=0)
        count = len(entries)
        if best:
            subline = (
                f"{count} sponsored pick{'s' if count != 1 else ''} · "
                f"save up to {best}% with live coupons"
            )
        else:
            subline = (
                f"{count} sponsored pick{'s' if count != 1 else ''} from verified "
                "BizHub vendors"
            )
        groups.append({
            "name": label,
            "picks": entries,
            "count": count,
            "best_discount": best,
            "badge": "Sponsored spotlight",
            "headline": f"The best of {label.lower()} — picked for you.",
            "subline": subline,
            "cta": "Shop the picks",
        })
    groups.sort(key=lambda group: (-group["count"], group["name"].lower()))
    return groups


def _featured_search_index(items):
    """Compact JSON index that powers the predictive search bar."""
    index = []
    for item in items or []:
        image = item.get("image_file") or ""
        index.append({
            "id": int(item.get("id") or 0),
            "title": item.get("title") or "",
            "vendor": item.get("business_label") or item.get("seller") or "",
            "category": item.get("category") or "",
            "location": item.get("vendor_location") or item.get("location") or "",
            "price": float(item.get("payable_price") or item.get("display_price") or 0),
            "list_price": float(item.get("list_price") or 0),
            "coupon": item.get("coupon_code") or "",
            "coupon_pct": int(item.get("coupon_pct") or 0),
            "promo": bool(item.get("is_promo")),
            "image": product_image_url(image, 120) if image else "",
            "keywords": " ".join(filter(None, [
                item.get("description"),
                item.get("menu_type"),
                item.get("category"),
                item.get("business_label"),
                item.get("vendor_location"),
            ]))[:240],
        })
    return index


@app.route("/featured-products")
def featured_products_page():
    """Dedicated showcase for every live sponsored listing."""
    current_username = session.get("username")
    user_role = session.get("role", "Customer")
    favorited_sellers = set()
    if current_username:
        fav_rows = query_db(
            """SELECT u.username FROM favorites f JOIN users u ON f.vendor_id = u.id
            WHERE f.customer_id = (SELECT id FROM users WHERE username = ?)""",
            (current_username,),
        ) or []
        favorited_sellers = {row["username"] for row in fav_rows}
    items = get_featured_products(current_username, user_role, favorited_sellers)
    # Owners see their own sponsored listings first — in the ad rails and the grid.
    # sorted() is stable, so the existing deal/super ranking is preserved per bucket.
    items = sorted(items or [], key=lambda item: 0 if item.get("is_own") else 1)
    # Media summary drives the card dashes and the owner's showcase quota box.
    try:
        from showcase_media import list_media, media_summary
        for item in items:
            item["media_summary"] = media_summary(query_db, item)
            item["showcase"] = list_media(query_db, item.get("id"))
    except Exception:
        for item in items:
            item.setdefault("media_summary", {"core": False, "extra": 0, "total": 0, "quota": 4, "remaining": 4, "scrollable": False})
            item.setdefault("showcase", [])
    cart_count = _cart_units(session.get("cart") or {})
    return render_template(
        "featured_products.html",
        featured_products=items,
        featured_groups=_featured_spotlight_groups(items),
        search_index=_featured_search_index(items),
        deal_count=sum(1 for item in items if item.get("has_discount")),
        coupon_count=sum(1 for item in items if item.get("coupon")),
        sponsor_price=SPONSOR_PRICE_GHS,
        sponsor_days=SPONSOR_DURATION_DAYS,
        sponsor_status=request.args.get("sponsor"),
        cart_count=cart_count,
        current_username=current_username,
        user_role=user_role,
    )


@app.route("/promotions/deals")
def promo_marketplace():
    now_iso = promotion_now_iso()
    search_q = (request.args.get("q") or "").strip()
    current_user = None
    favorite_vendor_ids = set()
    if session.get("username"):
        current_user = query_db("SELECT id, username, role FROM users WHERE username = ?", (session["username"],), one=True)
        if current_user:
            favorite_rows = query_db("SELECT vendor_id FROM favorites WHERE customer_id = ?", (current_user["id"],)) or []
            favorite_vendor_ids = {int(row["vendor_id"]) for row in favorite_rows}
    search_pattern = f"%{search_q.lower()}%" if search_q else None
    if search_pattern:
        rows = query_db("""
            SELECT pr.*, p.id AS product_id, p.title AS product_title, p.price AS product_price,
                   p.description AS product_description, p.image_file AS product_image, p.video_file AS product_video,
                   p.stock_quantity, p.status AS product_status, p.location AS product_location,
                   u.id AS vendor_user_id, u.username AS vendor_username, u.company_name, u.business_location,
                   u.whatsapp_number, u.company_logo, u.role AS vendor_role,
                   u.plan, u.trial_started_at, u.subscription_expires_at
            FROM promotions pr
            JOIN users u ON u.id = pr.vendor_id
            LEFT JOIN products p ON p.id = pr.product_id
            WHERE pr.active = 1
              AND replace(pr.starts_at, 'T', ' ') <= ? AND replace(pr.ends_at, 'T', ' ') >= ?
              AND (p.id IS NULL OR (p.status = 'Available' AND (p.category = 'Fast Food' OR p.stock_quantity >= 0)))
              AND u.role IN ('Vendor', 'Fast Food')
              AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
              AND (lower(p.title) LIKE ? OR lower(u.company_name) LIKE ? OR lower(u.username) LIKE ? OR lower(pr.title) LIKE ?)
            ORDER BY pr.id DESC
        """, (now_iso, now_iso, search_pattern, search_pattern, search_pattern, search_pattern)) or []
    else:
        rows = query_db("""
            SELECT pr.*, p.id AS product_id, p.title AS product_title, p.price AS product_price,
                   p.description AS product_description, p.image_file AS product_image, p.video_file AS product_video,
                   p.stock_quantity, p.status AS product_status, p.location AS product_location,
                   u.id AS vendor_user_id, u.username AS vendor_username, u.company_name, u.business_location,
                   u.whatsapp_number, u.company_logo, u.role AS vendor_role,
                   u.plan, u.trial_started_at, u.subscription_expires_at
            FROM promotions pr
            JOIN users u ON u.id = pr.vendor_id
            LEFT JOIN products p ON p.id = pr.product_id
            WHERE pr.active = 1
              AND replace(pr.starts_at, 'T', ' ') <= ? AND replace(pr.ends_at, 'T', ' ') >= ?
              AND (p.id IS NULL OR (p.status = 'Available' AND (p.category = 'Fast Food' OR p.stock_quantity >= 0)))
              AND u.role IN ('Vendor', 'Fast Food')
              AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
            ORDER BY pr.id DESC
        """, (now_iso, now_iso)) or []
    deals = []
    for row in rows:
        deal = dict(row)
        deal["is_owner"] = bool(current_user and current_user["role"] in ("Vendor", "Fast Food") and current_user["id"] == row["vendor_user_id"])
        deal["is_favorite"] = int(row["vendor_user_id"]) in favorite_vendor_ids
        deal["effective_price"] = promo_effective_price(deal, deal)
        # A promotion can exist without a linked product (LEFT JOIN), so
        # product_price is legitimately None here.
        deal["original_price"] = (
            float(row["main_price"]) if row.get("main_price") is not None
            else float(row.get("product_price") or 0)
        )
        deal["vendor_whatsapp"] = normalize_whatsapp_number(row.get("whatsapp_number"))
        deal["inquiry_text"] = quote(f"Hello {row.get('company_name') or row.get('vendor_username')}, I saw your promo ad on Biz Hub and I'd want to know much about it")
        
        # 👑 ROLE ASSIGNMENT ATTACHMENT: Tracks if the promo belongs to an Uber Eats or Amazon style layout
        deal["is_fast_food"] = bool(row.get("vendor_role") == "Fast Food")
        
        if row.get("discount") is not None:
            deal["discount_percent"] = float(row["discount"])
        elif row.get("main_price") is not None and float(row["main_price"] or 0) > 0:
            effective = promo_effective_price(deal, deal)
            deal["discount_percent"] = max(0.0, (1 - effective / float(row["main_price"])) * 100)
        elif row.get("promo_price") is not None and float(row["product_price"] or 0) > 0:
            deal["discount_percent"] = max(0.0, (1 - float(row["promo_price"]) / float(row["product_price"])) * 100)
        else:
            deal["discount_percent"] = None
        deals.append(deal)
    # Featured promotions lead the page, then Super subscribers, then favourites.
    sponsored_promo_ids = set()
    sponsored_product_ids = set()
    for sponsor_row in query_db(
        """SELECT promotion_id, product_id FROM sponsored_listings
        WHERE status = 'paid' AND replace(starts_at, 'T', ' ') <= ? AND replace(ends_at, 'T', ' ') >= ?""",
        (now_iso, now_iso),
    ) or []:
        if sponsor_row.get("promotion_id"):
            sponsored_promo_ids.add(int(sponsor_row["promotion_id"]))
        if sponsor_row.get("product_id"):
            sponsored_product_ids.add(int(sponsor_row["product_id"]))
    for deal in deals:
        deal["is_featured"] = bool(
            int(deal["id"]) in sponsored_promo_ids
            or (deal.get("product_id") and int(deal["product_id"]) in sponsored_product_ids)
        )
        deal["featured_badge"] = (
            "Your featured product" if deal["is_owner"]
            else ("Featured Dish" if deal["is_fast_food"] else "Featured Item")
        )
        deal["is_super"] = subscription_status({
            "role": deal.get("vendor_role"),
            "plan": deal.get("plan"),
            "trial_started_at": deal.get("trial_started_at"),
            "subscription_expires_at": deal.get("subscription_expires_at"),
        })["is_super"]
    deals.sort(key=lambda d: (
        0 if d["is_featured"] else 1,
        0 if d["is_owner"] else 1,
        0 if d["is_super"] else 1,
        0 if d["is_favorite"] else 1,
        -int(d["id"]),
    ))
    return render_template("todays_deals.html", deals=deals, current_user=current_user, search_query=search_q, promo_ad_url=promo_ad_url())


@app.route("/vendor/paystack/subaccount", methods=["POST"])
def vendor_paystack_subaccount():
    """Connect a vendor payout route: a bank account or a Mobile Money wallet."""
    if "username" not in session or session.get("role") not in ("Vendor", "Fast Food"):
        return {"error": "Vendor login required."}, 401
    data = request.get_json(silent=True) or request.form
    wants_json = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def fail(message, status=400):
        if wants_json:
            return {"error": message}, status
        return redirect(url_for("settings", paystack_error=message))

    method = str(data.get("payout_method") or "bank").strip().lower()
    if method not in ("bank", "momo"):
        method = "bank"
    momo_network = str(data.get("momo_network") or "").strip()
    momo_type = str(data.get("momo_type") or "personal").strip().lower()
    if momo_type not in ("personal", "merchant"):
        momo_type = "personal"
    momo_name = str(data.get("momo_name") or "").strip()[:120]

    if method == "momo":
        account_number = re.sub(r"\s+", "", str(data.get("momo_number") or ""))
        if not momo_network or not account_number:
            return fail("Choose the Mobile Money network and enter the number.")
        bank_code = _resolve_paystack_bank_code(momo_network)
        if not bank_code:
            return fail("That Mobile Money network is not available for payouts right now.")
    else:
        bank_name = str(data.get("bank_name") or data.get("bank_code") or "").strip()
        account_number = re.sub(r"\s+", "", str(data.get("account_number") or data.get("bank_account_number") or ""))
        if not bank_name or not account_number:
            return fail("Choose your bank and enter the account number.")
        bank_code = _resolve_paystack_bank_code(bank_name)
        if not bank_code:
            return fail("We could not match that bank. Pick it from the list and try again.")

    vendor = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return {"error": "Vendor account was not found."}, 404
    try:
        code = create_paystack_subaccount_for_vendor(vendor["id"], bank_code, account_number)
        if method == "momo":
            query_db(
                "UPDATE users SET momo_number = ?, momo_name = ?, momo_network = ?, momo_type = ?, payout_method = 'momo' WHERE id = ?",
                (account_number, momo_name or None, momo_network, momo_type, vendor["id"]),
            )
        else:
            query_db("UPDATE users SET payout_method = 'bank' WHERE id = ?", (vendor["id"],))
        if wants_json:
            return {"status": "ok", "subaccount_code": code, "message": "Vendor payout account connected."}
        return redirect(url_for("settings", paystack_connected="1"))
    except (ValueError, RuntimeError) as exc:
        if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return {"error": str(exc)}, 400
        return redirect(url_for("settings", paystack_error=str(exc)))
    except Exception:
        logger.exception("Vendor Paystack subaccount setup failed")
        message = "Could not connect this payout account. Check the bank details and try again."
        if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return {"error": message}, 502
        return redirect(url_for("settings", paystack_error=message))


@app.route("/vendor/payout", methods=["POST"])
def vendor_payout():
    """Let a vendor draw down what they have accrued.

    The GH₵1 withdrawal fee applies here exactly as it does to customers, so
    Tozots Wallet earns on vendor payouts too.
    """
    if not session.get("username"):
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user or user.get("role") not in ("Vendor", "Fast Food"):
        return redirect(url_for("order_history", error="Only vendors can request a payout."))

    engine = bh_payments()
    if not engine:
        return redirect(url_for("order_history", error="Payouts are unavailable right now."))

    try:
        amount_minor = int(round(float(request.form.get("amount") or 0) * 100))
    except Exception:
        return redirect(url_for("order_history", error="Enter a valid payout amount."))

    try:
        result = engine.payout_vendor(
            int(user["id"]),
            amount_minor,
            destination=request.form.get("destination") or "",
            network=request.form.get("network") or "",
        )
    except Exception as exc:
        logger.warning("Vendor payout failed for user %s: %s", user["id"], exc)
        return redirect(url_for("order_history", error=str(exc)))

    fee = result.get("fee_minor") or 0
    net = result.get("net_minor") or amount_minor
    return redirect(
        url_for(
            "order_history",
            success="Payout of GH₵%.2f requested (GH₵%.2f after the GH₵%.2f fee)."
            % (amount_minor / 100.0, net / 100.0, fee / 100.0),
        )
    )


@app.route("/vendor/sales-ledger")
def vendor_sales_ledger():
    """Earnings and item-by-item sales history for the signed-in vendor."""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return {"success": False, "error": "Vendor only"}, 403
    username = session.get("username")
    rows = _vendor_sales_rows(username)
    earnings = _vendor_earnings_summary(rows)
    by_product = {}
    for r in rows:
        key = str(r.get("product_id") or r.get("title"))
        bucket = by_product.setdefault(key, {
            "product_id": r.get("product_id"), "title": r.get("title"),
            "units": 0, "revenue": 0.0, "last_sold": r.get("created_at"),
        })
        bucket["units"] += r["quantity"]
        bucket["revenue"] += r["total"]
    products = sorted(by_product.values(), key=lambda x: -x["revenue"])
    listings = _vendor_listing_history(username)
    weekly = _vendor_weekly_breakdown(rows)
    previous_weekly = _vendor_weekly_breakdown(rows, offset_days=7)
    return {
        "success": True,
        "weekly": weekly,
        "weekly_previous": previous_weekly,
        "weekly_total": round(sum(day["revenue"] for day in weekly), 2),
        "weekly_orders": sum(day["orders"] for day in weekly),
        "weekly_units": sum(day["units"] for day in weekly),
        "weekly_previous_total": round(sum(day["revenue"] for day in previous_weekly), 2),
        "totals": {
            "revenue": earnings["total"],
            "units": earnings["units"],
            "orders": earnings["orders"],
            "quarter_revenue": earnings["quarter"],
            "average_order": earnings["average_order"],
        },
        "products": products,
        # The History Log also lists the vendor's listings, not only sales.
        "listings": listings,
        "summary": _vendor_listing_summary(listings),
        "rows": [{
            "order_id": r.get("order_id"), "title": r.get("title"),
            "quantity": r.get("quantity"), "unit_price": r.get("unit_price"),
            "total": r.get("total"), "customer": r.get("buyer"),
            "buyer_location": r.get("buyer_location"),
            "created_at": r.get("created_at"), "created_label": r.get("created_label"),
        } for r in rows],
    }


@app.route("/vendor/<username>/history-log")
def vendor_history_log(username):
    """Full History Log: listing history plus sales, opened from the profile."""
    vendor = query_db(
        "SELECT id, username, company_name, company_logo, role FROM users "
        "WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
        (username,), one=True,
    )
    if not vendor:
        return redirect(url_for("home"))
    is_owner = bool(session.get("username") == vendor["username"])
    listings = _vendor_listing_history(vendor["username"])
    summary = _vendor_listing_summary(listings)
    sales = []
    earnings = {"total": 0.0, "quarter": 0.0, "orders": 0, "units": 0, "average_order": 0.0}
    if is_owner:
        sales = _vendor_sales_rows(vendor["username"])
        earnings = _vendor_earnings_summary(sales)
    return render_template_string(
        """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>History Log · {{ vendor.company_name or vendor.username }} | BizHub</title>
        <style>
        :root{--bg:#F0F4FF;--card:#fff;--text:#0F172A;--muted:#64748B;--line:#E2E8F0;--green:#06C167;--blue:#6366F1}
        *{box-sizing:border-box}body{margin:0;font-family:Inter,system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.5}
        .wrap{max-width:1180px;margin:0 auto;padding:20px 14px 48px}
        .top{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:16px}
        h1{font-size:20px;margin:0;font-weight:900;letter-spacing:-.4px}
        .sub{font-size:12px;color:var(--muted);margin:4px 0 0}
        .btn{display:inline-flex;align-items:center;gap:6px;padding:9px 14px;border-radius:11px;border:1px solid var(--line);background:#fff;color:var(--text);font-size:12px;font-weight:700;text-decoration:none}
        .cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:16px}
        @media(min-width:760px){.cards{grid-template-columns:repeat(5,minmax(0,1fr))}}
        .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px}
        .card b{display:block;font-size:18px;font-weight:900}
        .card span{font-size:10px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted);font-weight:700}
        .card.money b{color:#047857}
        .panel{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-bottom:16px;min-width:0}
        .panel h2{font-size:14px;margin:0 0 4px;font-weight:800}
        .panel .hint{font-size:11px;color:var(--muted);margin:0 0 10px}
        .scroll{width:100%;max-width:100%;overflow-x:auto}
        table{width:100%;border-collapse:collapse;min-width:760px}
        th,td{padding:9px 10px;text-align:left;font-size:12px;border-bottom:1px solid var(--line);white-space:nowrap}
        th{font-size:10px;text-transform:uppercase;letter-spacing:.5px;color:var(--muted)}
        td.wrap-cell{white-space:normal;min-width:150px}
        .pill{display:inline-block;padding:3px 8px;border-radius:999px;font-size:10px;font-weight:800;border:1px solid var(--line)}
        .ok{color:#065F46;background:rgba(6,193,103,.12);border-color:rgba(6,193,103,.25)}
        .warn{color:#92400E;background:rgba(245,158,11,.14);border-color:rgba(245,158,11,.3)}
        .empty{padding:18px;text-align:center;color:var(--muted);font-size:12px}
        .thumb{width:34px;height:34px;border-radius:9px;object-fit:cover;border:1px solid var(--line);background:#F8FAFC;vertical-align:middle;margin-right:6px}
        .money{font-weight:800;color:#047857}
        </style></head><body><div class="wrap">
        <div class="top"><div><h1>History Log</h1>
        <p class="sub">{{ vendor.company_name or vendor.username }} · {{ summary.total }} listings · {{ earnings.orders }} orders · {{ quarter_name }}</p></div>
        <a class="btn" href="{{ url_for('vendor_profile', username=vendor.username) }}">← Back to store</a></div>

        <div class="cards">
          <div class="card money"><span>Total earnings</span><b>GH₵{{ "%.2f"|format(earnings.total) }}</b></div>
          <div class="card money"><span>This quarter</span><b>GH₵{{ "%.2f"|format(earnings.quarter) }}</b></div>
          <div class="card"><span>Orders</span><b>{{ earnings.orders }}</b></div>
          <div class="card"><span>Units sold</span><b>{{ earnings.units }}</b></div>
          <div class="card"><span>Total listings</span><b>{{ summary.total }}</b></div>
        </div>

        {% if is_owner %}
        <div class="panel"><h2>Earnings from BizHub sales</h2>
        <p class="hint">Every purchase, when it happened, what was bought, who bought it and where it is going. Average order GH₵{{ "%.2f"|format(earnings.average_order) }}.</p>
        <div class="scroll">
        {% if sales %}<table><thead><tr><th>Date &amp; time</th><th>Order</th><th>Item</th><th>Qty</th><th>Unit price</th><th>Total</th><th>Buyer</th><th>Buyer location</th></tr></thead><tbody>
        {% for row in sales %}<tr>
          <td>{{ row.created_label }}</td>
          <td>#{{ row.order_id }}</td>
          <td class="wrap-cell">{{ row.title }}</td>
          <td>{{ row.quantity }}</td>
          <td>GH₵{{ "%.2f"|format(row.unit_price) }}</td>
          <td class="money">GH₵{{ "%.2f"|format(row.total) }}</td>
          <td>{{ row.buyer }}</td>
          <td class="wrap-cell">📍 {{ row.buyer_location }}</td>
        </tr>{% endfor %}</tbody></table>
        {% else %}<div class="empty">No sales recorded yet. Every purchase will appear here with its date, time, buyer and delivery location.</div>{% endif %}
        </div></div>
        {% endif %}

        <div class="panel"><h2>Listing history</h2>
        <p class="hint">Everything you published, with the date and time it went live.</p>
        <div class="scroll">
        {% if listings %}<table><thead><tr><th>Item</th><th>Price</th><th>Category</th><th>Stock</th><th>Sold</th><th>Status</th><th>Listed</th></tr></thead><tbody>
        {% for item in listings %}<tr>
          <td class="wrap-cell">{% if item.image_url %}<img class="thumb" src="{{ item.image_url }}" alt="">{% endif %}{{ item.title }}</td>
          <td>GH₵{{ "%.2f"|format(item.price) }}</td>
          <td>{{ item.category or '—' }}</td>
          <td>{{ item.stock_quantity }}</td>
          <td>{{ item.sold_quantity }}</td>
          <td><span class="pill {% if item.is_out_of_stock %}warn{% else %}ok{% endif %}">{{ 'Out of stock' if item.is_out_of_stock else ('Active' if item.is_active else (item.status or 'Available')) }}</span></td>
          <td>{{ item.created_at|bh_datetime }}</td>
        </tr>{% endfor %}</tbody></table>
        {% else %}<div class="empty">No listings published yet.</div>{% endif %}
        </div></div>
        </div></body></html>""",
        vendor=vendor, listings=listings, summary=summary,
        sales=sales, earnings=earnings, is_owner=is_owner,
        quarter_name=_quarter_key().replace("-", " "),
    )


# routes_orders.py owns the canonical `vendor_orders_latest` endpoint for this
# same URL. Registering the name twice made Flask abort at import time with
# "View function mapping is overwriting an existing endpoint function", so this
# copy keeps its own endpoint name. The URL is unchanged either way.
@app.route("/vendor/orders/latest", endpoint="vendor_orders_latest_vendor")
def vendor_orders_latest():
    """Lightweight poll used by the vendor orders page for new-order alerts."""
    if "username" not in session:
        return jsonify({"ok": False}), 401
    if session.get("role") not in ("Vendor", "Fast Food"):
        return jsonify({"ok": False}), 403
    after = request.args.get("after", type=int) or 0
    row = query_db(
        "SELECT MAX(o.id) AS latest, COUNT(DISTINCT o.id) AS new_count "
        "FROM orders o JOIN order_items oi ON oi.order_id = o.id "
        "WHERE oi.seller = ? AND o.id > ?",
        (session["username"], after), one=True,
    ) or {}
    return jsonify({
        "ok": True,
        "latest_order_id": int(row.get("latest") or 0),
        "new_count": int(row.get("new_count") or 0),
    })


@app.route("/vendor/order-coverage", methods=["POST"])
def save_vendor_order_coverage():
    """Save where a vendor accepts orders from."""
    if "username" not in session:
        return jsonify({"ok": False, "error": "Please log in."}), 401
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"ok": False, "error": "Account not found."}), 404
    if user.get("role") not in {"Vendor", "Fast Food", "Delivery Service"}:
        return jsonify({"ok": False, "error": "Only vendors can set order coverage."}), 403

    payload = request.get_json(silent=True) or request.form
    mode = (payload.get("mode") or COVERAGE_ALL_GHANA).strip().lower()
    if mode not in COVERAGE_LABELS:
        return jsonify({"ok": False, "error": "Unknown coverage option."}), 400

    regions = payload.get("regions") or []
    towns = payload.get("towns") or []
    if isinstance(regions, str):
        regions = [r for r in regions.split(",") if r.strip()]
    if isinstance(towns, str):
        towns = [t for t in towns.split(",") if t.strip()]

    regions = [r.strip() for r in regions if r.strip() in GHANA_REGIONS]
    towns = [t.strip() for t in towns if t.strip()]

    if mode == COVERAGE_SELECTED and not towns:
        return jsonify({"ok": False, "error": "Tick at least one town you deliver to."}), 400

    query_db(
        "UPDATE users SET order_coverage=?, order_regions=?, order_towns=? WHERE id=?",
        (
            mode,
            json.dumps(regions) if mode == COVERAGE_SELECTED else None,
            json.dumps(towns) if mode == COVERAGE_SELECTED else None,
            user["id"],
        ),
    )
    return jsonify({
        "ok": True,
        "message": "Order coverage saved",
        "coverage": {"mode": mode, "regions": regions, "towns": towns},
    })


@app.route("/vendor/orders")
def vendor_orders():
    """Legacy URL — the vendor order inbox now lives on the orders page."""
    return redirect(url_for("order_history"))


def _vendor_buyer_orders(vendor_username, customer_username, only_awaiting=True):
    """Every live order one buyer placed with one seller.

    The seller approves a buyer, not a line item, so this is the unit the
    approve and decline buttons act on.
    """
    sql = (
        "SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
        "WHERE oi.seller = ? AND o.customer_username = ? AND o.status != 'Cancelled'"
    )
    params = [vendor_username, customer_username]
    if only_awaiting:
        sql += " AND COALESCE(o.approval_status, 'Awaiting vendor approval') = 'Awaiting vendor approval'"
    return query_db(sql + " ORDER BY o.id ASC", params) or []


def _approve_orders_for_buyer(vendor, customer_username):
    """Approve every awaiting order this buyer placed with this seller."""
    orders = _vendor_buyer_orders(vendor["username"], customer_username)
    if not orders:
        return []
    now = datetime.now(timezone.utc).isoformat()
    approved_ids = []
    for order in orders:
        query_db(
            "UPDATE orders SET approval_status='Approved', approved_at=? WHERE id=?",
            (now, order["id"]),
        )
        approved_ids.append(order["id"])
    customer = query_db(
        "SELECT * FROM users WHERE username=?", (customer_username,), one=True
    )
    if customer:
        refs = ", ".join(f"#{oid}" for oid in approved_ids)
        create_notification(
            customer["id"],
            "order",
            "Order approved",
            f"{vendor.get('company_name') or vendor['username']} approved {refs}. "
            "You can now proceed to payment.",
            url_for("order_history"),
        )
    return approved_ids


@app.route("/vendor/orders/<int:order_id>/approve", methods=["POST"])
def approve_vendor_order(order_id):
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))

    order = query_db(
        "SELECT * FROM orders WHERE id=? AND vendor_username=?",
        (order_id, user["username"]),
        one=True,
    )
    if not order:
        abort(404)

    # Approving one order approves the buyer's whole set with this seller, so
    # a buyer is never left half-approved.
    approved_ids = _approve_orders_for_buyer(user, order["customer_username"])
    if not approved_ids:
        flash("That order is already approved.", "success")
    else:
        flash(
            f"Approved {len(approved_ids)} order{'s' if len(approved_ids) != 1 else ''} "
            "for this buyer. They can now pay.",
            "success",
        )
    return redirect(url_for("order_history"))


# routes_orders.py owns the canonical `approve_vendor_buyer` endpoint. This
# route keeps its own endpoint name so both URLs stay live without a duplicate.
@app.route(
    "/vendor/buyers/<username>/approve",
    methods=["POST"],
    endpoint="vendor_buyer_approve",
)
def approve_vendor_buyer(username):
    """Approve every awaiting order from one buyer in a single tap."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    approved_ids = _approve_orders_for_buyer(user, username)
    if not approved_ids:
        flash("Nothing to approve for that buyer.", "success")
    else:
        flash(
            f"Approved {len(approved_ids)} order{'s' if len(approved_ids) != 1 else ''} "
            f"for @{username}. They can now pay.",
            "success",
        )
    return redirect(url_for("order_history"))


@app.route("/vendor/orders/<int:order_id>/decline", methods=["POST"])
def decline_vendor_order(order_id):
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))

    order = query_db(
        "SELECT * FROM orders WHERE id=? AND vendor_username=?",
        (order_id, user["username"]),
        one=True,
    )
    if not order:
        abort(404)

    reason = (request.form.get("reason") or "").strip()
    orders = _vendor_buyer_orders(user["username"], order["customer_username"])
    for row in orders:
        query_db(
            "UPDATE orders SET approval_status='Declined', approval_note=? WHERE id=?",
            (reason, row["id"]),
        )

    customer = query_db(
        "SELECT * FROM users WHERE username=?", (order["customer_username"],), one=True
    )
    if customer:
        detail = f" Reason: {reason}" if reason else ""
        refs = ", ".join(f"#{row['id']}" for row in orders) or f"#{order_id}"
        create_notification(
            customer["id"],
            "order",
            "Order declined",
            f"{user.get('company_name') or user['username']} declined {refs}.{detail}",
            url_for("cart_page"),
        )

    flash("Order declined. The buyer has been notified.", "success")
    return redirect(url_for("order_history"))


# routes_orders.py owns the canonical `decline_vendor_buyer` endpoint. This
# route keeps its own endpoint name so both URLs stay live without a duplicate.
@app.route(
    "/vendor/buyers/<username>/decline",
    methods=["POST"],
    endpoint="vendor_buyer_decline",
)
def decline_vendor_buyer(username):
    """Decline every awaiting order from one buyer in a single tap."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    reason = (request.form.get("reason") or "").strip()
    orders = _vendor_buyer_orders(user["username"], username)
    for row in orders:
        query_db(
            "UPDATE orders SET approval_status='Declined', approval_note=? WHERE id=?",
            (reason, row["id"]),
        )
    customer = query_db("SELECT * FROM users WHERE username=?", (username,), one=True)
    if customer and orders:
        detail = f" Reason: {reason}" if reason else ""
        refs = ", ".join(f"#{row['id']}" for row in orders)
        create_notification(
            customer["id"],
            "order",
            "Order declined",
            f"{user.get('company_name') or user['username']} declined {refs}.{detail}",
            url_for("cart_page"),
        )
    flash("Orders declined. The buyer has been notified.", "success")
    return redirect(url_for("order_history"))


@app.route("/vendor/bio/save", methods=["POST"])
def save_vendor_bio():
    """Create or update the owner's bio. Premium and Super plans only."""
    if "username" not in session or session.get("role") not in ["Vendor", "Fast Food"]:
        return jsonify({"ok": False, "error": "Sign in as a vendor or kitchen to add a bio."}), 401
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return jsonify({"ok": False, "error": "Account not found."}), 404
    status = subscription_status(vendor)
    if not (status.get("is_premium") or status.get("is_super")):
        return jsonify({
            "ok": False,
            "error": "Vendor bios are available on the Premium and Super plans. Upgrade to add yours.",
        }), 403

    position = (request.form.get("bio_position") or "").strip()[:80]
    about = (request.form.get("bio_about") or "").strip()[:500]
    hobby = (request.form.get("bio_hobby") or "").strip()[:200]
    socials = {}
    for platform, _label in BIO_SOCIAL_PLATFORMS:
        value = (request.form.get(f"social_{platform}") or "").strip()[:300]
        if value:
            socials[platform] = value

    photo = _save_bio_photo(request.files.get("bio_photo"))
    remove_photo = (request.form.get("bio_remove_photo") or "").strip() == "1"
    stamp = datetime.now(timezone.utc).isoformat()

    conn = open_db()
    cursor = conn.cursor()
    if photo:
        cursor.execute(
            "UPDATE users SET bio_photo=?, bio_position=?, bio_about=?, bio_socials=?, bio_hobby=?, bio_updated_at=? WHERE id=?",
            (photo, position, about, json.dumps(socials), hobby, stamp, vendor["id"]),
        )
    elif remove_photo:
        cursor.execute(
            "UPDATE users SET bio_photo=NULL, bio_position=?, bio_about=?, bio_socials=?, bio_hobby=?, bio_updated_at=? WHERE id=?",
            (position, about, json.dumps(socials), hobby, stamp, vendor["id"]),
        )
    else:
        cursor.execute(
            "UPDATE users SET bio_position=?, bio_about=?, bio_socials=?, bio_hobby=?, bio_updated_at=? WHERE id=?",
            (position, about, json.dumps(socials), hobby, stamp, vendor["id"]),
        )
    conn.commit()
    conn.close()

    refreshed = query_db("SELECT * FROM users WHERE id = ?", (vendor["id"],), one=True) or vendor
    return jsonify({"ok": True, "message": "Bio saved", "bio": _vendor_bio_payload(refreshed)})


@app.route("/vendor/what-we-sell", methods=["POST"])
def save_what_we_sell():
    """Owner-only: save the short list of what the store or kitchen sells."""
    if "username" not in session:
        return jsonify({"ok": False, "error": "Sign in first."}), 401
    vendor = query_db(
        "SELECT id, username FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
        (session["username"],), one=True,
    )
    if not vendor:
        return jsonify({"ok": False, "error": "Vendor account not found."}), 404
    raw = (request.form.get("what_we_sell") or "").strip()[:600]
    items = [item.strip() for item in re.split(r"[,\n]+", raw) if item.strip()][:20]
    query_db("UPDATE users SET what_we_sell = ? WHERE id = ?", (", ".join(items) or None, vendor["id"]))
    return jsonify({"ok": True, "items": items})


@app.route("/vendor/<username>/motto", methods=["POST"])
def save_vendor_motto(username):
    """Save the owner's optional store/kitchen motto."""
    if "username" not in session:
        return jsonify({"ok": False, "error": "Sign in to add a motto."}), 401
    if session.get("username") != username:
        return jsonify({"ok": False, "error": "You can only edit your own motto."}), 403
    vendor = query_db("SELECT id, role FROM users WHERE username = ?", (username,), one=True)
    if not vendor or vendor.get("role") not in ("Vendor", "Fast Food"):
        return jsonify({"ok": False, "error": "Vendor account not found."}), 404
    motto = (request.form.get("store_motto") or "").strip()[:120]
    conn = open_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET store_motto=? WHERE id=?", (motto or None, vendor["id"]))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "motto": motto, "message": "Motto saved"})


@app.route("/vendor/<username>/bio")
def vendor_bio_data(username):
    """Public read of a vendor bio, used by the View Bio modal."""
    vendor = query_db(
        "SELECT * FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
        (username,),
        one=True,
    )
    if not vendor:
        return jsonify({"ok": False, "error": "Vendor not found."}), 404
    return jsonify({"ok": True, "bio": _vendor_bio_payload(vendor)})


@app.route("/vendor/<username>")
def vendor_profile(username):
    """Renders customized store pages grouped by restaurant menus or catalog grids."""
    vendor = query_db("SELECT * FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')", (username,), one=True)
    if not vendor:
        return redirect(url_for("home"))
    vendor_schedule = _business_hours_status(vendor.get("business_hours"))
    vendor["business_hours_data"] = vendor_schedule["hours"]
        
    welcome_message = bool(session.pop("welcome_message", False)) if session.get("username") == vendor.get("username") else False
    favorite_added_message = session.pop("favorite_added_message", None)
    vendor_status = subscription_status(vendor)
    vendor["is_verified"] = vendor_status["is_premium"]
    vendor["is_premium"] = vendor_status["is_premium"]
    vendor_bio = _vendor_bio_payload(vendor)
    what_we_sell_items = [item.strip() for item in re.split(r"[,\n]+", vendor.get("what_we_sell") or "") if item.strip()][:20]
    can_use_bio = bool(vendor_status.get("is_premium") or vendor_status.get("is_super"))
    store_link = url_for("vendor_profile", username=vendor["username"], _external=True)
    is_verified_brand = bool(vendor.get("is_verified_brand"))
    is_owner = bool(session.get("username") and session.get("username") == vendor["username"])
    now_iso = promotion_now_iso()
    # Buyers only ever see what the review desk left on the shelf. The owner
    # still sees every listing, badged with its review state, so a hidden or
    # flagged item is never a mystery on their own store page.
    if is_owner:
        visibility_sql = ""
    else:
        visibility_sql = " AND COALESCE(status, 'Available') NOT IN ('Hidden', 'Removed')"
    if vendor.get("role") == "Fast Food":
        products = query_db("SELECT * FROM products WHERE seller = ?" + visibility_sql + " ORDER BY CASE menu_type WHEN 'Main Dishes' THEN 1 WHEN 'Sides' THEN 2 WHEN 'Drinks' THEN 3 WHEN 'Desserts' THEN 4 ELSE 5 END, id DESC", (username,)) or []
    else:
        products = query_db("SELECT * FROM products WHERE seller = ?" + visibility_sql + " ORDER BY id DESC", (username,)) or []
    if is_owner and products:
        try:
            review_rows = query_db(
                "SELECT product_id, state, reason FROM listing_reviews WHERE vendor_id = ?",
                (vendor["id"],),
            ) or []
            review_map = {int(row["product_id"]): row for row in review_rows if row.get("product_id")}
            for product in products:
                review = review_map.get(int(product["id"]))
                state = (review or {}).get("state") or ""
                product["review_state"] = state
                product["review_state_label"] = _core.LISTING_REVIEW_STATES.get(state, "")
                product["review_reason"] = (review or {}).get("reason") or ""
        except Exception:
            logger.warning("Could not read the review states for %s", username, exc_info=True)
        
    product_promo_map = active_promos_for_products([product["id"] for product in products], now_iso)
    for product in products:
        product_promo = product_promo_map.get(int(product["id"]))
        product["active_promo"] = product_promo
        if product_promo:
            product["promo_original_price"] = float(product_promo.get("main_price") if product_promo.get("main_price") is not None else product["price"])
            product["promo_effective_price"] = promo_effective_price(product, product_promo)
    sponsored_product_ids = set()
    for sponsor_row in query_db(
        """SELECT product_id FROM sponsored_listings
        WHERE vendor_id = ? AND status = 'paid'
          AND replace(starts_at, 'T', ' ') <= ? AND replace(ends_at, 'T', ' ') >= ?""",
        (vendor["id"], now_iso, now_iso),
    ) or []:
        if sponsor_row.get("product_id"):
            sponsored_product_ids.add(int(sponsor_row["product_id"]))
    for product in products:
        product["is_featured"] = int(product["id"]) in sponsored_product_ids
    # Coupon badges: every live coupon the viewer may use is stamped on the
    # listings it covers, so the storefront, the fast-food tabs and the cart
    # all agree on which items are discounted.
    viewer_username = session.get("username")
    coupon_badges = vendor_coupon_badges(vendor["id"], viewer_username)
    for product in products:
        badge = coupon_badge_for_product(coupon_badges, product["id"])
        product["coupon"] = badge
        product["coupon_pct"] = float(badge.get("discount") or 0) if badge else 0
    # Coupon items lead their section, then featured items, then newest.
    # Fast-food sections keep their menu order so Mains/Sides/Drinks/Desserts
    # each open with their own discounted dishes.
    menu_rank = {"Main Dishes": 1, "Sides": 2, "Drinks": 3, "Desserts": 4}
    is_fast_food = vendor.get("role") == "Fast Food"
    products.sort(key=lambda p: (
        menu_rank.get(p.get("menu_type"), 5) if is_fast_food else 0,
        0 if p.get("coupon") else 1,
        0 if p.get("is_featured") else 1,
        -int(p.get("id") or 0),
    ))
    vendor_coupons = vendor_live_coupons(vendor["id"], viewer_username)
    reviews = query_db("SELECT r.*, u.username AS reviewer_username FROM reviews r JOIN users u ON u.id = r.reviewer_id WHERE r.vendor_id = ? ORDER BY r.id DESC", (vendor["id"],)) or []
    review_summary = query_db("SELECT AVG(rating) AS average_rating, COUNT(*) AS review_count FROM reviews WHERE vendor_id = ?", (vendor["id"],), one=True) or {"average_rating": None, "review_count": 0}
    categories = get_vendor_categories(vendor["id"])
    active_promos = query_db("SELECT * FROM promotions WHERE vendor_id = ? AND active = 1 AND replace(starts_at, 'T', ' ') <= ? AND replace(ends_at, 'T', ' ') >= ? ORDER BY id DESC", (vendor["id"], now_iso, now_iso)) or []
    if not is_owner:
        # A promotion for a hidden or removed listing must not advertise it.
        visible_ids = {int(product["id"]) for product in products}
        active_promos = [
            promo for promo in active_promos
            if not promo.get("product_id") or int(promo["product_id"]) in visible_ids
        ]
    
    promo_product_ids = [int(p["product_id"]) for p in active_promos if p.get("product_id")]
    promo_products = {}
    if promo_product_ids:
        placeholders = ",".join("?" for _ in promo_product_ids)
        promo_products = {
            int(row["id"]): row
            for row in query_db(f"SELECT * FROM products WHERE id IN ({placeholders})", tuple(promo_product_ids)) or []
        }
    for promo_item in active_promos:
        linked_product = promo_products.get(int(promo_item["product_id"])) if promo_item.get("product_id") else None
        promo_item["product"] = linked_product
        promo_item["promo_product_title"] = linked_product.get("title") if linked_product else None
        promo_item["promo_product_image"] = linked_product.get("image_file") if linked_product else None
        promo_item["promo_product_video"] = linked_product.get("video_file") if linked_product else None
        promo_item["promo_original_price"] = float(promo_item.get("main_price") if promo_item.get("main_price") is not None else (linked_product.get("price") if linked_product else 0))
        promo_item["promo_effective_price"] = promo_effective_price(linked_product or {"price": promo_item["promo_original_price"]}, promo_item)
        
    promo = active_promos[0] if active_promos else None
    favorite = False
    favorite_count = 0
    try:
        favorite_count = int((query_db("SELECT COUNT(*) AS c FROM favorites WHERE vendor_id = ?", (vendor["id"],), one=True) or {}).get("c") or 0)
    except Exception:
        favorite_count = 0
    if session.get("username"):
        current_user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
        if current_user and current_user["id"] != vendor["id"]:
            favorite = bool(query_db("SELECT id FROM favorites WHERE customer_id = ? AND vendor_id = ?", (current_user["id"], vendor["id"]), one=True))
            
    vendor_whatsapp = normalize_whatsapp_number(vendor.get("whatsapp_number"))
    vendor_whatsapp_text = quote(f"Hey {vendor.get('company_name') or vendor.get('username')}, I visited your store on BizHub and I'd love to know more about your brand.")
    
    for product in products:
        product["meal_whatsapp_number"] = vendor_whatsapp
        product["meal_whatsapp_text"] = quote(f"Hello {vendor.get('company_name') or vendor.get('username')}, I want to buy {product.get('title')} on BizHub, lets arrange for payment and delivery.")
    
    # 👑 FIX: Always pass user for template (prevents 'user' is undefined for guests)
    current_template_user = None
    try:
        if session.get('username'):
            current_template_user = query_db("SELECT * FROM users WHERE username = ?", (session['username'],), one=True)
    except Exception:
        current_template_user = None
    cart_count = _cart_units(session.get("cart") or {})
    # History Log: the listing side of the log is restored next to the sales.
    listing_history = _vendor_listing_history(vendor["username"])
    listing_summary = _vendor_listing_summary(listing_history)
    return render_template("vendor_profile.html",
        mapbox_access_token=MAPBOX_ACCESS_TOKEN, user=current_template_user, vendor=vendor, products=products, categories=categories, product_categories=PRODUCT_CATEGORIES, promo=promo, active_promos=active_promos, favorite=favorite, favorite_count=favorite_count, product_count=len(products), subscription=vendor_status, vendor_whatsapp=vendor_whatsapp, vendor_whatsapp_text=vendor_whatsapp_text, reviews=reviews, review_summary=review_summary, is_owner=is_owner, is_verified_brand=is_verified_brand, welcome_message=welcome_message, favorite_added_message=favorite_added_message, vendor_schedule=vendor_schedule, cart_count=cart_count, sponsor_price=SPONSOR_PRICE_GHS, sponsor_days=SPONSOR_DURATION_DAYS, sponsor_status=(request.args.get("sponsor") or ""), vendor_bio=vendor_bio, can_use_bio=can_use_bio, store_link=store_link, bio_platforms=BIO_SOCIAL_PLATFORMS, what_we_sell_items=what_we_sell_items, listing_history=listing_history, listing_summary=listing_summary, history_log_url=url_for("vendor_history_log", username=vendor["username"]), vendor_coupons=vendor_coupons)


@app.route("/top-brands")
@app.route("/top")  # Backward-compatible URL for older BizHub navigation links.
def top_brands():
    current_user = None
    if "username" in session:
        current_user = query_db("SELECT id, username, role FROM users WHERE username = ?", (session["username"],), one=True)

    now_dt = datetime.now(timezone.utc)
    quarter_start_month = ((now_dt.month - 1) // 3) * 3 + 1
    quarter_start = datetime(now_dt.year, quarter_start_month, 1, tzinfo=timezone.utc).isoformat()
    quarter_name = f"Q{((now_dt.month - 1) // 3) + 1} {now_dt.year}"
    filter_role = (request.args.get("filter") or "all").strip().lower()
    role_clause = ""
    role_params = []
    if filter_role == "vendor":
        role_clause = " AND u.role = ?"
        role_params.append("Vendor")
    elif filter_role in ("fast_food", "fast-food", "kitchen", "kitchens"):
        filter_role = "fast_food"
        role_clause = " AND u.role = ?"
        role_params.append("Fast Food")
    else:
        filter_role = "all"

    base_where = "u.role IN ('Vendor','Fast Food') AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')"
    try:
        top_brands = query_db(f"""
            SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role,
                   ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status = 'Available') AS product_count,
                   (SELECT COUNT(*) FROM products p2 WHERE p2.seller = u.username) AS total_listings
            FROM users u JOIN reviews r ON r.vendor_id = u.id
            WHERE {base_where} AND r.created_at >= ? {role_clause}
            GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC, u.id ASC LIMIT 20
        """, [quarter_start] + role_params) or []
        # Keep the quarterly board useful for new installations with limited recent ratings.
        if len(top_brands) < 5:
            top_brands = query_db(f"""
                SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role,
                       ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                       (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status = 'Available') AS product_count,
                       (SELECT COUNT(*) FROM products p2 WHERE p2.seller = u.username) AS total_listings
                FROM users u JOIN reviews r ON r.vendor_id = u.id
                WHERE {base_where} {role_clause}
                GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC, u.id ASC LIMIT 20
            """, role_params) or []
        # Final fallback: show the most active vendors so the board is never blank.
        if not top_brands:
            top_brands = query_db(f"""
                SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role,
                       0.0 AS avg_rating, 0 AS rating_count,
                       (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status = 'Available') AS product_count,
                       (SELECT COUNT(*) FROM products p2 WHERE p2.seller = u.username) AS total_listings
                FROM users u
                WHERE {base_where} {role_clause}
                ORDER BY product_count DESC, u.id ASC LIMIT 20
            """, role_params) or []
        for brand in top_brands:
            brand["business_label"] = brand.get("company_name") or brand.get("username") or "BizHub Brand"
            brand["product_count"] = brand.get("product_count") or 0
            brand["total_listings"] = brand.get("total_listings") or 0
    except Exception:
        app.logger.exception("Unable to load the Top Brands leaderboard")
        top_brands = []

    total_vendors = query_db("SELECT COUNT(*) AS total FROM users WHERE role='Vendor' AND COALESCE(account_status,'Active') NOT IN ('Suspended','Terminated')", one=True) or {}
    total_kitchens = query_db("SELECT COUNT(*) AS total FROM users WHERE role='Fast Food' AND COALESCE(account_status,'Active') NOT IN ('Suspended','Terminated')", one=True) or {}
    # Congratulate this quarter's Top 20 once each. Throttled and idempotent, so
    # a page view can never send a duplicate push, email or in-app message.
    try:
        award_quarterly_brand_champions()
    except Exception:
        app.logger.exception("Quarterly Top 20 congratulations failed")
    celebrate = (request.args.get("celebrate") or "").strip().lower()
    my_award = None
    if current_user:
        my_award = query_db(
            "SELECT * FROM brand_awards WHERE vendor_id = ? AND quarter_key = ?",
            (current_user["id"], _quarter_key()), one=True,
        )
    return render_template(
        "top_brands.html", top_brands=top_brands, top_20_brands=top_brands,
        current_user=current_user, quarter_name=quarter_name,
        total_vendors=total_vendors.get("total", 0),
        total_kitchens=total_kitchens.get("total", 0), filter_role=filter_role,
        celebrate=celebrate, my_award=my_award,
    )


@app.route("/promotions", methods=["GET", "POST"])
def promotions():
    """FIXED: Clean promotions - no N+1 queries, no 500 on None values."""
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if session.get("role") not in ["Vendor", "Fast Food"]:
        if is_ajax:
            return {"success": False, "error": "Sign in as a vendor or kitchen to manage promotions."}, 401
        return redirect(url_for("login"))
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        if is_ajax:
            return {"success": False, "error": "Your vendor account could not be found."}, 401
        return redirect(url_for("login"))
    subscription = subscription_status(vendor)
    can_manage_promotions = bool(subscription.get("is_premium") or subscription.get("is_super"))
    if not can_manage_promotions and request.method == "POST":
        if is_ajax:
            return {"success": False, "error": "Promotions are available to Premium and Super subscribers. Upgrade your plan to launch a campaign."}, 403
        return redirect(url_for("subscription", feature="promotions"))
    if not can_manage_promotions:
        existing_campaign = query_db(
            "SELECT id FROM promotions WHERE vendor_id=? LIMIT 1", (vendor["id"],), one=True,
        )
        if not existing_campaign:
            return redirect(url_for("subscription", feature="promotions"))
    promo_error = None
    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip() or None
        discount_raw = (request.form.get("discount") or "").strip()
        main_price_raw = (request.form.get("main_price") or "").strip()
        # Issue 1 (server side): fall back to the Original Value field when the
        # retail base price is missing, and vice versa, so the two never drift.
        original_value_raw = (request.form.get("original_value") or "").strip()
        if not main_price_raw and original_value_raw:
            main_price_raw = original_value_raw
        if not original_value_raw and main_price_raw:
            original_value_raw = main_price_raw
        product_mode = (request.form.get("product_mode") or "existing").strip().lower()
        product_id_raw = (request.form.get("product_id") or "").strip()
        promo_stock_raw = (request.form.get("promo_stock_quantity") or "").strip()
        starts_at = (request.form.get("starts_at") or "").strip()
        ends_at = (request.form.get("ends_at") or "").strip()
        # Issue 2: a launch with no explicit window runs from now to end of day,
        # so "Launch promotion" always lands in today's deals instead of
        # bouncing back with "Title, start date, and end date required."
        if not starts_at:
            starts_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        if not ends_at:
            ends_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT23:59")
        if starts_at and len(starts_at) == 16: starts_at += ":00"
        if ends_at and len(ends_at) == 16: ends_at += ":00"
        starts_iso = starts_at.replace("T", " ") if starts_at else ""
        ends_iso = ends_at.replace("T", " ") if ends_at else ""
        promo_video = request.files.get("promo_video")
        try: discount = float(discount_raw) if discount_raw else None
        except: discount = None
        try: main_price = float(main_price_raw) if main_price_raw else None
        except: main_price = None
        try: product_id = int(product_id_raw) if product_id_raw else None
        except: product_id = None
        promo_price = None
        linked_product = None
        is_kitchen = bool(vendor.get("role") == "Fast Food")
        # Handle new product creation for promo
        if product_mode == "new":
            new_title = (request.form.get("new_product_title") or "").strip()
            new_description = (request.form.get("new_product_description") or "").strip()
            new_price_raw = (request.form.get("new_product_price") or "").strip()
            new_location = (request.form.get("new_product_location") or "").strip() or vendor.get("business_location") or "Accra"
            new_category = (request.form.get("new_product_category") or "Other").strip() or "Other"
            try: new_price = float(new_price_raw)
            except: new_price = None
            if is_kitchen:
                new_stock = 1
                new_category = "Fast Food"
            else:
                try: new_stock = int(promo_stock_raw)
                except: new_stock = None
            new_image = request.files.get("new_product_image")
            new_video = request.files.get("new_product_video")
            if not new_title or new_price is None or new_price < 0:
                promo_error = "Enter the new product's title and price."
            elif not is_kitchen and (new_stock is None or new_stock < 1):
                promo_error = "Enter quantity greater than zero for this deal."
            elif not (new_image and new_image.filename) and not (new_video and new_video.filename):
                promo_error = "Add an image or video for the product."
            else:
                product_image_filename = ""
                product_video_filename = None
                if new_image and new_image.filename:
                    ext = os.path.splitext(secure_filename(new_image.filename))[1].lower()
                    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                        promo_error = "Images must be PNG, JPG, JPEG, WEBP, or GIF."
                    else:
                        product_image_filename = f"product-{uuid.uuid4().hex}{ext}"
                if not promo_error and new_video and new_video.filename:
                    ext = os.path.splitext(new_video.filename)[1].lower()
                    if ext not in VIDEO_EXTENSIONS:
                        promo_error = "Videos must be MP4, WebM, or MOV."
                    else:
                        video_error = _validate_promo_video(
                            new_video,
                            "",
                            request.form.get("new_product_video_duration"),
                            request.form.get("new_product_video_trim_start"),
                            request.form.get("new_product_video_trim_end"),
                        )
                        if video_error:
                            promo_error = video_error
                        else:
                            cloudinary_video_url = _cloudinary_upload_file(
                                new_video, f"bizhub/promos/{vendor['id']}", "video"
                            )
                            if cloudinary_video_url:
                                actual_duration = None
                                try:
                                    actual_duration = _cloudinary_video_duration(cloudinary_video_url)
                                except Exception:
                                    logger.warning("Could not verify uploaded promo item video duration.")
                                effective = _trimmed_duration(
                                    actual_duration,
                                    request.form.get("new_product_video_trim_start"),
                                    request.form.get("new_product_video_trim_end"),
                                )
                                if effective is not None and effective > PROMO_VIDEO_MAX_SECONDS + 0.5:
                                    _delete_cloudinary_video_url(cloudinary_video_url)
                                    promo_error = (
                                        "Promo item videos must be 20 seconds or shorter "
                                        f"(this clip is {effective:.1f}s). Trim it and try again."
                                    )
                                else:
                                    product_video_filename = _apply_cloudinary_video_trim(
                                        cloudinary_video_url,
                                        request.form.get("new_product_video_trim_start"),
                                        request.form.get("new_product_video_trim_end"),
                                    )
                            else:
                                product_video_filename = f"video-{uuid.uuid4().hex}{ext}"
                                os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                                new_video.save(os.path.join(app.config["UPLOAD_FOLDER"], product_video_filename))
                ai_result = {"tags": []}
                if not promo_error:
                    try:
                        ai_result = _moderate_product_submission(
                            new_title, new_description, new_category,
                            new_image if new_image and new_image.filename else None,
                        )
                        if not ai_result.get("approved", True):
                            promo_error = ai_result.get("reason") or "This listing needs changes before it can be published."
                            if product_video_filename and _is_cloudinary_video_url(product_video_filename):
                                _delete_cloudinary_video_url(product_video_filename)
                        else:
                            new_description = new_description or ai_result.get("description") or ""
                            if not is_kitchen and ai_result.get("category") in VENDOR_CATEGORIES:
                                new_category = ai_result["category"]
                    except (ValueError, RuntimeError) as exc:
                        # The AI review is advisory: a paid campaign must never be blocked by it.
                        logger.warning("Promotion listing review skipped: %s", exc)
                        ai_result = {"tags": []}
                if not promo_error:
                    if new_image and new_image.filename:
                        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                        new_image.save(os.path.join(app.config["UPLOAD_FOLDER"], product_image_filename))
                    query_db("""INSERT INTO products (
                    title, price, description, image_file, video_file, stock_quantity, 
                    initial_stock_quantity, sold_quantity, status, seller, seller_email, 
                    seller_whatsapp, location, business_label, category, ai_tags
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Available', ?, ?, ?, ?, ?, ?, ?)""",
                              (new_title, new_price, new_description, product_image_filename, product_video_filename, new_stock, new_stock, vendor["username"], vendor.get("email"), vendor.get("whatsapp_number"), new_location, vendor.get("company_name") or vendor.get("username"), new_category, json.dumps(ai_result["tags"])))
                    linked_product = query_db("SELECT * FROM products WHERE seller = ? ORDER BY id DESC LIMIT 1", (vendor["username"],), one=True)
                    product_id = linked_product["id"] if linked_product else None
        else:
            if not product_id:
                promo_error = "Choose one of your published items to promote."
            else:
                linked_product = query_db("SELECT * FROM products WHERE id = ? AND seller = ?", (product_id, vendor["username"]), one=True)
                if not linked_product:
                    promo_error = "Selected item invalid."
        # Normalise the schedule to UTC. A start time in the past, or within the
        # next 10 minutes, is treated as "now" so the deal appears immediately.
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.strftime("%Y-%m-%d %H:%M:%S")
        if starts_iso and starts_iso <= (now_utc + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"):
            starts_iso = now_iso
        if not promo_error and (not title or not starts_at or not ends_at):
            promo_error = "Title, start date, and end date required."
        if not promo_error:
            if ends_iso <= starts_iso:
                promo_error = "End date must be after start date."
            elif main_price is None or main_price < 0:
                promo_error = "Provide baseline main price."
            elif discount is None or not (0 <= discount <= 100):
                promo_error = "Enter valid discount 0-100."
            else:
                promo_price = max(0.0, main_price * (1 - discount / 100))
        promo_ad_video_filename = None
        if not promo_error and promo_video and promo_video.filename:
            ext = os.path.splitext(promo_video.filename)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                promo_error = "Promo ad videos must be MP4, WebM, or MOV."
            else:
                video_error = _validate_promo_video(
                    promo_video,
                    "",
                    request.form.get("promo_video_duration"),
                    request.form.get("promo_video_trim_start"),
                    request.form.get("promo_video_trim_end"),
                )
                if video_error:
                    promo_error = video_error
                else:
                    cloudinary_video_url = _cloudinary_upload_file(
                        promo_video, f"bizhub/promos/{vendor['id']}", "video"
                    )
                    if cloudinary_video_url:
                        actual_duration = None
                        try:
                            actual_duration = _cloudinary_video_duration(cloudinary_video_url)
                        except Exception:
                            logger.warning("Could not verify uploaded promo ad duration.")
                        effective = _trimmed_duration(
                            actual_duration,
                            request.form.get("promo_video_trim_start"),
                            request.form.get("promo_video_trim_end"),
                        )
                        if effective is not None and effective > PROMO_VIDEO_MAX_SECONDS + 0.5:
                            _delete_cloudinary_video_url(cloudinary_video_url)
                            promo_error = (
                                "Promo ad videos must be 20 seconds or shorter "
                                f"(this clip is {effective:.1f}s). Trim it and try again."
                            )
                        else:
                            promo_ad_video_filename = _apply_cloudinary_video_trim(
                                cloudinary_video_url,
                                request.form.get("promo_video_trim_start"),
                                request.form.get("promo_video_trim_end"),
                            )
                    else:
                        promo_ad_video_filename = f"promo-video-{uuid.uuid4().hex}{ext}"
                        os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
                        promo_video.save(os.path.join(app.config["UPLOAD_FOLDER"], promo_ad_video_filename))
        if not promo_error:
            image_filename = linked_product.get("image_file") if linked_product else None
            video_filename = linked_product.get("video_file") if linked_product else None
            if promo_ad_video_filename:
                video_filename = promo_ad_video_filename
            query_db("INSERT INTO promotions (vendor_id, product_id, title, description, discount, promo_price, main_price, image_file, video_file, starts_at, ends_at, active, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                      (vendor["id"], product_id, title, description, discount, promo_price, main_price, image_filename, video_filename, starts_iso, ends_iso, datetime.now(timezone.utc).isoformat()))
            created_promo = query_db("SELECT id FROM promotions WHERE vendor_id = ? ORDER BY id DESC LIMIT 1", (vendor["id"],), one=True)
            # Issue 2: make sure the row is committed and actually live before
            # reporting success, so the deal shows in today's deals, in Active
            # Promotions and in Promotion History.
            if created_promo:
                query_db(
                    "UPDATE promotions SET active = 1 WHERE id = ? AND vendor_id = ?",
                    (created_promo["id"], vendor["id"]),
                )
            new_promotion_id = created_promo["id"] if created_promo else None
            # Notify followers off the request thread so launching stays fast.
            try:
                import threading as _threading
                _threading.Thread(
                    target=notify_favorite_customers,
                    args=(vendor["id"], "promotion",
                          f"{vendor['company_name'] or vendor['username']} launched a flash sale!",
                          title, url_for("vendor_profile", username=vendor["username"])),
                    daemon=True,
                ).start()
            except Exception:
                logger.exception("Could not queue promotion notifications")
            if is_ajax:
                return {
                    "success": True,
                    "message": "Your promotion campaign is live.",
                    "promotion_id": new_promotion_id,
                    "product_id": product_id,
                }, 201
            return redirect(url_for("promotions", saved="1"))
    # FIXED: No N+1, single query
    promo_rows = query_db("SELECT pr.*, p.title AS product_title FROM promotions pr LEFT JOIN products p ON p.id=pr.product_id WHERE pr.vendor_id=? ORDER BY pr.id DESC",(vendor["id"],)) or []
    history_now_iso = promotion_now_iso()
    for promo_row in promo_rows:
        try:
            s = str(promo_row.get("starts_at") or "").replace("T", " ")
            e = str(promo_row.get("ends_at") or "").replace("T", " ")
            promo_row["is_live"] = bool(promo_row.get("active") and s <= history_now_iso <= e)
        except:
            promo_row["is_live"] = False
    if is_ajax and promo_error:
        return {"success": False, "error": promo_error}, 400
    products = query_db("SELECT id,title,price FROM products WHERE seller=? ORDER BY id DESC",(vendor["username"],)) or []
    is_fast_food = bool(vendor.get("role") == "Fast Food")
    sponsored_promo_ids = set()
    sponsored_product_ids = set()
    for sponsor_row in query_db(
        "SELECT promotion_id, product_id FROM sponsored_listings WHERE vendor_id = ? AND status = 'paid'",
        (vendor["id"],),
    ) or []:
        if sponsor_row.get("promotion_id"):
            sponsored_promo_ids.add(int(sponsor_row["promotion_id"]))
        if sponsor_row.get("product_id"):
            sponsored_product_ids.add(int(sponsor_row["product_id"]))
    for promo_row in promo_rows:
        promo_row["is_featured"] = bool(
            promo_row.get("id") in sponsored_promo_ids
            or (promo_row.get("product_id") and int(promo_row["product_id"]) in sponsored_product_ids)
        )
    try:
        from promo_tracking import stats_for_vendor
        _promo_stats = stats_for_vendor(query_db, (vendor or {}).get("id"))
    except Exception:
        _promo_stats = {}
    return render_template("promotions.html", promo_stats=_promo_stats, vendor=vendor, promotions=promo_rows, products=products, product_categories=PRODUCT_CATEGORIES, subscription=subscription, can_manage_promotions=can_manage_promotions, promo_error=promo_error, saved=request.args.get("saved")=="1", is_fast_food=is_fast_food, sponsor_price=SPONSOR_PRICE_GHS, sponsor_days=SPONSOR_DURATION_DAYS)


@app.route("/promotions/<int:promotion_id>/deactivate", methods=["POST"])
def deactivate_promotion(promotion_id):
    if session.get("role") not in ["Vendor", "Fast Food"]: return redirect(url_for("login"))
    vendor=query_db("SELECT id FROM users WHERE username=?",(session["username"],),one=True)
    if vendor: query_db("UPDATE promotions SET active=0 WHERE id=? AND vendor_id=?",(promotion_id,vendor["id"]))
    return redirect(url_for("promotions",deactivated="1"))


@app.route("/promotions/<int:promotion_id>/delete-history", methods=["POST"])
def delete_promotion_history(promotion_id):
    if session.get("role") not in ["Vendor", "Fast Food"]: return redirect(url_for("login"))
    vendor=query_db("SELECT id FROM users WHERE username=?",(session["username"],),one=True)
    if vendor:
        query_db("UPDATE promotions SET active=0 WHERE id=? AND vendor_id=?",(promotion_id,vendor["id"]))
        query_db("DELETE FROM promotions WHERE id=? AND vendor_id=?",(promotion_id,vendor["id"]))
    return redirect(url_for("promotions",deleted="1"))


@app.route("/sparks")
@app.route("/sparks/")
def sparks_page():
    """Public Sparks & Live Feeds hub — ended live sessions show real video replays."""
    try:
        return _sparks_page_impl()
    except Exception:
        logger.exception("Sparks hub failed - serving an empty hub instead of a 500")
        return render_template(
            "sparks.html",
            live_feeds=[], ended_feeds=[], sparks=[],
            spark_groups=[], spark_groups_json=[], spark_of_week=None,
            total_count=0, ended_json=[],
        )


@app.route("/sparks/watch/<kind>/<int:item_id>")
def sparks_watch(kind, item_id):
    """Deep links land on the single Sparks hub and open the player there."""
    if kind == "live":
        row = query_db(
            "SELECT id, status FROM live_sessions WHERE id = ?",
            (item_id,),
            one=True,
        )
        if not row:
            flash("That live feed is no longer available.", "error")
            return redirect("/sparks")
        if row["status"] == "live":
            return redirect("/live/%d" % item_id)
        return redirect("/sparks?open=live-%d" % item_id)

    row = query_db("SELECT id FROM sparks WHERE id = ?", (item_id,), one=True)
    if not row:
        flash("That spark is no longer available.", "error")
        return redirect("/sparks")
    return redirect("/sparks?open=spark-%d" % item_id)

@app.route("/api/vendor/publishing-status")
def vendor_publishing_status():
    """Tell the vendor composer whether publishing is currently allowed.

    The Sparks composer and the Go Live button call this before opening, so a
    blocked vendor reads the reason instead of filling a form that will fail.
    """
    username = session.get("username")
    if not username:
        return {"signed_in": False, "can_publish_sparks": False, "can_go_live": False}, 401
    user = query_db("SELECT id, username, role FROM users WHERE username=?", (username,), one=True)
    if not user:
        return {"signed_in": False, "can_publish_sparks": False, "can_go_live": False}, 401
    spark_block = active_publishing_block(user["id"], "spark")
    live_block = active_publishing_block(user["id"], "live")
    return {
        "signed_in": True,
        "can_publish_sparks": spark_block is None,
        "can_go_live": live_block is None,
        "spark_notice": publishing_block_message(spark_block, "spark") if spark_block else "",
        "live_notice": publishing_block_message(live_block, "live") if live_block else "",
        "spark_reason": (spark_block or {}).get("reason") or "",
        "live_reason": (live_block or {}).get("reason") or "",
        "spark_expires_at": (spark_block or {}).get("expires_at") or "",
        "live_expires_at": (live_block or {}).get("expires_at") or "",
        # Where a blocked vendor takes a complaint or asks for help. The
        # composer shows these next to the notice, so the vendor never has to
        # hunt for an address while a restriction is in force.
        "reviews_email": _core.REVIEWS_EMAIL,
        "support_email": _core.SUPPORT_EMAIL,
        "appeal_hint": (
            "Complaints about this decision: %s. General help: %s."
            % (_core.REVIEWS_EMAIL, _core.SUPPORT_EMAIL)
        ) if (spark_block or live_block) else "",
    }