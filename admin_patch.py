import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from logging import getLogger

from flask import redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

logger = getLogger(__name__)
_INSTALLED = False


def install(app, namespace):
    """Register every admin route on `app`, using helpers from `namespace`."""
    global _INSTALLED
    if _INSTALLED:
        return app

    query_db = namespace.get("query_db")
    is_admin = namespace.get("is_admin")
    get_admin_hive = namespace.get("get_admin_hive")
    get_admin_income_breakdown = namespace.get("get_admin_income_breakdown")
    get_or_create_hive = namespace.get("get_or_create_hive")
    create_notification = namespace.get("create_notification")
    original_publish_response = namespace.get("_publish_product_response")

    if not callable(query_db):
        raise RuntimeError("admin_patch: query_db() was not found in app.py")

    def now_str():
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def window(days=7):
        start = datetime.now(timezone.utc)
        return start.strftime("%Y-%m-%d %H:%M:%S"), (start + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    def admin_ok():
        if callable(is_admin):
            try:
                return bool(is_admin())
            except Exception:
                return False
        return bool(session.get("is_admin"))

    def route(rule, endpoint=None, **options):
        """Register a rule only when its endpoint name is still free.

        routes_admin.py owns the canonical admin endpoints and is imported
        before this patch runs. Claiming the same name here aborted the whole
        boot with "View function mapping is overwriting an existing endpoint
        function", so a patch fills gaps instead of overwriting. The URL keeps
        working either way: routes_admin.py already serves every rule below.
        """
        def decorator(view_func):
            name = endpoint or view_func.__name__
            if name not in app.view_functions:
                app.add_url_rule(rule, endpoint=name, view_func=view_func, **options)
            return view_func
        return decorator

    def admin_hive():
        if callable(get_admin_hive):
            try:
                return get_admin_hive()
            except Exception:
                logger.exception("Admin Hive lookup failed")
        return None

    def breakdown():
        if callable(get_admin_income_breakdown):
            try:
                return get_admin_income_breakdown() or {}
            except Exception:
                logger.exception("Admin income breakdown failed")
        return {}

    def ensure_hive(user_id):
        if callable(get_or_create_hive):
            try:
                return get_or_create_hive(user_id)
            except Exception:
                logger.exception("Could not create Hive for user %s", user_id)
        return None

    def notify_vendor(vendor, title):
        if callable(create_notification):
            try:
                create_notification(
                    vendor["id"], "product", "Your listing is live",
                    f"{title} was published by BizHub support.",
                    url_for("vendor_profile", username=vendor["username"]),
                )
            except Exception:
                logger.exception("Could not notify vendor about admin-published listing")

    def create_tables():
        try:
            query_db("""
                CREATE TABLE IF NOT EXISTS publish_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vendor_id INTEGER,
                    vendor_username TEXT,
                    title TEXT,
                    description TEXT,
                    price REAL DEFAULT 0,
                    category TEXT,
                    menu_type TEXT,
                    image_file TEXT,
                    video_file TEXT,
                    failure_reason TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT,
                    resolved_product_id INTEGER,
                    resolved_at TEXT
                )
            """)
        except Exception:
            logger.exception("Could not create publish_failures table")

    def record_failure(vendor_username, error):
        try:
            vendor = query_db("SELECT id, role FROM users WHERE username = ?", (vendor_username,), one=True)
            if not vendor:
                return
            is_fast_food = vendor.get("role") == "Fast Food"
            form = request.form
            title = (form.get("meal_name" if is_fast_food else "title") or "").strip()
            description = (form.get("meal_description" if is_fast_food else "description") or "").strip()
            try:
                price = float(form.get("price") or 0)
            except (TypeError, ValueError):
                price = 0.0
            category = "Fast Food" if is_fast_food else ((form.get("category") or "Other").strip() or "Other")
            menu_type = (form.get("menu_type") or "Main Dishes").strip() if is_fast_food else "General"
            image_ref = (form.get("cloudinary_image_url") or "").strip()
            video_ref = (form.get("cloudinary_video_url") or "").strip()
            if not image_ref:
                image_file = request.files.get("product_image")
                image_ref = image_file.filename if (image_file and image_file.filename) else ""
            if not video_ref:
                video_file = request.files.get("product_video")
                video_ref = video_file.filename if (video_file and video_file.filename) else ""
            query_db(
                """INSERT INTO publish_failures (vendor_id, vendor_username, title, description, price,
                       category, menu_type, image_file, video_file, failure_reason, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (vendor["id"], vendor_username, title, description, price, category, menu_type,
                 image_ref, video_ref, str(error)[:500], datetime.now(timezone.utc).isoformat()),
            )
        except Exception:
            logger.exception("Could not record failed publish attempt")

    def create_listing(vendor, title, description, price, category, menu_type,
                       image_file, video_file, stock_quantity=1):
        is_fast_food = vendor.get("role") == "Fast Food"
        category = "Fast Food" if is_fast_food else (category or "Other")
        menu_type = menu_type or ("Main Dishes" if is_fast_food else "General")
        business_label = vendor.get("company_name") or vendor.get("username") or "Individual Vendor"
        location = vendor.get("business_location") or "Accra"
        try:
            stock_quantity = max(0, int(stock_quantity or 0))
        except (TypeError, ValueError):
            stock_quantity = 0
        query_db(
            """INSERT INTO products (
                   title, price, description, image_file, video_file, stock_quantity,
                   initial_stock_quantity, sold_quantity, status, seller, seller_email,
                   seller_whatsapp, location, business_label, category, menu_type, served_with, ai_tags
               ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Available', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, float(price or 0), description or "", image_file or "", video_file or None,
             stock_quantity, stock_quantity, vendor["username"], vendor.get("email"),
             vendor.get("whatsapp_number"), location, business_label, category, menu_type,
             None, json.dumps([])),
        )
        created = query_db("SELECT id FROM products WHERE seller = ? ORDER BY id DESC LIMIT 1",
                           (vendor["username"],), one=True)
        product_id = created["id"] if created else None
        notify_vendor(vendor, title)
        return product_id

    create_tables()

    if "endpoint_exists" not in app.jinja_env.globals:
        app.jinja_env.globals["endpoint_exists"] = lambda endpoint: endpoint in app.view_functions

    if "safe_url_for" not in app.jinja_env.globals:
        def safe_url_for(endpoint, **values):
            try:
                return url_for(endpoint, **values)
            except Exception:
                return "#"
        app.jinja_env.globals["safe_url_for"] = safe_url_for

    @route("/admin/hive")
    def admin_hive_dashboard():
        if not admin_ok():
            return redirect(url_for("admin_login"))
        owner_username = (os.environ.get("TOZOTS_ADMIN_USERNAME") or "").strip()
        hive = admin_hive()
        locked_hives = query_db(
            "SELECT ha.*, u.username, u.email FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id "
            "WHERE ha.is_locked=1 ORDER BY ha.updated_at DESC LIMIT 50") or []
        fraud_alerts = query_db("SELECT * FROM tozots_hive_fraud_alerts ORDER BY created_at DESC LIMIT 50") or []
        all_hives = query_db(
            "SELECT ha.*, u.username, u.email, "
            "(SELECT COUNT(*) FROM tozots_hive_recovery WHERE hive_id=ha.id) AS has_recovery "
            "FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id ORDER BY ha.balance DESC LIMIT 100") or []
        return render_template(
            "admin_tozots_hive.html",
            breakdown=breakdown(), admin_hive=hive,
            locked_hives=locked_hives, fraud_alerts=fraud_alerts, all_hives=all_hives,
            hive_owner_username=owner_username,
            hive_owner_unset=not owner_username,
            hive_owner_missing=bool(owner_username and not hive),
            hive_owner_status=request.args.get("owner"),
        )

    @route("/admin/hive/bootstrap-owner", methods=["POST"])
    def admin_hive_bootstrap_owner():
        if not admin_ok():
            return redirect(url_for("admin_login"))
        owner_username = (os.environ.get("TOZOTS_ADMIN_USERNAME") or "").strip()
        if not owner_username:
            return redirect(url_for("admin_hive_dashboard", owner="unset"))
        existing = query_db("SELECT id FROM users WHERE lower(username) = lower(?)", (owner_username,), one=True)
        if existing:
            ensure_hive(existing["id"])
            return redirect(url_for("admin_hive_dashboard", owner="exists"))
        stamp = datetime.now(timezone.utc).isoformat()
        slug = "".join(ch if ch.isalnum() else "." for ch in owner_username.lower()).strip(".") or "admin"
        query_db(
            """INSERT INTO users (username, email, password_hash, role, seller_type, company_name,
                   plan, trial_started_at, subscription_expires_at, registered_at, account_status)
               VALUES (?, ?, ?, 'Admin', 'Individual', ?, 'super', ?, ?, ?, 'Active')""",
            (owner_username, f"{slug}@bizhub.local",
             generate_password_hash(secrets.token_urlsafe(32)), owner_username, stamp, stamp, stamp),
        )
        created = query_db("SELECT id FROM users WHERE username = ?", (owner_username,), one=True)
        if created:
            ensure_hive(created["id"])
        return redirect(url_for("admin_hive_dashboard", owner="created"))

    @route("/admin/featured/<int:sponsor_id>/activate", methods=["POST"])
    def admin_featured_activate(sponsor_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        starts_at, ends_at = window(7)
        query_db("UPDATE sponsored_listings SET status='paid', starts_at=?, ends_at=?, paid_at=? WHERE id=?",
                 (starts_at, ends_at, datetime.now(timezone.utc).isoformat(), sponsor_id))
        return redirect(url_for("admin_dashboard") + "#featured")

    @route("/admin/featured/<int:sponsor_id>/extend", methods=["POST"])
    def admin_featured_extend(sponsor_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        try:
            days = max(1, min(90, int(request.form.get("days") or 7)))
        except (TypeError, ValueError):
            days = 7
        row = query_db("SELECT * FROM sponsored_listings WHERE id=?", (sponsor_id,), one=True)
        if row:
            base = (row.get("ends_at") or now_str())[:19].replace("T", " ")
            try:
                new_end = (datetime.strptime(base, "%Y-%m-%d %H:%M:%S")
                           + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                new_end = (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            query_db("UPDATE sponsored_listings SET status='paid', ends_at=? WHERE id=?", (new_end, sponsor_id))
        return redirect(url_for("admin_dashboard") + "#featured")

    @route("/admin/featured/<int:sponsor_id>/revoke", methods=["POST"])
    def admin_featured_revoke(sponsor_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        query_db("UPDATE sponsored_listings SET status='revoked', ends_at=? WHERE id=?",
                 (now_str(), sponsor_id))
        return redirect(url_for("admin_dashboard") + "#featured")

    @route("/admin/publish-failures/<int:failure_id>/approve", methods=["POST"])
    def admin_publish_failure_approve(failure_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        row = query_db("SELECT * FROM publish_failures WHERE id=?", (failure_id,), one=True)
        if row:
            vendor = query_db("SELECT * FROM users WHERE id=?", (row.get("vendor_id"),), one=True)
            if vendor:
                product_id = create_listing(
                    vendor, row.get("title") or "Untitled listing", row.get("description"),
                    row.get("price"), row.get("category"), row.get("menu_type"),
                    row.get("image_file"), row.get("video_file"), 1)
                query_db("UPDATE publish_failures SET status='resolved', resolved_product_id=?, resolved_at=? WHERE id=?",
                         (product_id, datetime.now(timezone.utc).isoformat(), failure_id))
        return redirect(url_for("admin_dashboard") + "#publish-failures")

    @route("/admin/publish-failures/<int:failure_id>/publish", methods=["POST"])
    def admin_publish_failure_publish(failure_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        row = query_db("SELECT * FROM publish_failures WHERE id=?", (failure_id,), one=True)
        if row:
            vendor = query_db("SELECT * FROM users WHERE id=?", (row.get("vendor_id"),), one=True)
            if vendor:
                product_id = create_listing(
                    vendor,
                    (request.form.get("title") or row.get("title") or "Untitled listing").strip(),
                    (request.form.get("description") or row.get("description") or "").strip(),
                    request.form.get("price") or row.get("price"),
                    (request.form.get("category") or row.get("category") or "Other").strip(),
                    (request.form.get("menu_type") or row.get("menu_type") or "General").strip(),
                    (request.form.get("image_file") or row.get("image_file") or "").strip(),
                    (request.form.get("video_file") or row.get("video_file") or "").strip(),
                    request.form.get("stock_quantity") or 1)
                query_db("UPDATE publish_failures SET status='resolved', resolved_product_id=?, resolved_at=? WHERE id=?",
                         (product_id, datetime.now(timezone.utc).isoformat(), failure_id))
        return redirect(url_for("admin_dashboard") + "#publish-failures")

    @route("/admin/publish-failures/<int:failure_id>/dismiss", methods=["POST"])
    def admin_publish_failure_dismiss(failure_id):
        if not admin_ok():
            return redirect(url_for("admin_login"))
        query_db("UPDATE publish_failures SET status='dismissed', resolved_at=? WHERE id=?",
                 (datetime.now(timezone.utc).isoformat(), failure_id))
        return redirect(url_for("admin_dashboard") + "#publish-failures")

    @route("/admin/manual-listing", methods=["POST"])
    def admin_manual_listing():
        if not admin_ok():
            return redirect(url_for("admin_login"))
        vendor = query_db("SELECT * FROM users WHERE username=?",
                          ((request.form.get("vendor_username") or "").strip(),), one=True)
        title = (request.form.get("title") or "").strip()
        if vendor and title:
            create_listing(
                vendor, title, (request.form.get("description") or "").strip(),
                request.form.get("price") or 0,
                (request.form.get("category") or "Other").strip(),
                (request.form.get("menu_type") or "General").strip(),
                (request.form.get("image_file") or "").strip(),
                (request.form.get("video_file") or "").strip(),
                request.form.get("stock_quantity") or 1)
        return redirect(url_for("admin_dashboard") + "#publish-failures")

    @app.context_processor
    def admin_patch_context():
        if request.endpoint != "admin_dashboard":
            return {}
        empty = {"sponsorships": [], "publish_failures": [], "vendors": [],
                 "featured_stats": {"live": 0, "pending": 0, "failed": 0, "revenue": 0}}
        try:
            sponsorships = query_db(
                """SELECT sl.*, u.username AS vendor_username, u.company_name,
                          p.title AS product_title, p.category AS product_category,
                          pr.title AS promotion_title
                   FROM sponsored_listings sl
                   LEFT JOIN users u ON u.id = sl.vendor_id
                   LEFT JOIN products p ON p.id = sl.product_id
                   LEFT JOIN promotions pr ON pr.id = sl.promotion_id
                   ORDER BY sl.id DESC LIMIT 200""") or []
            stamp = now_str()
            for sponsorship in sponsorships:
                sponsorship["is_live"] = bool(
                    sponsorship.get("status") == "paid"
                    and (sponsorship.get("ends_at") or "") >= stamp)
            stats = {
                "live": sum(1 for row in sponsorships if row["is_live"]),
                "pending": sum(1 for row in sponsorships if row.get("status") == "pending"),
                "failed": sum(1 for row in sponsorships if row.get("status") == "failed"),
                "revenue": sum(float(row.get("amount") or 0) for row in sponsorships
                               if row.get("status") == "paid"),
            }
            failures = query_db(
                "SELECT * FROM publish_failures WHERE status='pending' ORDER BY id DESC LIMIT 100") or []
            vendors = query_db(
                "SELECT id, username, company_name, role FROM users "
                "WHERE role IN ('Vendor','Fast Food') ORDER BY username LIMIT 500") or []
            return {"sponsorships": sponsorships, "featured_stats": stats,
                    "publish_failures": failures, "vendors": vendors}
        except Exception:
            logger.exception("Could not load admin featured/publish-failure data")
            return empty

    @route("/admin/verification/<int:request_id>/review", methods=["POST"], endpoint="admin_review_verification")
    def admin_review_verification(request_id):
        """Apply an approve/reject decision to a verification request.

        The old form posted to an endpoint that was never registered, so every
        click returned 404. This route owns the whole decision: status, note,
        the green verified badge and the vendor notification.
        """
        if not admin_ok():
            return redirect(url_for("admin_login"))
        action = (request.form.get("action") or "").strip()
        note = (request.form.get("note") or "").strip()
        status = "Approved" if action.lower().startswith("approv") else "Rejected"
        row = query_db("SELECT * FROM verification_requests WHERE id=?", (request_id,), one=True)
        if not row:
            return redirect(url_for("admin_dashboard") + "#verification")
        query_db(
            "UPDATE verification_requests SET status=?, note=?, reviewed_at=? WHERE id=?",
            (status, note, now_str(), request_id),
        )
        user = query_db("SELECT * FROM users WHERE id=?", (row.get("user_id"),), one=True)
        if user:
            if status == "Approved":
                query_db(
                    "UPDATE users SET is_verified_brand=1, verified_brand_type=? WHERE id=?",
                    ("kitchen" if user.get("role") == "Fast Food" else "vendor", user["id"]),
                )
            if callable(create_notification):
                try:
                    create_notification(
                        user["id"], "announcement",
                        "Verification " + status.lower(),
                        "Your BizHub verification request was " + status.lower() + "."
                        + (" Admin note: " + note if note else ""),
                        "/vendor/" + str(user.get("username") or ""),
                    )
                except Exception:
                    logger.exception("Verification notification failed")
        return redirect(url_for("admin_dashboard") + "#verification")

    @route("/admin/account-history", methods=["GET"], endpoint="admin_account_history")
    def admin_account_history():
        """Truthful per-account history: only rows that really belong to them."""
        if not admin_ok():
            return {"success": False, "error": "Admin login required."}, 403
        username = (request.args.get("username") or "").strip().lstrip("@")
        user = query_db("SELECT * FROM users WHERE lower(username)=lower(?)", (username,), one=True)
        if not user:
            return {"success": False, "error": "Account not found."}, 404
        uid = user.get("id")

        def rows(sql, params=()):
            try:
                return [dict(r) for r in (query_db(sql, params) or [])]
            except Exception:
                logger.exception("account history query failed: %s", sql[:60])
                return []

        promotions = rows(
            "SELECT created_at, kind, title, amount, status, created_by FROM promotion_history "
            "WHERE vendor=? ORDER BY id DESC LIMIT 100", (user.get("username"),))
        featured = rows(
            "SELECT sl.created_at, p.title AS product_title, sl.amount, sl.status, sl.ends_at "
            "FROM sponsored_listings sl LEFT JOIN products p ON p.id=sl.product_id "
            "WHERE sl.vendor_id=? ORDER BY sl.id DESC LIMIT 100", (uid,))
        listings = rows(
            "SELECT id, title, price, category, status FROM products "
            "WHERE seller=? AND COALESCE(category,'')<>'Fast Food' ORDER BY id DESC LIMIT 100",
            (user.get("username"),))
        kitchen = rows(
            "SELECT id, title, price, menu_type, status FROM products "
            "WHERE seller=? AND category='Fast Food' ORDER BY id DESC LIMIT 100",
            (user.get("username"),))
        orders = rows(
            "SELECT o.id, o.total, o.status, o.payment_status, o.created_at FROM orders o "
            "JOIN order_items oi ON oi.order_id=o.id WHERE oi.seller=? "
            "GROUP BY o.id ORDER BY o.id DESC LIMIT 100", (user.get("username"),))
        deliveries = rows(
            "SELECT id, total, status, created_at FROM delivery_requests "
            "WHERE vendor_id=? ORDER BY id DESC LIMIT 50", (uid,))
        buys = rows(
            "SELECT id, total, status, payment_status, created_at FROM orders "
            "WHERE customer_username=? ORDER BY id DESC LIMIT 100", (user.get("username"),))
        reviews = rows(
            "SELECT created_at, rating, comment FROM reviews WHERE vendor_id=? ORDER BY id DESC LIMIT 50",
            (uid,))
        enforcement = rows(
            "SELECT created_at, action, reason FROM enforcement_actions WHERE user_id=? ORDER BY id DESC LIMIT 50",
            (uid,))
        receipts = rows(
            "SELECT issued_at, receipt_number, plan_name, amount FROM subscription_receipts "
            "WHERE user_id=? ORDER BY id DESC LIMIT 50", (uid,))
        gifts = rows(
            "SELECT created_at, tier_points, gift_value, status FROM loyalty_gift_claims "
            "WHERE user_id=? ORDER BY id DESC LIMIT 50", (uid,))
        ledger = rows(
            "SELECT created_at, transaction_type, amount, status FROM financial_ledger "
            "WHERE username=? ORDER BY id DESC LIMIT 100", (user.get("username"),))
        wallet = rows(
            "SELECT COALESCE(SUM(CASE WHEN direction='credit' THEN amount_minor ELSE -amount_minor END),0) AS balance "
            "FROM wallet_movements WHERE user_id=?", (uid,))
        balance = float((wallet[0]["balance"] if wallet else 0) or 0) / 100.0

        # A plan only counts while it is actually paid up.
        plan = str(user.get("plan") or "basic").lower()
        expires = str(user.get("subscription_expires_at") or "")[:19].replace("T", " ")
        plan_live = bool(expires and expires >= now_str()[:19])
        plan_label = plan if plan_live else (plan + " (expired)" if plan != "basic" else "basic")

        return {
            "success": True,
            "user": {
                "username": user.get("username"),
                "role": user.get("role"),
                "account_status": user.get("account_status") or "Active",
                "plan": plan_label,
                "company_name": user.get("company_name"),
                "email": user.get("email"),
                "phone_number": user.get("phone_number"),
                "whatsapp_number": user.get("whatsapp_number"),
                "registered_at": user.get("registered_at"),
                "enforcement_reason": user.get("enforcement_reason"),
            },
            "summary": {
                "promotions": len(promotions),
                "featured": len(featured),
                "listings": len(listings),
                "kitchen": len(kitchen),
                "orders": len(orders),
                "deliveries": len(deliveries),
                "buys": len(buys),
                "loyalty_points": 0,
                "wallet_balance": round(balance, 2),
            },
            "promotions": promotions,
            "featured": featured,
            "listings": listings,
            "kitchen": kitchen,
            "orders": orders,
            "deliveries": deliveries,
            "buys": buys,
            "reviews": reviews,
            "enforcement": enforcement,
            "receipts": receipts,
            "gift_claims": gifts,
            "ledger": ledger,
        }

    if callable(original_publish_response):
        def publish_response(vendor_username=None, error=None, status=400, product_id=None):
            if error and vendor_username:
                record_failure(vendor_username, error)
            return original_publish_response(vendor_username, error, status, product_id)
        namespace["_publish_product_response"] = publish_response

    _INSTALLED = True
    logger.info("BizHub admin patch installed: Admin Hive, Featured Products, Failed Publishes")
    return app
