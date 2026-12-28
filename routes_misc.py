"""BizHub Market - public pages, auth and account settings routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403
from core import (  # noqa: F401
    _apply_cloudinary_video_trim,
    _business_hours_from_form,
    _business_hours_summary,
    _cloudinary_upload_file,
    _delete_cloudinary_image_url,
    _delete_cloudinary_video_url,
    _delete_local_spark_url,
    _is_vendor_cloudinary_image_url,
    _is_vendor_cloudinary_video_url,
    _normalise_cart,
    _normalize_business_hours,
    _paystack_api,
    _prune_cart,
    _purge_expired_live_replays,
    _purge_expired_sparks,
    _resolve_paystack_bank_code,
    _spark_relative_time,
    _unique_coupon_code,
    _validate_product_video,
)

from routes_admin import admin_desk_asset  # noqa: F401


@app.route("/static/admin_desk.css")
@app.route("/static/admin_desk.js")
def admin_desk_static_alias():
    """Alias the Admin Desk assets under /static/.

    The desk markup asks for /static/admin_desk.css and /static/admin_desk.js
    while the files are served from /admin-desk-assets/. Flask's static handler
    answered 404 for both, which is the pair of errors in the server log.
    """
    return admin_desk_asset(request.path.rsplit("/", 1)[-1])


@app.route("/fonts/<path:filename>")
def brand_font(filename):
    """Serve self-hosted brand fonts, and answer 204 when one is not shipped.

    A stylesheet declares OptimisticAI_VF_Optimized.woff2. When the file is not
    deployed the browser logs a 404 on every page load; a 204 lets the font
    stack fall back silently instead of filling the log.
    """
    fonts_dir = os.path.join(app.static_folder, "fonts")
    target = os.path.normpath(os.path.join(fonts_dir, filename))
    if target.startswith(os.path.normpath(fonts_dir) + os.sep) and os.path.isfile(target):
        return send_from_directory(fonts_dir, filename, max_age=60 * 60 * 24 * 30)
    return ("", 204, {"Cache-Control": "public, max-age=86400"})


@app.route("/service-worker.js")
def service_worker():
    # Preserve the existing service-worker/cache behavior and append only the
    # push handlers needed for BizHub notifications.
    worker_path = os.path.join(app.static_folder, "service-worker.js")
    try:
        with open(worker_path, "r", encoding="utf-8") as worker_file:
            worker_source = worker_file.read()
    except OSError:
        worker_source = ""
    push_handlers = r'''
/* BizHub push notification layer. */
self.addEventListener("push", function(event) {
    let payload = {};
    try { payload = event.data ? event.data.json() : {}; } catch (e) {}
    const title = payload.title || "BizHub";
    const message = payload.message || "You have a new BizHub notification.";
    const target = payload.link || "/notifications";
    event.waitUntil(self.registration.showNotification(title, {
        body: message,
        icon: "/static/uploads/bizhub-app-icon.png",
        badge: "/static/uploads/bizhub-app-icon.png",
        tag: "bizhub-notification",
        data: { link: target },
        renotify: true
    }));
});
self.addEventListener("notificationclick", function(event) {
    event.notification.close();
    const target = event.notification && event.notification.data && event.notification.data.link
        ? event.notification.data.link
        : "/notifications";
    event.waitUntil(clients.matchAll({ type: "window", includeUncontrolled: true }).then(function(clientList) {
        for (const client of clientList) {
            if ("focus" in client) {
                if ("navigate" in client) client.navigate(target);
                return client.focus();
            }
        }
        return clients.openWindow(target);
    }));
});
'''
    if "/* BizHub push notification layer. */" not in worker_source:
        worker_source += push_handlers
    response = Response(worker_source, mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.route("/favicon.ico")
def favicon():
    """Serve the BizHub app icon for /favicon.ico.

    FIX (issue 2): browsers request /favicon.ico automatically on every page
    load and the app had no route for it, so the log filled with
    'GET /favicon.ico 404'. Serve the existing app icon; if none of the icon
    files are present, answer 204 so the request still resolves cleanly.
    """
    for candidate in (
        "uploads/bizhub-app-icon.png",
        "uploads/bizhub-app-icon.svg",
        "uploads/icon-192.png",
    ):
        if os.path.exists(os.path.join(app.static_folder, candidate)):
            return send_from_directory(app.static_folder, candidate)
    return ("", 204)


@app.route("/rules")
def rules():
    return render_template("rules.html")


@app.route("/about")
def about_page():
    return render_template("legal_page.html", page_key="about")


@app.route("/privacy-policy")
def privacy_policy_page():
    return render_template("legal_page.html", page_key="privacy")


@app.route("/cookies-policy")
def cookies_policy_page():
    return render_template("legal_page.html", page_key="cookies")


@app.route("/disclaimer")
def disclaimer_page():
    return render_template("legal_page.html", page_key="disclaimer")


@app.route("/terms-and-conditions")
def terms_and_conditions_page():
    return render_template("legal_page.html", page_key="terms")


@app.route("/privacy-act")
def privacy_act_page():
    return render_template("legal_page.html", page_key="privacy_act")


@app.route("/contact-us")
def contact_us_page():
    return render_template("legal_page.html", page_key="contact")


@app.route("/", methods=["GET", "POST"])
def home():
    """👑 BIZHUB SMART MARKETPLACE CONTROLLER: Handles product creation and tiered chronological feed ranking."""
    welcome_message = bool(session.pop("welcome_message", False))
    listing_error = request.args.get("listing_error")
    company_search = (request.args.get("company_search") or request.args.get("search") or "").strip()
    # ==========================================================================
    # 📦 1. SECURED PRODUCT PUBLISHING ENGINE (POST CHANNELS)
    # ==========================================================================
    if request.method == "POST":
        if "username" not in session or session.get("role") not in ["Vendor", "Fast Food"]:
            return redirect(url_for("home"))
            
        vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
        subscription = subscription_status(vendor)
        listing_count_row = query_db("SELECT COUNT(*) AS count FROM products WHERE seller = ?", (session["username"],), one=True)
        listing_count = listing_count_row["count"] if listing_count_row else 0
        
        if not subscription["is_premium"] and listing_count >= 3:
            return redirect(url_for("home", listing_error="Basic accounts can list up to 3 products. Upgrade to Premium for unlimited listings."))
        price = request.form.get("price")
        is_fast_food = bool(vendor and vendor.get("role") == "Fast Food")
        
        title = request.form.get("meal_name" if is_fast_food else "title")
        description = request.form.get("meal_description" if is_fast_food else "description")
        menu_type = request.form.get("menu_type", "Main Dishes").strip() if is_fast_food else "General"
        accompaniments = html.escape(request.form.get("accompaniments", "").strip()) if is_fast_food else None
        category = "Fast Food" if is_fast_food else (request.form.get("category", "Other").strip() or "Other")
        stock_quantity_raw = request.form.get("stock_quantity", "1")
        location = request.form.get("location", "").strip() or vendor.get("business_location") or "Accra"
        
        file = request.files.get("product_image")
        cloudinary_url = (request.form.get("cloudinary_image_url") or "").strip()
        video = request.files.get("product_video")
        cloudinary_video_url = (request.form.get("cloudinary_video_url") or "").strip()
        
        if cloudinary_url and not _is_vendor_cloudinary_image_url(cloudinary_url, vendor["id"]):
            return redirect(url_for("home", listing_error="The uploaded image URL is invalid. Please upload the image again."))
        if cloudinary_url and file and file.filename:
            return redirect(url_for("home", listing_error="Submit either a direct Cloudinary upload or a local image, not both."))
        if cloudinary_video_url and (not _is_vendor_cloudinary_video_url(cloudinary_video_url, vendor["id"]) or (video and video.filename)):
            return redirect(url_for("home", listing_error="The uploaded video URL is invalid. Please upload the video again."))
        has_image = bool(cloudinary_url or (file and file.filename))
        has_video = bool(cloudinary_video_url or (video and video.filename))
        
        if not is_fast_food and has_image == has_video:
            return redirect(url_for("home", listing_error="Choose exactly one item media option: Image OR Showcase Video."))
        image_ext = None
        video_ext = None
        if has_image and not cloudinary_url:
            image_ext = os.path.splitext(secure_filename(file.filename))[1].lower()
            if image_ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                return redirect(url_for("home", listing_error="Item images must be PNG, JPG, JPEG, WEBP, or GIF files."))
        filename = cloudinary_url or ""
        video_filename = cloudinary_video_url or None
        if has_video:
            if not subscription["is_premium"]:
                return redirect(url_for("home", listing_error="Only verified vendors with an active Premium Store can upload videos."))
            if not cloudinary_video_url:
                video_ext = os.path.splitext(secure_filename(video.filename))[1].lower()
                if video_ext not in VIDEO_EXTENSIONS:
                    return redirect(url_for("home", listing_error="Product videos must be MP4, WebM, or MOV files."))
            video_error = _validate_product_video(
                video if (video and video.filename) else None,
                cloudinary_video_url,
                request.form.get("video_duration"),
                request.form.get("video_trim_start"),
                request.form.get("video_trim_end"),
            )
            if video_error:
                return redirect(url_for("home", listing_error=video_error))
               # Publish directly using the selected product channel/category.
        # AI is not involved in homepage item publishing.
        if not title or not price:
            return redirect(url_for(
                "home",
                listing_error="Enter a title and price for this listing."
            ))

        if not is_fast_food and category not in VENDOR_CATEGORIES:
            return redirect(url_for(
                "home",
                listing_error="Please select a valid product category."
            ))

        if is_fast_food:
            category = "Fast Food"

        # The Fast Food description field is optional in the existing form.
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
        stock_quantity = 0 if is_fast_food else int(stock_quantity_raw or 1)
        if title and price and description:
            b_label = vendor.get("company_name") or vendor.get("username") or "Individual Vendor"
            query_db("""INSERT INTO products (
                    title, price, description, image_file, video_file, stock_quantity, 
                    initial_stock_quantity, sold_quantity, status, seller, seller_email, 
                    seller_whatsapp, location, business_label, category, menu_type, served_with, ai_tags
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Available', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (title, float(price), description, filename, video_filename, stock_quantity, stock_quantity, vendor["username"], vendor["email"], vendor.get("whatsapp_number"), location, b_label, category, menu_type, accompaniments, json.dumps([]))
            )
            return redirect(url_for("vendor_profile", username=vendor["username"], published="fastfood" if is_fast_food else "item"))
    # ==========================================================================
    # 👑 2. CHRONOLOGICAL TIERED SORTING ENGINE (GET CHANNELS)
    # ==========================================================================
    current_username = session.get("username")
    user_role = session.get("role", "Customer")
    
    # Smart Predictive Search Bar Interceptor - FIXED to handle vendor name, store, location, item name (partial + exact)
    search_filter = None
    if company_search:
        cs_lower = company_search.lower().strip()
        # 1. Exact store match username or company_name
        exact_store_match = query_db(
            "SELECT username FROM users WHERE (lower(company_name) = ? OR lower(username) = ?) AND role IN ('Vendor', 'Fast Food') LIMIT 1",
            (cs_lower, cs_lower), one=True
        )
        if exact_store_match:
            return redirect(url_for("vendor_profile", username=exact_store_match["username"]))
        # 2. Partial store match - company_name or username LIKE
        partial_store_match = query_db(
            "SELECT username FROM users WHERE (lower(company_name) LIKE ? OR lower(username) LIKE ?) AND role IN ('Vendor', 'Fast Food') LIMIT 1",
            (f"%{cs_lower}%", f"%{cs_lower}%"), one=True
        )
        if partial_store_match and len(cs_lower) >= 3:
            # If many matches, go to all_stores filtered, else direct
            count_partial = query_db("SELECT COUNT(*) as c FROM users WHERE (lower(company_name) LIKE ? OR lower(username) LIKE ?) AND role IN ('Vendor', 'Fast Food')", (f"%{cs_lower}%", f"%{cs_lower}%"), one=True)
            if count_partial and count_partial["c"] == 1:
                return redirect(url_for("vendor_profile", username=partial_store_match["username"]))
            else:
                return redirect(url_for("all_stores", company_search=company_search))
        # 3. Exact location match
        location_match_check = query_db(
            "SELECT DISTINCT business_location FROM users WHERE lower(business_location) = ? AND role IN ('Vendor', 'Fast Food') LIMIT 1",
            (cs_lower,), one=True
        )
        if location_match_check:
            return redirect(url_for("all_stores", company_search=location_match_check["business_location"]))
        # 4. Partial location match
        location_partial = query_db(
            "SELECT DISTINCT business_location FROM users WHERE lower(business_location) LIKE ? AND role IN ('Vendor', 'Fast Food') LIMIT 1",
            (f"%{cs_lower}%",), one=True
        )
        if location_partial and len(cs_lower) >= 2:
            return redirect(url_for("all_stores", company_search=company_search))
        # 5. Item name - will filter products below, not redirect
        search_filter = cs_lower
    # Core Query Execution: Tag promotions and join business labels cleanly (EXCLUDES FAST FOOD FROM HOME FEED)
    # Build product query with optional item search filter
    if 'search_filter' in locals() and search_filter:
        sf = f"%{search_filter}%"
        raw_products = query_db("""
            SELECT p.*, 
                   u.company_name AS business_label, u.business_location, u.company_logo AS seller_logo, u.role AS seller_role, u.subscription_expires_at, u.trial_started_at, u.plan
            FROM products p
            JOIN users u ON p.seller = u.username
            WHERE COALESCE(p.status,'Available') = 'Available'
              AND (p.category = 'Fast Food' OR COALESCE(p.stock_quantity,0) >= 0)
              AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
              AND (lower(p.title) LIKE ? OR lower(p.description) LIKE ? OR lower(COALESCE(p.ai_tags,'')) LIKE ? OR lower(p.category) LIKE ? OR lower(u.company_name) LIKE ? OR lower(u.username) LIKE ?)
        """, (sf, sf, sf, sf, sf, sf)) or []
    else:
        raw_products = query_db("""
            SELECT p.*, 
                   u.company_name AS business_label, u.business_location, u.company_logo AS seller_logo, u.role AS seller_role, u.subscription_expires_at, u.trial_started_at, u.plan
            FROM products p
            JOIN users u ON p.seller = u.username
            WHERE COALESCE(p.status,'Available') = 'Available'
              AND (p.category = 'Fast Food' OR COALESCE(p.stock_quantity,0) >= 0)
              AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
            ORDER BY p.id DESC LIMIT 150
            """) or []
    
    _holds = vendor_payment_holds()
    if _holds:
        raw_products = [
            p for p in raw_products
            if _holds.get(p.get("seller")) != "suspended"
        ]

    # One batched promotions lookup replaces three correlated subqueries per row.
    if raw_products:
        promo_ids = [product["id"] for product in raw_products]
        promo_placeholders = ",".join("?" for _ in promo_ids)
        promo_rows = query_db(
            f"""SELECT product_id, id, main_price, promo_price FROM promotions
            WHERE active=1 AND product_id IN ({promo_placeholders}) ORDER BY id""",
            tuple(promo_ids),
        ) or []
        promo_by_product = {}
        for row in promo_rows:
            promo_by_product.setdefault(row["product_id"], row)
        for product in raw_products:
            promo = promo_by_product.get(product["id"])
            product["active_promo_id"] = promo["id"] if promo else None
            product["promo_original_price"] = promo["main_price"] if promo else None
            product["promo_effective_price"] = promo["promo_price"] if promo else None
    # Active promotions are shown only in Today's Deals, never in the main product feed.
    promo_now = promotion_now_iso()
    promoted_product_rows = query_db(
        """SELECT DISTINCT product_id FROM promotions WHERE active=1 AND product_id IS NOT NULL
        AND replace(starts_at,'T',' ')<=? AND replace(ends_at,'T',' ')>=?""",
        (promo_now, promo_now),
    ) or []
    promoted_product_ids = {row["product_id"] for row in promoted_product_rows}
    raw_products = [product for product in raw_products if product.get("id") not in promoted_product_ids]
    # Expiry auto-cleanup + Basic limit: after expiry, only basic listings remain available.
    from collections import defaultdict
    vendor_counts = defaultdict(int)
    filtered_products = []
    now = datetime.now(timezone.utc)
    for prod in sorted(raw_products, key=lambda x: x.get('id',0), reverse=True):
        # Check vendor subscription
        exp_raw = prod.get('subscription_expires_at')
        exp = None
        if exp_raw:
            try:
                clean = exp_raw.strip().replace(' ','T')
                if '+' not in clean and 'Z' not in clean:
                    clean += '+00:00'
                exp = datetime.fromisoformat(clean)
            except:
                exp = None
        is_expired = not exp or exp <= now
        seller = prod.get('seller')
        if is_expired:
            # FIXED: Basic account now shows up to 10 listings (was 3) - general vendors visible
            if vendor_counts[seller] >= 10:  # FIXED: was 3, now 10 for general vendors
                continue
        # Keep available listings visible even when stock reaches zero.
        # Purchase/checkout logic remains responsible for preventing unavailable sales.
        filtered_products.append(prod)
        vendor_counts[seller] += 1
    raw_products = filtered_products
    product_ids = [product["id"] for product in raw_products]
    product_heart_stats = {}
    if product_ids:
        placeholders = ",".join("?" for _ in product_ids)
        current_customer = query_db(
            "SELECT id FROM users WHERE username = ?",
            (current_username,),
            one=True,
        ) if current_username else None
        current_customer_id = current_customer["id"] if current_customer else -1
        heart_rows = query_db(
            f"""SELECT product_id, COUNT(*) AS heart_count,
            MAX(CASE WHEN customer_id = ? THEN 1 ELSE 0 END) AS is_hearted
            FROM product_hearts WHERE product_id IN ({placeholders}) GROUP BY product_id""",
            (current_customer_id, *product_ids),
        ) or []
        product_heart_stats = {row["product_id"]: row for row in heart_rows}
        seller_names = sorted({product["seller"] for product in raw_products if product.get("seller")})
        if seller_names:
            seller_placeholders = ",".join("?" for _ in seller_names)
            rating_rows = query_db(
                f"""SELECT u.username, ROUND(AVG(r.rating), 1) AS avg_rating,
                COUNT(r.id) AS rating_count
                FROM users u LEFT JOIN reviews r ON r.vendor_id = u.id
                WHERE u.username IN ({seller_placeholders}) GROUP BY u.id""",
                tuple(seller_names),
            ) or []
            seller_ratings = {row["username"]: row for row in rating_rows}
            for product in raw_products:
                rating = seller_ratings.get(product.get("seller"), {})
                product["avg_rating"] = rating.get("avg_rating")
                product["rating_count"] = rating.get("rating_count") or 0
    for product in raw_products:
        heart_stats = product_heart_stats.get(product["id"], {})
        product["heart_count"] = heart_stats.get("heart_count") or 0
        product["is_hearted"] = bool(heart_stats.get("is_hearted"))
    # Get user's favorites map context safely
    favorited_sellers = set()
    if current_username:
        fav_rows = query_db("""
            SELECT u.username FROM favorites f 
            JOIN users u ON f.vendor_id = u.id 
            WHERE f.customer_id = (SELECT id FROM users WHERE username = ?)
        """, (current_username,)) or []
        favorited_sellers = {row["username"] for row in fav_rows}
    processed_items = []
    for p in raw_products:
        p["is_promo"] = False
        p["is_own"] = bool(current_username and p["seller"] == current_username)
        p["is_favorite"] = bool(p["seller"] in favorited_sellers)
        p["is_kitchen"] = bool(p.get("seller_role") == "Fast Food")
        p["role"] = p.get("seller_role")
        p["is_super"] = subscription_status(p)["is_super"]
        # Verified-tick tier, taken from the stored plan (not is_super, which is
        # true for any live expiry). Empty string means no tick.
        _plan = str(p.get("plan") or "").lower()
        _expires = parse_subscription_expiry(p.get("subscription_expires_at"))
        p["vendor_tick"] = (
            "super" if _plan == "super" else "premium" if _plan == "premium" else ""
        ) if (_expires and _expires > datetime.now(timezone.utc)) else ""
        # Resolved, browser-ready vendor logo URL so the feed card can show the
        # real logo for Cloudinary and /static uploads alike.
        p["seller_logo_url"] = product_image_url(p.get("seller_logo"), 80, watermark=False) if p.get("seller_logo") else ""
        
        # ASSIGN TIER SCORES ACCORDING TO YOUR EXACT MULTI-ROLE LOGIC RULES
        if user_role in ["Vendor", "Fast Food"]:
            if p["is_own"] and p["is_promo"]:
                p["tier_score"] = 10
                p["display_badge"] = "🔥 Your Promo Listing"
            elif p["is_own"]:
                p["tier_score"] = 9
                p["display_badge"] = " Your Listing"
            elif p["is_favorite"] and p["is_promo"]:
                p["tier_score"] = 8
                p["display_badge"] = "⭐ Favorite Vendor Promo"
            elif not p["is_own"] and p["is_promo"]:
                p["tier_score"] = 7
                p["display_badge"] = "⚡ Market Promotion"
            elif p["is_favorite"]:
                p["tier_score"] = 6
                p["display_badge"] = "💖 Favorite Vendor Stock"
            else:
                p["tier_score"] = 5
                p["display_badge"] = "📦 General Listing"
        else:
            # Customers and Riders Sorting Logic Tier Loops
            if p["is_favorite"] and p["is_promo"]:
                p["tier_score"] = 10
                p["display_badge"] = "⭐ Favorite Vendor Promo"
            elif not p["is_favorite"] and p["is_promo"]:
                p["tier_score"] = 9
                p["display_badge"] = "⚡ Flash Promotion Deal"
            elif p["is_favorite"]:
                p["tier_score"] = 8
                p["display_badge"] = "💖 Favorite Vendor Stock"
            else:
                p["tier_score"] = 7
                p["display_badge"] = "📦 General Listing"
        if p["is_super"]:
            p["tier_score"] += 20
            p["display_badge"] = "✦ Super"
        processed_items.append(p)
    # Sort: Priority Rank First, Then Fall Back to Latest Posts (id DESC)
    processed_items.sort(key=lambda x: (-x["tier_score"], -x["id"]))
    # Hide own listings from Live Marketplace Feed for owner (they see them in Your product listings above)
    if current_username and user_role in ["Vendor", "Fast Food"]:
        processed_items = [p for p in processed_items if p["seller"] != current_username]
    # FIXED: Keep own listings in marketplace feed but they will be labeled "Your product listings" swipeable on top
    # For owner view, marketplace will still show them but swipeable section is primary - no double removal
    # 👑 QUARTERLY TOP 20 BRANDS LEADERBOARD - Based on customer ratings (quarterly)
    # Calculate current quarter start
    now_dt = datetime.now(timezone.utc)
    quarter_start_month = ((now_dt.month - 1) // 3) * 3 + 1
    quarter_start = datetime(now_dt.year, quarter_start_month, 1, tzinfo=timezone.utc).isoformat()
    
    # Top 20 brands by avg rating this quarter, fallback to all-time if not enough
    top_20_brands = query_db("""
        SELECT DISTINCT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role, u.is_verified_brand, u.verified_brand_type,
               ROUND(AVG(r.rating), 1) AS avg_rating,
               COUNT(r.id) AS rating_count,
               (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status='Available') AS product_count
        FROM users u
        JOIN reviews r ON r.vendor_id = u.id
        WHERE u.role IN ('Vendor', 'Fast Food') 
          AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
          AND r.created_at >= ?
        GROUP BY u.id
        HAVING COUNT(r.id) >= 1
        ORDER BY avg_rating DESC, rating_count DESC, u.id DESC
        LIMIT 20
    """, (quarter_start,)) or []
    
    # Fallback to all-time top 20 if quarterly has less than 5 brands
    if len(top_20_brands) < 5:
        top_20_brands = query_db("""
            SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role, u.is_verified_brand, u.verified_brand_type,
                   ROUND(AVG(r.rating), 1) AS avg_rating,
                   COUNT(r.id) AS rating_count,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status='Available') AS product_count
            FROM users u
            JOIN reviews r ON r.vendor_id = u.id
            WHERE u.role IN ('Vendor', 'Fast Food') 
              AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
            GROUP BY u.id
            HAVING COUNT(r.id) >= 1
            ORDER BY avg_rating DESC, rating_count DESC, u.id DESC
            LIMIT 20
            """) or []
    
    # If still empty (no reviews yet), fallback to most active vendors by product count
    if not top_20_brands:
        top_20_brands = query_db("""
            SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role, u.is_verified_brand, u.verified_brand_type,
                   5.0 AS avg_rating,
                   0 AS rating_count,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.status='Available') AS product_count
            FROM users u
            WHERE u.role IN ('Vendor', 'Fast Food') 
              AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
            ORDER BY product_count DESC, u.id DESC
            LIMIT 20
            """) or []
    
    for brand in top_20_brands:
        brand["business_label"] = brand.get("company_name") or brand.get("username") or "BizHub Brand"
        # Ensure logo fallback
        if not brand.get("company_logo"):
            brand["company_logo"] = None
    # Restores Live Fast Food Vendors Row
    fast_food_vendors = query_db("""
        SELECT u.id, u.username, u.company_name, u.business_location, u.company_logo, u.whatsapp_number,
               u.plan, u.trial_started_at, u.subscription_expires_at,
               (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.category = 'Fast Food') AS menu_count
        FROM users u WHERE u.role = 'Fast Food' AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
        ORDER BY u.id DESC
            """) or []
    # Per-kitchen menu breakdown so the homepage card can show what each
    # kitchen actually sells (Main dish, Drinks, Dessert ...) with counts.
    kitchen_category_rows = query_db("""
        SELECT p.seller, p.category, COUNT(*) AS total
        FROM products p
        JOIN users u ON u.username = p.seller AND u.role = 'Fast Food'
        WHERE p.category IS NOT NULL AND TRIM(p.category) <> ''
        GROUP BY p.seller, p.category
        ORDER BY total DESC
            """) or []
    kitchen_categories = {}
    for row in kitchen_category_rows:
        kitchen_categories.setdefault(row["seller"], []).append({"name": row["category"], "count": row["total"]})
    for kitchen in fast_food_vendors:
        kitchen["business_label"] = kitchen.get("company_name") or kitchen.get("username")
        kitchen["is_super"] = subscription_status({**kitchen, "role": "Fast Food"})["is_super"]
        kitchen["categories"] = kitchen_categories.get(kitchen["username"], [])
    fast_food_vendors.sort(key=lambda kitchen: (not kitchen.get("is_super"), -int(kitchen.get("id") or 0)))
    # Homepage highlights only active Super-subscription kitchens; /fast-food remains the complete directory.
    # Show every active kitchen on the homepage, regardless of subscription plan.
# Subscription status can still be used for ranking and badges, not visibility.
    fast_food_vendors_all = fast_food_vendors
    fast_food_vendors = fast_food_vendors_all
    marketplace_promos = []
    # ==========================================================================
    # 🔔 3. COUNTER UNREAD ALERTS FOR THE BELL SHAKE SYSTEM
    # ==========================================================================
    customer_notification_count = 0
    unread_notifications_count = 0
    if current_username:
        notif_row = query_db("""
            SELECT COUNT(*) AS count FROM notifications 
            WHERE recipient_id = (SELECT id FROM users WHERE username = ?) AND is_read = 0
        """, (current_username,), one=True)
        if notif_row:
            customer_notification_count = notif_row["count"]
            unread_notifications_count = notif_row["count"]
    # ==========================================================================
    # 🖼️ 4. BUILD LOGO MAPS & PREPARE SHOPPING BASKET VARIABLES
    # ==========================================================================
    # vendor_logos was loaded on every request but never rendered - removed.
    # FIXED: Batched cart - 1 query for all products + 1 for promos instead of N+1 per item (was slow)
    cart_session = _normalise_cart(session.get("cart") or {})
    cart_items = []
    cart_total = 0.0
    if cart_session:
        try:
            # Collect valid product IDs
            cart_ids = []
            for k in cart_session.keys():
                try:
                    cart_ids.append(int(k))
                except:
                    continue
            if cart_ids:
                placeholders = ",".join("?" for _ in cart_ids)
                # One query for all products in cart
                all_cart_products = query_db(f"SELECT * FROM products WHERE id IN ({placeholders})", tuple(cart_ids)) or []
                prod_map = {str(p["id"]): p for p in all_cart_products}
                # Drop lines whose product was deleted so the badge cannot
                # advertise items the cart page is unable to show.
                cart_session = _prune_cart(cart_session, prod_map.keys())
                # One query for all active promos for these products
                promo_rows = query_db(f"SELECT product_id, promo_price FROM promotions WHERE product_id IN ({placeholders}) AND active=1", tuple(cart_ids)) or []
                promo_map = {str(r["product_id"]): float(r["promo_price"]) for r in promo_rows if r.get("promo_price") is not None}
                for p_id, qty in cart_session.items():
                    item_data = prod_map.get(str(p_id))
                    if not item_data:
                        continue
                    price_val = promo_map.get(str(p_id), float(item_data["price"] or 0))
                    try:
                        line_total = price_val * int(qty)
                    except:
                        line_total = price_val
                    cart_total += line_total
                    cart_items.append({
                        "id": item_data["id"],
                        "title": item_data["title"],
                        "cart_quantity": qty,
                        "stock_quantity": item_data["stock_quantity"],
                        "card_unit_price": price_val,
                        "cart_line_total": line_total
                    })
        except Exception:
            # Fallback safe - don't crash home if cart fails, but say why.
            logger.exception("Home cart build failed")
            cart_items = []
            cart_total = 0.0
    # Prepare vendor dashboard parameters securely
    vendor_user_record = query_db("SELECT * FROM users WHERE username = ?", (current_username,), one=True) if current_username else None
    vendor_subscription = subscription_status(vendor_user_record)
    seller_orders = []
    # Extract the seller's specific current live stock listings panel arrays
    your_marketplace_products = []
    if current_username:
        your_marketplace_products = query_db("SELECT * FROM products WHERE seller = ? ORDER BY id DESC", (current_username,)) or []
        # Promotion state for the owner's own cards: red border for vendors,
        # green + black for kitchens, plus the attached promo ad video.
        own_promo_rows = query_db(
            """SELECT product_id, promo_price, video_file, image_file FROM promotions
               WHERE active = 1 AND product_id IN (SELECT id FROM products WHERE seller = ?)""",
            (current_username,),
        ) or []
        own_promo_map = {str(row["product_id"]): row for row in own_promo_rows}
        for product in your_marketplace_products:
            product["promo_original_price"] = float(product["price"])
            own_promo = own_promo_map.get(str(product["id"]))
            product["is_promo"] = bool(own_promo)
            product["promo_price"] = (
                float(own_promo["promo_price"])
                if own_promo and own_promo.get("promo_price") is not None else None
            )
            product["promo_video"] = (own_promo or {}).get("video_file")
            product["promo_image"] = (own_promo or {}).get("image_file")
    feed_now = datetime.now(timezone.utc).isoformat()
    end_expired_live_sessions(query_db, datetime.fromisoformat(feed_now))
    live_sessions = query_db(
        """SELECT ls.id, ls.title, ls.started_at, ls.ends_at, u.username,
        u.company_name, u.company_logo
        FROM live_sessions ls JOIN users u ON u.id=ls.vendor_id
        WHERE ls.status='live' AND ls.ends_at>? AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
        ORDER BY ls.started_at DESC LIMIT 30""",
        (feed_now,),
    ) or []
    sparks_feed = query_db(
        """SELECT s.id, s.media_url, s.media_type, s.caption, s.text_background, s.text_color,
        s.text_font, s.trim_start, s.trim_end, s.created_at, s.expires_at,
        COALESCE(s.is_official, 0) AS is_official,
        u.username, u.company_name, u.company_logo, u.role AS vendor_role
        FROM sparks s JOIN users u ON u.id=s.vendor_id
        WHERE s.expires_at>? AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
        ORDER BY s.created_at DESC LIMIT 40""",
        (feed_now,),
    ) or []
    spark_ids = [int(spark["id"]) for spark in sparks_feed]
    current_spark_viewer = query_db("SELECT id FROM users WHERE username=?", (current_username,), one=True) if current_username else None
    if spark_ids:
        spark_placeholders = ",".join("?" for _ in spark_ids)
        spark_like_rows = query_db(
            f"SELECT spark_id,COUNT(*) AS like_count,MAX(CASE WHEN user_id=? THEN 1 ELSE 0 END) AS is_liked FROM spark_likes WHERE spark_id IN ({spark_placeholders}) GROUP BY spark_id",
            (current_spark_viewer["id"] if current_spark_viewer else -1,*spark_ids),
        ) or []
        spark_like_stats = {int(row["spark_id"]): row for row in spark_like_rows}
    else:
        spark_like_stats = {}
    for spark in sparks_feed:
        spark["is_favorite"] = spark["username"] in favorited_sellers
        spark["like_count"] = int(spark_like_stats.get(int(spark["id"]),{}).get("like_count") or 0)
        spark["is_liked"] = bool(spark_like_stats.get(int(spark["id"]),{}).get("is_liked"))
    sparks_feed.sort(key=lambda spark: spark["created_at"], reverse=True)
    sparks_feed.sort(key=lambda spark: not spark["is_favorite"])
    spark_groups_by_vendor = {}
    for spark in sparks_feed:
        spark["is_official"] = (
            bool(int(spark.get("is_official") or 0))
            or str(spark.get("vendor_role") or "").lower() in ("admin", "super admin")
            or str(spark.get("username") or "").lower() == "bizhub_official"
        )
        spark["caption"] = normalize_spark_caption(spark.get("caption"), spark)
        if spark["is_official"]:
            spark["company_name"] = "BizHub Official"
            spark["company_logo"] = "/static/uploads/bizhub-app-icon.png"
        group = spark_groups_by_vendor.setdefault(spark["username"], {
            "username": spark["username"],
            "company_name": spark["company_name"],
            "company_logo": spark["company_logo"],
            "company_logo_url": (
                product_image_url(spark["company_logo"], 96, watermark=False)
                if spark.get("company_logo") else ""
            ),
            "vendor_role": spark.get("vendor_role") or "",
            "is_official": bool(spark["is_official"]),
            "is_owner": bool(
                (session.get("username") and spark.get("username") == session.get("username"))
                or spark_viewer_owns_official(spark)
            ),
            "is_favorite": spark["is_favorite"],
            "sparks": [],
        })
        group["sparks"].append({
            "id": spark["id"],
            "like_count": spark["like_count"],
            "is_liked": spark["is_liked"],
            "media_url": spark["media_url"],
            "media_type": spark["media_type"],
            "caption": spark["caption"],
            "text_background": spark.get("text_background") or "#111827",
            "text_color": spark.get("text_color") or "#FFFFFF",
            "text_font": spark.get("text_font") or "bold",
            "trim_start": spark.get("trim_start") or 0,
            "trim_end": spark.get("trim_end"),
            "recently": _spark_relative_time(spark.get("created_at")),
            "media_url": spark["media_url"],
            "thumb_url": spark_thumb_url(spark["media_url"], spark["media_type"], 400)
                if spark["media_type"] != "text" else "",
            "poster_url": video_poster_url(spark["media_url"], 720) if spark["media_type"] == "video" else "",
        })
    spark_groups = list(spark_groups_by_vendor.values())
    # BizHub Official leads, the signed-in owner follows, then everyone else.
    spark_groups = (
        [g for g in spark_groups if g.get("is_official")]
        + [g for g in spark_groups if g.get("is_owner") and not g.get("is_official")]
        + [g for g in spark_groups if not g.get("is_owner") and not g.get("is_official")]
    )
    try:
        spark_of_week = spark_of_week_context()
    except Exception as exc:
        # The homepage must never 500 because the weekly highlight failed.
        app.logger.warning("Spark of the Week unavailable: %s", exc)
        spark_of_week = None
    # ==========================================================================
    # ⭐ 4b. SPONSORED LISTINGS ("FEATURED BIZHUB BRANDS")
    # ==========================================================================
    featured_products = get_featured_products(
        current_username, user_role, favorited_sellers, search_term=search_filter
    )
    if search_filter:
        # A search must surface every matching featured listing ahead of the rest.
        featured_ids = {int(item["id"]) for item in featured_products}
        processed_items.sort(key=lambda item: (
            0 if int(item["id"]) in featured_ids else 1,
            -item["tier_score"],
            -int(item["id"]),
        ))
    featured_ids = {int(item["id"]) for item in featured_products}
    # Featured products have their own homepage shelf. Keep them out of the
    # marketplace feed so a paid listing is rendered only once on the homepage.
    marketplace_feed = [
        item for item in processed_items
        if not item.get("is_kitchen") and int(item["id"]) not in featured_ids
    ]
    # ==========================================================================
    # 🎨 5. RENDER THE SECURED PORTAL CONSOLE
    # ==========================================================================
    return render_template("index.html",
                           top_20_brands=top_20_brands,
                           processed_items=processed_items,
                           marketplace_promos=marketplace_promos,
                           live_sessions=live_sessions,
                           sparks_feed=sparks_feed,
                           spark_groups=spark_groups,
                           spark_of_week=spark_of_week,
                           featured_products=featured_products,
                           marketplace_feed=marketplace_feed,
                           sponsor_price=SPONSOR_PRICE_GHS,
                           sponsor_days=SPONSOR_DURATION_DAYS,
                           fast_food_vendors=fast_food_vendors,
                           fast_food_vendors_all=fast_food_vendors_all,
                           kitchens=fast_food_vendors_all,
                           categories=PRODUCT_CATEGORIES,                           
                           cart_items=cart_items,
                           cart_total=cart_total,
                           seller_orders=seller_orders,
                           vendor_subscription=vendor_subscription,
                           customer_notification_count=customer_notification_count,
                           unread_notifications_count=unread_notifications_count,
                           your_marketplace_products=your_marketplace_products,
                           products=processed_items,
                           company_search=company_search,
                           listing_error=listing_error,
                           welcome_message=welcome_message,
                           assistant_suggestions=assistant_suggestions_for(session.get("role")),
                           delivery_area=delivery_area_context(),
                           region_names=REGION_NAMES,
                           towns_map=GHANA_REGIONS,
                           kitchen=None)


@app.route("/product/<int:product_id>")
def product_details(product_id):
    details_view = app.view_functions.get("bh_product_details_page")
    if details_view:
        return details_view(product_id)
    logger.error("Product details handler is not registered for product %s", product_id)
    return "Product details are temporarily unavailable.", 503


@app.route("/fast-food")
def fast_food_stores():
    if "username" in session:
        current_user = query_db("SELECT id, username, role FROM users WHERE username = ?", (session["username"],), one=True)
    else:
        current_user = None
    # --- TOP 20 KITCHENS OF QUARTER (auto flash) ---
    try:
        now_dt = datetime.now(timezone.utc)
        quarter_start_month = ((now_dt.month - 1) // 3) * 3 + 1
        quarter_start = datetime(now_dt.year, quarter_start_month, 1, tzinfo=timezone.utc).isoformat()
        quarter_name = f"Q{((now_dt.month-1)//3)+1} {now_dt.year}"
        top_kitchens_quarter = query_db("""
            SELECT DISTINCT u.id, u.username, u.company_name, u.business_location, u.company_logo,
                   ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.category = 'Fast Food') AS menu_count
            FROM users u JOIN reviews r ON r.vendor_id = u.id
            WHERE u.role = 'Fast Food' AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
            AND r.created_at >= ?
            GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
        """, (quarter_start,)) or []
        if len(top_kitchens_quarter) < 3:
            top_kitchens_quarter = query_db("""
                SELECT DISTINCT u.id, u.username, u.company_name, u.business_location, u.company_logo,
                       ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                       (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.category = 'Fast Food') AS menu_count
                FROM users u JOIN reviews r ON r.vendor_id = u.id
                WHERE u.role = 'Fast Food' AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
                GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
            """) or []
        for b in top_kitchens_quarter:
            b['business_label'] = b.get('company_name') or b.get('username')
    except Exception as e:
        logger.exception("top kitchens quarter failed")
        top_kitchens_quarter = []
        quarter_name = ""
    # --- ALL KITCHENS ---
    kitchens = query_db("""
        SELECT u.id, u.username, u.company_name, u.business_location, u.company_logo, u.whatsapp_number,
               u.plan, u.trial_started_at, u.subscription_expires_at, u.what_we_sell,
               (SELECT COUNT(*) FROM products p WHERE p.seller = u.username AND p.category = 'Fast Food') AS menu_count,
               (SELECT ROUND(AVG(r.rating),1) FROM reviews r WHERE r.vendor_id = u.id) AS avg_rating,
               (SELECT COUNT(*) FROM reviews r WHERE r.vendor_id = u.id) AS rating_count,
               (SELECT GROUP_CONCAT(DISTINCT p.title) FROM products p WHERE p.seller = u.username AND p.category = 'Fast Food') AS meal_names
        FROM users u
        WHERE u.role = 'Fast Food' AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
        ORDER BY u.id DESC
    """) or []
    owner_username = current_user["username"] if current_user and current_user["role"] == "Fast Food" else None
    favorite_vendor_ids = set()
    if current_user and current_user.get("role") in FAVORITE_ACTOR_ROLES:
        favorite_rows = query_db("SELECT vendor_id FROM favorites WHERE customer_id = ?", (current_user["id"],)) or []
        favorite_vendor_ids = {row["vendor_id"] for row in favorite_rows}
    favorite_added_message = session.pop("favorite_added_message", None)
    for kitchen in kitchens:
        kitchen["business_label"] = kitchen.get("company_name") or kitchen.get("username")
        raw_items = kitchen.get("what_we_sell") or kitchen.get("meal_names") or ""
        kitchen["what_we_sell_list"] = [i.strip() for i in re.split(r"[,\n]+", raw_items) if i.strip()][:12]
        kitchen["is_owner"] = kitchen.get("username") == owner_username
        kitchen["is_favorite"] = kitchen.get("id") in favorite_vendor_ids
        kitchen["is_super"] = subscription_status({**kitchen, "role": "Fast Food"})["is_super"]
    kitchens.sort(key=lambda k: (not k.get("is_super"), k.get("username") != owner_username, -int(k.get("id") or 0)))
    return render_template("fast_food_stores.html", kitchens=kitchens, top_kitchens_quarter=top_kitchens_quarter, quarter_name=quarter_name, favorite_added_message=favorite_added_message)


@app.route("/all-stores")
def all_stores():
    if "username" in session:
        current_user = query_db("SELECT id, username, role FROM users WHERE username = ?", (session["username"],), one=True)
    else:
        current_user = None
    search_query = (request.args.get("company_search") or request.args.get("search") or "").strip()
    target_category = request.args.get("category", "").strip()
    target_role = request.args.get("role", "").strip()
    
    product_args = []
    base_conditions = ["COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')"]
    if target_role:
        base_conditions.append("u.role = ?"); product_args.append(target_role)
    elif target_category:
        base_conditions.append("u.id IN (SELECT user_id FROM vendor_categories WHERE category = ?)"); product_args.append(target_category)
    elif search_query:
        search_pattern = f"%{search_query}%"
        base_conditions.append("(u.company_name LIKE ? OR u.username LIKE ? OR u.business_location LIKE ?)")
        product_args.extend([search_pattern, search_pattern, search_pattern])
    else:
        base_conditions.append("u.role = 'Vendor'")
    # --- TOP 20 VENDORS OF QUARTER (auto flash) ---
    try:
        now_dt = datetime.now(timezone.utc)
        quarter_start_month = ((now_dt.month - 1) // 3) * 3 + 1
        quarter_start = datetime(now_dt.year, quarter_start_month, 1, tzinfo=timezone.utc).isoformat()
        quarter_name = f"Q{((now_dt.month-1)//3)+1} {now_dt.year}"
        top_vendors_quarter = query_db("""
            SELECT DISTINCT u.id, u.username, u.company_name, u.business_location, u.company_logo,
                   ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username) AS product_count
            FROM users u JOIN reviews r ON r.vendor_id = u.id
            WHERE u.role = 'Vendor' AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
            AND r.created_at >= ?
            GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
        """, (quarter_start,)) or []
        if len(top_vendors_quarter) < 3:
            top_vendors_quarter = query_db("""
                SELECT DISTINCT u.id, u.username, u.company_name, u.business_location, u.company_logo,
                       ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count,
                       (SELECT COUNT(*) FROM products p WHERE p.seller = u.username) AS product_count
                FROM users u JOIN reviews r ON r.vendor_id = u.id
                WHERE u.role = 'Vendor' AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
                GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
            """) or []
        for b in top_vendors_quarter:
            b['business_label'] = b.get('company_name') or b.get('username')
    except Exception:
        top_vendors_quarter = []; quarter_name = ""
    stores_query = f"""
        SELECT u.id, u.username, u.company_name, u.business_location, u.company_logo, u.whatsapp_number, u.role,
               u.plan, u.trial_started_at, u.subscription_expires_at,
               (SELECT COUNT(*) FROM products p WHERE p.seller = u.username) AS product_count,
               (SELECT ROUND(AVG(r.rating),1) FROM reviews r WHERE r.vendor_id = u.id) AS avg_rating,
               (SELECT COUNT(*) FROM reviews r WHERE r.vendor_id = u.id) AS rating_count,
               (SELECT GROUP_CONCAT(DISTINCT vc.category) FROM vendor_categories vc WHERE vc.user_id = u.id) AS categories,
               (SELECT GROUP_CONCAT(DISTINCT p.category) FROM products p WHERE p.seller = u.username) AS product_categories
        FROM users u WHERE {" AND ".join(base_conditions)} ORDER BY u.id DESC
    """
    stores = query_db(stores_query, product_args) or []
    owner_username = current_user["username"] if current_user and current_user["role"] in ("Vendor", "Fast Food") else None
    favorite_vendor_ids = set()
    if current_user and current_user.get("role") in FAVORITE_ACTOR_ROLES:
        favorite_rows = query_db("SELECT vendor_id FROM favorites WHERE customer_id = ?", (current_user["id"],)) or []
        favorite_vendor_ids = {row["vendor_id"] for row in favorite_rows}
    favorite_added_message = session.pop("favorite_added_message", None)
    for store in stores:
        store["business_label"] = store.get("company_name") or store.get("username")
        raw_categories = store.get("categories") or store.get("product_categories") or ""
        store["category_list"] = [c.strip() for c in raw_categories.split(",") if c.strip()][:10]
        store["is_owner"] = store.get("username") == owner_username
        store["is_favorite"] = store.get("id") in favorite_vendor_ids
        store["is_super"] = subscription_status(store)["is_super"]
    stores.sort(key=lambda s: (not s.get("is_super"), s.get("username") != owner_username, -int(s.get("id") or 0)))
        
    return render_template("all_stores.html", stores=stores, top_vendors_quarter=top_vendors_quarter, quarter_name=quarter_name, favorite_added_message=favorite_added_message, search_query=search_query or target_category or target_role)


@app.route("/favorites")
def favorites():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id, username, role FROM users WHERE username = ?", (session["username"],), one=True)
    vendors = []
    if user:
        vendors = query_db("""
            SELECT u.*,
                   (SELECT COUNT(*) FROM products p WHERE p.seller = u.username) AS product_count
            FROM favorites f
            JOIN users u ON u.id = f.vendor_id
            WHERE f.customer_id = ? AND u.role IN ('Vendor', 'Fast Food')
              AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
            ORDER BY f.id DESC
        """, (user["id"],)) or []
        now_iso = promotion_now_iso()
        for vendor in vendors:
            vendor["categories"] = get_vendor_categories(vendor["id"])
            vendor["promo"] = query_db("SELECT * FROM promotions WHERE vendor_id = ? AND active = 1 AND replace(starts_at, 'T', ' ') <= ? AND replace(ends_at, 'T', ' ') >= ? ORDER BY id DESC LIMIT 1", (vendor["id"], now_iso, now_iso), one=True)
            vendor["business_label"] = vendor.get("company_name") or vendor.get("username")
            # company_logo is either a bare filename, a /static path or a full
            # Cloudinary URL. Building url_for('static', 'uploads/' + value)
            # broke the last two, which is why favorite logos rendered broken.
            logo = (vendor.get("company_logo") or "").strip()
            vendor["logo_url"] = product_image_url(logo, 160, watermark=False) if logo else ""
    return render_template("favorites.html", vendors=vendors, current_user=user)


@app.route("/features")
def features():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    loyalty = query_db("SELECT * FROM loyalty_accounts WHERE user_id = ?", (user["id"],), one=True)
    if not loyalty:
        now = datetime.now(timezone.utc).isoformat()
        query_db("INSERT INTO loyalty_accounts (user_id, points, updated_at) VALUES (?, 0, ?)", (user["id"], now))
        loyalty = {"points": 0}
    reviews = query_db("SELECT r.*, u.username AS vendor_username, u.company_name FROM reviews r JOIN users u ON u.id = r.vendor_id WHERE r.reviewer_id = ? ORDER BY r.id DESC", (user["id"],)) or []
    delivery_requests = query_db("SELECT dr.*, ds.service_name FROM delivery_requests dr JOIN delivery_services ds ON ds.id = dr.service_id WHERE dr.vendor_id = ? ORDER BY dr.id DESC", (user["id"],)) or []
    rated_request_ids = {r["request_id"] for r in (query_db("SELECT request_id FROM delivery_ratings WHERE vendor_id = ?", (user["id"],)) or [])}
    verification_request = query_db("SELECT * FROM verification_requests WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user["id"],), one=True)
    saved_searches = query_db("SELECT * FROM saved_searches WHERE user_id = ? ORDER BY id DESC", (user["id"],)) or []
    analytics = None
    coupons = []
    coupon_requests_inbox = []
    coupon_requests_mine = []
    coupon_market = []
    coupon_market_totals = {"vendors": 0, "coupons": 0}
    vendor_products = []
    today = datetime.now(timezone.utc).date().isoformat()
    if user["role"] in ["Vendor", "Fast Food"]:
        analytics = query_db(
            """
            SELECT COUNT(*) AS listings,
                   COALESCE(SUM(views), 0) AS views,
                   COALESCE(SUM(sold_quantity), 0) AS sold_units,
                   COALESCE(SUM(stock_quantity), 0) AS stock_units,
                   COALESCE(SUM(price * stock_quantity), 0) AS stock_value,
                   COALESCE(SUM(CASE WHEN stock_quantity <= 0 THEN 1 ELSE 0 END), 0) AS out_of_stock,
                   COALESCE(SUM(CASE WHEN stock_quantity > 0 AND stock_quantity <= 3 THEN 1 ELSE 0 END), 0) AS low_stock,
                   COALESCE(AVG(views), 0) AS avg_views,
                   COALESCE(MAX(views), 0) AS top_views
            FROM products WHERE seller = ?
            """,
            (user["username"],),
            one=True,
        )
        if analytics:
            # sqlite3.Row is read-only; the detail sheet needs derived metrics.
            analytics = dict(analytics)
            top_viewed = query_db(
                "SELECT title, views FROM products WHERE seller = ? ORDER BY views DESC, id DESC LIMIT 1",
                (user["username"],),
                one=True,
            )
            top_sold = query_db(
                "SELECT title, sold_quantity FROM products WHERE seller = ? ORDER BY sold_quantity DESC, id DESC LIMIT 1",
                (user["username"],),
                one=True,
            )
            listings = int(analytics.get("listings") or 0)
            views = int(analytics.get("views") or 0)
            sold = int(analytics.get("sold_units") or 0)
            out_of_stock = int(analytics.get("out_of_stock") or 0)
            analytics["in_stock"] = max(listings - out_of_stock, 0)
            analytics["in_stock_pct"] = round(analytics["in_stock"] / listings * 100) if listings else 0
            analytics["conversion"] = round(sold / views * 100, 1) if views else 0.0
            analytics["avg_views"] = int(round(float(analytics.get("avg_views") or 0)))
            analytics["avg_sold"] = round(sold / listings, 1) if listings else 0.0
            analytics["stock_value"] = round(float(analytics.get("stock_value") or 0), 2)
            analytics["top_viewed_title"] = (top_viewed["title"] if top_viewed else "") or ""
            analytics["top_viewed_views"] = int(top_viewed["views"] or 0) if top_viewed else 0
            analytics["top_sold_title"] = (top_sold["title"] if top_sold else "") or ""
            analytics["top_sold_units"] = int(top_sold["sold_quantity"] or 0) if top_sold else 0
        coupons = query_db("""
    SELECT c.*, (SELECT COUNT(*) FROM coupon_redemptions cr WHERE cr.coupon_id = c.id) AS usage_count 
    FROM coupons c 
    WHERE c.vendor_id = ? 
    ORDER BY c.id DESC
""", (user["id"],)) or []
        coupon_requests_inbox = query_db("""
            SELECT cr.*, u.username AS customer_username, u.company_name AS customer_name,
                   p.title AS product_title, p.image_file AS product_image, p.price AS product_price
            FROM coupon_requests cr
            JOIN users u ON u.id = cr.customer_id
            LEFT JOIN products p ON p.id = cr.product_id
            WHERE cr.vendor_id = ?
            ORDER BY CASE WHEN cr.status = 'Pending' THEN 0 ELSE 1 END, cr.id DESC
            LIMIT 40
        """, (user["id"],)) or []
        # `category` is required: features.html groups these rows with
        # `|groupby('category')` and also reads p.category in the coupon
        # wizard. Selecting only id/title/price/image_file raised
        # UndefinedError and took the whole /features page down with a 500.
        vendor_products = query_db(
            "SELECT id, title, price, image_file, category FROM products "
            "WHERE seller = ? ORDER BY title LIMIT 200",
            (user["username"],),
        ) or []
    else:
        coupon_requests_mine = query_db("""
            SELECT cr.*, u.username AS vendor_username, u.company_name AS vendor_name,
                   p.title AS product_title, p.image_file AS product_image, p.price AS product_price,
                   c.code AS coupon_code
            FROM coupon_requests cr
            JOIN users u ON u.id = cr.vendor_id
            LEFT JOIN products p ON p.id = cr.product_id
            LEFT JOIN coupons c ON c.id = cr.coupon_id
            WHERE cr.customer_id = ?
            ORDER BY cr.id DESC
            LIMIT 40
        """, (user["id"],)) or []
        coupon_market = query_db("""
            SELECT u.id AS vendor_id, u.username, u.company_name,
                   COUNT(c.id) AS coupon_count, MAX(c.discount) AS best_discount,
                   (SELECT COUNT(*) FROM coupon_requests cr
                     WHERE cr.vendor_id = u.id AND cr.customer_id = ? AND cr.status = 'Pending') AS pending_request
            FROM coupons c
            JOIN users u ON u.id = c.vendor_id
            WHERE c.active = 1 AND (c.expires_at IS NULL OR c.expires_at = '' OR c.expires_at >= ?)
            GROUP BY u.id
            ORDER BY coupon_count DESC, best_discount DESC
            LIMIT 30
        """, (user["id"], today)) or []
        totals = query_db("""
            SELECT COUNT(DISTINCT c.vendor_id) AS vendors, COUNT(c.id) AS coupons
            FROM coupons c
            WHERE c.active = 1 AND (c.expires_at IS NULL OR c.expires_at = '' OR c.expires_at >= ?)
        """, (today,), one=True)
        if totals:
            coupon_market_totals = {"vendors": int(totals["vendors"] or 0), "coupons": int(totals["coupons"] or 0)}
    return render_template("features.html", user=user, loyalty=loyalty, reviews=reviews, delivery_requests=delivery_requests, rated_request_ids=rated_request_ids, verification_request=verification_request, saved_searches=saved_searches, analytics=analytics, coupons=coupons, coupon_requests_inbox=coupon_requests_inbox, coupon_requests_mine=coupon_requests_mine, coupon_market=coupon_market, coupon_market_totals=coupon_market_totals, vendor_products=vendor_products, coupon_sent=request.args.get("coupon_sent") == "1", coupon_answered=request.args.get("coupon_answered"), coupon_error=request.args.get("coupon_error"), verification_sent=request.args.get("verification_sent") == "1")


@app.route("/coupon-requests/<int:request_id>/respond", methods=["POST"])
def respond_coupon_request(request_id):
    """Vendor accepts (any item or one item) or declines a coupon request."""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    vendor = query_db("SELECT id, username, company_name FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return redirect(url_for("login"))
    req = query_db(
        "SELECT cr.*, u.username AS customer_username FROM coupon_requests cr "
        "JOIN users u ON u.id = cr.customer_id WHERE cr.id = ? AND cr.vendor_id = ?",
        (request_id, vendor["id"]), one=True,
    )
    if not req:
        return redirect(url_for("features", coupon_error="That request was not found."))
    if req["status"] != "Pending":
        return redirect(url_for("features", coupon_error="That request has already been answered."))
    action = (request.form.get("action") or "").strip().lower()
    now = datetime.now(timezone.utc).isoformat()

    if action == "decline":
        note = (request.form.get("vendor_note") or "").strip()[:200]
        query_db(
            "UPDATE coupon_requests SET status = 'Declined', vendor_note = ?, responded_at = ? WHERE id = ?",
            (note or None, now, req["id"]),
        )
        create_notification(
            req["customer_id"], "coupon", "Coupon request declined",
            f"{vendor['username']} could not offer a coupon right now." + (f" Note: {note}" if note else ""),
            url_for("features") + "#coupon-requests",
            channels=("inapp", "push"),
        )
        return redirect(url_for("features", coupon_answered="declined") + "#coupon-requests")

    if action != "accept":
        return redirect(url_for("features", coupon_error="Choose accept or decline."))

    scope = "item" if (request.form.get("scope") or "any") == "item" else "any"
    product = None
    if scope == "item":
        try:
            product_id = int(request.form.get("product_id") or 0)
        except (TypeError, ValueError):
            product_id = 0
        product = query_db(
            "SELECT id, title, price FROM products WHERE id = ? AND seller = ?",
            (product_id, vendor["username"]), one=True,
        )
        if not product:
            return redirect(url_for("features", coupon_error="Pick one of your own items for this coupon."))
    try:
        discount = float(request.form.get("discount") or 10)
    except (TypeError, ValueError):
        discount = 10
    discount = min(100.0, max(1.0, round(discount, 1)))
    code = _unique_coupon_code(req["customer_username"][:4])
    description = (
        f"Personal coupon for {req['customer_username']} — {discount:g}% off {product['title']}"
        if product else
        f"Personal coupon for {req['customer_username']} — {discount:g}% off any item"
    )
    query_db(
        "INSERT INTO coupons (vendor_id, code, description, discount, max_redemptions, expires_at, created_at, scope, product_id) "
        "VALUES (?, ?, ?, ?, 1, NULL, ?, ?, ?)",
        (vendor["id"], code, description[:200], discount, now, scope, product["id"] if product else None),
    )
    coupon = query_db("SELECT id FROM coupons WHERE code = ?", (code,), one=True)
    query_db(
        "UPDATE coupon_requests SET status = 'Approved', coupon_id = ?, scope = ?, product_id = ?, discount = ?, responded_at = ? WHERE id = ?",
        (coupon["id"] if coupon else None, scope, product["id"] if product else None, discount, now, req["id"]),
    )
    where = f" on {product['title']}" if product else " on anything in the store"
    create_notification(
        req["customer_id"], "coupon", "Your coupon is ready 🎟️",
        f"{vendor['username']} approved your request: use {code} for {discount:g}% off{where}.",
        url_for("features") + "#coupon-requests",
        channels=("inapp", "push"),
    )
    return redirect(url_for("features", coupon_answered="approved") + "#coupon-requests")


@app.route("/verification/request", methods=["POST"])
def request_verification():
    if session.get("role") not in ["Vendor", "Fast Food", "Delivery Service"]:
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    user_message = request.form.get("user_message", "").strip()[:2000]
    # Drivers live on the driver terminal, so send them back there instead of
    # dropping them on the vendor features page.
    is_driver = session.get("role") == "Delivery Service"
    back_endpoint = "delivery_dashboard" if is_driver else "features"
    if user:
        pending = query_db("SELECT id FROM verification_requests WHERE user_id = ? AND status = 'Pending'", (user["id"],), one=True)
        if not pending:
            query_db(
                "INSERT INTO verification_requests (user_id, user_message, created_at) VALUES (?, ?, ?)",
                (user["id"], user_message or None, datetime.now(timezone.utc).isoformat())
            )
            create_notification(user["id"], "announcement", "Verification request sent", "Your BizHub verification request has been sent. BizHub will review it and notify you of the outcome.", url_for(back_endpoint))
        return redirect(url_for(back_endpoint, verification_sent="1"))
    return redirect(url_for(back_endpoint))


@app.route("/disputes", methods=["POST"])
def submit_dispute():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    subject = request.form.get("subject", "Order or payment dispute").strip()
    details = request.form.get("details", "").strip()
    if user and subject and details:
        query_db("INSERT INTO disputes (reporter_id, order_id, subject, details, created_at) VALUES (?, ?, ?, ?, ?)", (user["id"], request.form.get("order_id") or None, subject, details, datetime.now(timezone.utc).isoformat()))
        new_dispute_row = query_db("SELECT id FROM disputes WHERE reporter_id = ? ORDER BY id DESC LIMIT 1", (user["id"],), one=True)
        if new_dispute_row:
            enqueue_ai_job("dispute_summary", {"dispute_id": new_dispute_row["id"]}, entity_type="dispute", entity_id=new_dispute_row["id"])
        create_notification(user["id"], "announcement", "Dispute received", "BizHub received your dispute for review.", url_for("features"))
    return redirect(url_for("features"))


@app.route("/tasks/subscription-reminders", methods=["POST"])
def send_subscription_reminders():
    cron_token = os.environ.get("BIZ_HUB_SUBSCRIPTION_CRON_TOKEN", "").strip()
    provided_token = request.headers.get("X-BizHub-Cron-Token", "").strip()
    if not cron_token:
        return {"error": "Subscription reminder job is not configured."}, 503
    if not provided_token or not hmac.compare_digest(provided_token, cron_token):
        return {"error": "Unauthorized."}, 401

    now = datetime.now(timezone.utc)
    end_expired_live_sessions(query_db, now)
    users = query_db(
        """SELECT id, username, role, plan, trial_started_at, subscription_expires_at
        FROM users WHERE role IN ('Vendor', 'Fast Food', 'Delivery Service')
        AND subscription_expires_at IS NOT NULL"""
    ) or []
    sent = 0
    # Ghana uses UTC year-round. Convert explicitly so vendors see their local
    # expiry date and clock time in notifications.
    try:
        from zoneinfo import ZoneInfo
        ghana_tz = ZoneInfo("Africa/Accra")
    except Exception:
        ghana_tz = timezone.utc

    for user in users:
        expires = parse_subscription_expiry(user.get("subscription_expires_at"))
        if not expires:
            continue
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        expires_local = expires.astimezone(ghana_tz)
        now_local = now.astimezone(ghana_tz)
        days_before = (expires_local.date() - now_local.date()).days
        remaining = expires - now
        if remaining <= timedelta(0):
            continue

        # days_before=-1 is a dedicated idempotency marker for the final-hour
        # notice. The cron endpoint should be called every 5-15 minutes so this
        # notice is delivered close to the actual expiry hour.
        reminder_keys = []
        if days_before in {7, 3, 1, 0}:
            reminder_keys.append(days_before)
        if timedelta(0) < remaining <= timedelta(hours=1):
            # Keep the expiry-day notice as well if this is the first run that
            # day; the unique key prevents either notice being repeated.
            reminder_keys.append(-1)
        if not reminder_keys:
            continue

        if not subscription_status(user)["is_premium"]:
            continue

        expiry_date = expires_local.strftime("%d %b %Y")
        expiry_time = expires_local.strftime("%I:%M %p").lstrip("0")
        target = "delivery_subscription" if user["role"] == "Delivery Service" else "subscription"
        for reminder_key in reminder_keys:
            inserted = query_db(
                """INSERT INTO subscription_reminders(user_id, expires_at, days_before, sent_at)
                VALUES (?,?,?,?) ON CONFLICT(user_id, expires_at, days_before) DO NOTHING""",
                (user["id"], user["subscription_expires_at"], reminder_key, now.isoformat()),
            )
            # rowcount is 0 when another worker already recorded this reminder.
            if not inserted:
                continue

            if reminder_key == -1:
                title = "Subscription expires within the next hour"
                message = (
                    f"Your current paid or trial access is due to expire at {expiry_time} Ghana time "
                    f"on {expiry_date}. Renew now from your subscription page to keep your current features."
                )
            elif reminder_key == 0:
                title = "Subscription expires today"
                message = (
                    f"Your paid or trial access expires today, {expiry_date}, at {expiry_time} Ghana time. "
                    "Renew from your subscription page to keep your current features."
                )
            elif reminder_key == 1:
                title = "Subscription expires tomorrow"
                message = (
                    f"Your subscription expires tomorrow, {expiry_date}, at {expiry_time} Ghana time. "
                    "Renew from your subscription page to keep your current features."
                )
            else:
                title = f"Subscription expires in {reminder_key} days"
                message = (
                    f"Your subscription expires on {expiry_date} at {expiry_time} Ghana time. "
                    "Renew from your subscription page to keep your current features."
                )
            create_notification(user["id"], "announcement", title, message, url_for(target))
            sent += 1
    compliance_notices = 0
    compliance_suspensions = 0
    compliance_reactivations = 0
    minimum_items = 2
    warning_grace = timedelta(days=7)
    compliance_reason = "Listing compliance: fewer than two published listings after the 7-day grace period."
    merchants = query_db(
        """SELECT id, username, role, company_name, registered_at, account_status,
                  enforcement_reason
           FROM users
           WHERE role IN ('Vendor', 'Fast Food') AND registered_at IS NOT NULL"""
    ) or []
    for merchant in merchants:
        registered_raw = (merchant.get("registered_at") or "").strip()
        try:
            registered_at = datetime.fromisoformat(registered_raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            logger.warning(
                "Skipping listing-compliance check for user %s: invalid registered_at value",
                merchant.get("id"),
            )
            continue
        if registered_at.tzinfo is None:
            registered_at = registered_at.replace(tzinfo=timezone.utc)
        if now < registered_at + timedelta(hours=24):
            continue

        published = query_db(
            "SELECT COUNT(*) AS count FROM products WHERE seller=? AND status='Available'",
            (merchant["username"],), one=True,
        )
        item_count = int((published or {}).get("count") or 0)
        state = query_db(
            "SELECT warned_at, suspended_at, resolved_at FROM listing_compliance WHERE user_id=?",
            (merchant["id"],), one=True,
        )

        if item_count >= minimum_items:
            if state and state.get("warned_at") and not state.get("resolved_at"):
                query_db(
                    "UPDATE listing_compliance SET resolved_at=? WHERE user_id=?",
                    (now.isoformat(), merchant["id"]),
                )
            if (
                merchant.get("account_status") == "Suspended"
                and (merchant.get("enforcement_reason") or "").startswith("Listing compliance:")
            ):
                query_db(
                    "UPDATE users SET account_status='Active', enforcement_reason=NULL, suspended_until=NULL "
                    "WHERE id=? AND account_status='Suspended' AND enforcement_reason LIKE 'Listing compliance:%'",
                    (merchant["id"],),
                )
                create_notification(
                    merchant["id"], "announcement", "Your BizHub account is active again",
                    "Thank you for publishing at least two items. Your store or kitchen is back on BizHub.",
                    url_for("vendor_profile", username=merchant["username"]),
                    channels=("inapp", "email", "push"),
                )
                compliance_reactivations += 1
            continue

        if not state:
            query_db(
                "INSERT INTO listing_compliance (user_id) VALUES (?) ON CONFLICT(user_id) DO NOTHING",
                (merchant["id"],),
            )
            state = query_db(
                "SELECT warned_at, suspended_at, resolved_at FROM listing_compliance WHERE user_id=?",
                (merchant["id"],), one=True,
            )
        if state and not state.get("warned_at") and not state.get("resolved_at"):
            enforcement_at = now + warning_grace
            create_notification(
                merchant["id"], "announcement", "Action needed: publish two items to keep your store active",
                f"Your {('kitchen' if merchant['role'] == 'Fast Food' else 'store')} has fewer than two published items. "
                f"Please publish at least two items by {enforcement_at.strftime('%d %b %Y')} to keep your BizHub account active. "
                "If you need help, contact BizHub support.",
                url_for("vendor_profile", username=merchant["username"]),
                channels=("inapp", "email", "push"),
            )
            query_db(
                "UPDATE listing_compliance SET warned_at=? WHERE user_id=? AND warned_at IS NULL",
                (now.isoformat(), merchant["id"]),
            )
            compliance_notices += 1
            state["warned_at"] = now.isoformat()

        if not state or not state.get("warned_at") or state.get("resolved_at"):
            continue
        try:
            warned_at = datetime.fromisoformat(state["warned_at"].replace("Z", "+00:00"))
        except (TypeError, ValueError):
            logger.warning("Skipping listing-compliance enforcement for user %s: invalid warned_at value", merchant["id"])
            continue
        if warned_at.tzinfo is None:
            warned_at = warned_at.replace(tzinfo=timezone.utc)
        if now < warned_at + warning_grace:
            continue

        status = merchant.get("account_status") or "Active"
        reason = merchant.get("enforcement_reason") or ""
        if status == "Active":
            query_db(
                "UPDATE users SET account_status='Suspended', enforcement_reason=?, suspended_until=NULL WHERE id=? AND account_status='Active'",
                (compliance_reason, merchant["id"]),
            )
            merchant["account_status"] = "Suspended"
            merchant["enforcement_reason"] = compliance_reason
            compliance_suspensions += 1
            reason = compliance_reason
        if (
            merchant.get("account_status") == "Suspended"
            and reason.startswith("Listing compliance:")
            and not state.get("suspended_at")
        ):
            create_notification(
                merchant["id"], "announcement", "Your BizHub store has been temporarily suspended",
                "Your account was temporarily suspended because it still has fewer than two published items after the seven-day grace period. "
                "Publish two items with BizHub support or contact support to restore your store.",
                url_for("vendor_profile", username=merchant["username"]),
                channels=("inapp", "email", "push"),
            )
            query_db(
                "UPDATE listing_compliance SET suspended_at=? WHERE user_id=? AND suspended_at IS NULL",
                (now.isoformat(), merchant["id"]),
            )

    active_winner = query_db("SELECT spark_id FROM spark_of_week ORDER BY id DESC LIMIT 1", one=True)
    winner_spark_id = int(active_winner["spark_id"]) if active_winner else -1
    expired_sparks = query_db(
        "SELECT id, media_url, media_type FROM sparks WHERE expires_at<=? AND id<>?",
        (now.isoformat(), winner_spark_id),
    ) or []
    for spark in expired_sparks:
        if spark["media_type"] == "video":
            _delete_cloudinary_video_url(spark["media_url"])
        else:
            _delete_cloudinary_image_url(spark["media_url"])
        _delete_local_spark_url(spark["media_url"])
    query_db("DELETE FROM sparks WHERE expires_at<=? AND id<>?", (now.isoformat(), winner_spark_id))
    return {
        "sent": sent,
        "listing_compliance_notices": compliance_notices,
        "listing_compliance_suspensions": compliance_suspensions,
        "listing_compliance_reactivations": compliance_reactivations,
    }


@app.route("/settings/theme", methods=["POST"])
def save_theme_preference():
    """Save only the Day/Night theme, independent of the rest of the settings form."""
    if "username" not in session:
        return jsonify({"success": False, "error": "Please sign in again."}), 401
    account = query_db("SELECT role FROM users WHERE username = ?", (session["username"],), one=True)
    if not account or account.get("role") != "Customer":
        return jsonify({"success": False, "error": "Only customer accounts can change the app theme."}), 403
    payload = request.get_json(silent=True) or {}
    theme = (request.form.get("theme") or payload.get("theme") or "").strip().lower()
    if theme not in ("day", "night"):
        return jsonify({"success": False, "error": "Choose Day or Night."}), 400
    query_db("UPDATE users SET theme = ? WHERE username = ?", (theme, session["username"]))
    session["theme"] = theme
    return jsonify({"success": True, "theme": theme})


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if "username" not in session:
        return redirect(url_for("login"))
    current_username = session["username"]
    user = query_db("SELECT * FROM users WHERE username = ?", (current_username,), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    is_vendor_any = user["role"] in ["Vendor", "Fast Food"]
    try:
        user["business_hours_data"] = _normalize_business_hours(user.get("business_hours"))
    except ValueError:
        logger.warning("Invalid saved working hours for user id %s", user.get("id"))
        user["business_hours_data"] = {}
    vendor_categories = get_vendor_categories(user["id"]) if is_vendor_any else []
    if request.method == "POST":
        form = request.form
        # Partial updates: a field that was not submitted keeps its stored value,
        # so a vendor can change only the theme without touching anything else.
        new_username = form.get("username", "").strip() or current_username
        email = form.get("email", "").strip() or (user["email"] or "")
        whatsapp_number = normalize_whatsapp_number(form.get("whatsapp_number")) or user["whatsapp_number"]
        company_name = (html.escape(form.get("company_name", "").strip()) or None) if "company_name" in form else user["company_name"]
        business_location = (html.escape(form.get("business_location", "").strip()) or None) if "business_location" in form else user["business_location"]
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        # Only customers may change the app theme; every other role keeps its stored value.
        theme = user.get("theme") or "day"
        if user["role"] == "Customer":
            requested_theme = (
                form.get("theme")
                or form.get("theme_mode")
                or form.get("app_theme")
                or ""
            ).strip().lower()
            if requested_theme in ("day", "night"):
                theme = requested_theme
        company_logo = user["company_logo"]
        logo_upload = request.files.get("company_logo")
        catalog_mode = form.get("catalog_mode") or user.get("catalog_mode") or "Focused"
        payout_method = (form.get("payout_method") or user.get("payout_method") or "bank").strip().lower()
        if payout_method not in ("bank", "momo"):
            payout_method = "bank"
        momo_network = (html.escape(form.get("momo_network", "").strip())[:40] or None) if "momo_network" in form else user.get("momo_network")
        momo_type = (form.get("momo_type") or user.get("momo_type") or "personal").strip().lower()
        if momo_type not in ("personal", "merchant"):
            momo_type = "personal"
        momo_number = (re.sub(r"\s+", "", form.get("momo_number", ""))[:30] or None) if "momo_number" in form else user.get("momo_number")
        momo_name = (html.escape(form.get("momo_name", "").strip())[:120] or None) if "momo_name" in form else user.get("momo_name")
        bank_name = (html.escape(form.get("bank_name", "").strip())[:120] or None) if "bank_name" in form else user.get("bank_name")
        bank_account_number = (re.sub(r"\s+", "", form.get("bank_account_number", ""))[:40] or None) if "bank_account_number" in form else user.get("bank_account_number")
        bank_account_name = (html.escape(form.get("bank_account_name", "").strip())[:120] or None) if "bank_account_name" in form else user.get("bank_account_name")
        contact_name = (html.escape(form.get("contact_name", "").strip())[:120] or None) if "contact_name" in form else user.get("contact_name")
        alternate_phone = normalize_whatsapp_number(form.get("alternate_phone")) or user.get("alternate_phone")
        selected_categories = list(dict.fromkeys(
            category for category in form.getlist("vendor_categories")
            if category in VENDOR_CATEGORIES
        )) if "vendor_categories" in form else vendor_categories
        # Partial updates: only validate the username when the user actually changes it.
        if new_username != current_username and not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", new_username):
            return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Username must be 3-40 characters: letters, numbers, _ . -", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
        if new_username != current_username:
            existing = query_db("SELECT id FROM users WHERE username = ?", (new_username,), one=True)
            if existing:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="That username is already taken.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
        if email and ("@" not in email or "." not in email):
            return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Enter a valid email address.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
        # Only reject a number the user actually typed. An empty field must never
        # block an unrelated save such as switching the theme.
        raw_whatsapp = form.get("whatsapp_number")
        if is_vendor_any and raw_whatsapp is not None and raw_whatsapp.strip() and not whatsapp_number:
            return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Enter a valid WhatsApp number, e.g. 024 123 4567.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
        if new_password:
            if not current_password:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Enter current password to change password.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
            if not check_password_hash(user["password_hash"], current_password):
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Current password is incorrect.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
            if len(new_password) < 6:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="New password must be at least 6 characters.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
            if new_password != confirm_password:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="New passwords do not match.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
        if theme not in ("day", "night"):
            theme = "day"
        language = (form.get("language") or user.get("language") or "en").strip().lower()
        if language not in LANGUAGES:
            language = "en"
        if logo_upload and logo_upload.filename:
            new_logo = save_company_logo(logo_upload)
            if not new_logo:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error="Logo must be PNG/JPG/JPEG/WEBP/GIF.", app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
            try:
                if company_logo:
                    old_path = os.path.join(app.config["UPLOAD_FOLDER"], company_logo)
                    if os.path.exists(old_path):
                        os.remove(old_path)
            except:
                pass
            company_logo = new_logo
        if user["role"] == "Delivery Service":
            # Delivery service profile fields are also reflected in its public service card.
            # Delivery partners collect delivery fees on MoMo or a bank account and
            # pay subscription fees by card, so their payout details are kept.
            catalog_mode = None
            selected_categories = []
            company_logo = None
        elif not is_vendor_any:
            company_name = None
            business_location = None
            whatsapp_number = None
            catalog_mode = None
            selected_categories = []
            company_logo = None
            momo_network = momo_number = momo_name = None
            payout_method = None
        elif catalog_mode not in ("Variety", "Focused"):
            catalog_mode = user.get("catalog_mode") or "Focused"
        if is_vendor_any and not selected_categories:
            selected_categories = vendor_categories
        password_hash = generate_password_hash(new_password) if new_password else user["password_hash"]
# --- BIZHUB FIX: Save working hours from settings (real, not fake) ---
        business_hours_json = user.get("business_hours") or "{}"
        if is_vendor_any:
            try:
                # Prefer explicit day/time fields; otherwise accept the serialized settings value.
                if request.form.getlist("open_days") or any(request.form.get(f"hours_{d}_open") for d in BUSINESS_DAYS):
                    bh = _business_hours_from_form(request.form, require_open_day=False)
                    business_hours_json = json.dumps(bh)
                elif request.form.get("business_hours_json"):
                    bh = _normalize_business_hours(json.loads(request.form.get("business_hours_json")), require_open_day=False)
                    business_hours_json = json.dumps(bh)
            except ValueError as e:
                return render_template("settings.html", user=user, subscription=subscription_status(user), vendor_categories=vendor_categories, vendor_category_options=VENDOR_CATEGORIES, product_categories=PRODUCT_CATEGORIES, settings_error=str(e), app_theme=user.get("theme") or "day", can_change_theme=user.get("role") == "Customer", coverage=vendor_coverage(user), ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES, towns_map=GHANA_REGIONS, towns_for=towns_for)
            except Exception:
                pass
        query_db(
            "UPDATE users SET username = ?, email = ?, password_hash = ?, company_name = ?, whatsapp_number = ?, catalog_mode = ?, company_logo = ?, business_location = ?, theme = ?, language = ?, business_hours = ?, momo_number = ?, momo_name = ?, momo_network = ?, momo_type = ?, payout_method = ?, bank_name = ?, bank_account_number = ?, bank_account_name = ?, contact_name = ?, alternate_phone = ? WHERE id = ?",
            (new_username, email, password_hash, company_name, whatsapp_number, catalog_mode, company_logo, business_location, theme, language, business_hours_json, momo_number, momo_name, momo_network, momo_type, payout_method, bank_name, bank_account_number, bank_account_name, contact_name, alternate_phone, user["id"])
        )
        if is_vendor_any:
            subaccount_bank_code = ""
            subaccount_account = ""
            if payout_method == "bank" and bank_name and bank_account_number:
                subaccount_bank_code = _resolve_paystack_bank_code(bank_name)
                subaccount_account = bank_account_number
            elif payout_method == "momo" and momo_network and momo_number:
                subaccount_bank_code = _resolve_paystack_bank_code(momo_network)
                subaccount_account = momo_number
            if subaccount_bank_code and subaccount_account:
                try:
                    create_paystack_subaccount_for_vendor(user["id"], subaccount_bank_code, subaccount_account)
                except Exception as exc:
                    logger.info("Could not sync Paystack subaccount for vendor %s: %s", user["id"], exc)
        if user["role"] in ["Vendor", "Fast Food"] and "order_coverage" in form:
            coverage_mode = (form.get("order_coverage") or "own_area").strip().lower()
            if coverage_mode not in COVERAGE_LABELS:
                coverage_mode = "own_area"
            coverage_towns = [t.strip() for t in (form.get("order_towns") or "").split(",") if t.strip()]
            coverage_regions = [r.strip() for r in (form.get("order_regions") or "").split(",") if r.strip() in GHANA_REGIONS]
            if coverage_mode == "selected" and not coverage_towns:
                coverage_mode = "own_area"
            if coverage_mode != "selected":
                coverage_towns, coverage_regions = [], []
            query_db(
                "UPDATE users SET order_coverage = ?, order_regions = ?, order_towns = ? WHERE id = ?",
                (coverage_mode,
                 json.dumps(coverage_regions) if coverage_mode == "selected" else None,
                 json.dumps(coverage_towns) if coverage_mode == "selected" else None,
                 user["id"]),
            )
        if user["role"] == "Customer" and ("delivery_region" in form or "delivery_town" in form):
            delivery_region = (form.get("delivery_region") or "").strip()
            delivery_town = (form.get("delivery_town") or "").strip()
            if delivery_region and delivery_region not in GHANA_REGIONS:
                delivery_region = ""
            if delivery_town and delivery_region and delivery_town not in towns_for(delivery_region):
                delivery_town = ""
            query_db(
                "UPDATE users SET delivery_region = ?, delivery_town = ? WHERE id = ?",
                (delivery_region or None, delivery_town or None, user["id"]),
            )
        if user["role"] == "Delivery Service":
            delivery_service = get_delivery_service(user["id"])
            if delivery_service:
                payment_note = (html.escape(form.get("payment_note", "").strip())[:240] or None) if "payment_note" in form else delivery_service.get("payment_note")
                query_db(
                    "UPDATE delivery_services SET service_name = ?, operating_location = ?, phone_number = ?, "
                    "contact_name = ?, alternate_phone = ?, momo_network = ?, momo_number = ?, momo_name = ?, "
                    "momo_type = ?, payout_method = ?, bank_name = ?, bank_account_number = ?, bank_account_name = ?, "
                    "payment_note = ?, updated_at = ? WHERE user_id = ?",
                    (
                        company_name or new_username,
                        business_location or delivery_service.get("operating_location") or "",
                        whatsapp_number or delivery_service.get("phone_number") or "",
                        contact_name, alternate_phone, momo_network, momo_number, momo_name, momo_type,
                        payout_method, bank_name, bank_account_number, bank_account_name, payment_note,
                        datetime.now(timezone.utc).isoformat(), user["id"],
                    )
                )
        if new_username != current_username:
            for q in [
                "UPDATE products SET seller = ? WHERE seller = ?",
                "UPDATE order_items SET seller = ? WHERE seller = ?",
                "UPDATE orders SET customer_username = ? WHERE customer_username = ?",
                "UPDATE financial_ledger SET username = ? WHERE username = ?",
                "UPDATE vendor_notifications SET customer_username = ? WHERE customer_username = ?",
                "UPDATE promotions SET vendor_username = ? WHERE vendor_username = ?",
                "UPDATE cart_history SET seller = ? WHERE seller = ?",
            ]:
                try:
                    query_db(q, (new_username, current_username))
                except:
                    pass
        query_db("DELETE FROM vendor_categories WHERE user_id = ?", (user["id"],))
        for category in selected_categories:
            query_db("INSERT INTO vendor_categories (user_id, category) VALUES (?, ?)", (user["id"], category))
        session["username"] = new_username
        session["email"] = email
        session["company_name"] = company_name
        session["business_location"] = business_location
        session["whatsapp_number"] = whatsapp_number
        session["theme"] = theme
        session["language"] = language
        if new_password:
            return redirect(url_for("settings", updated="1", password_changed="1"))
        return redirect(url_for("settings", updated="1"))
    subscriber_type = (
        "delivery" if user.get("role") == "Delivery Service"
        else "vendor" if user.get("role") in ("Vendor", "Fast Food")
        else None
    )
    billing_subscription = query_db(
        "SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type=? "
        "ORDER BY id DESC LIMIT 1",
        (user["id"], subscriber_type), one=True,
    ) if subscriber_type else None
    payment_card = query_db(
        "SELECT card_last4, card_brand, status, auto_deduct FROM tozots_hive_subscriptions "
        "WHERE subscriber_id=? AND subscriber_type=? "
        "AND COALESCE(card_last4,'') <> '' ORDER BY id DESC LIMIT 1",
        (user["id"], subscriber_type), one=True,
    ) if subscriber_type else None
    return render_template(
        "settings.html",
        user=user,
        subscription=subscription_status(user),
        vendor_categories=vendor_categories,
        vendor_category_options=VENDOR_CATEGORIES,
        product_categories=PRODUCT_CATEGORIES,
        app_theme=user.get("theme") or session.get("theme") or "day",
        can_change_theme=user.get("role") == "Customer",
        coverage=vendor_coverage(user),
        ghana_regions=GHANA_REGIONS,
        region_names=REGION_NAMES,
        towns_map=GHANA_REGIONS,
        towns_for=towns_for,
        delivery_request_usage=delivery_request_usage(user) if user.get("role") == "Delivery Service" else 0,
        billing_subscription=billing_subscription,
        hours_summary=_business_hours_summary(user.get("business_hours_data") or {}),
        delivery_service=get_delivery_service(user["id"]) if user.get("role") == "Delivery Service" else None,
        payment_card=payment_card,
        updated=request.args.get("updated") == "1"
    )


@app.route("/settings/toggle-auto-renew", methods=["POST"])
def toggle_auto_renew():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    subscriber_type = (
        "delivery" if user.get("role") == "Delivery Service"
        else "vendor" if user.get("role") in ("Vendor", "Fast Food")
        else None
    )
    target = "delivery_subscription" if subscriber_type == "delivery" else "subscription"
    if not subscriber_type:
        return redirect(url_for("home"))
    sub = query_db(
        "SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? "
        "AND subscriber_type=? ORDER BY id DESC LIMIT 1",
        (user["id"], subscriber_type), one=True,
    )
    if not sub or not sub.get("paystack_subscription_code") or not sub.get("paystack_email_token"):
        return redirect(url_for(target, error="Complete a card recurring checkout first. Manual MoMo payments cannot auto-renew."))
    currently_on = bool(sub.get("auto_deduct"))
    endpoint = "/subscription/disable" if currently_on else "/subscription/enable"
    try:
        _paystack_api("POST", endpoint, {
            "code": sub["paystack_subscription_code"],
            "token": sub["paystack_email_token"],
        })
    except Exception as exc:
        logger.warning("Paystack auto-renew change failed for user %s: %s", user["id"], exc)
        return redirect(url_for(target, error="Paystack could not update auto-renew. Please try again."))
    new_value = 0 if currently_on else 1
    new_status = "Active" if new_value else "Non-renewing"
    query_db("UPDATE tozots_hive_subscriptions SET auto_deduct=?, status=?, payment_method=?, updated_at=? WHERE id=?",
             (new_value, new_status, "card" if new_value else (sub.get("payment_method") or "momo"),
              datetime.now(timezone.utc).isoformat(), sub["id"]))
    return redirect(url_for(target, success="Automatic card renewal enabled." if new_value else "Automatic renewal turned off. Your paid access remains until its expiry date."))


@app.route("/settings/manage-subscription-card")
def manage_subscription_card():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id, role FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    subscriber_type = (
        "delivery" if user.get("role") == "Delivery Service"
        else "vendor" if user.get("role") in ("Vendor", "Fast Food")
        else None
    )
    target = "delivery_subscription" if subscriber_type == "delivery" else "subscription"
    if not subscriber_type:
        return redirect(url_for("home"))
    sub = query_db(
        "SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type=? "
        "AND paystack_subscription_code<>'' ORDER BY id DESC LIMIT 1",
        (user["id"], subscriber_type), one=True,
    )
    if not sub:
        return redirect(url_for(target, error="There is no saved recurring card to manage yet."))
    try:
        data = _paystack_api("GET", f"/subscription/{quote(sub['paystack_subscription_code'], safe='')}/manage/link/")
        link = data.get("link")
        if not link:
            raise RuntimeError("Paystack did not return a card-management link.")
        return redirect(link)
    except Exception as exc:
        logger.warning("Paystack card-management link failed for user %s: %s", user["id"], exc)
        return redirect(url_for(target, error="Could not open Paystack card management. Please try again."))


@app.route("/settings/switch-subscription-to-momo", methods=["POST"])
def switch_subscription_to_momo():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    subscriber_type = (
        "delivery" if user.get("role") == "Delivery Service"
        else "vendor" if user.get("role") in ("Vendor", "Fast Food")
        else None
    )
    target = "delivery_subscription" if subscriber_type == "delivery" else "subscription"
    if not subscriber_type:
        return redirect(url_for("home"))
    sub = query_db(
        "SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type=? "
        "ORDER BY id DESC LIMIT 1",
        (user["id"], subscriber_type), one=True,
    )
    if not sub:
        return redirect(url_for(target, error="No subscription is linked to this account."))
    if sub.get("auto_deduct") and sub.get("paystack_subscription_code") and sub.get("paystack_email_token"):
        try:
            _paystack_api("POST", "/subscription/disable", {
                "code": sub["paystack_subscription_code"],
                "token": sub["paystack_email_token"],
            })
        except Exception as exc:
            logger.warning("Paystack disable failed for user %s: %s", user["id"], exc)
            return redirect(url_for(target, error="Paystack could not stop the card renewal. Please try again."))
    query_db(
        "UPDATE tozots_hive_subscriptions SET auto_deduct=0, status='Non-renewing', "
        "payment_method='momo', updated_at=? WHERE id=?",
        (datetime.now(timezone.utc).isoformat(), sub["id"]),
    )
    return redirect(url_for(target, success="Card renewal stopped. Your paid access remains until expiry; renew manually with Mobile Money."))


# ==========================================================================
# 👑 UPDATED LOGIN ROUTE METHOD (ISOLATES DELIVERY CRASH LABELS)
# ==========================================================================
@app.route("/login", methods=["GET", "POST"])
def login():
    """FIXED: Handles username OR email login for all roles including Delivery Service."""
    if request.method == "POST":
        # FIX 1: Robust detection - check both field names, allow email
        # The delivery form used to submit a hidden delivery_login_user="1" flag
        # alongside the real username, so .get() returned "1" and every correct
        # password was rejected. Take the last non-flag value instead.
        _delivery_values = [
            v.strip() for v in request.form.getlist("delivery_login_user")
            if v and v.strip() and v.strip().lower() not in {"1", "true", "yes", "on"}
        ]
        delivery_user = _delivery_values[-1] if _delivery_values else ""
        delivery_pass = request.form.get("delivery_login_pass") or ""
        normal_user = (request.form.get("login_user") or request.form.get("username") or "").strip()
        normal_pass = request.form.get("login_pass") or request.form.get("password") or ""
        
        # SAFE: If both fields filled, check referrer - prefer normal login unless delivery form explicitly used
        # Trim both to prevent spaces causing false invalid
        delivery_user = delivery_user.strip()
        normal_user = normal_user.strip()
        if delivery_user and not normal_user:
            username = delivery_user
            password = delivery_pass
            is_delivery_login = True
        elif delivery_user and normal_user and len(delivery_user) > len(normal_user):
            # Both filled - likely autofill, prefer normal
            username = normal_user
            password = normal_pass
            is_delivery_login = False
        elif delivery_user and normal_user:
            username = normal_user
            password = normal_pass
            is_delivery_login = False
        else:
            username = normal_user or delivery_user
            password = normal_pass or delivery_pass
            is_delivery_login = bool(delivery_user and not normal_user)
        
        # FIX 1: Allow login with username OR email (case-insensitive for username)
        user = query_db("SELECT * FROM users WHERE lower(username) = lower(?) OR lower(email) = lower(?)", (username, username), one=True)
        
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["username"] = user["username"]
            session["email"] = user["email"]
            session["role"] = user["role"]
            session["seller_type"] = user["seller_type"]
            session["company_name"] = user["company_name"]
            session["business_location"] = user.get("business_location")
            session["whatsapp_number"] = user["whatsapp_number"]
            session["theme"] = user["theme"] or "day"
            
            if user["role"] == "Delivery Service":
                return redirect(url_for("delivery_dashboard"))
            elif user["role"] in ["Vendor", "Fast Food"]:
                return redirect(url_for("vendor_profile", username=user["username"]))
            else:
                return redirect(url_for("home"))
        else:
            # 🚨 FIX: Diverts credential log mistakes into the specific screen dashboard nodes
            if is_delivery_login:
                return render_template("login.html", delivery_login_error="Wrong username or password.", ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES)
            else:
                return render_template("login.html", login_error="Wrong username or password.", ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES)
            
    return render_template("login.html", ghana_regions=GHANA_REGIONS, region_names=REGION_NAMES)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    reset_error = None
    reset_success = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email or "@" not in email:
            reset_error = "Enter a valid email address."
        else:
            user = query_db("SELECT * FROM users WHERE lower(email) = lower(?)", (email,), one=True)
            if not user:
                    reset_success = f"If an account exists for {email}, we've sent a reset link."
            else:
                if user.get("account_status") in ("Suspended", "Terminated"):
                    reset_error = "This account is suspended."
                else:
                    token = secrets.token_urlsafe(32)
                    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
                    query_db("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (user["id"],))
                    query_db("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?, ?, ?)", (user["id"], token, expires_at))
                    reset_link = url_for("reset_credentials", token=token, _external=True)
                    sent = send_password_reset_email(user, reset_link)
                    if sent:
                        reset_success = f"If an account exists for {email}, a reset link was sent. Check inbox and spam; it expires in 60 minutes. If it does not arrive, contact support@bizhubmarket.shop."
                    else:
                        reset_success = f"If an account exists for {email}, a reset link was requested. Check inbox and spam; if it does not arrive, contact support@bizhubmarket.shop."
    return render_template("forgot_password.html", reset_error=reset_error, reset_success=reset_success, app_theme=session.get("theme") or "day")


@app.route("/reset-credentials/<token>", methods=["GET", "POST"])
@app.route("/reset-password/<token>", methods=["GET", "POST"])
@app.route("/reset-password", methods=["GET", "POST"])
def reset_credentials(token=None):
    if not token:
        token = request.args.get("token", "").strip()
    reset = valid_reset_token(token) if token else None
    if not reset:
        return render_template("reset_credentials.html", reset_error="Link invalid/expired (60 min). Request new one.", token=None, app_theme=session.get("theme") or "day")
    user = query_db("SELECT * FROM users WHERE id = ?", (reset["user_id"],), one=True)
    if not user:
        return render_template("reset_credentials.html", reset_error="Account not found.", token=None, app_theme=session.get("theme") or "day")
    reset_expires_at = reset.get("expires_at")
    if request.method == "POST":
        new_username = request.form.get("username", "").strip() or user["username"]
        new_password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        if not new_username or not new_password:
            return render_template("reset_credentials.html", reset_error="Username and password required.", token=token, user=user, reset_expires_at=reset_expires_at, app_theme=session.get("theme") or "day")
        if len(new_password) < 6:
            return render_template("reset_credentials.html", reset_error="Password min 6 chars.", token=token, user=user, reset_expires_at=reset_expires_at, app_theme=session.get("theme") or "day")
        if new_password != confirm_password:
            return render_template("reset_credentials.html", reset_error="Passwords don't match.", token=token, user=user, reset_expires_at=reset_expires_at, app_theme=session.get("theme") or "day")
        query_db("UPDATE users SET username = ?, password_hash = ? WHERE id = ?", (new_username, generate_password_hash(new_password), user["id"]))
        query_db("UPDATE password_resets SET used = 1 WHERE token = ?", (token,))
        query_db("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (user["id"],))
        session.clear()
        session["username"] = new_username
        session["email"] = user["email"]
        session["role"] = user["role"]
        session["theme"] = user.get("theme") or "day"
        if user["role"] == "Delivery Service":
            return redirect(url_for("delivery_dashboard"))
        elif user["role"] in ["Vendor", "Fast Food"]:
            return redirect(url_for("vendor_profile", username=new_username))
        else:
            return redirect(url_for("home"))
    return render_template("reset_credentials.html", token=token, user=user, reset_expires_at=reset_expires_at, app_theme=session.get("theme") or "day")


@app.route("/register", methods=["GET", "POST"])
def register():
    """Handles multi-tier merchant registrations, configuring complementary trials securely."""
    if request.method == "POST":
        username = request.form.get("reg_user", "").strip()
        email = request.form.get("reg_email", "").strip()
        password = request.form.get("reg_pass", "")
        submitted_role = request.form.get("role", "").strip()
        role_aliases = {"customer": "Customer", "vendor": "Vendor", "general store": "Vendor", "store": "Vendor", "general vendor": "Vendor", "fast food": "Fast Food", "kitchen": "Fast Food", "delivery service": "Delivery Service"}
        submitted_raw = submitted_role.strip()
        role = role_aliases.get(submitted_raw.lower(), submitted_raw)
        if role not in ("Customer", "Vendor", "Fast Food", "Delivery Service"):
            if "food" in submitted_raw.lower() or "kitchen" in submitted_raw.lower():
                role = "Fast Food"
            else:
                role = "Vendor"
        
        if not username or not email or not password:
            return render_template("login.html", reg_error="Username, email, and password are required.")
        if role == "Delivery Service":
            return redirect(url_for("delivery_register"))
            
        seller_type = request.form.get("seller_type", "Individual")
        catalog_mode = request.form.get("catalog_mode", "Focused")
        selected_categories = [category for category in request.form.getlist("vendor_categories") if category in VENDOR_CATEGORIES]
        company_name = request.form.get("company_name", "").strip() or None
        business_location = request.form.get("business_location", "").strip() or None
        whatsapp_number = normalize_whatsapp_number(request.form.get("whatsapp_number"))
        payout_method = (request.form.get("payout_method") or "").strip().lower()
        if payout_method not in ("bank", "momo"):
            payout_method = "momo" if request.form.get("momo_number") else "bank"
        bank_name = html.escape(request.form.get("bank_name", "").strip()) or None
        bank_account_number = re.sub(r"\s+", "", request.form.get("bank_account_number", ""))[:40] or None
        bank_account_name = html.escape(request.form.get("bank_account_name", "").strip()) or None
        momo_network = html.escape(request.form.get("momo_network", "").strip())[:40] or None
        momo_type = (request.form.get("momo_type") or "personal").strip().lower()
        if momo_type not in ("personal", "merchant"):
            momo_type = "personal"
        momo_number = re.sub(r"\s+", "", request.form.get("momo_number", ""))[:30] or None
        momo_name = html.escape(request.form.get("momo_name", "").strip())[:120] or None
        business_hours = {}
        if role in ("Vendor", "Fast Food"):
            try:
                business_hours = _business_hours_from_form(request.form)
            except ValueError as exc:
                return render_template("login.html", reg_error=str(exc))
        
        logo_upload = request.files.get("company_logo")
        company_logo_filename = None
        if logo_upload and logo_upload.filename:
            company_logo_filename = save_company_logo(logo_upload)
        
        if role == "Fast Food":
            seller_type = "Fast Food"
            catalog_mode = "Focused"
            selected_categories = ["Fast Food"]
        elif role == "Vendor" and seller_type == "Individual":
            company_name = None
        elif role == "Customer":
            seller_type = "Individual"
            company_name = None
            business_location = request.form.get("customer_location", "").strip() or "Accra"
            whatsapp_number = None
            catalog_mode = None
            selected_categories = []
            company_logo_filename = None
            bank_name = bank_account_number = bank_account_name = None
            momo_network = momo_number = momo_name = None
            
        if role in ["Vendor", "Fast Food"] and not whatsapp_number:
            return render_template("login.html", reg_error="Merchant and Fast Food vendor accounts need a compulsory WhatsApp number to receive order tallies.")
        if role in ["Vendor", "Fast Food"] and payout_method == "momo":
            if momo_number and not momo_network:
                return render_template("login.html", reg_error="Choose the Mobile Money network for that number.")
            if momo_network and not momo_number:
                return render_template("login.html", reg_error="Enter the Mobile Money number for the selected network.")
        if role == "Vendor" and (catalog_mode not in ("Variety", "Focused") or not selected_categories):
            return render_template("login.html", reg_error="Choose a product range and select at least one category.")
            
        try:
            hashed_pwd = generate_password_hash(password)
            trial_started_at = datetime.now(timezone.utc)
            trial_expires_at = trial_started_at + timedelta(days=60)
            user_plan = "super" if role in ["Vendor", "Fast Food"] else "basic"
            
            # SAFE: Use query_db which respects persistent disk /data/marketplace.db
            coverage_mode = (request.form.get("order_coverage") or "own_area").strip().lower()
            if coverage_mode not in COVERAGE_LABELS:
                coverage_mode = "own_area"
            coverage_towns = [t.strip() for t in (request.form.get("order_towns") or "").split(",") if t.strip()]
            coverage_regions = [r.strip() for r in (request.form.get("order_regions") or "").split(",") if r.strip() in GHANA_REGIONS]
            if coverage_mode == "selected" and not coverage_towns:
                coverage_mode = "own_area"
            if coverage_mode != "selected":
                coverage_towns, coverage_regions = [], []
            coverage_regions_json = json.dumps(coverage_regions) if coverage_mode == "selected" else None
            coverage_towns_json = json.dumps(coverage_towns) if coverage_mode == "selected" else None
            if role not in ["Vendor", "Fast Food"]:
                coverage_mode, coverage_regions_json, coverage_towns_json = "all_ghana", None, None

            query_db(
                "INSERT INTO users (username, email, password_hash, role, seller_type, company_name, whatsapp_number, plan, trial_started_at, subscription_expires_at, catalog_mode, company_logo, business_location, registered_at, business_hours, bank_name, bank_account_number, bank_account_name, momo_number, momo_name, momo_network, momo_type, payout_method, order_coverage, order_regions, order_towns) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (username, email, hashed_pwd, role, seller_type, company_name, whatsapp_number, user_plan, trial_started_at.isoformat() if role in ["Vendor", "Fast Food"] else None, trial_expires_at.isoformat() if role in ["Vendor", "Fast Food"] else None, catalog_mode, company_logo_filename, business_location, datetime.now(timezone.utc).isoformat(), json.dumps(business_hours), bank_name if role in ["Vendor", "Fast Food"] else None, bank_account_number if role in ["Vendor", "Fast Food"] else None, bank_account_name if role in ["Vendor", "Fast Food"] else None, momo_number if role in ["Vendor", "Fast Food"] else None, momo_name if role in ["Vendor", "Fast Food"] else None, momo_network if role in ["Vendor", "Fast Food"] else None, momo_type if role in ["Vendor", "Fast Food"] else None, payout_method if role in ["Vendor", "Fast Food"] else None, coverage_mode, coverage_regions_json, coverage_towns_json)
            )
            inserted = query_db("SELECT id FROM users WHERE username=?", (username,), one=True)
            inserted_id = inserted["id"] if inserted else None
            if inserted_id and role in ["Vendor", "Fast Food"]:
                subaccount_bank_code = ""
                subaccount_account = ""
                if payout_method == "bank" and bank_name and bank_account_number:
                    subaccount_bank_code = _resolve_paystack_bank_code(bank_name)
                    subaccount_account = bank_account_number
                elif payout_method == "momo" and momo_network and momo_number:
                    subaccount_bank_code = _resolve_paystack_bank_code(momo_network)
                    subaccount_account = momo_number
                if subaccount_bank_code and subaccount_account:
                    try:
                        create_paystack_subaccount_for_vendor(inserted_id, subaccount_bank_code, subaccount_account)
                    except Exception as exc:
                        logger.info("Could not create Paystack subaccount for new vendor %s: %s", inserted_id, exc)
            if inserted_id:
                # A guest who checked out with this phone or email keeps their history.
                guest_keys = []
                digits = normalize_whatsapp_number(whatsapp_number)
                if digits:
                    guest_keys.append(f"guest_{digits}")
                if email:
                    prior = query_db(
                        "SELECT username FROM users WHERE username LIKE 'guest_%' AND lower(email) = ?",
                        (email.lower(),), one=True,
                    )
                    if prior:
                        guest_keys.append(prior["username"])
                for guest_key in dict.fromkeys(guest_keys):
                    merge_guest_account(guest_key, inserted_id, username)
            if inserted_id and selected_categories:
                for cat in selected_categories:
                    try:
                        query_db("INSERT OR IGNORE INTO vendor_categories (user_id, category) VALUES (?, ?)", (inserted_id, cat))
                    except:
                        pass
                    
            session.clear()
            # The guest name has now been claimed by a real account; drop the
            # prefill so a later unrelated signup does not inherit it.
            session.pop("guest_prefill_username", None)
            session["username"] = username
            session["email"] = email
            session["role"] = role
            session["seller_type"] = seller_type
            session["company_name"] = company_name
            session["business_location"] = business_location
            session["whatsapp_number"] = whatsapp_number
            session["theme"] = "day"
            session["welcome_message"] = True
            if role in ["Vendor", "Fast Food"]:
                return redirect(url_for("vendor_profile", username=username))
            return redirect(url_for("home"))
            
        except sqlite3.IntegrityError:
            return render_template("login.html", reg_error="Username is already taken.")
            
    return redirect(url_for("login"))


@app.route("/logout")
def logout():
    """👑 CORE ROLE-ADAPTIVE LOGOUT GATEWAY: Safely distinguishes admin sessions from normal store users."""
    # 🕵️‍♂️ Check who is logging out before we clear cookies out of memory
    is_admin_session = bool(session.get("is_admin") == True or session.get("role") == "Admin")
    
    # Securely wipe out active session parameters, cart arrays, and state tokens
    session.clear()
    session.modified = True
    
    # 🚀 ADAPTIVE DIRECTION MATRIX: Directs administrators to admin login, and vendors/customers to standard login!
    if is_admin_session:
        return redirect(url_for("admin_login"))
    else:
        return redirect(url_for("login"))


@app.route("/cron/media-cleanup", methods=["GET", "POST"])
def cron_media_cleanup():
    """Scheduled cleanup for expired Sparks and live replays.

    Protect it with BIZHUB_CRON_TOKEN and call it from any cron service:
    /cron/media-cleanup?token=...
    """
    token = os.environ.get("BIZHUB_CRON_TOKEN", "").strip()
    supplied = request.headers.get("X-Cron-Token") or request.args.get("token") or ""
    if token:
        if not secrets.compare_digest(str(supplied), token):
            return {"error": "Unauthorized"}, 401
    elif not is_admin():
        return {"error": "Unauthorized"}, 401
    now = datetime.now(timezone.utc)
    sparks = _purge_expired_sparks(now)
    replays = _purge_expired_live_replays(now)
    return {"success": True, "sparks": sparks, "live_replays_deleted": replays}


@app.route("/health/static")
def health_static():
    """Report whether the static folder and the referenced media actually exist."""
    if not is_admin():
        return {"error": "Not admin"}, 403
    import os
    root = os.path.join(app.root_path, "static")
    uploads = os.path.join(root, "uploads")

    def info(path):
        if not os.path.isdir(path):
            return {"exists": False, "files": 0, "sample": []}
        names = sorted(os.listdir(path))
        return {"exists": True, "files": len(names), "sample": names[:10]}

    required = [
        "uploads/bizhub-app-icon.png",
        "uploads/tozots-glass-logo.png",
        "manifest.webmanifest",
    ]
    return {
        "static_dir": root,
        "static": info(root),
        "uploads": info(uploads),
        "required_missing": [r for r in required if not os.path.exists(os.path.join(root, r))],
    }


@app.route("/firebase-messaging-sw.js")
def firebase_messaging_sw():
    firebase_config_json = os.environ.get("FIREBASE_CONFIG_JSON","")
    vapid_key = os.environ.get("FIREBASE_VAPID_KEY","") or os.environ.get("VAPID_PUBLIC_KEY","")
    sw_js = f"""
    importScripts('https://www.gstatic.com/firebasejs/9.22.0/firebase-app-compat.js');
    importScripts('https://www.gstatic.com/firebasejs/9.22.0/firebase-messaging-compat.js');
    const firebaseConfig = {firebase_config_json if firebase_config_json else 'null'};
    if (firebaseConfig) {{
        try {{
            firebase.initializeApp(firebaseConfig);
            const messaging = firebase.messaging();
            messaging.onBackgroundMessage((payload) => {{
                const title = payload.notification ? payload.notification.title : 'TOZOTS Hive';
                const body = payload.notification ? payload.notification.body : 'Money dropped in!';
                const isEmergency = title.includes('Emergency') || title.includes('🚨');
                self.registration.showNotification(title, {{
                    body: body,
                    icon: '/static/uploads/bizhub-app-icon.png',
                    vibrate: isEmergency ? [500,200,500,200,1000] : [200,100,200],
                    data: {{url: '/tozots/hive'}},
                    requireInteraction: isEmergency
                }});
            }});
        }} catch(e) {{ console.error(e); }}
    }}
    self.addEventListener('push', event => {{
        let data = {{title: 'TOZOTS Hive', body: 'Money dropped in!'}};
        try {{ if(event.data) data = event.data.json(); }} catch(e) {{ data = {{title: 'TOZOTS Hive', body: event.data ? event.data.text() : 'Money dropped in!'}}; }}
        const isEmergency = data.title.includes('Emergency') || data.title.includes('🚨');
        event.waitUntil(self.registration.showNotification(data.title, {{
            body: data.body,
            icon: data.icon || '/static/uploads/bizhub-app-icon.png',
            vibrate: isEmergency ? [500,200,500,200,1000] : [200,100,200],
            data: data.data || {{url: '/tozots/hive'}},
            requireInteraction: isEmergency
        }}));
    }});
    self.addEventListener('notificationclick', event => {{
        event.notification.close();
        event.waitUntil(clients.openWindow(event.notification.data.url || '/tozots/hive'));
    }});
    """
    return Response(sw_js, mimetype="application/javascript")


@app.route("/media/thumb/<path:filename>")
def media_thumb(filename):
    """Serve a cached WebP thumbnail for a local upload.

    Spark grids used to pull the original 3-8 MB phone photo for every card,
    which is why a spark took a minute to appear. This resizes once, caches the
    result on disk and serves it with a long max-age afterwards.
    """
    width = request.args.get("w", 420, type=int)
    width = max(80, min(width, 1600))
    uploads = os.path.abspath(os.path.join(app.static_folder, "uploads"))
    source = os.path.abspath(os.path.join(uploads, filename))
    if not source.startswith(uploads + os.sep) or not os.path.isfile(source):
        return "", 404
    thumb_dir = os.path.join(uploads, ".thumbs")
    try:
        os.makedirs(thumb_dir, exist_ok=True)
    except Exception:
        return send_from_directory(uploads, filename)
    stem = os.path.splitext(filename)[0].replace(os.sep, "_").replace("/", "_")
    target_name = "%s-%d.webp" % (stem, width)
    target = os.path.join(thumb_dir, target_name)
    try:
        if not os.path.isfile(target) or os.path.getmtime(target) < os.path.getmtime(source):
            from PIL import Image
            with Image.open(source) as img:
                img = img.convert("RGB")
                if img.width > width:
                    height = max(1, int(img.height * (width / float(img.width))))
                    img = img.resize((width, height), Image.LANCZOS)
                img.save(target, "WEBP", quality=78, method=4)
        return send_from_directory(thumb_dir, target_name, max_age=604800)
    except Exception:
        logger.exception("Thumbnail generation failed for %s", filename)
        return send_from_directory(uploads, filename)


# ==========================================================================
# Video streaming with correct HTTP Range handling
# ==========================================================================
# The old handler answered 416 Range Not Satisfiable whenever the browser's
# byte range did not line up with the file on disk (a trimmed or re-encoded
# upload, a stale Content-Length, a suffix range such as "bytes=-500" or an
# open-ended "bytes=0-"). Chrome then aborts playback, so the video looked
# broken. This handler understands every range form, clamps the end offset,
# and — when a range truly cannot be satisfied — falls back to the full file
# with 200 instead of 416, which every browser plays.

import mimetypes
import urllib.parse

from werkzeug.http import http_date, parse_range_header

_VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".ogg": "video/ogg",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
}


def _bh_media_roots():
    """Directories a streamed video may live in, most specific first."""
    static_folder = app.static_folder or os.path.join(app.root_path, "static")
    roots = [os.path.join(static_folder, "uploads"), static_folder]
    extra = (os.environ.get("BIZHUB_MEDIA_ROOT") or "").strip()
    if extra:
        roots.insert(0, extra)
    return [os.path.abspath(root) for root in roots if root]


def _bh_resolve_media_path(filename):
    """Map a URL filename to a real file, refusing anything outside the roots."""
    raw = urllib.parse.unquote(str(filename or "")).replace("\\", "/").strip().lstrip("/")
    if not raw or ".." in raw.split("/"):
        return None
    for root in _bh_media_roots():
        candidate = os.path.abspath(os.path.join(root, raw))
        if candidate != root and not candidate.startswith(root + os.sep):
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def _bh_video_mimetype(path):
    ext = os.path.splitext(path)[1].lower()
    return _VIDEO_MIME_TYPES.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def _bh_iter_file(path, start, length, chunk_size=64 * 1024):
    """Yield exactly ``length`` bytes from ``start`` without loading the file."""
    with open(path, "rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _bh_stream_video(filename=None, **kwargs):
    """Serve a local video with full byte-range support.

    ``werkzeug.parse_range_header`` understands ``bytes=0-``, ``bytes=0-499``
    and ``bytes=-500``; ``range_for_length`` returns an exclusive stop offset.
    Anything it cannot satisfy is served as a normal 200 response instead of a
    416, because a 416 makes the browser give up on the video entirely.
    """
    if not filename:
        for key in ("filename", "filepath", "path", "name", "video", "media"):
            if kwargs.get(key):
                filename = kwargs[key]
                break

    path = _bh_resolve_media_path(filename)
    if not path:
        return Response("Video not found", status=404, mimetype="text/plain")

    try:
        stat = os.stat(path)
    except OSError:
        return Response("Video not found", status=404, mimetype="text/plain")

    size = int(stat.st_size)
    mtime = stat.st_mtime
    etag = '"%x-%x"' % (int(mtime), size)
    last_modified = http_date(mtime)

    range_header = (request.headers.get("Range") or "").strip()
    if_range = (request.headers.get("If-Range") or "").strip()
    if range_header and if_range and if_range not in (etag, last_modified):
        # The client is asking for a range of a version we no longer serve.
        range_header = ""

    start, stop = 0, size  # stop is exclusive
    status = 200
    if range_header and size > 0:
        parsed = parse_range_header(range_header)
        span = parsed.range_for_length(size) if parsed is not None else None
        if span is not None:
            start, stop = int(span[0]), int(span[1])
            status = 206
        # An unsatisfiable range is ignored on purpose: answering 416 makes
        # Chrome/Firefox abort the video, while a 200 full body always plays.

    length = max(0, stop - start)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=86400",
        "Content-Disposition": 'inline; filename="%s"' % os.path.basename(path).replace('"', ""),
        "ETag": etag,
        "Last-Modified": last_modified,
        "X-Content-Type-Options": "nosniff",
    }
    if status == 206:
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, stop - 1, size)

    if request.method == "HEAD" or length == 0:
        response = Response(b"", status=status, mimetype=_bh_video_mimetype(path))
        response.headers.extend(headers)
        response.headers["Content-Length"] = str(length)
        return response

    response = Response(
        _bh_iter_file(path, start, length),
        status=status,
        mimetype=_bh_video_mimetype(path),
        direct_passthrough=True,
    )
    response.headers.extend(headers)
    response.headers["Content-Length"] = str(length)
    return response


def _bh_install_stream_video():
    """Point the ``stream_video`` endpoint at the Range-safe handler.

    Route modules are imported in an order this file does not control, so the
    swap happens on the first request: by then every module has registered its
    rules and the endpoint name is guaranteed to resolve.
    """
    if getattr(app, "_bh_stream_video_ready", False):
        return
    app._bh_stream_video_ready = True
    if "stream_video" in app.view_functions:
        app.view_functions["stream_video"] = _bh_stream_video
        logger.info("stream_video upgraded to the Range-safe handler")
    else:
        app.add_url_rule(
            "/media/video/<path:filename>",
            "stream_video",
            _bh_stream_video,
            methods=["GET", "HEAD"],
        )
        logger.info("stream_video registered at /media/video/<path:filename>")


@app.before_request
def _bh_ensure_stream_video_handler():
    _bh_install_stream_video()


# ==========================================================================
# Notification centre: open the tapped message and give every alert a button
# ==========================================================================
# notifications.html ships outside this bundle, so the behaviour is layered on
# top of the rendered page: the drawer links to /notifications?open=<id>, and
# this hook scrolls that message into view, marks it read and appends the
# action button that belongs to each alert.

_BH_NOTIF_ACTION_CSS = (
    "<style id=\"bhNotifActionsCss\">"
    ".bh-notif-action-btn{display:inline-flex;align-items:center;gap:6px;margin-top:9px;"
    "padding:8px 14px;border-radius:999px;background:linear-gradient(135deg,#4C1D95,#6D28D9);"
    "color:#fff!important;font-size:12px;font-weight:800;text-decoration:none!important;"
    "box-shadow:0 8px 20px -8px rgba(76,29,149,.7);border:1px solid rgba(255,255,255,.22);"
    "line-height:1.2;white-space:nowrap}"
    ".bh-notif-action-btn:hover{filter:brightness(1.08)}"
    ".bh-notif-opened{outline:2px solid #8B5CF6!important;outline-offset:2px;border-radius:14px;"
    "background:#F5F3FF!important;animation:bhNotifPulse 1.6s ease-out 1}"
    "@keyframes bhNotifPulse{0%{box-shadow:0 0 0 0 rgba(139,92,246,.55)}"
    "100%{box-shadow:0 0 0 18px rgba(139,92,246,0)}}"
    "</style>"
)

_BH_NOTIF_ACTION_JS = """
<script id="bhNotifActions">
(function(){
  var OPEN_ID = "__OPEN_ID__";
  function cardId(el){
    return el.getAttribute('data-notification-id')
      || el.getAttribute('data-id')
      || String(el.id || '').replace(/^notification-/, '');
  }
  function looksLikeCard(el){
    var cls = String(el.className || '') + ' ' + String((el.parentElement && el.parentElement.className) || '');
    return /notif|alert/i.test(cls);
  }
  function cards(){
    var nodes = document.querySelectorAll('[data-notification-id],[data-id],[id^="notification-"]');
    var out = [];
    for (var i = 0; i < nodes.length; i++) {
      if (looksLikeCard(nodes[i])) out.push(nodes[i]);
    }
    return out;
  }
  function addButton(card, item){
    if (!item || !item.action_label || !item.action_url) return;
    if (card.querySelector('.bh-notif-action-btn')) return;
    var a = document.createElement('a');
    a.className = 'bh-notif-action-btn';
    a.href = item.action_url;
    a.textContent = item.action_label + ' \\u2192';
    card.appendChild(a);
  }
  function decorate(items){
    var byId = {};
    (items || []).forEach(function(item){ byId[String(item.id)] = item; });
    var found = cards();
    found.forEach(function(card){ addButton(card, byId[cardId(card)]); });
    if (found.length) return;
    // Fallback for templates without data attributes: match the stored link.
    (items || []).forEach(function(item){
      if (!item.action_label || !item.action_url) return;
      var anchors = document.querySelectorAll('a[href="' + String(item.link || '').replace(/"/g, '\\\\"') + '"]');
      for (var i = 0; i < anchors.length; i++) {
        var host = anchors[i].closest('article,li,div');
        if (host) addButton(host, item);
      }
    });
  }
  function openTarget(){
    if (!OPEN_ID) return;
    var target = document.querySelector(
      '[data-notification-id="' + OPEN_ID + '"], [data-id="' + OPEN_ID + '"], #notification-' + OPEN_ID
    );
    if (!target) return;
    target.classList.add('bh-notif-opened');
    var details = target.querySelector('details');
    if (details) details.open = true;
    try { target.scrollIntoView({behavior: 'smooth', block: 'center'}); }
    catch (e) { target.scrollIntoView(); }
  }
  function boot(){
    openTarget();
    fetch('/notifications/feed', {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function(r){ return r.ok ? r.json() : null; })
      .then(function(data){ if (data && data.items) decorate(data.items); })
      .catch(function(){});
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
</script>
"""


def _bh_notifications_path():
    try:
        return url_for("notifications")
    except Exception:
        return "/notifications"


def _bh_notification_page_script(opened_id):
    return _BH_NOTIF_ACTION_CSS + _BH_NOTIF_ACTION_JS.replace("__OPEN_ID__", str(opened_id or ""))


@app.before_request
def _bh_mark_opened_notification_read():
    """Opening a message from the drawer marks it read before the page renders."""
    if request.method != "GET":
        return None
    if request.path.rstrip("/") != _bh_notifications_path().rstrip("/"):
        return None
    raw = request.args.get("open") or request.args.get("notification") or ""
    try:
        notification_id = int(raw)
    except (TypeError, ValueError):
        return None
    username = (session.get("username") or "").strip()
    if not username or notification_id <= 0:
        return None
    try:
        user = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
        if not user:
            return None
        query_db(
            "UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?",
            (notification_id, user["id"]),
        )
    except Exception:
        logger.warning("Could not mark notification %s read", notification_id, exc_info=True)
    return None


@app.after_request
def _bh_inject_notification_actions(response):
    try:
        if request.method != "GET":
            return response
        if request.path.rstrip("/") != _bh_notifications_path().rstrip("/"):
            return response
        if response.status_code != 200 or response.direct_passthrough or response.is_streamed:
            return response
        if response.headers.get("Content-Encoding"):
            return response
        if "text/html" not in (response.content_type or "").lower():
            return response
        body = response.get_data(as_text=True)
        if "bhNotifActions" in body or "</body>" not in body:
            return response
        try:
            opened_id = int(request.args.get("open") or 0)
        except (TypeError, ValueError):
            opened_id = 0
        response.set_data(
            body.replace("</body>", _bh_notification_page_script(opened_id) + "</body>", 1)
        )
    except Exception:
        logger.warning("Notification actions skipped", exc_info=True)
    return response