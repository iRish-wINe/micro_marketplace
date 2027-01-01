"""BizHub Market - admin and super-admin console routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403
import core as _core

# Tolerant binding: a core.py from a different build may not expose every
# helper. A hard "from core import (...)" raised ImportError and stopped the
# whole app from booting, so each name is bound individually instead.
_MISSING_CORE_NAMES = []
for _name in (
    "_PERF_STATS",
    "_abandoned_carts",
    "_admin_account",
    "_admin_action_response",
    "_admin_create_listing",
    "_ai_assistant_chat",
    "_bizhub_vapid_material",
    "_cloudinary_upload_file",
    "_delete_cloudinary_image_url",
    "_delete_cloudinary_video_url",
    "_delete_local_spark_url",
    "_emergency_passkey_binding",
    "_ensure_admin_user_row",
    "_ensure_ai_workers",
    "_ensure_official_spark_account",
    "_ensure_promotion_history",
    "_ensure_referral_table",
    "_ensure_saved_carts_table",
    "_fallback_insight_answer",
    "_grant_subscription",
    "_hive_ai_context",
    "_is_cloudinary_image_url",
    "_is_cloudinary_video_url",
    "_live_rates_cache",
    "_maybe_reconcile_wallets",
    "_paystack_api",
    "_probe_video_duration",
    "_promotion_history_for",
    "_purge_user_data",
    "_record_promotion",
    "_safe_rows",
    "_sponsor_promo_context",
    "_update_live_payout_from_paystack",
    "_video_upload_size",
    "_webauthn_settings",
    "_websafe_encode",
):
    try:
        globals()[_name] = getattr(_core, _name)
    except AttributeError:
        _MISSING_CORE_NAMES.append(_name)
        globals()[_name] = None

if _MISSING_CORE_NAMES:
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "core.py is missing these helpers: %s", ", ".join(_MISSING_CORE_NAMES)
    )

if globals().get("_ensure_late_routes") is None:
    def _ensure_late_routes(*args, **kwargs):
        """No-op: this build registers its late routes directly."""
        return None


ADMIN_DESK_ASSETS = {"admin_desk.js", "admin_desk.css"}


def _admin_notify_user(user_id, title, message, link=None, channels=("inapp",)):
    """Persist an admin-action notice in the recipient's BizHub notification centre."""
    if not user_id:
        logger.error("Could not save admin notification without a recipient: %s", title)
        return False
    try:
        create_notification(
            user_id,
            "announcement",
            title,
            message,
            link or url_for("notifications"),
            channels=channels,
        )
    except Exception:
        logger.exception("Could not save admin notification for user %s", user_id)
        return False
    return True


def _admin_validate_promotion(title, main_price, discount, starts_at, ends_at):
    """Validate campaign inputs before creating its linked product."""
    title = (title or "").strip()
    if not title:
        raise ValueError("Enter a promotion title.")
    try:
        main_price = float(main_price)
        discount = float(discount)
    except (TypeError, ValueError):
        raise ValueError("Enter a valid original price and discount.")
    if main_price < 0 or not 0 <= discount <= 100:
        raise ValueError("The original price must be non-negative and the discount must be between 0 and 100%.")

    def parse_campaign_time(value, fallback):
        value = (value or "").strip()
        if not value:
            return fallback
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Enter valid promotion start and end dates.")
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed

    now = datetime.now(timezone.utc)
    starts = parse_campaign_time(starts_at, now)
    ends = parse_campaign_time(ends_at, now + timedelta(days=1))
    if ends <= starts:
        raise ValueError("Promotion end date must be after its start date.")
    return title, main_price, discount, starts, ends


def _admin_create_promotion(vendor, product_id, title, description, main_price, discount,
                            starts_at, ends_at):
    """Create an active campaign linked to a product published for a vendor."""
    title, main_price, discount, starts, ends = _admin_validate_promotion(
        title, main_price, discount, starts_at, ends_at,
    )
    now = datetime.now(timezone.utc)
    product = query_db(
        "SELECT id, title, image_file, video_file FROM products WHERE id=? AND seller=?",
        (product_id, vendor["username"]), one=True,
    )
    if not product:
        raise ValueError("The new listing could not be linked to its promotion.")
    promo_price = max(0.0, main_price * (1 - discount / 100))
    query_db(
        """INSERT INTO promotions
           (vendor_id, product_id, title, description, discount, promo_price, main_price,
            image_file, video_file, starts_at, ends_at, active, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
        (vendor["id"], product_id, title, description or None, discount, promo_price,
         main_price, product.get("image_file"), product.get("video_file"),
         starts.strftime("%Y-%m-%d %H:%M:%S"), ends.strftime("%Y-%m-%d %H:%M:%S"),
         now.isoformat()),
    )
    _record_promotion(
        vendor["username"], product_id, "Promotion campaign", title, 0,
        max(1, (ends.date() - starts.date()).days), session.get("admin_username") or "Admin",
        status="Active", notes="Created by admin", product_title=product.get("title"),
        source="admin-promo",
    )
    try:
        notify_favorite_customers(
            vendor["id"], "promotion",
            f"{vendor.get('company_name') or vendor['username']} launched a promotion",
            title, url_for("vendor_profile", username=vendor["username"]),
        )
    except Exception:
        logger.exception("Could not notify customers about admin-created promotion")
    return promo_price


def _save_official_spark_file(upload, vendor_id):
    """Store an official Spark on disk when Cloudinary is not configured."""
    try:
        extension = os.path.splitext(upload.filename)[1].lower()
        folder = os.path.join(app.config["UPLOAD_FOLDER"], SPARK_UPLOAD_SUBDIR, str(vendor_id))
        os.makedirs(folder, exist_ok=True)
        filename = uuid.uuid4().hex + extension
        upload.stream.seek(0)
        upload.save(os.path.join(folder, filename))
        return "/static/uploads/%s/%d/%s" % (SPARK_UPLOAD_SUBDIR, vendor_id, filename)
    except Exception:
        logger.exception("Could not store the official Spark file")
        return None


def _admin_desk_asset_path(filename):
    """Return the on-disk path for an Admin Desk asset, or None.

    Canonical location is static/css/admin_desk.css and static/js/admin_desk.js.
    Anything under static/ is served by Flask's own static handler, so the
    browser can fetch it directly with url_for('static', ...). The flat
    static/ and project-root locations stay supported for older deployments.
    """
    subdir = "css" if filename.endswith(".css") else "js"
    candidates = (
        os.path.join(app.static_folder, subdir, filename),
        os.path.join(app.static_folder, filename),
        os.path.join(app.root_path, subdir, filename),
        os.path.join(app.root_path, filename),
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None



# --- Compatibility shim -----------------------------------------------------
# Older core.py builds do not expose _coerce_ai_text. Importing it directly
# raised "ImportError: cannot import name '_coerce_ai_text' from 'core'" and
# stopped the whole app from booting, so the helper is defined locally when
# the import is unavailable.
try:  # pragma: no cover - depends on the deployed core.py
    from core import _coerce_ai_text  # noqa: F401
except ImportError:  # pragma: no cover
    def _coerce_ai_text(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (bytes, bytearray)):
            return value.decode("utf-8", "replace")
        if isinstance(value, (list, tuple)):
            return "".join(_coerce_ai_text(part) for part in value)
        if hasattr(value, "__iter__"):
            try:
                return "".join(_coerce_ai_text(part) for part in value)
            except Exception:
                return str(value)
        return str(value)

@app.route("/admin-desk-assets/<path:filename>")
def admin_desk_asset(filename):
    """Serve Admin Desk assets from static/css, static/js, static/ or the root."""
    if filename not in ADMIN_DESK_ASSETS:
        return ("Not found", 404)
    path = _admin_desk_asset_path(filename)
    if not path:
        return ("Not found", 404)
    return send_from_directory(os.path.dirname(path), filename)


@app.route("/admin/live/payouts")
def admin_live_payouts():
    if not is_admin():
        return redirect(url_for("admin_login"))
    payouts = query_db(
        """SELECT p.*,u.username,u.company_name,a.account_name,a.masked_account,a.bank_name,a.recipient_type
        FROM live_gift_payouts p JOIN users u ON u.id=p.vendor_id
        LEFT JOIN live_payout_accounts a ON a.vendor_id=p.vendor_id
        ORDER BY p.requested_at DESC LIMIT 200"""
    ) or []
    gifts = query_db(
        """SELECT g.*, u.username, u.company_name FROM live_gifts g JOIN users u ON u.id=g.vendor_id
        WHERE g.status IN ('completed','refunded') ORDER BY g.id DESC LIMIT 100"""
    ) or []
    return render_template("admin_live_payouts.html", payouts=payouts, gifts=gifts, csrf_token=get_csrf_token())


@app.route("/admin/live/payouts/<int:payout_id>/reconcile", methods=["POST"])
def admin_reconcile_live_payout(payout_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    payout = query_db("SELECT * FROM live_gift_payouts WHERE id=?", (payout_id,), one=True)
    if not payout:
        return redirect(url_for("admin_live_payouts"))
    try:
        details = _paystack_api("GET", f"/transfer/verify/{payout['reference']}")
        _update_live_payout_from_paystack(payout["reference"], details)
        message = f"Paystack transfer checked: {details.get('status','unknown')}"
    except Exception as exc:
        logger.warning("Live payout reconciliation failed: %s", exc)
        message = "Could not verify this transfer with Paystack. It remains reserved for manual review."
    return redirect(url_for("admin_live_payouts", result=message))


@app.route("/admin/live/payouts/<int:payout_id>/finalize", methods=["POST"])
def admin_finalize_live_payout(payout_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    payout = query_db("SELECT * FROM live_gift_payouts WHERE id=? AND status='otp'", (payout_id,), one=True)
    otp = re.sub(r"\D", "", str(request.form.get("otp") or ""))
    if not payout or not payout.get("transfer_code") or not re.fullmatch(r"\d{4,8}", otp):
        return redirect(url_for("admin_live_payouts", result="A valid Paystack OTP and OTP-pending payout are required."))
    try:
        transfer = _paystack_api("POST", "/transfer/finalize_transfer", {"transfer_code": payout["transfer_code"], "otp": otp})
        _update_live_payout_from_paystack(payout["reference"], transfer)
        message = f"Transfer finalized: {transfer.get('status','pending')}"
    except Exception as exc:
        logger.warning("Live payout OTP finalization failed: %s", exc)
        message = "Paystack did not finalize the transfer. Check the OTP and transfer status."
    return redirect(url_for("admin_live_payouts", result=message))


@app.route("/admin/live/payouts/<int:payout_id>/release", methods=["POST"])
def admin_release_live_payout(payout_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    payout = query_db("SELECT * FROM live_gift_payouts WHERE id=? AND status IN ('needs_review','initiating')", (payout_id,), one=True)
    reason = str(request.form.get("reason") or "").strip()[:250]
    if not payout or len(reason) < 8:
        return redirect(url_for("admin_live_payouts", result="A payout can only be released from needs-review state with a reason of at least 8 characters."))
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE live_gift_payouts SET status='failed',failure_reason=?,updated_at=? WHERE id=? AND status IN ('needs_review','initiating')",
             ("Admin released after Paystack dashboard review: " + reason, now, payout_id))
    create_notification(payout["vendor_id"], "live", "Payout request released", f"Your payout request {payout['reference']} was not sent and has been released back to your available earnings. Reason: {reason}", url_for("live_earnings"))
    return redirect(url_for("admin_live_payouts", result="Payout reservation released after recording the review reason."))


@app.route("/admin/live/gifts/<int:gift_id>/refund", methods=["POST"])
def admin_refund_live_gift(gift_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    gift = query_db("SELECT * FROM live_gifts WHERE id=?", (gift_id,), one=True)
    reason = str(request.form.get("reason") or "").strip()[:250]
    if not gift or gift["status"] != "completed" or len(reason) < 8:
        return redirect(url_for("admin_live_payouts", result="Only completed gifts can be refunded, and a reason of at least 8 characters is required."))
    if not PAYSTACK_SECRET:
        return redirect(url_for("admin_live_payouts", result="Paystack is not configured, so refunds cannot be sent."))
    if not gift.get("paystack_transaction_id"):
        return redirect(url_for("admin_live_payouts", result="This gift has no Paystack transaction reference to refund."))
    try:
        _paystack_api("POST", "/refund", {"transaction": gift["paystack_transaction_id"], "amount": int(gift["amount_pesewas"])})
    except Exception as exc:
        logger.warning("Live gift refund failed for %s: %s", gift["reference"], exc)
        return redirect(url_for("admin_live_payouts", result="Paystack did not accept the refund. Check the transaction in the Paystack dashboard."))
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE live_gifts SET status='refunded', refunded_at=?, refund_reason=? WHERE id=? AND status='completed'", (now, reason, gift_id))
    create_notification(
        gift["vendor_id"], "live", "Live gift refunded",
        f"A GH₵{gift['amount_pesewas']/100:.2f} gift from @{gift['sender_username']} was refunded. Reason: {reason}",
        url_for("live_earnings"),
    )
    return redirect(url_for("admin_live_payouts", result="Gift refunded through Paystack and removed from the vendor's available earnings."))


@app.route("/admin/abandoned-carts")
def admin_abandoned_carts():
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    return jsonify({"success": True, "carts": _abandoned_carts()})


@app.route("/admin/abandoned-carts/remind", methods=["POST"])
def admin_abandoned_cart_remind():
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    payload = request.get_json(silent=True) or {}
    username = request.form.get("username") or payload.get("username") or ""
    username = str(username).strip()
    if not username:
        return jsonify({"success": False, "error": "Missing username"}), 400
    user = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
    if not user:
        return jsonify({"success": False, "error": "That customer account no longer exists"}), 404
    sent = _admin_notify_user(
        user["id"],
        "Your BizHub cart is still waiting",
        "You left items in your cart. They are still saved—open your cart and pick up where you left off.",
        url_for("cart_page"),
    )
    if not sent:
        return jsonify({"success": False, "error": "Could not save the in-app reminder. Please try again."}), 500
    return jsonify({
        "success": True,
        "message": f"In-app cart reminder sent to @{username}.",
        "sent_to": username,
        "channel": "in-app",
    })


@app.route("/admin/entity-history")
def admin_entity_history():
    """Everything an admin needs about one vendor or customer, in one payload.

    The admin clicks a vendor or customer name and gets their complete record:
    promo runs, featured placements, general and kitchen listings, orders,
    deliveries, purchases, reviews, enforcement history, wallet and loyalty.
    """
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    username = (request.args.get("username") or "").strip()
    if not username:
        return jsonify({"success": False, "error": "Missing username"}), 400
    _ensure_promotion_history()
    user = query_db(
        "SELECT id, username, role, company_name, "
        "COALESCE(NULLIF(company_name, ''), username) AS business_label, "
        "email, phone_number, whatsapp_number, plan, subscription_expires_at, "
        "account_status, enforcement_reason, wallet_balance, is_verified_brand, "
        "verified_brand_type, registered_at FROM users WHERE lower(username) = lower(?)",
        (username,), one=True,
    )
    if not user:
        return jsonify({"success": False, "error": "Account not found."}), 404
    username = user["username"]
    user_id = user["id"]
    promotions = _promotion_history_for(username, 80)
    featured = _safe_rows(
        "SELECT sl.id, sl.amount, sl.status, sl.starts_at, sl.ends_at, sl.reference, "
        "sl.created_at, p.title AS product_title, p.category AS product_category "
        "FROM sponsored_listings sl LEFT JOIN products p ON p.id = sl.product_id "
        "WHERE sl.vendor_id = ? ORDER BY sl.id DESC LIMIT 60",
        (user_id,),
    )
    listings = _safe_rows(
        "SELECT id, title, price, category, status, stock_quantity, is_featured, created_at "
        "FROM products WHERE seller = ? ORDER BY id DESC LIMIT 80",
        (username,),
    )
    kitchen = _safe_rows(
        "SELECT id, title, price, menu_type, status, created_at FROM products "
        "WHERE seller = ? AND category = 'Fast Food' ORDER BY id DESC LIMIT 80",
        (username,),
    )
    orders = _safe_rows(
        "SELECT id, total, status, payment_status, approval_status, created_at "
        "FROM orders WHERE vendor_username = ? ORDER BY id DESC LIMIT 80",
        (username,),
    )
    deliveries = _safe_rows(
        "SELECT id, total, status, created_at FROM orders "
        "WHERE vendor_username = ? AND status = 'Delivered' ORDER BY id DESC LIMIT 80",
        (username,),
    )
    buys = _safe_rows(
        "SELECT id, total, status, payment_status, created_at FROM orders "
        "WHERE customer_username = ? ORDER BY id DESC LIMIT 80",
        (username,),
    )
    reviews = _safe_rows(
        "SELECT id, rating, comment, created_at FROM reviews "
        "WHERE vendor_id = ? ORDER BY id DESC LIMIT 40",
        (user_id,),
    )
    enforcement = _safe_rows(
        "SELECT id, action, reason, created_at FROM enforcement_actions "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 40",
        (user_id,),
    )
    receipts = _safe_rows(
        "SELECT id, receipt_number, plan_name, amount, issued_at FROM subscription_receipts "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 40",
        (user_id,),
    )
    loyalty = query_db(
        "SELECT points FROM loyalty_accounts WHERE user_id = ?", (user_id,), one=True
    ) or {}
    gift_claims = _safe_rows(
        "SELECT id, tier_points, gift_value, status, created_at FROM loyalty_gift_claims "
        "WHERE user_id = ? ORDER BY id DESC LIMIT 20",
        (user_id,),
    )
    ledger = _safe_rows(
        "SELECT id, transaction_type, amount, momo_reference, status, created_at "
        "FROM financial_ledger WHERE username = ? ORDER BY id DESC LIMIT 40",
        (username,),
    )
    data = {
        "success": True,
        "user": dict(user),
        "summary": {
            "promotions": len(promotions),
            "featured": len(featured),
            "listings": len(listings),
            "kitchen": len(kitchen),
            "orders": len(orders),
            "deliveries": len(deliveries),
            "buys": len(buys),
            "reviews": len(reviews),
            "loyalty_points": int(loyalty.get("points") or 0),
            "wallet_balance": float(user.get("wallet_balance") or 0),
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
        "gift_claims": gift_claims,
        "ledger": ledger,
    }
    return jsonify(data)


@app.route("/admin/promotion-history")
def admin_promotion_history():
    """Every promo run across the marketplace, filterable by vendor and kind."""
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    _ensure_promotion_history()
    vendor = (request.args.get("vendor") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    where = []
    args = []
    if vendor:
        where.append("vendor = ?")
        args.append(vendor)
    if kind:
        where.append("kind = ?")
        args.append(kind)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = _safe_rows(
        "SELECT id, vendor, product_id, kind, title, product_title, amount, starts_at, "
        "ends_at, status, created_by, reference, notes, plan, source, created_at "
        "FROM promotion_history" + clause + " ORDER BY id DESC LIMIT 300",
        tuple(args),
    )
    return jsonify({"success": True, "promotions": rows, "count": len(rows)})


@app.route("/admin/vendors/search")
def admin_vendor_search():
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"success": True, "vendors": []})
    # users has no business_label column; the display label is the company name
    # with the username as the fallback.
    rows = query_db(
        "SELECT username, COALESCE(NULLIF(company_name, ''), username) AS business_label, role "
        "FROM users WHERE role IN ('Vendor','Fast Food') "
        "AND (lower(username) LIKE lower(?) OR lower(COALESCE(NULLIF(company_name, ''), username)) LIKE lower(?)) "
        "ORDER BY username LIMIT 12",
        ("%" + q + "%", "%" + q + "%"),
    ) or []
    return jsonify({"success": True, "vendors": [dict(r) for r in rows]})


@app.route("/admin/vendor-products")
def admin_vendor_products():
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    vendor_query = (request.args.get("vendor") or "").strip()
    vendor_row = query_db(
        "SELECT username FROM users WHERE lower(username)=lower(?) "
        "AND role IN ('Vendor','Fast Food')",
        (vendor_query,), one=True,
    )
    if not vendor_row:
        return jsonify({"success": False, "error": "Choose a valid vendor or kitchen."}), 404
    vendor = vendor_row["username"]
    rows = query_db(
        "SELECT id, title, price, category, menu_type, description, stock_quantity, "
        "sold_days, served_with, location, image_file, video_file, is_featured "
        "FROM products WHERE seller = ? ORDER BY id DESC LIMIT 60",
        (vendor,),
    ) or []
    products = []
    for row in rows:
        item = dict(row)
        item["image_url"] = product_image_url(item.get("image_file"), 160) if item.get("image_file") else ""
        item["video_poster"] = video_poster_url(item.get("video_file"), 160) if item.get("video_file") else ""
        products.append(item)
    return jsonify({"success": True, "products": products})


@app.route("/admin/vendor-promo", methods=["POST"])
def admin_vendor_promo():
    """Admin rescue: republish a failed promo with every field the vendor needs.

    The rescue form carries the full listing payload (title, price, category,
    menu section, description, stock, sold days, served-with, location, listing
    type and media). Media is optional when the admin only corrects text, and
    every rescue is written to the vendor's promotion history so it shows up in
    the vendor History Log and the admin promotion feed.
    """
    if session.get("role") != "Admin":
        return jsonify({"success": False, "error": "Admin only"}), 403
    product_id = request.form.get("product_id")
    upload = request.files.get("media")
    if not product_id:
        return jsonify({"success": False, "error": "Pick a product to rescue"}), 400
    product = query_db(
        "SELECT id, seller, category, title, price, description, menu_type, "
        "stock_quantity, sold_days, served_with, location, image_file, video_file "
        "FROM products WHERE id = ?",
        (product_id,), one=True,
    )
    if not product:
        return jsonify({"success": False, "error": "Product not found"}), 404

    has_upload = bool(upload and upload.filename)
    title = (request.form.get("title") or "").strip()
    price_raw = (request.form.get("price") or "").strip()
    category = (request.form.get("category") or "").strip()
    menu_type = (request.form.get("menu_type") or "").strip()
    description = (request.form.get("description") or "").strip()
    stock_raw = (request.form.get("stock_quantity") or "").strip()
    sold_days = (request.form.get("sold_days") or "").strip()
    served_with = (request.form.get("served_with") or "").strip()
    location = (request.form.get("location") or "").strip()
    listing_type = (request.form.get("listing_type") or "general").strip().lower()
    sponsor_amount = (request.form.get("sponsor_amount") or "").strip()
    is_featured = (request.form.get("featured") or "").lower() in {"1", "on", "true", "yes"}
    if listing_type in {"featured", "sponsored"}:
        is_featured = True

    if not has_upload and not any([title, price_raw, category, menu_type, description,
                                   stock_raw, sold_days, served_with, location]):
        return jsonify({"success": False, "error": "Pick a photo or video, or correct at least one field."}), 400

    url = ""
    kind = "image"
    if has_upload:
        is_video = (upload.mimetype or "").startswith("video/")
        kind = "video" if is_video else "image"
        try:
            result = _cloudinary_upload_file(
                upload, "bizhub/vendor-promo", resource_type=kind
            )
            url = (result.get("secure_url") or result.get("url")) if isinstance(result, dict) else str(result)
            if not url:
                raise ValueError("Cloudinary returned no URL")
        except Exception as exc:
            logger.warning("Admin vendor promo upload failed: %s", exc)
            return jsonify({"success": False, "error": "Upload failed — check Cloudinary credentials"}), 500
        column = "video_file" if kind == "video" else "image_file"
        query_db("UPDATE products SET " + column + " = ? WHERE id = ?", (url, product["id"]))

    updates = []
    params = []
    if title:
        updates.append("title = ?")
        params.append(title[:120])
    if price_raw:
        try:
            updates.append("price = ?")
            params.append(float(price_raw))
        except ValueError:
            return jsonify({"success": False, "error": "Enter a valid price."}), 400
    if category:
        updates.append("category = ?")
        params.append(category[:60])
    if menu_type:
        updates.append("menu_type = ?")
        params.append(menu_type[:60])
    if description:
        updates.append("description = ?")
        params.append(description[:2000])
    if stock_raw:
        try:
            updates.append("stock_quantity = ?")
            params.append(max(0, int(float(stock_raw))))
        except ValueError:
            return jsonify({"success": False, "error": "Enter a valid stock quantity."}), 400
    if sold_days:
        updates.append("sold_days = ?")
        params.append(sold_days[:80])
    if served_with:
        updates.append("served_with = ?")
        params.append(served_with[:200])
    if location:
        updates.append("location = ?")
        params.append(location[:120])
    if updates:
        params.append(product["id"])
        query_db("UPDATE products SET " + ", ".join(updates) + " WHERE id = ?", tuple(params))

    if is_featured:
        for column in ("is_featured", "featured"):
            try:
                query_db("UPDATE products SET " + column + " = 1 WHERE id = ?", (product["id"],))
                break
            except Exception:
                continue

    final_title = title or product.get("title") or ("Product #" + str(product["id"]))
    _record_promotion(
        product["seller"], product["id"],
        "Featured promo" if is_featured else "Promo media",
        final_title,
        sponsor_amount or price_raw or 0, 30, session.get("admin_username") or "Admin",
        status="Active",
        notes="Admin promo rescue" + (" (media replaced)" if has_upload else " (details corrected)"),
        product_title=product.get("title"), source="vendor-promo-rescue",
    )
    vendor = query_db("SELECT id FROM users WHERE username = ?", (product["seller"],), one=True)
    if vendor:
        _admin_notify_user(
            vendor["id"],
            "Listing updated by BizHub",
            f"BizHub administration updated the details or media for '{final_title}'.",
        )
    return jsonify({
        "success": True,
        "url": url,
        "kind": kind,
        "product_id": product["id"],
        "message": f"Rescued '{final_title}' for @{product['seller']}.",
    })


@app.route("/admin/promo-ad", methods=["POST"])
def admin_promo_ad():
    """Replace the 30-second promo spot. Uploads to Cloudinary, stores the URL."""
    if session.get("role") != "Admin":
        return redirect(url_for("login"))
    upload = request.files.get("promo_video")
    if not upload or not upload.filename:
        return redirect(url_for("admin_dashboard", promo_error="Choose a video file first."))
    try:
        result = _cloudinary_upload_file(upload, "bizhub/promo", resource_type="video")
        url = result.get("secure_url") or result.get("url") if isinstance(result, dict) else str(result)
        if not url:
            raise ValueError("Cloudinary returned no URL")
        _ensure_saved_carts_table()
        query_db(
            "CREATE TABLE IF NOT EXISTS site_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        query_db(
            "INSERT INTO site_settings (key, value) VALUES ('promo_ad_url', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (url,),
        )
        _record_promotion(
            None, None, "Site promo ad", "Today's Deals promo spot", 0, 30,
            session.get("admin_username") or "Admin", status="Active",
            reference=url, notes="30-second promo video replaced by admin",
            source="promo-ad",
        )
        return redirect(url_for("admin_dashboard", promo_ok="Promo ad replaced."))
    except Exception as exc:
        logger.warning("Promo ad upload failed: %s", exc)
        return redirect(url_for("admin_dashboard", promo_error="Upload failed — check Cloudinary credentials."))


def _referral_panel_counts():
    """Unseen referrals and referrals still waiting for a reward."""
    unseen = query_db(
        "SELECT COUNT(*) AS total FROM referral_sources WHERE COALESCE(seen, 0) = 0",
        one=True,
    )
    placeholders = ", ".join("?" for _ in REFERRAL_USER_SOURCES)
    pending = query_db(
        "SELECT COUNT(*) AS total FROM referral_sources r "
        "JOIN users u ON lower(u.username) = lower(r.referrer) "
        "WHERE COALESCE(r.rewarded, 0) = 0 "
        "AND lower(COALESCE(r.source, '')) IN (" + placeholders + ")",
        tuple(REFERRAL_USER_SOURCES),
        one=True,
    )
    return int((unseen or {}).get("total") or 0), int((pending or {}).get("total") or 0)


@app.route("/admin/referrals")
def admin_referrals():
    """Referral answers behind the “How customers found BizHub” panel."""
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    _ensure_referral_table()
    rows = query_db(
        "SELECT source, COUNT(*) AS total FROM referral_sources GROUP BY source"
    ) or []
    rich_sql = (
        "SELECT r.id, r.username, r.source, r.referrer, r.created_at, r.seen, r.rewarded, "
        "r.reward_points, r.rewarded_at, r.referrer_user_id, "
        "u.id AS referrer_id, u.username AS referrer_username, "
        "u.company_name AS referrer_company, COALESCE(la.points, 0) AS referrer_points "
        "FROM referral_sources r "
        "LEFT JOIN users u ON lower(u.username) = lower(r.referrer) "
        "LEFT JOIN loyalty_accounts la ON la.user_id = u.id "
        "ORDER BY r.id DESC LIMIT 60"
    )
    try:
        recent = query_db(rich_sql) or []
    except Exception:
        logger.warning("Referral join failed, using plain rows", exc_info=True)
        recent = query_db(
            "SELECT id, username, source, referrer, created_at, seen, rewarded, "
            "reward_points, rewarded_at FROM referral_sources ORDER BY id DESC LIMIT 60"
        ) or []
    items = []
    for row in recent:
        item = dict(row)
        source = str(item.get("source") or "").strip()
        item["source_label"] = REFERRAL_SOURCE_LABELS.get(source, source.title() or "Other")
        item["is_new"] = not int(item.get("seen") or 0)
        item["rewarded"] = bool(int(item.get("rewarded") or 0))
        item["reward_points"] = int(item.get("reward_points") or 0)
        item["referrer_display"] = (
            item.get("referrer_company")
            or item.get("referrer_username")
            or item.get("referrer")
            or ""
        )
        item["rewardable"] = bool(
            source in REFERRAL_USER_SOURCES
            and str(item.get("referrer") or "").strip()
            and item.get("referrer_id")
            and not item["rewarded"]
        )
        items.append(item)
    new_count, pending_rewards = _referral_panel_counts()
    return jsonify({
        "success": True,
        "totals": {r["source"]: r["total"] for r in rows},
        "labels": REFERRAL_SOURCE_LABELS,
        "recent": items,
        "new_count": new_count,
        "pending_rewards": pending_rewards,
        "reward_points": list(REFERRAL_REWARD_POINTS),
    })


@app.route("/admin/referrals/<int:referral_id>/seen", methods=["POST"])
def admin_referral_seen(referral_id):
    """Opening a referral clears its purple NEW flag and lowers the counter."""
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    _ensure_referral_table()
    row = query_db(
        "SELECT id, seen FROM referral_sources WHERE id = ?", (referral_id,), one=True
    )
    if not row:
        return jsonify({"success": False, "error": "That referral no longer exists."}), 404
    if not int(row.get("seen") or 0):
        query_db("UPDATE referral_sources SET seen = 1 WHERE id = ?", (referral_id,))
    new_count, pending_rewards = _referral_panel_counts()
    return jsonify({
        "success": True,
        "id": referral_id,
        "new_count": new_count,
        "pending_rewards": pending_rewards,
    })


@app.route("/admin/referrals/<int:referral_id>/reward", methods=["POST"])
def admin_reward_referral(referral_id):
    """Award loyalty points to the member who brought a new customer in.

    The referrer is credited, both people are told in-app, by phone push and by
    email, and the referral is stamped as rewarded so the button can never pay
    the same referral twice.
    """
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    _ensure_referral_table()
    payload = request.get_json(silent=True) or request.form
    try:
        points = int(payload.get("points") or 0)
    except (TypeError, ValueError):
        points = 0
    if points not in REFERRAL_REWARD_POINTS:
        return jsonify({
            "success": False,
            "error": "Choose 10, 20, 30, 40 or 50 points.",
        }), 400
    referral = query_db(
        "SELECT * FROM referral_sources WHERE id = ?", (referral_id,), one=True
    )
    if not referral:
        return jsonify({"success": False, "error": "That referral no longer exists."}), 404
    if int(referral.get("rewarded") or 0):
        return jsonify({
            "success": False,
            "error": "This referral has already been rewarded.",
        }), 400
    source = str(referral.get("source") or "").strip()
    if source not in REFERRAL_USER_SOURCES:
        return jsonify({
            "success": False,
            "error": "Only a person who referred this customer can be rewarded.",
        }), 400
    referrer_name = str(referral.get("referrer") or "").strip().lstrip("@")
    if not referrer_name:
        return jsonify({
            "success": False,
            "error": "This answer has no referrer to reward.",
        }), 400
    referrer = query_db(
        "SELECT id, username, company_name, email FROM users WHERE lower(username) = lower(?)",
        (referrer_name,), one=True,
    )
    if not referrer:
        return jsonify({
            "success": False,
            "error": "The referrer's account no longer exists.",
        }), 404
    referred = query_db(
        "SELECT id, username FROM users WHERE lower(username) = lower(?)",
        (str(referral.get("username") or ""),), one=True,
    )
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "INSERT OR IGNORE INTO loyalty_accounts (user_id, points, updated_at) VALUES (?, 0, ?)",
        (referrer["id"], now),
    )
    query_db(
        "UPDATE loyalty_accounts SET points = COALESCE(points, 0) + ?, updated_at = ? "
        "WHERE user_id = ?",
        (points, now, referrer["id"]),
    )
    balance_row = query_db(
        "SELECT points FROM loyalty_accounts WHERE user_id = ?", (referrer["id"],), one=True
    )
    balance = int((balance_row or {}).get("points") or 0)
    try:
        import time as _time
        query_db(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, ?, ?, 'Referral reward', ?)",
            (referrer["id"], -int(_time.time() * 1000), points, now),
        )
    except Exception:
        logger.warning(
            "Could not record the referral reward for user %s", referrer["id"], exc_info=True
        )
    query_db(
        "UPDATE referral_sources SET rewarded = 1, reward_points = ?, rewarded_at = ?, "
        "rewarded_by = ?, seen = 1, referrer_user_id = ? WHERE id = ?",
        (
            points,
            now,
            session.get("admin_username") or session.get("username") or "Admin",
            referrer["id"],
            referral_id,
        ),
    )
    gift_check = getattr(_core, "_loyalty_gift_check", None)
    if callable(gift_check):
        try:
            gift_check(referrer["id"])
        except Exception:
            logger.debug("Loyalty gift check failed after a referral reward", exc_info=True)
    # Referral milestones: 5, 10, 15 and 20 rewarded referrals pay a bonus on
    # top of the per-referral points, up to the 500 the member is promised.
    try:
        import loyalty_engine
        loyalty_engine.referral_bonus(referrer["id"])
    except Exception:
        logger.debug("Referral milestone bonus skipped", exc_info=True)
    referrer_handle = referrer.get("username") or referrer_name
    referred_handle = (referred or {}).get("username") or str(referral.get("username") or "")
    loyalty_link = url_for("features") + "#loyalty-gifts"
    _admin_notify_user(
        referrer["id"],
        f"You earned {points} loyalty points 🎉",
        f"@{referred_handle} joined BizHub because you referred them. "
        f"{points} loyalty points have been added to your balance — you now have {balance}. "
        "Keep inviting people to BizHub and you will earn more points to spend on marketplace purchases.",
        loyalty_link,
        channels=("inapp", "push", "email"),
    )
    if referred:
        _admin_notify_user(
            referred["id"],
            "Your referral earned a loyalty bonus 💜",
            f"@{referrer_handle} earned {points} loyalty points for introducing you to BizHub. "
            "Tell your friends and family about BizHub too — every person you bring earns you "
            "loyalty points you can spend on marketplace purchases.",
            loyalty_link,
            channels=("inapp", "push", "email"),
        )
    new_count, pending_rewards = _referral_panel_counts()
    message = (
        f"{points} loyalty points added to @{referrer_handle}. "
        f"Their balance is now {balance}."
    )
    if is_ajax_request():
        return jsonify({
            "success": True,
            "message": message,
            "id": referral_id,
            "points": points,
            "balance": balance,
            "referrer": referrer_handle,
            "new_count": new_count,
            "pending_rewards": pending_rewards,
        })
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#refHub")


@app.route("/admin/vendors/<int:vendor_id>/release-hold", methods=["POST"])
def admin_release_vendor_hold(vendor_id):
    """Admin-only: lift a payment hold once the vendor has settled their debt."""
    if not session.get("username") or not is_admin():
        return redirect(url_for("admin_dashboard", error="Only an admin can release a payment hold."))
    vendor = query_db("SELECT id, username FROM users WHERE id = ?", (vendor_id,), one=True)
    if not vendor:
        return redirect(url_for("admin_dashboard", error="That vendor account no longer exists."))
    engine = bh_payments()
    debt = engine.vendor_debt(vendor_id) if engine else 0
    if debt > 0:
        return redirect(
            url_for(
                "admin_dashboard",
                error="This vendor still owes GH₵%.2f. Collect it before releasing the hold."
                % (debt / 100.0),
            )
        )
    query_db(
        "UPDATE users SET payment_hold = 0, payment_hold_at = NULL WHERE id = ?", (vendor_id,)
    )
    invalidate_vendor_holds()
    notified = _admin_notify_user(
        vendor_id,
        "Payment hold released",
        "Your BizHub payment hold has been released. Your account can receive payments again.",
        url_for("notifications"),
    )
    result = "Payment hold released."
    if not notified:
        result += " The vendor notification could not be recorded."
    return redirect(url_for("admin_dashboard", success=result))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if is_admin():
        return redirect(url_for("admin_dashboard"))
    if request.method == "POST":
        username_input = request.form.get("username", "").strip()
        password_input = request.form.get("password", "")
        authenticated = False
        authenticated_username = None
        configured_username = get_admin_username()
        configured_password = get_admin_password()
        # SAFE: Strip and compare safely - compare_digest needs same length for str, so check length first or use hmac safe
        configured_username_clean = (configured_username or "").strip()
        configured_password_clean = (configured_password or "").strip()
        username_input_clean = (username_input or "").strip()
        if (
            configured_username_clean
            and configured_password_clean
            and len(username_input_clean) == len(configured_username_clean)
            and len(password_input) == len(configured_password_clean)
            and secrets.compare_digest(
                username_input_clean.casefold(),
                configured_username_clean.casefold(),
            )
            and secrets.compare_digest(password_input, configured_password_clean)
        ):
            authenticated = True
            authenticated_username = configured_username
        else:
            admin = query_db(
                "SELECT * FROM admin_users WHERE lower(username) = lower(?)",
                (username_input,),
                one=True,
            )
            if admin and check_password_hash(
                admin["password_hash"],
                password_input,
            ):
                authenticated = True
                authenticated_username = admin["username"]
        if not authenticated:
            return render_template(
                "admin_login.html",
                login_error="Invalid administrator credentials.",
            )
        # Keep the CSRF token across the privilege change. session.clear() used
        # to wipe it, so any form already open in another tab (or the login page
        # itself after a failed attempt) posted a token the new session no
        # longer knew and was rejected with "Invalid or missing CSRF token."
        csrf_token = session.get("_csrf_token")
        session.clear()
        if csrf_token:
            session["_csrf_token"] = csrf_token
        session["is_admin"] = True
        session["admin_username"] = authenticated_username
        session["role"] = "Admin"
        # Let the admin browse the marketplace as a signed-in customer. Without
        # this the public pages see no username and bounce every nav to login.
        session["username"] = authenticated_username
        _ensure_admin_user_row(authenticated_username)
        return redirect(url_for("admin_dashboard"))
    return render_template("admin_login.html", login_error=None)


@app.route("/admin/signup", methods=["GET", "POST"])
def admin_signup():
    if not admin_signup_available():
        return redirect(url_for("admin_login"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        if not username or not password:
            return render_template("admin_signup.html", admin_error="Username and password are required.")
        if len(password) < 12:
            return render_template("admin_signup.html", admin_error="Admin password must be at least 12 characters.")
        if password != confirm_password:
            return render_template("admin_signup.html", admin_error="The passwords do not match.")
        try:
            query_db("INSERT INTO admin_users (username, password_hash, created_at) VALUES (?, ?, ?)", (username, generate_password_hash(password), datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError:
            return render_template("admin_signup.html", admin_error="That admin username is already taken.")
        return redirect(url_for("admin_login", registered="1"))
    return render_template("admin_signup.html")


@app.route("/admin/featured/<int:sponsor_id>/activate", methods=["POST"])
def admin_featured_activate(sponsor_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    row = _sponsor_promo_context(sponsor_id)
    if not row:
        return _admin_action_response(False, "That featured placement no longer exists.", 404)
    starts_at, ends_at = sponsor_window()
    query_db("UPDATE sponsored_listings SET status='paid', starts_at=?, ends_at=?, paid_at=? WHERE id=?",
             (starts_at, ends_at, datetime.now(timezone.utc).isoformat(), sponsor_id))
    _record_promotion(
        row.get("vendor_username"), row.get("product_id"), "Featured placement",
        row.get("product_title") or f"Sponsored listing #{sponsor_id}",
        row.get("amount") or 0, SPONSOR_DURATION_DAYS,
        session.get("admin_username") or "Admin", status="Active",
        reference=row.get("reference"), notes="Activated by admin",
        product_title=row.get("product_title"), source="featured-activate",
    )
    _admin_notify_user(
        row.get("vendor_id"),
        "Featured placement activated",
        f"Your featured placement for '{row.get('product_title') or 'your listing'}' is now live.",
    )
    return _admin_action_response(True, f"Featured placement #{sponsor_id} is now live.", reload=True)


@app.route("/admin/featured/<int:sponsor_id>/extend", methods=["POST"])
def admin_featured_extend(sponsor_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    try:
        days = max(1, min(90, int(request.form.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7
    row = _sponsor_promo_context(sponsor_id)
    if not row:
        return _admin_action_response(False, "That featured placement no longer exists.", 404)
    base = (row.get("ends_at") or sponsor_now_iso())[:19].replace("T", " ")
    try:
        new_end = (datetime.strptime(base, "%Y-%m-%d %H:%M:%S") + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        new_end = (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    query_db("UPDATE sponsored_listings SET status='paid', ends_at=? WHERE id=?", (new_end, sponsor_id))
    _record_promotion(
        row.get("vendor_username"), row.get("product_id"), "Featured extension",
        row.get("product_title") or f"Sponsored listing #{sponsor_id}",
        row.get("amount") or 0, days,
        session.get("admin_username") or "Admin", status="Active",
        reference=row.get("reference"), notes=f"Extended by {days} day(s) by admin",
        product_title=row.get("product_title"), source="featured-extend",
    )
    _admin_notify_user(
        row.get("vendor_id"),
        "Featured placement extended",
        f"Your featured placement for '{row.get('product_title') or 'your listing'}' was extended by {days} day(s).",
    )
    return _admin_action_response(
        True, f"Featured placement #{sponsor_id} extended by {days} day(s).", reload=True
    )


@app.route("/admin/featured/<int:sponsor_id>/revoke", methods=["POST"])
def admin_featured_revoke(sponsor_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    row = _sponsor_promo_context(sponsor_id)
    if not row:
        return _admin_action_response(False, "That featured placement no longer exists.", 404)
    query_db("UPDATE sponsored_listings SET status='revoked', ends_at=? WHERE id=?",
             (sponsor_now_iso(), sponsor_id))
    _record_promotion(
        row.get("vendor_username"), row.get("product_id"), "Featured revoked",
        row.get("product_title") or f"Sponsored listing #{sponsor_id}",
        row.get("amount") or 0, 0,
        session.get("admin_username") or "Admin", status="Revoked",
        reference=row.get("reference"), notes="Revoked by admin",
        product_title=row.get("product_title"), source="featured-revoke",
    )
    _admin_notify_user(
        row.get("vendor_id"),
        "Featured placement ended",
        f"Your featured placement for '{row.get('product_title') or 'your listing'}' has ended. Contact BizHub support if you need more information.",
    )
    return _admin_action_response(True, f"Featured placement #{sponsor_id} revoked.", reload=True)


@app.route("/admin/publish-failures/<int:failure_id>/approve", methods=["POST"])
def admin_publish_failure_approve(failure_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    row = query_db("SELECT * FROM publish_failures WHERE id=?", (failure_id,), one=True)
    if not row:
        return _admin_action_response(False, "That failed publish no longer exists.", 404)
    if (row.get("status") or "pending") != "pending":
        return _admin_action_response(False, "This failed publish was already handled.", 409)
    vendor = query_db(
        "SELECT * FROM users WHERE id=? OR lower(username)=lower(?) "
        "ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END LIMIT 1",
        (row.get("vendor_id"), row.get("vendor_username"), row.get("vendor_id")), one=True,
    )
    if not vendor:
        return _admin_action_response(False, "The vendor account for this listing no longer exists.", 404)
    listing_type = (row.get("listing_type") or "general").strip().lower()
    try:
        product_id = _admin_create_listing(
            vendor, row.get("title") or "Untitled listing", row.get("description"),
            row.get("price"), row.get("category"), row.get("menu_type"),
            row.get("image_file"), row.get("video_file"),
            0 if vendor.get("role") == "Fast Food" else 1,
            listing_type=listing_type,
            sponsor_amount=SPONSOR_PRICE_GHS if listing_type in {"featured", "sponsored"} else None,
        )
    except ValueError as exc:
        return _admin_action_response(False, str(exc), 400)
    query_db("UPDATE publish_failures SET status='resolved', resolved_product_id=?, resolved_at=? WHERE id=?",
             (product_id, datetime.now(timezone.utc).isoformat(), failure_id))
    _admin_notify_user(
        vendor["id"],
        "Your listing is now published",
        f"BizHub administration published '{row.get('title') or 'your listing'}' to your store.",
        channels=("inapp", "email", "push"),
    )
    return _admin_action_response(
        True,
        f"Published '{row.get('title') or 'listing'}' for @{vendor['username']}.",
        product_id=product_id, reload=True,
    )


@app.route("/admin/publish-failures/<int:failure_id>/publish", methods=["POST"])
def admin_publish_failure_publish(failure_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    row = query_db("SELECT * FROM publish_failures WHERE id=?", (failure_id,), one=True)
    if not row:
        return _admin_action_response(False, "That failed publish no longer exists.", 404)
    if (row.get("status") or "pending") != "pending":
        return _admin_action_response(False, "This failed publish was already handled.", 409)
    vendor = query_db(
        "SELECT * FROM users WHERE id=? OR lower(username)=lower(?) "
        "ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END LIMIT 1",
        (row.get("vendor_id"), row.get("vendor_username"), row.get("vendor_id")), one=True,
    )
    if not vendor:
        return _admin_action_response(False, "The vendor account for this listing no longer exists.", 404)
    listing_type = (request.form.get("listing_type") or row.get("listing_type") or "general").strip().lower()
    is_promo = request.form.get("is_promo") == "1"
    stock_quantity = 0 if vendor.get("role") == "Fast Food" else (
        request.form.get("promo_stock_quantity") or request.form.get("stock_quantity")
        if is_promo else request.form.get("stock_quantity")
    )
    if is_promo and vendor.get("role") != "Fast Food":
        try:
            if int(stock_quantity or 0) < 1:
                return _admin_action_response(False, "Enter a promo quantity greater than zero.", 400)
        except (TypeError, ValueError):
            return _admin_action_response(False, "Enter a valid promo quantity.", 400)
    try:
        if is_promo:
            _admin_validate_promotion(
                request.form.get("promo_title"),
                request.form.get("promo_main_price") or request.form.get("price"),
                request.form.get("promo_discount"),
                request.form.get("promo_starts_at"), request.form.get("promo_ends_at"),
            )
        product_id = _admin_create_listing(
            vendor,
            (request.form.get("title") or row.get("title") or "Untitled listing").strip(),
            (request.form.get("description") or row.get("description") or "").strip(),
            request.form.get("price") or row.get("price"),
            (request.form.get("category") or row.get("category") or "Other").strip(),
            (request.form.get("menu_type") or row.get("menu_type") or "General").strip(),
            (request.form.get("image_file") or row.get("image_file") or "").strip(),
            (request.form.get("video_file") or row.get("video_file") or "").strip(),
            stock_quantity if stock_quantity not in (None, "") else (0 if vendor.get("role") == "Fast Food" else 1),
            listing_type=listing_type,
            sponsor_amount=SPONSOR_PRICE_GHS if listing_type in {"featured", "sponsored"} else None,
            image_upload=request.files.get("image_upload"),
            video_upload=request.files.get("video_upload"),
            sold_days=(request.form.get("sold_days") or "Everyday").strip(),
            served_with=(request.form.get("served_with") or "").strip(),
            location=(request.form.get("location") or row.get("location") or "").strip(),
        )
        if is_promo:
            _admin_create_promotion(
                vendor, product_id, request.form.get("promo_title"),
                (request.form.get("promo_description") or "").strip(),
                request.form.get("promo_main_price") or request.form.get("price") or row.get("price"),
                request.form.get("promo_discount"),
                request.form.get("promo_starts_at"), request.form.get("promo_ends_at"),
            )
    except ValueError as exc:
        return _admin_action_response(False, str(exc), 400)
    query_db("UPDATE publish_failures SET status='resolved', resolved_product_id=?, resolved_at=? WHERE id=?",
             (product_id, datetime.now(timezone.utc).isoformat(), failure_id))
    if is_promo:
        _admin_notify_user(
            vendor["id"], "Your promotion is live",
            f"BizHub published '{request.form.get('title') or row.get('title') or 'your listing'}' "
            "with your promotion on Today's Deals and your vendor profile.",
            url_for("promotions"), channels=("inapp", "email", "push"),
        )
    else:
        _admin_notify_user(
            vendor["id"],
            "Your listing is now published",
            f"BizHub administration published '{request.form.get('title') or row.get('title') or 'your listing'}' to your store.",
            channels=("inapp", "email", "push"),
        )
    return _admin_action_response(
        True,
        f"Published '{request.form.get('title') or row.get('title') or 'listing'}' for @{vendor['username']}.",
        product_id=product_id, reload=True,
    )


@app.route("/admin/publish-failures/<int:failure_id>/dismiss", methods=["POST"])
def admin_publish_failure_dismiss(failure_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    row = query_db("SELECT id, status, vendor_id, title FROM publish_failures WHERE id=?", (failure_id,), one=True)
    if not row:
        return _admin_action_response(False, "That failed publish no longer exists.", 404)
    if (row.get("status") or "pending") != "pending":
        return _admin_action_response(False, "This failed publish was already handled.", 409)
    query_db("UPDATE publish_failures SET status='dismissed', resolved_at=? WHERE id=?",
             (datetime.now(timezone.utc).isoformat(), failure_id))
    _admin_notify_user(
        row.get("vendor_id"),
        "Listing submission reviewed",
        f"Your submission '{row.get('title') or 'listing'}' was not published. Contact BizHub support if you need help.",
        channels=("inapp", "email", "push"),
    )
    return _admin_action_response(True, "Failed publish dismissed.", reload=True)


@app.route("/admin/manual-listing", methods=["POST"])
def admin_manual_listing():
    if not is_admin():
        return redirect(url_for("admin_login"))
    vendor_username = (request.form.get("vendor_username") or "").strip()
    vendor = query_db("SELECT * FROM users WHERE lower(username)=lower(?)", (vendor_username,), one=True)
    if not vendor:
        return _admin_action_response(False, "Choose a valid vendor or kitchen.", 400)
    title = (request.form.get("title") or "").strip()
    if not title:
        return _admin_action_response(False, "Enter a listing title.", 400)
    listing_type = (request.form.get("listing_type") or "general").strip().lower()
    if listing_type not in {"general", "featured", "sponsored"}:
        listing_type = "general"
    if listing_type == "sponsored":
        listing_type = "featured"
    is_promo = request.form.get("is_promo") == "1"
    stock_quantity = 0 if vendor.get("role") == "Fast Food" else (
        request.form.get("promo_stock_quantity") or request.form.get("stock_quantity")
        if is_promo else request.form.get("stock_quantity")
    )
    if is_promo and vendor.get("role") != "Fast Food":
        try:
            if int(stock_quantity or 0) < 1:
                return _admin_action_response(False, "Enter a promo quantity greater than zero.", 400)
        except (TypeError, ValueError):
            return _admin_action_response(False, "Enter a valid promo quantity.", 400)
    try:
        if is_promo:
            _admin_validate_promotion(
                request.form.get("promo_title"),
                request.form.get("promo_main_price") or request.form.get("price"),
                request.form.get("promo_discount"),
                request.form.get("promo_starts_at"), request.form.get("promo_ends_at"),
            )
        product_id = _admin_create_listing(
            vendor, title, (request.form.get("description") or "").strip(),
            request.form.get("price") or 0,
            (request.form.get("category") or "Other").strip(),
            (request.form.get("menu_type") or "General").strip(),
            (request.form.get("image_file") or "").strip(),
            (request.form.get("video_file") or "").strip(),
            stock_quantity if stock_quantity not in (None, "") else (0 if vendor.get("role") == "Fast Food" else 1),
            listing_type=listing_type,
            sponsor_amount=SPONSOR_PRICE_GHS if listing_type == "featured" else None,
            image_upload=request.files.get("image_upload"),
            video_upload=request.files.get("video_upload"),
            sold_days=(request.form.get("sold_days") or "Everyday").strip(),
            served_with=(request.form.get("served_with") or "").strip(),
            location=(request.form.get("location") or "").strip(),
        )
        if is_promo:
            _admin_create_promotion(
                vendor, product_id, request.form.get("promo_title"),
                (request.form.get("promo_description") or "").strip(),
                request.form.get("promo_main_price") or request.form.get("price"),
                request.form.get("promo_discount"),
                request.form.get("promo_starts_at"), request.form.get("promo_ends_at"),
            )
    except ValueError as exc:
        return _admin_action_response(False, str(exc), 400)
    label = "paid featured listing" if listing_type == "featured" else "general listing"
    if listing_type == "featured":
        _record_promotion(
            vendor["username"], product_id, "Featured listing", title,
            SPONSOR_PRICE_GHS, SPONSOR_DURATION_DAYS,
            session.get("admin_username") or "Admin", status="Active",
            notes="Published by admin as a featured listing",
            product_title=title, source="manual-listing",
        )
    if is_promo:
        _admin_notify_user(
            vendor["id"], "Your promotion is live",
            f"BizHub published '{title}' with your promotion on Today's Deals and your vendor profile.",
            url_for("promotions"), channels=("inapp", "email", "push"),
        )
    else:
        _admin_notify_user(
            vendor["id"], "Listing published",
            f"BizHub administration published '{title}' to your store.",
            channels=("inapp", "email", "push"),
        )
    return _admin_action_response(
        True,
        f"Published {label} '{title}' for @{vendor['username']}.",
        product_id=product_id, reload=True,
    )


@app.route("/admin/sparks", methods=["POST"])
def admin_post_spark():
    """Publish a BizHub official Spark — a picture or a 30-second video.

    Official Sparks live in the same table as vendor Sparks, owned by the
    dedicated "BizHub official" account, so they appear in the homepage Sparks
    strip and on the Sparks page with no extra plumbing.
    """
    if not is_admin():
        return redirect(url_for("admin_login"))
    caption = (request.form.get("caption") or "").strip()[:280]
    spark_text = (request.form.get("spark_text") or "").strip()[:280]
    spark_text_bg = (request.form.get("spark_text_bg") or "").strip()[:32]
    badge_tier = (request.form.get("badge_tier") or "").strip().lower()[:16]
    if badge_tier not in ("blue", "gold", "purple", "ultra"):
        badge_tier = ""
    allowed_text_backgrounds = {
        "#1F2C34", "#0B192C", "#4A1D6A", "#7A1F4B", "#0B4F3F", "#8A5A00",
    }
    media_url = (request.form.get("media_url") or "").strip()
    image_upload = request.files.get("image_upload")
    video_upload = request.files.get("video_upload")
    has_image = bool(image_upload and getattr(image_upload, "filename", ""))
    has_video = bool(video_upload and getattr(video_upload, "filename", ""))
    sources = sum(1 for flag in (bool(media_url), has_image, has_video) if flag)
    if sources == 0 and not spark_text:
        return _admin_action_response(
            False, "Add a picture, a video, a Cloudinary link, or write a text Spark.", 400
        )
    if sources > 1:
        return _admin_action_response(
            False, "Choose one media source: upload a picture, upload a video, or paste a link.", 400
        )

    official = _ensure_official_spark_account()
    if not official:
        return _admin_action_response(False, "The BizHub official account could not be prepared.", 500)
    vendor_id = int(official["id"])

    media_type = "image"
    stored_url = ""
    if media_url:
        if _is_cloudinary_video_url(media_url):
            media_type = "video"
        elif _is_cloudinary_image_url(media_url):
            media_type = "image"
        else:
            return _admin_action_response(
                False, "That link is not a Cloudinary image or video URL.", 400
            )
        stored_url = media_url
    elif has_image:
        extension = os.path.splitext(image_upload.filename)[1].lower()
        if extension not in SPARK_IMAGE_EXTENSIONS:
            return _admin_action_response(False, "Pictures must be PNG, JPG, WEBP or GIF.", 400)
        stored_url = _cloudinary_upload_file(
            image_upload, "bizhub/sparks/%d" % vendor_id, "image"
        ) or ""
        if not stored_url:
            stored_url = _save_official_spark_file(image_upload, vendor_id)
        if not stored_url:
            return _admin_action_response(
                False, "The picture could not be saved. Try a smaller file.", 400
            )
    elif has_video:
        extension = os.path.splitext(video_upload.filename)[1].lower()
        if extension not in SPARK_VIDEO_EXTENSIONS:
            return _admin_action_response(False, "Videos must be MP4, WEBM or MOV.", 400)
        size = _video_upload_size(video_upload)
        if size and size > SPARK_VIDEO_MAX_BYTES:
            return _admin_action_response(False, "Sparks must be 40 MB or smaller.", 400)
        duration = _probe_video_duration(video_upload)
        if duration is None:
            try:
                duration = float(request.form.get("duration") or 0) or None
            except (TypeError, ValueError):
                duration = None
        if duration is not None and duration > SPARK_OFFICIAL_MAX_SECONDS + 0.5:
            return _admin_action_response(
                False,
                "Official Sparks must be 30 seconds or shorter (this clip is %.1fs)." % duration,
                400,
            )
        media_type = "video"
        stored_url = _cloudinary_upload_file(
            video_upload, "bizhub/sparks/%d" % vendor_id, "video"
        ) or ""
        if not stored_url:
            stored_url = _save_official_spark_file(video_upload, vendor_id)
        if not stored_url:
            return _admin_action_response(
                False, "The video could not be saved. Try a smaller file.", 400
            )

    else:
        # Text-only Spark: no media file, the words are the Spark.
        media_type = "text"
        stored_url = ""
        caption = caption or spark_text
        if spark_text_bg not in allowed_text_backgrounds:
            return _admin_action_response(False, "Choose an available text Spark background.", 400)

    now = datetime.now(timezone.utc)
    query_db(
        "INSERT INTO sparks (vendor_id, media_url, media_type, caption, created_at, expires_at, "
        "text_background, text_color, text_font, is_official, badge_tier) "
        "VALUES (?,?,?,?,?,?,?,?,?,1,?)",
        (vendor_id, stored_url, media_type, caption, now.isoformat(),
         (now + timedelta(hours=24)).isoformat(),
         spark_text_bg if media_type == "text" else "#1F2C34", "#FFFFFF", "bold",
         badge_tier or None),
    )
    return _admin_action_response(
        True,
        "BizHub official Spark published — it is live on the homepage and the Sparks page.",
        reload=True,
    )


@app.route("/admin/sparks/<int:spark_id>/delete", methods=["POST"])
def admin_delete_spark(spark_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    spark = query_db(
        "SELECT id, media_url, media_type FROM sparks WHERE id = ?", (spark_id,), one=True
    )
    if not spark:
        return _admin_action_response(False, "That Spark no longer exists.", 404)
    try:
        if (spark.get("media_type") or "") == "video":
            _delete_cloudinary_video_url(spark.get("media_url"))
        else:
            _delete_cloudinary_image_url(spark.get("media_url"))
        _delete_local_spark_url(spark.get("media_url"))
    except Exception:
        logger.warning("Spark media cleanup skipped", exc_info=True)
    query_db("DELETE FROM sparks WHERE id = ?", (spark_id,))
    return _admin_action_response(True, "Spark removed.", reload=True)


@app.route("/admin/hive", strict_slashes=False)
def admin_hive_dashboard():
    """Admin-only view of the platform Admin Hive wallet."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    owner_username = (os.environ.get("TOZOTS_ADMIN_USERNAME") or "").strip()
    try:
        admin_hive = get_admin_hive()
    except Exception:
        admin_hive = None
    try:
        breakdown = get_admin_income_breakdown() or {}
    except Exception:
        breakdown = {}
    locked_hives = query_db(
        "SELECT ha.*, u.username, u.email FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id "
        "WHERE ha.is_locked=1 ORDER BY ha.updated_at DESC LIMIT 50") or []
    fraud_alerts = query_db(
        "SELECT * FROM tozots_hive_fraud_alerts ORDER BY created_at DESC LIMIT 50") or []
    all_hives = query_db(
        "SELECT ha.*, u.username, u.email, "
        "(SELECT COUNT(*) FROM tozots_hive_recovery WHERE hive_id=ha.id) AS has_recovery "
        "FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id ORDER BY ha.balance DESC LIMIT 100") or []
    return admin_hive_recovery_panel()


@app.route("/admin/hive/bootstrap-owner", methods=["POST"])
def admin_hive_bootstrap_owner():
    """Idempotently create the users row that owns the Admin Hive."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    owner_username = (os.environ.get("TOZOTS_ADMIN_USERNAME") or "").strip()
    if not owner_username:
        return redirect(url_for("admin_hive_dashboard", owner="unset"))
    existing = query_db("SELECT id FROM users WHERE lower(username) = lower(?)", (owner_username,), one=True)
    if existing:
        get_or_create_hive(existing["id"])
        return redirect(url_for("admin_hive_dashboard", owner="exists"))
    stamp = datetime.now(timezone.utc).isoformat()
    query_db(
        """INSERT INTO users (username, email, password_hash, role, seller_type, company_name,
               plan, trial_started_at, subscription_expires_at, registered_at, account_status)
           VALUES (?, ?, ?, 'Admin', 'Individual', ?, 'super', ?, ?, ?, 'Active')""",
        (owner_username, _core.SUPPORT_EMAIL,
         generate_password_hash(secrets.token_urlsafe(32)), owner_username, stamp, stamp, stamp),
    )
    created = query_db("SELECT id FROM users WHERE username = ?", (owner_username,), one=True)
    if created:
        get_or_create_hive(created["id"])
    return redirect(url_for("admin_hive_dashboard", owner="created"))


@app.route("/admin/loyalty-gifts/<int:claim_id>/pay", methods=["POST"])
def pay_loyalty_gift(claim_id):
    """Pay an unlocked loyalty gift from the Tozots wallet into the member's wallet."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    claim = query_db(
        "SELECT c.*, u.username, u.company_name FROM loyalty_gift_claims c "
        "JOIN users u ON u.id = c.user_id WHERE c.id = ?",
        (claim_id,), one=True,
    )
    if not claim:
        return redirect(url_for("admin_dashboard", gift_error="That gift claim was not found.") + "#loyalty-gifts")
    if claim["status"] != "Pending":
        return redirect(url_for("admin_dashboard", gift_error="That gift has already been handled.") + "#loyalty-gifts")
    admin = _admin_account()
    if not admin:
        return redirect(url_for("admin_dashboard", gift_error="Set TOZOTS_ADMIN_USERNAME so the Tozots wallet has an owner.") + "#loyalty-gifts")
    amount = round(float(claim["gift_value"] or 0), 2)
    if amount <= 0:
        return redirect(url_for("admin_dashboard", gift_error="This gift has no value.") + "#loyalty-gifts")
    now = datetime.now(timezone.utc).isoformat()
    # Double-entry: Tozots drawings (3000) -> Wallet liability (2000).
    try:
        if Ledger is not None:
            Ledger(query_db).post(
                f"gift-{claim_id}",
                "Loyalty gift",
                f"Loyalty gift for {claim['username']} at {claim['tier_points']} points",
                [
                    ("3000", 0, DEBIT, int(round(amount * 100))),
                    ("2000", claim["user_id"], CREDIT, int(round(amount * 100))),
                ],
            )
    except Exception:
        logger.exception("Ledger post failed for gift %s; falling back to balance updates", claim_id)
    query_db("UPDATE users SET wallet_balance = COALESCE(wallet_balance, 0) + ? WHERE id = ?", (amount, claim["user_id"]))
    query_db("UPDATE users SET wallet_balance = COALESCE(wallet_balance, 0) - ? WHERE id = ?", (amount, admin["id"]))
    query_db("UPDATE loyalty_gift_claims SET status = 'Paid', paid_at = ? WHERE id = ?", (now, claim_id))
    create_notification(
        claim["user_id"], "gift", "Gift paid 🎁",
        f"GH₵{amount:.2f} was added to your BizHub wallet from your {claim['tier_points']}-point loyalty gift.",
        url_for("wallet_page"),
        channels=("inapp", "push"),
    )
    return redirect(url_for("admin_dashboard", gift_paid="1") + "#loyalty-gifts")


@app.route("/admin/loyalty-gifts/<int:claim_id>/decline", methods=["POST"])
def decline_loyalty_gift(claim_id):
    """Close a gift claim without paying it."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    claim = query_db("SELECT * FROM loyalty_gift_claims WHERE id = ?", (claim_id,), one=True)
    if not claim or claim["status"] != "Pending":
        return redirect(url_for("admin_dashboard", gift_error="That gift has already been handled.") + "#loyalty-gifts")
    note = (request.form.get("note") or "").strip()[:200]
    query_db(
        "UPDATE loyalty_gift_claims SET status = 'Declined', note = ?, paid_at = ? WHERE id = ?",
        (note or None, datetime.now(timezone.utc).isoformat(), claim_id),
    )
    create_notification(
        claim["user_id"], "gift", "Gift claim closed",
        "Your loyalty gift claim was closed by admin." + (f" Note: {note}" if note else ""),
        url_for("features") + "#loyalty-gifts",
        channels=("inapp", "push"),
    )
    return redirect(url_for("admin_dashboard") + "#loyalty-gifts")


@app.route("/admin/wallets/reconcile", methods=["POST"])
def admin_reconcile_wallets():
    """Run the wallet/ledger reconciliation on demand.

    Answers JSON for the AJAX engine so the four reconciliation tiles can be
    refreshed in place, and falls back to a redirect for a plain form post.
    """
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Your admin session expired. Sign in again."}), 401
        return redirect(url_for("admin_login"))
    result = reconcile_wallet_balances()
    if not result.get("ok"):
        message = result.get("error") or "Reconciliation failed."
        if is_ajax_request():
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("admin_dashboard", gift_error=message) + "#wallet-reconcile")
    if is_ajax_request():
        return jsonify({
            "success": True,
            "message": (
                f"Reconciliation finished — {result.get('checked', 0)} wallets checked, "
                f"{result.get('fixed', 0)} corrected."
            ),
            "checked": result.get("checked", 0),
            "fixed": result.get("fixed", 0),
            "drift_total": round(sum(abs(d["stored"] - d["ledger"]) for d in result.get("drifted", [])), 2),
            "drifted": result.get("drifted", []),
            "ran_at": result.get("ran_at"),
            "ran_at_label": bh_datetime(result.get("ran_at")),
        })
    return redirect(url_for("admin_dashboard", reconciled="1") + "#wallet-reconcile")


@app.route("/admin/tozots-wallet/reconcile", methods=["POST"])
def tozots_wallet_reconcile():
    """Run reconciliation from the Tozots wallet page and stay there."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    result = reconcile_wallet_balances()
    if not result.get("ok"):
        flash(result.get("error") or "Reconciliation failed.", "error")
    else:
        flash(
            f"Reconciliation finished — {result.get('checked', 0)} wallets checked, "
            f"{result.get('fixed', 0)} corrected.",
            "success",
        )
    return redirect(url_for("tozots_wallet_page"))


@app.route("/admin/order-intelligence")
def admin_order_intelligence():
    """Every order, every user, one searchable page.

    The whole index is built in three queries and shipped once as JSON, so
    typing in the search box never touches the network and the phone stays cool.
    """
    if not is_admin():
        return redirect(url_for("admin_login"))
    users = query_db("SELECT * FROM users ORDER BY role, username") or []
    orders = query_db("SELECT * FROM orders ORDER BY id DESC LIMIT 1500") or []
    items = query_db(
        "SELECT order_id, seller, title, quantity, price FROM order_items "
        "WHERE order_id IN (SELECT id FROM orders ORDER BY id DESC LIMIT 1500) "
        "ORDER BY id ASC"
    ) or []
    items_by_order = {}
    for item in items:
        bucket = items_by_order.setdefault(int(item["order_id"]), [])
        if len(bucket) >= 8:
            continue
        bucket.append({
            "t": item.get("title") or "",
            "q": int(item.get("quantity") or 1),
            "p": round(float(item.get("price") or 0), 2),
            "s": item.get("seller") or "",
        })
    order_index = {}
    buyer_map = {}
    seller_map = {}
    for order in orders:
        oid = int(order["id"])
        buyer = order.get("customer_username") or ""
        seller = order.get("vendor_username") or ""
        lines = items_by_order.get(oid, [])
        if not seller and lines:
            seller = lines[0]["s"]
        order_index[str(oid)] = {
            "id": oid,
            "buyer": buyer,
            "seller": seller,
            "total": round(float(order.get("total") or 0), 2),
            "status": order.get("status") or "Pending",
            "payment": order.get("payment_status") or "Unpaid",
            "approval": order.get("approval_status") or "Awaiting vendor approval",
            "stage": order_stage_key(order),
            "created": order.get("created_at") or "",
            "paid_at": order.get("paystack_paid_at") or "",
            "delivered_at": order.get("seller_delivered_at") or "",
            "confirmed_at": order.get("buyer_confirmed_at") or "",
            "source": payment_source_label(order),
            "channel": order.get("payment_channel") or "",
            "coupon": order.get("coupon_code") or "",
            "region": order.get("delivery_region") or "",
            "town": order.get("delivery_town") or "",
            "address": order.get("delivery_address") or "",
            "items": lines,
        }
        if buyer:
            buyer_map.setdefault(buyer, []).append(oid)
        if seller:
            seller_map.setdefault(seller, []).append(oid)
    people = []
    role_counts = {}
    for user in users:
        username = user.get("username") or ""
        bought = buyer_map.get(username, [])
        sold = seller_map.get(username, [])
        spent = sum(order_index[str(i)]["total"] for i in bought)
        earned = sum(order_index[str(i)]["total"] for i in sold)
        role = user.get("role") or "Customer"
        role_counts[role] = role_counts.get(role, 0) + 1
        people.append({
            "id": user.get("id"),
            "u": username,
            "role": role,
            "name": user.get("company_name") or username,
            "email": user.get("email") or "",
            "phone": user.get("whatsapp_number") or user.get("phone") or user.get("phone_number") or "",
            "joined": user.get("registered_at") or "",
            "bought": bought,
            "sold": sold,
            "spent": round(spent, 2),
            "earned": round(earned, 2),
        })
    flags = {}
    try:
        for row in query_db(
            "SELECT username, note, created_at FROM admin_order_flags ORDER BY id DESC LIMIT 500"
        ) or []:
            flags.setdefault(row["username"], []).append({
                "note": row["note"], "at": row["created_at"],
            })
    except Exception:
        pass
    return render_template(
        "admin_order_intel.html",
        payload={"people": people, "orders": order_index, "flags": flags},
        people_count=len(people),
        order_count=len(order_index),
        role_counts=role_counts,
    )


@app.route("/admin/order-intelligence/flag", methods=["POST"])
def admin_order_intelligence_flag():
    if not is_admin():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    username = (request.form.get("username") or "").strip()
    note = (request.form.get("note") or "").strip()[:500]
    if not username or not note:
        return jsonify({"ok": False, "error": "missing"}), 400
    try:
        query_db(
            "CREATE TABLE IF NOT EXISTS admin_order_flags ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, note TEXT, created_at TEXT)"
        )
        query_db(
            "INSERT INTO admin_order_flags (username, note, created_at) VALUES (?, ?, ?)",
            (username, note, datetime.now(timezone.utc).isoformat()),
        )
    except Exception:
        logger.exception("Could not save the admin order flag")
        return jsonify({"ok": False, "error": "save_failed"}), 500
    return jsonify({"ok": True})


@app.route("/admin/order-intelligence/export")
def admin_order_intelligence_export():
    if not is_admin():
        return redirect(url_for("admin_login"))
    from flask import Response
    username = (request.args.get("username") or "").strip()
    if not username:
        return redirect(url_for("admin_order_intelligence"))
    rows = query_db(
        "SELECT * FROM orders WHERE customer_username = ? OR vendor_username = ? "
        "ORDER BY id DESC",
        (username, username),
    ) or []
    lines = ["order_id,buyer,seller,amount,status,payment,approval,stage,created,paid_at,delivered_at,confirmed_at,payment_source,coupon"]
    for order in rows:
        lines.append(",".join([
            str(order.get("id") or ""),
            (order.get("customer_username") or "").replace(",", " "),
            (order.get("vendor_username") or "").replace(",", " "),
            "%.2f" % float(order.get("total") or 0),
            (order.get("status") or "").replace(",", " "),
            (order.get("payment_status") or "").replace(",", " "),
            (order.get("approval_status") or "").replace(",", " "),
            order_stage_key(order),
            order.get("created_at") or "",
            order.get("paystack_paid_at") or "",
            order.get("seller_delivered_at") or "",
            order.get("buyer_confirmed_at") or "",
            payment_source_label(order).replace(",", " "),
            (order.get("coupon_code") or "").replace(",", " "),
        ]))
    return Response(
        "\n".join(lines),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders-%s.csv" % username},
    )


@app.route("/admin")
def admin_dashboard():
    if not is_admin():
        return redirect(url_for("admin_login"))
    users = query_db("""SELECT * FROM users ORDER BY COALESCE(registered_at, '') DESC, username LIMIT 500""")
    listing_counts = {row["seller"]: row["count"] for row in query_db("SELECT seller, COUNT(*) AS count FROM products GROUP BY seller")}
    ledger_entries = query_db("SELECT * FROM financial_ledger ORDER BY id DESC LIMIT 100") or []
    subscription_receipts = query_db("SELECT * FROM subscription_receipts ORDER BY id DESC LIMIT 100") or []
    reports = query_db("SELECT r.*, u.username AS reporter_username FROM reports r JOIN users u ON u.id = r.reporter_id ORDER BY CASE WHEN r.status = 'Pending' THEN 0 ELSE 1 END, r.id DESC") or []
    verification_requests = query_db("SELECT vr.*, u.username, u.company_name, u.role FROM verification_requests vr JOIN users u ON u.id = vr.user_id ORDER BY CASE WHEN vr.status = 'Pending' THEN 0 ELSE 1 END, vr.id DESC") or []
    disputes = query_db("SELECT d.*, u.username AS reporter_username FROM disputes d JOIN users u ON u.id = d.reporter_id ORDER BY CASE WHEN d.status = 'Pending' THEN 0 ELSE 1 END, d.id DESC") or []
    admin_audit_logs = query_db("SELECT * FROM admin_audit_log ORDER BY id DESC LIMIT 100") or []
    
    total_rev_row = query_db("SELECT SUM(amount) AS total FROM financial_ledger WHERE status = 'Verified'""", one=True)
    total_revenue = total_rev_row["total"] if total_rev_row and total_rev_row["total"] is not None else 0.0
    
    pending_momo_row = query_db("SELECT SUM(amount) AS total FROM financial_ledger WHERE status = 'Pending'", one=True)
    pending_momo = pending_momo_row["total"] if pending_momo_row and pending_momo_row["total"] is not None else 0.0
    
    verified_count_row = query_db("SELECT COUNT(*) AS count FROM financial_ledger WHERE status = 'Verified'", one=True)
    verified_count = verified_count_row["count"] if verified_count_row and verified_count_row["count"] is not None else 0
    
        # 🏆 Top 20 Brands for admin dashboard (quarterly)
    try:
        now_dt = datetime.now(timezone.utc)
        quarter_start_month = ((now_dt.month - 1) // 3) * 3 + 1
        quarter_start = datetime(now_dt.year, quarter_start_month, 1, tzinfo=timezone.utc).isoformat()
        top_brands_admin = query_db('''
            SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role, u.is_verified_brand, u.verified_brand_type,
                   ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count
            FROM users u JOIN reviews r ON r.vendor_id = u.id
            WHERE u.role IN ('Vendor','Fast Food') AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
            AND r.created_at >= ?
            GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
        ''', (quarter_start,)) or []
        if len(top_brands_admin) < 5:
            top_brands_admin = query_db('''
                SELECT u.id, u.username, u.company_name, u.company_logo, u.business_location, u.role, u.is_verified_brand, u.verified_brand_type,
                       ROUND(AVG(r.rating),1) AS avg_rating, COUNT(r.id) AS rating_count
                FROM users u JOIN reviews r ON r.vendor_id = u.id
                WHERE u.role IN ('Vendor','Fast Food') AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
                GROUP BY u.id ORDER BY avg_rating DESC, rating_count DESC LIMIT 20
            ''') or []
        for b in top_brands_admin:
            b['business_label'] = b.get('company_name') or b.get('username')
    except:
        top_brands_admin = []
    
    try:
        delivery_services_count = query_db("SELECT COUNT(*) as c FROM delivery_services", one=True)
        delivery_services_count = delivery_services_count['c'] if delivery_services_count else 0
    except:
        delivery_services_count = 0
    try:
        delivery_requests_pending = query_db("SELECT COUNT(*) as c FROM delivery_requests WHERE status='Pending'", one=True)
        delivery_requests_pending = delivery_requests_pending['c'] if delivery_requests_pending else 0
    except:
        delivery_requests_pending = 0
    top_brands_count = len(top_brands_admin)
    # --- BIZRIDES ADMIN DATA (SAFE ADDITION) ---
    plate_search = request.args.get('plate_search','').strip()
    try:
        if plate_search:
            pattern = f"%{plate_search.upper()}%"
            bizride_pending_subs = query_db("SELECT bs.*, bd.plate_number as driver_plate, bd.vehicle_type, u.username, u.whatsapp_number FROM bizride_subscriptions bs JOIN bizride_drivers bd ON bd.id=bs.driver_id JOIN users u ON u.id=bd.user_id WHERE bs.status='Pending' AND upper(bs.plate_number) LIKE ? ORDER BY bs.id DESC", (pattern,)) or []
        else:
            bizride_pending_subs = query_db("SELECT bs.*, bd.plate_number as driver_plate, bd.vehicle_type, u.username, u.whatsapp_number FROM bizride_subscriptions bs JOIN bizride_drivers bd ON bd.id=bs.driver_id JOIN users u ON u.id=bd.user_id WHERE bs.status='Pending' ORDER BY bs.id DESC LIMIT 30") or []
        bizride_drivers = query_db("SELECT bd.*, u.username, u.whatsapp_number, (SELECT expires_at FROM bizride_subscriptions WHERE driver_id=bd.id AND status='Active' ORDER BY id DESC LIMIT 1) as sub_expires_at FROM bizride_drivers bd JOIN users u ON u.id=bd.user_id ORDER BY bd.total_trips DESC") or []
        for d in bizride_drivers:
            exp = d.get("sub_expires_at")
            try:
                d["sub_is_expired"] = bool(not exp or exp < datetime.now(timezone.utc).isoformat())
            except:
                d["sub_is_expired"] = True
        bizride_stats = {
            "total_drivers": len(bizride_drivers),
            "pending_subs": len(query_db("SELECT id FROM bizride_subscriptions WHERE status='Pending'") or []),
            "active_subs": len(query_db("SELECT id FROM bizride_subscriptions WHERE status='Active' AND expires_at > ?", (datetime.now(timezone.utc).isoformat(),)) or []),
            "total_owed": 0
        }
    except Exception as e:
        bizride_pending_subs = []
        bizride_drivers = []
        bizride_stats = {"total_drivers":0,"pending_subs":0,"active_subs":0,"total_owed":0}
    sponsorships = query_db(
        """SELECT sl.*, u.username AS vendor_username, u.company_name,
                  p.title AS product_title, p.category AS product_category,
                  pr.title AS promotion_title
           FROM sponsored_listings sl
           LEFT JOIN users u ON u.id = sl.vendor_id
           LEFT JOIN products p ON p.id = sl.product_id
           LEFT JOIN promotions pr ON pr.id = sl.promotion_id
           ORDER BY sl.id DESC LIMIT 200""") or []
    sponsor_now = sponsor_now_iso()
    for sponsorship in sponsorships:
        sponsorship["is_live"] = bool(
            sponsorship.get("status") == "paid"
            and (sponsorship.get("ends_at") or "") >= sponsor_now
        )
    featured_stats = {
        "live": sum(1 for row in sponsorships if row["is_live"]),
        "pending": sum(1 for row in sponsorships if row.get("status") == "pending"),
        "failed": sum(1 for row in sponsorships if row.get("status") == "failed"),
        "revenue": sum(float(row.get("amount") or 0) for row in sponsorships if row.get("status") == "paid"),
    }
    publish_failures = query_db(
        "SELECT pf.*, u.username AS account_username, u.company_name AS vendor_company_name, "
        "u.company_logo AS vendor_company_logo, u.business_location AS vendor_location, "
        "u.role AS vendor_role FROM publish_failures pf "
        "LEFT JOIN users u ON u.id = pf.vendor_id OR lower(u.username) = lower(pf.vendor_username) "
        "WHERE pf.status='pending' ORDER BY pf.id DESC LIMIT 100") or []
    vendors = query_db(
        "SELECT id, username, company_name, company_logo, business_location, role "
        "FROM users WHERE role IN ('Vendor','Fast Food') ORDER BY username LIMIT 500") or []
    payment_holds = []
    try:
        _hold_engine = bh_payments()
        if _hold_engine:
            for _row in query_db(
                "SELECT id, username, company_name, payment_hold_at FROM users WHERE payment_hold = 1"
            ) or []:
                _row["debt_minor"] = _hold_engine.vendor_debt(_row["id"])
                payment_holds.append(_row)
    except Exception:
        logger.warning("Could not load vendor payment holds", exc_info=True)

    _maybe_reconcile_wallets()
    reconcile_log = query_db("SELECT * FROM wallet_reconciliation_log ORDER BY id DESC LIMIT 1", one=True)
    _ensure_promotion_history()
    promotion_history = _safe_rows(
        "SELECT id, vendor, product_id, kind, title, product_title, amount, starts_at, "
        "ends_at, status, created_by, reference, notes, plan, source, created_at "
        "FROM promotion_history ORDER BY id DESC LIMIT 200"
    )
    # Optional panel: a schema drift here must not take the whole console down.
    loyalty_gift_claims = _safe_rows("""
        SELECT c.*, u.username, u.company_name, u.email, u.phone_number, u.wallet_balance,
               COALESCE(la.points, 0) AS points
        FROM loyalty_gift_claims c
        JOIN users u ON u.id = c.user_id
        LEFT JOIN loyalty_accounts la ON la.user_id = c.user_id
        ORDER BY CASE WHEN c.status = 'Pending' THEN 0 ELSE 1 END, c.id DESC
        LIMIT 100
    """)
    loyalty_point_grants = _safe_rows("""
        SELECT t.id, t.user_id, t.points, t.created_at, u.username, u.company_name,
               COALESCE(la.points, 0) AS current_points
        FROM loyalty_transactions t
        JOIN users u ON u.id = t.user_id
        LEFT JOIN loyalty_accounts la ON la.user_id = t.user_id
        WHERE t.transaction_type = 'Admin grant'
        ORDER BY t.id DESC
        LIMIT 50
    """)
    try:
        reversed_ids = {
            row["order_id"]
            for row in _safe_rows(
                "SELECT order_id FROM loyalty_transactions WHERE transaction_type = 'Admin grant reversal'"
            )
        }
    except Exception:
        reversed_ids = set()
    for grant in loyalty_point_grants:
        grant["reversed"] = 1 if grant["id"] in reversed_ids else 0
    tozots_admin = _admin_account()
    official_sparks = _safe_rows(
        "SELECT s.id, s.media_url, s.media_type, s.caption, s.text_background, s.text_color, "
        "s.text_font, s.created_at, s.expires_at, "
        "s.is_official FROM sparks s JOIN users u ON u.id = s.vendor_id "
        "WHERE lower(u.username) = lower(?) ORDER BY s.id DESC LIMIT 24",
        (OFFICIAL_SPARK_USERNAME,),
    )
    for spark in official_sparks:
        spark["caption"] = normalize_spark_caption(spark.get("caption"), spark)
    # Sparks & Live control room. A failure here must never take the whole
    # dashboard down, so the section degrades to an empty state instead.
    try:
        sparks_live = admin_sparks_live_snapshot()
    except Exception:
        logger.exception("Sparks & Live control room data unavailable")
        sparks_live = {
            "lives": [], "live_now": [], "sparks": [], "replays": [], "blocks": [], "activity": [],
            "stats": {"lives_now": 0, "live_viewers": 0, "sparks_now": 0, "replays": 0, "blocked": 0},
            "reasons": list(_core.LIVE_END_REASONS),
            "scopes": _core.PUBLISHING_BLOCK_SCOPES,
            "durations": {key: value[0] for key, value in _core.PUBLISHING_BLOCK_DURATIONS.items()},
            "generated_label": "",
        }
    try:
        listing_review = _core.listing_review_snapshot()
    except Exception:
        logger.exception("Could not build the listing review desk")
        listing_review = {
            "vendors": [], "feed": [], "stats": {}, "reasons": [], "states": {},
            "vendors_pending": 0, "generated_label": "",
        }
    # A warning whose deadline passed is enforced the next time the console is
    # opened, so nothing waits on a cron job that may not exist.
    try:
        _core.sweep_due_warnings()
    except Exception:
        logger.warning("Could not sweep the warning queue", exc_info=True)
    try:
        moderation_warnings = _core.moderation_warnings_snapshot("open")
    except Exception:
        logger.exception("Could not build the warning queue")
        moderation_warnings = []
    try:
        moderation_trash = _core.moderation_trash_items(limit=60)
    except Exception:
        logger.exception("Could not read the recycle bin")
        moderation_trash = []
    try:
        activity_log = _core.activity_log_entries(limit=120)
        activity_counts = _core.activity_log_counts()
        activity_actors = _core.activity_log_actors()
    except Exception:
        logger.exception("Could not build the activity log")
        activity_log, activity_counts, activity_actors = [], {}, []
    return render_template("admin.html", sparks_live=sparks_live, listing_review=listing_review,
                           moderation_warnings=moderation_warnings, moderation_trash=moderation_trash,
                           warning_channels=_core.MODERATION_WARNING_CHANNELS,
                           warning_grace=_core.MODERATION_WARNING_GRACE,
                           warning_actions=_core.MODERATION_WARNING_ACTIONS,
                           warning_status=_core.MODERATION_WARNING_STATUS,
                           activity_log=activity_log, activity_counts=activity_counts,
                           activity_actors=activity_actors,
                           activity_groups=_core.ACTIVITY_ACTION_GROUPS,
                           official_sparks=official_sparks, users=users, subscription_status=subscription_status, listing_counts=listing_counts, ledger_entries=ledger_entries, subscription_receipts=subscription_receipts, reports=reports, verification_requests=verification_requests, disputes=disputes, admin_audit_logs=admin_audit_logs, total_revenue=total_revenue, pending_momo=pending_momo, verified_count=verified_count, top_brands_admin=top_brands_admin, top_brands_count=top_brands_count, delivery_services_count=delivery_services_count, delivery_requests_pending=delivery_requests_pending, bizride_pending_subs=bizride_pending_subs, bizride_drivers=bizride_drivers, bizride_stats=bizride_stats, sponsorships=sponsorships, featured_stats=featured_stats, publish_failures=publish_failures, vendors=vendors, sponsor_price=SPONSOR_PRICE_GHS, payment_holds=payment_holds, loyalty_gift_claims=loyalty_gift_claims, loyalty_point_grants=loyalty_point_grants, tozots_admin=tozots_admin, reconcile_log=reconcile_log, promotion_history=promotion_history, reconciled=request.args.get("reconciled") == "1", tozots_admin_email=TOZOTS_ADMIN_EMAIL, support_email=SUPPORT_EMAIL, reviews_email=_core.REVIEWS_EMAIL, review_signer=_core.REVIEW_TEAM_SIGNER, gift_paid=request.args.get("gift_paid") == "1", gift_error=request.args.get("gift_error"))


@app.route("/admin/support-reset", methods=["GET","POST"])
def admin_support_reset():
    if session.get("role") != "Admin" and session.get("username") not in ["your_admin_username"]:
        return "Unauthorized", 403
    user = None
    reset_link = None
    message = ""
    if request.method == "POST":
        action = request.form.get("action", "")
        email = request.form.get("email","").strip().lower()
        username = request.form.get("username","").strip()
        if email:
            user = query_db("SELECT * FROM users WHERE lower(email)=lower(?)", (email,), one=True)
        elif username:
            user = query_db("SELECT * FROM users WHERE lower(username)=lower(?)", (username,), one=True)
        if user and request.form.get("action")=="generate":
            token = secrets.token_urlsafe(32)
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
            query_db("UPDATE password_resets SET used=1 WHERE user_id=? AND used=0", (user["id"],))
            query_db("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?,?,?)", (user["id"], token, expires_at))
            reset_link = url_for("reset_credentials", token=token, _external=True)
            message = "Link generated - copy and send via email"
        elif action == "lock":
            query_db("UPDATE users SET account_status='Suspended' WHERE id=?", (user["id"],))
            message = f"Locked {user['username']}"
        elif action =="unlock":
            query_db("UPDATE users SET account_status='Active' WHERE id=?", (user["id"],))
            message = f"Unlocked {user['username']}"
        elif action == "change_email":
            new_email = request.form.get("new_email","").strip()
            if "@" in new_email:
                query_db("UPDATE users SET email=? WHERE id=?", (new_email, user["id"]))
                message = f"Email changed to {new_email}"
                user = query_db("SELECT * FROM users WHERE id=?", (user["id"],), one=True)

    return f'''
     <div style="font-family:sans-serif;max-width:500px;margin:20px auto;padding:16px;border:1px solid #ddd;border-radius:12px">
       <h3>Support - Generate Reset Link</h3>
       <form method="POST">
         <input name="email" placeholder="user email" style="width:100%;padding:8px;margin:4px 0;1px solid #ddd;border-radius:8px'>
         <input name="username" placeholder="or username" style="width:100%;padding:8px;margin:4px 0;1px solid #ddd;border-radius:8px'>
         <button name="action" value="search" style="padding:8px;width;100%;margin-top:60px">Search User</button>
         {f"<div style='margin-top:12px;padding:10px;background:#f6f7f9;border-radius:8px'><b>{user['username']}</b><br>{user['email']}<br>{user['role']} - {user.get('account_status','Active')}<br><br><button name='action' value='generate' style='padding:8px;background:#111;color:#fff;border-radius:8px;width:100%'>1. Generate Reset Link (Point 2 & 3)</button><br><br><div style='display:flex;gap:6px'><button name='action' value='lock' style='flex:1;padding:8px;background:#fee;border-radius:8px'>Lock (Point 4)</button><button name='action' value='unlock' style='flex:1;padding:8px;background:#efe;border-radius:8px'>Unlock (Point 4)</button></div><br><input name='new_email' placeholder='new email for Point 2' style='width:100%;padding:8px;border:1px solid #ddd;border-radius:8px'><button name='action' value='change_email' style='padding:8px;margin-top:4px;width:100%'>Change Email</button></div>" if user else ""}
       </form>
       {f"<p style='color:green'>{message}</p>" if message else ""}
       {f"<p style='word-break:break-all;background:#f3f4f6;padding:10px;border-radius:8px'><a href='{reset_link}' style='color:#fff'>{reset_link}</a></p><p>Copy this and send to user via Proton support@</p>" if reset_link else ""}
     </div>
     '''


@app.route("/admin/adjust-points", methods=["POST"])
def admin_adjust_points():
    """👑 ADMIN OVERRIDE: Manually adjust customer loyalty points balances."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    user_id = request.form.get("user_id")
    try:
        points = int(request.form.get("points", 0))
    except (ValueError, TypeError):
        if is_ajax_request():
            return jsonify({"success": False, "error": "Invalid points value"}), 400
        return redirect(url_for("admin_dashboard"))
        
    now = datetime.now(timezone.utc).isoformat()
    target = query_db("SELECT id, username FROM users WHERE id = ?", (user_id,), one=True)
    if not target:
        if is_ajax_request():
            return jsonify({"success": False, "error": "That user no longer exists."}), 404
        return redirect(url_for("admin_dashboard"))
    existing = query_db("SELECT points FROM loyalty_accounts WHERE user_id = ?", (user_id,), one=True)
    previous_points = int(existing["points"] or 0) if existing else 0
    # Admin grants add to the balance, they never overwrite it. Every other
    # source (orders, referrals, streaks, ratings) writes to the same table, so
    # the balance stays one running total.
    if points:
        query_db(
            "INSERT OR IGNORE INTO loyalty_accounts (user_id, points, updated_at) VALUES (?, 0, ?)",
            (user_id, now),
        )
        query_db(
            "UPDATE loyalty_accounts SET points = COALESCE(points, 0) + ?, updated_at = ? WHERE user_id = ?",
            (points, now, user_id),
        )
    delta = points
    if delta:
        try:
            import time as _time
            grant_ref = -int(_time.time() * 1000)
            query_db(
                "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
                "VALUES (?, ?, ?, 'Admin grant', ?)",
                (user_id, grant_ref, delta, now),
            )
        except Exception:
            logger.warning("Could not record loyalty grant for user %s", user_id, exc_info=True)
    _admin_notify_user(
        target["id"],
        "Loyalty points updated",
        f"Your BizHub loyalty points balance is now {points}.",
    )
    if is_ajax_request():
        return jsonify({
            "success": True,
            "message": f"Loyalty points updated to {points} for @{target['username']}.",
            "user_id": user_id,
            "points": points,
            "previous_points": previous_points,
            "delta": delta,
        })
    return redirect(url_for("admin_dashboard", points_updated="1"))


@app.route("/admin/loyalty-grants/<int:grant_id>/undo", methods=["POST"])
def admin_undo_loyalty_grant(grant_id):
    """Reverse a manual loyalty point grant and restore the previous balance."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    grant = query_db(
        "SELECT * FROM loyalty_transactions WHERE id = ? AND transaction_type = 'Admin grant'",
        (grant_id,), one=True,
    )
    if not grant:
        return _admin_action_response(False, "That point grant was not found.", 404)
    already = query_db(
        "SELECT id FROM loyalty_transactions WHERE transaction_type = 'Admin grant reversal' AND order_id = ?",
        (grant_id,), one=True,
    )
    if already:
        return _admin_action_response(False, "That grant was already reversed.", 400)
    user = query_db("SELECT id, username FROM users WHERE id = ?", (grant["user_id"],), one=True)
    if not user:
        return _admin_action_response(False, "The beneficiary account no longer exists.", 404)
    account = query_db("SELECT points FROM loyalty_accounts WHERE user_id = ?", (grant["user_id"],), one=True)
    current = int(account["points"] or 0) if account else 0
    new_balance = max(0, current - int(grant["points"] or 0))
    reversal = new_balance - current
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE loyalty_accounts SET points = ?, updated_at = ? WHERE user_id = ?", (new_balance, now, grant["user_id"]))
    try:
        query_db(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, ?, ?, 'Admin grant reversal', ?)",
            (grant["user_id"], grant_id, reversal, now),
        )
    except Exception:
        logger.debug("Could not record loyalty grant reversal for grant %s", grant_id, exc_info=True)
    _admin_notify_user(
        user["id"],
        "Loyalty grant reversed",
        f"A loyalty point grant was reversed. Your balance is now {new_balance}.",
    )
    message = f"Grant #{grant_id} reversed. @{user['username']} now has {new_balance} points."
    if is_ajax_request():
        return jsonify({"success": True, "message": message, "grant_id": grant_id, "new_balance": new_balance, "reversed": True})
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#loyalty-gifts")


@app.route("/admin/delete-coupon/<int:coupon_id>", methods=["POST"])
def admin_delete_coupon(coupon_id):
    """👑 ADMIN OVERRIDE: Force delete/revoke any vendor coupon code instantly."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    coupon = query_db("SELECT code, vendor_id FROM coupons WHERE id = ?", (coupon_id,), one=True)
    if not coupon:
        if is_ajax_request():
            return jsonify({"success": False, "error": "That coupon no longer exists."}), 404
        return redirect(url_for("admin_dashboard", coupon_error="That coupon no longer exists."))
    query_db("DELETE FROM coupons WHERE id = ?", (coupon_id,))
    _admin_notify_user(
        coupon["vendor_id"],
        "Coupon revoked",
        f"Your coupon code {coupon['code']} was revoked by BizHub administration.",
    )
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Coupon #{coupon_id} revoked.", "coupon_id": coupon_id})
    return redirect(url_for("admin_dashboard", coupon_deleted="1"))


@app.route("/admin/verification/<int:request_id>", methods=["POST", "GET"], strict_slashes=False)
@app.route("/admin/verifications/<int:request_id>", methods=["POST", "GET"], strict_slashes=False)
@app.route("/admin/verification/<int:request_id>/review", methods=["POST", "GET"], strict_slashes=False)
@app.route("/admin/verify-user/<int:request_id>", methods=["POST", "GET"], strict_slashes=False)
def admin_review_verification(request_id):
    """Approve or reject an identity verification request.

    Several aliases are registered on purpose: older admin pages and cached
    service workers still post to the shorter paths, and a single missing rule
    used to answer 404 the moment an admin approved a vendor. A GET now
    redirects back to the dashboard instead of dead-ending.
    """
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Your admin session expired. Sign in again."}), 401
        return redirect(url_for("admin_login"))
    if request.method == "GET":
        return redirect(url_for("admin_dashboard") + "#verification")
    item = query_db("SELECT * FROM verification_requests WHERE id = ?", (request_id,), one=True)
    action = (request.form.get("action") or "Approved").strip().title()
    if not item:
        return _admin_action_response(False, "That verification request no longer exists.", 404)
    if action not in {"Approved", "Rejected"}:
        return _admin_action_response(False, "Choose Approve or Reject.", 400)
    vendor_user = query_db("SELECT id, username, role FROM users WHERE id = ?", (item["user_id"],), one=True)
    if not vendor_user:
        return _admin_action_response(False, "The account for this verification request no longer exists.", 404)
    now = datetime.now(timezone.utc).isoformat()
    note = (request.form.get("note") or "Reviewed by BizHub administration.").strip()
    query_db("UPDATE verification_requests SET status = ?, note = ?, reviewed_at = ? WHERE id = ?", (action, note, now, request_id))
    if action == "Approved":
        role_type = vendor_user["role"]
        brand_type = (
            "Kitchen Brand" if role_type == "Fast Food"
            else "Delivery Service" if role_type == "Delivery Service"
            else "Store"
        )
        query_db("UPDATE users SET account_status = 'Active', is_verified_brand = 1, verified_at = ?, verified_brand_type = ? WHERE id = ?", (now, brand_type, item["user_id"]))
    else:
        query_db("UPDATE users SET is_verified_brand = 0, verified_brand_type = NULL WHERE id = ?", (item["user_id"],))
    role_label = (
        "Fast Food kitchen" if vendor_user["role"] == "Fast Food"
        else "delivery service" if vendor_user["role"] == "Delivery Service"
        else "vendor"
    )
    notice_title = "BizHub verification approved" if action == "Approved" else "BizHub verification update"
    notice_message = (
        f"Your {role_label} verification was approved. Your verified status is now active."
        if action == "Approved"
        else f"Your {role_label} verification request was rejected. Admin note: {note}"
    )
    notice_link = (
        url_for("vendor_profile", username=vendor_user["username"])
        if vendor_user["role"] in ("Vendor", "Fast Food")
        else url_for("notifications")
    )
    notification_sent = _admin_notify_user(item["user_id"], notice_title, notice_message, notice_link)
    query_db("INSERT INTO admin_audit_log (admin_username, action, target_username, details, created_at) VALUES (?, ?, ?, ?, ?)", (session.get("admin_username", "admin"), "Verification " + action, str(item["user_id"]), note, now))
    response_message = f"Verification request #{request_id} has been {action.lower()}."
    if not notification_sent:
        response_message += " The account status was saved, but its notification could not be recorded."
    return _admin_action_response(
        True,
        response_message,
        request_id=request_id, action=action, reload=True, notification_sent=notification_sent, anchor="verification",
    )


# Legacy endpoint alias: older templates, cached service workers and bookmarked
# forms still build url_for('review_verification', ...). Without this rule Flask
# raises BuildError and the whole admin dashboard 500s.
app.add_url_rule(
    "/admin/verification/<int:request_id>",
    endpoint="review_verification",
    view_func=admin_review_verification,
    methods=["POST", "GET"],
    strict_slashes=False,
)


@app.route("/admin/reports/<int:report_id>/review", methods=["POST"])
@app.route("/admin/report/<int:report_id>/review", methods=["POST"])
@app.route("/admin/reports/<int:report_id>/action", methods=["POST"])
def review_report(report_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    report = query_db("SELECT * FROM reports WHERE id = ?", (report_id,), one=True)
    if not report or report["status"] != "Pending":
        return redirect(url_for("admin_dashboard"))
    action = request.form.get("action", "Dismissed")
    allowed_actions = {"Dismissed", "Warned", "Suspended", "Terminated", "More information"}
    if action not in allowed_actions:
        return redirect(url_for("admin_dashboard"))
    note = request.form.get("admin_note", "").strip() or "Reviewed by BizHub administration."
    reviewed_at = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE reports SET status = 'Reviewed', admin_action = ?, admin_note = ?, reviewed_at = ? WHERE id = ?", (action, note, reviewed_at, report_id))
    if action in {"Warned", "Suspended", "Terminated"}:
        query_db("UPDATE users SET account_status = ?, enforcement_reason = ?, suspended_until = NULL WHERE id = ?", (action if action != "Warned" else "Warned", note, report["target_user_id"]))
        query_db("INSERT INTO enforcement_actions (user_id, action, reason, created_at) VALUES (?, ?, ?, ?)", (report["target_user_id"], action, note, reviewed_at))
        if action in {"Suspended", "Terminated"}:
            query_db("UPDATE delivery_services SET availability = 'Unavailable', updated_at = ? WHERE user_id = ?", (reviewed_at, report["target_user_id"]))
        notify_account_enforcement(report["target_user_id"], action, note)
    create_notification(
        report["reporter_id"], "announcement", "Report reviewed",
        f"Your report about @{report['target_username']} was reviewed by BizHub. Outcome: {action}."
        + "\n\n" + _core.review_team_signature(session.get("admin_username")),
        url_for("notifications"),
    )
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Report #{report_id} reviewed with outcome: {action}.", "report_id": report_id, "action": action})
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/verify-transaction/<int:entry_id>", methods=["POST"])
def verify_transaction(entry_id):
    if not is_admin(): 
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    query_db("UPDATE financial_ledger SET status = 'Verified' WHERE id = ?", (entry_id,))
    issue_subscription_receipt(entry_id)
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Transaction #{entry_id} verified and receipt issued.", "entry_id": entry_id, "status": "Verified"})
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/log-payment", methods=["POST"])
def log_payment():
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    username = request.form.get("username", "").strip()
    try:
        amount = float(request.form.get("amount", 0.0))
    except (ValueError, TypeError):
        if is_ajax_request():
            return jsonify({"success": False, "error": "Invalid amount"}), 400
        return redirect(url_for("admin_dashboard"))
    tx_type = request.form.get("transaction_type", "Subscription")
    ref = request.form.get("momo_reference", "").strip() or f"WA-{uuid.uuid4().hex[:8].upper()}"
    if tx_type == "Subscription":
        vendor = query_db(
            "SELECT id, username FROM users WHERE lower(username) = lower(?) "
            "AND role IN ('Vendor', 'Fast Food', 'Delivery Service')",
            (username,), one=True,
        )
        if amount <= 0 or not vendor:
            if is_ajax_request():
                return jsonify({"success": False, "error": "Choose a valid vendor or delivery service and enter a positive subscription amount."}), 400
            return redirect(url_for("admin_dashboard"))
        username = vendor["username"]
    query_db("INSERT INTO financial_ledger (transaction_type, username, amount, momo_reference, status, created_at) VALUES (?, ?, ?, ?, 'Pending', ?)", (tx_type, username, amount, ref, datetime.now(timezone.utc).isoformat()))
    if tx_type == "Subscription" and amount > 0:
        entry = query_db("SELECT id FROM financial_ledger WHERE momo_reference = ?", (ref,), one=True)
        if entry:
            query_db("UPDATE financial_ledger SET status = 'Verified' WHERE id = ?", (entry["id"],))
            issue_subscription_receipt(entry["id"])
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Payment of GH₵{amount:.2f} logged for @{username} (Ref: {ref}).", "username": username, "amount": amount, "momo_reference": ref})
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/dispatch-message", methods=["POST"])
def admin_dispatch_message():
    """👑 CORE DISPATCH ROUTER: Directs private single-user notes, role-group pings, or global announcements."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
        
    title = request.form.get("title", "").strip()
    message = request.form.get("message", "").strip()
    target_scope = request.form.get("target_scope", "All").strip() # 'Individual', 'Group', 'All'
    target_username = request.form.get("target_username", "").strip()
    target_role = request.form.get("target_role", "").strip()
    
    if not title or not message:
        if is_ajax_request():
            return jsonify({"success": False, "error": "Title and message are required."}), 400
        return redirect(url_for("admin_dashboard"))

    if target_scope not in {"Individual", "Group", "All"}:
        if is_ajax_request():
            return jsonify({"success": False, "error": "Choose Individual, Group or All recipients."}), 400
        return redirect(url_for("admin_dashboard", message_error="Invalid recipient scope."))
    if target_scope == "Individual":
        if not target_username:
            if is_ajax_request():
                return jsonify({"success": False, "error": "Choose a recipient username."}), 400
            return redirect(url_for("admin_dashboard", message_error="Choose a recipient username."))
        recipients = query_db("SELECT id FROM users WHERE lower(username) = lower(?)", (target_username,)) or []
        if not recipients:
            if is_ajax_request():
                return jsonify({"success": False, "error": "That recipient account could not be found."}), 404
            return redirect(url_for("admin_dashboard", message_error="That recipient account could not be found."))
    elif target_scope == "Group":
        if not target_role:
            if is_ajax_request():
                return jsonify({"success": False, "error": "Choose a recipient group."}), 400
            return redirect(url_for("admin_dashboard", message_error="Choose a recipient group."))
        group_queries = {
            "Customer": ("SELECT id FROM users WHERE role = 'Customer'", ()),
            "Rider": ("SELECT id FROM users WHERE role IN ('Rider', 'Customer')", ()),
            "Vendor": ("SELECT id FROM users WHERE role = 'Vendor'", ()),
            "Fast Food": ("SELECT id FROM users WHERE role = 'Fast Food'", ()),
            "Delivery Service": ("SELECT id FROM users WHERE role = 'Delivery Service'", ()),
            "BizRide Driver": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers)", (),
            ),
            "BizRide Driver Moto": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE vehicle_type = ?)",
                ("Moto",),
            ),
            "BizRide Driver Taxi": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE vehicle_type = ?)",
                ("Taxi",),
            ),
            "BizRide Driver Tricycle": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE vehicle_type = ?)",
                ("Tricycle",),
            ),
            "Eastern Region Drivers": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE region LIKE ?)",
                ("%Eastern%",),
            ),
            "Greater Accra Drivers": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE region LIKE ?)",
                ("%Greater Accra%",),
            ),
            "Ashanti Drivers": (
                "SELECT id FROM users WHERE id IN (SELECT user_id FROM bizride_drivers WHERE region LIKE ?)",
                ("%Ashanti%",),
            ),
        }
        group_query = group_queries.get(target_role)
        if not group_query:
            if is_ajax_request():
                return jsonify({"success": False, "error": "Choose a supported recipient group."}), 400
            return redirect(url_for("admin_dashboard", message_error="Choose a supported recipient group."))
        recipients = query_db(group_query[0], group_query[1]) or []
        if not recipients:
            if is_ajax_request():
                return jsonify({"success": False, "error": "No accounts were found in that group."}), 404
            return redirect(url_for("admin_dashboard", message_error="No accounts were found in that group."))
    else:
        recipients = query_db("SELECT id FROM users") or []
        if not recipients:
            if is_ajax_request():
                return jsonify({"success": False, "error": "There are no accounts to notify."}), 404
            return redirect(url_for("admin_dashboard", message_error="There are no accounts to notify."))

    now_iso = datetime.now(timezone.utc).isoformat()
    query_db(
        "INSERT INTO admin_direct_messages (target_scope, target_username, target_role, title, message, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (target_scope, target_username or None, target_role or None, title, message, now_iso)
    )
    notice_title = (
        f"🔒 Private Admin Note: {title}" if target_scope == "Individual"
        else f"📢 Group Notice: {title}" if target_scope == "Group"
        else title
    )
    recipient_count = 0
    notification_failures = 0
    for recipient in recipients:
        if _admin_notify_user(
            recipient["id"],
            notice_title,
            message,
            channels=("inapp", "email", "whatsapp", "push"),
        ):
            recipient_count += 1
        else:
            notification_failures += 1

    query_db(
        "INSERT INTO admin_audit_log (admin_username, action, target_username, details, created_at) VALUES (?, ?, ?, ?, ?)",
        (session.get("admin_username", "admin"), f"Dispatched {target_scope} Message", target_username or target_role or "All", title, now_iso)
    )
    if is_ajax_request():
        recipient_desc = target_username or target_role or "All Users"
        dispatch_message = f"Successfully dispatched {target_scope} Message to {recipient_desc} ({recipient_count} recipient(s))."
        if notification_failures:
            dispatch_message += f" {notification_failures} notification(s) could not be recorded."
        return jsonify({"success": True, "message": dispatch_message, "recipient_count": recipient_count, "notification_failures": notification_failures})
    return redirect(url_for("admin_dashboard", message_sent="1"))


@app.route("/admin/disputes/<int:dispute_id>/review", methods=["POST"])
@app.route("/admin/dispute/<int:dispute_id>/review", methods=["POST"])
def review_dispute(dispute_id):
    """👑 CORE DISPUTE RESOLUTION: Review, resolve, reject, or escalate user disputes."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    dispute = query_db("SELECT * FROM disputes WHERE id = ?", (dispute_id,), one=True)
    if not dispute:
        if is_ajax_request():
            return jsonify({"success": False, "error": "Dispute not found"}), 404
        return redirect(url_for("admin_dashboard"))
    action = request.form.get("action", "Resolved")
    note = request.form.get("note", "").strip() or f"Dispute marked as {action} by administration."
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE disputes SET status = ?, resolution_note = ?, reviewed_at = ? WHERE id = ?", (action, note, now, dispute_id))
    create_notification(
        dispute["reporter_id"], "announcement", f"Dispute #{dispute_id} Updated",
        f"Your dispute regarding '{dispute['subject']}' was reviewed. Status: {action}. Note: {note}"
        + "\n\n" + _core.review_team_signature(session.get("admin_username")),
        url_for("features"),
    )
    query_db("INSERT INTO admin_audit_log (admin_username, action, target_username, details, created_at) VALUES (?, ?, ?, ?, ?)", (session.get("admin_username", "admin"), f"Dispute {action}", str(dispute["reporter_id"]), note, now))
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Dispute #{dispute_id} updated to '{action}'.", "dispute_id": dispute_id, "status": action})
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/approve-premium/<int:user_id>", methods=["POST"])
def approve_premium(user_id):
    """Backwards-compatible Premium button. Accepts plan/days from the form."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    existing = query_db(
        "SELECT id, username, role, plan, subscription_expires_at FROM users WHERE id = ?",
        (user_id,), one=True,
    )
    if not existing:
        return _admin_action_response(False, "That account no longer exists.", 404)
    if (existing.get("role") or "") not in ("Vendor", "Fast Food", "Delivery Service"):
        return _admin_action_response(
            False, "Subscriptions only apply to Vendor, Fast Food and Delivery Service accounts.", 400
        )
    plan = (request.form.get("plan") or "premium").strip().lower()
    try:
        days = int(request.form.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    result = _grant_subscription(
        existing, plan, days, session.get("admin_username") or "Admin",
        (request.form.get("note") or "").strip() or None,
    )
    message = (
        f"Granted {result['plan_name']} for {result['days']} day(s) to "
        f"@{existing['username']} — active until {result['expires_at']}."
    )
    if is_ajax_request():
        return jsonify({"success": True, "message": message, "user_id": user_id, **result})
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/grant-subscription", methods=["POST"])
def admin_grant_subscription():
    """Manual subscription grant by username or user id (Premium or Super)."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    raw_id = (request.form.get("user_id") or "").strip()
    username = (request.form.get("username") or "").strip()
    user = None
    if raw_id:
        try:
            user = query_db(
                "SELECT id, username, role, plan, subscription_expires_at FROM users WHERE id = ?",
                (int(raw_id),), one=True,
            )
        except (TypeError, ValueError):
            user = None
    if not user and username:
        user = query_db(
            "SELECT id, username, role, plan, subscription_expires_at FROM users WHERE lower(username) = lower(?)",
            (username,), one=True,
        )
    if not user:
        return _admin_action_response(False, "Choose a valid account.", 404)
    if (user.get("role") or "") not in ("Vendor", "Fast Food", "Delivery Service"):
        return _admin_action_response(
            False, "Subscriptions only apply to Vendor, Fast Food and Delivery Service accounts.", 400
        )
    plan = (request.form.get("plan") or "premium").strip().lower()
    try:
        days = int(request.form.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    result = _grant_subscription(
        user, plan, days, session.get("admin_username") or "Admin",
        (request.form.get("note") or "").strip() or None,
    )
    message = (
        f"Granted {result['plan_name']} for {result['days']} day(s) to "
        f"@{user['username']} — active until {result['expires_at']}."
    )
    if is_ajax_request():
        return jsonify({"success": True, "message": message, "user_id": user["id"], **result})
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/enforce", methods=["POST"])
@app.route("/admin/enforce/<int:user_id>", methods=["POST"])
@app.route("/admin/users/<int:user_id>/enforce", methods=["POST"])
@app.route("/admin/enforce-account/<int:user_id>", methods=["POST"])
def enforce_account(user_id=None):
    """Warn, suspend, terminate, restore — or terminate and erase an account."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    if user_id is None:
        raw_id = request.form.get("user_id") or request.form.get("id")
        try:
            user_id = int(raw_id)
        except (TypeError, ValueError):
            return _admin_action_response(False, "Missing or invalid user id.", 400)
    action = (request.form.get("action") or "Warned").strip()
    allowed_actions = {"Warned", "Suspended", "Terminated", "Active"}
    if action not in allowed_actions:
        return _admin_action_response(False, "Invalid enforcement action.", 400)
    reason = (request.form.get("reason") or "").strip() or "Rule violation reviewed by BizHub."
    purge = (request.form.get("purge") or "").strip().lower() in {"1", "true", "on", "yes"}
    target = query_db(
        "SELECT id, username, role, email, company_logo FROM users WHERE id = ?",
        (user_id,), one=True,
    )
    if not target:
        return _admin_action_response(False, "That account no longer exists.", 404)
    now_iso = datetime.now(timezone.utc).isoformat()
    actor = session.get("admin_username") or "Admin"

    if action == "Terminated" and purge:
        result = _purge_user_data(target, actor=actor)
        message = (
            f"@{target['username']} was terminated and erased — "
            f"{result['deleted']} rows removed across {result['tables']} tables."
        )
        if is_ajax_request():
            return jsonify({"success": True, "message": message, "user_id": user_id,
                            "action": "Erased", **result})
        flash(message, "success")
        return redirect(url_for("admin_dashboard") + "#users")

    query_db(
        "UPDATE users SET account_status = ?, enforcement_reason = ?, suspended_until = NULL WHERE id = ?",
        (action, reason, user_id),
    )
    query_db(
        "INSERT INTO enforcement_actions (user_id, action, reason, created_at) VALUES (?, ?, ?, ?)",
        (user_id, action, reason, now_iso),
    )
    query_db(
        "INSERT INTO admin_audit_log (admin_username, action, target_username, details, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (actor, "Account " + action, target["username"], reason, now_iso),
    )
    if action in ("Suspended", "Terminated"):
        query_db(
            "UPDATE delivery_services SET availability = 'Unavailable', updated_at = ? WHERE user_id = ?",
            (now_iso, user_id),
        )
    notify_account_enforcement(user_id, action, reason)
    message = f"Account status set to '{action}' for @{target['username']}."
    if is_ajax_request():
        return jsonify({"success": True, "message": message, "user_id": user_id,
                        "action": action, "reason": reason})
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/admin/delete-user/<int:user_id>", methods=["POST"])
def admin_delete_user(user_id):
    """Permanently erase an account and every record that belongs to it."""
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    user = query_db("SELECT * FROM users WHERE id = ?", (user_id,), one=True)
    if not user:
        return _admin_action_response(False, "That account no longer exists.", 404)
    # Remove owned media before the rows disappear.
    try:
        for product in query_db(
            "SELECT image_file, video_file FROM products WHERE seller = ?", (user["username"],)
        ) or []:
            for filename in (product.get("image_file"), product.get("video_file"), user.get("company_logo")):
                if not filename:
                    continue
                if _is_cloudinary_image_url(filename):
                    _delete_cloudinary_image_url(filename)
                elif _is_cloudinary_video_url(filename):
                    _delete_cloudinary_video_url(filename)
                elif not str(filename).startswith(("https://", "http://")):
                    file_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
                    if os.path.isfile(file_path):
                        os.remove(file_path)
        for spark in query_db(
            "SELECT media_url, media_type FROM sparks WHERE vendor_id = ?", (user["id"],)
        ) or []:
            try:
                if spark.get("media_type") == "video":
                    _delete_cloudinary_video_url(spark["media_url"])
                else:
                    _delete_cloudinary_image_url(spark["media_url"])
                _delete_local_spark_url(spark["media_url"])
            except Exception:
                logger.debug("Could not remove Spark media for deleted user %s", user["id"], exc_info=True)
    except Exception:
        logger.debug("Media cleanup skipped for user %s", user_id, exc_info=True)
    result = _purge_user_data(user, actor=session.get("admin_username") or "Admin")
    message = (
        f"@{user['username']} and all related records were deleted — "
        f"{result['deleted']} rows across {result['tables']} tables."
    )
    if is_ajax_request():
        return jsonify({"success": True, "message": message, "user_id": user_id, **result})
    flash(message, "success")
    return redirect(url_for("admin_dashboard") + "#users")


# ===========================================================================
# ADMIN DIAGNOSTICS - proves which build is running and which routes exist
# ===========================================================================
@app.route("/admin/performance")
def admin_performance():
    """Production performance check: table sizes, indexes, slow queries."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    engine = "PostgreSQL" if (os.environ.get("DATABASE_URL") or "").startswith(("postgres://", "postgresql://")) else "SQLite"
    tables = []
    for name in ("users", "products", "orders", "order_items", "vendor_sales_ledger",
                 "promotions", "reviews", "notifications", "delivery_services",
                 "delivery_requests", "sparks", "favorites"):
        try:
            row = query_db(f"SELECT COUNT(*) AS total FROM {name}", one=True)
            tables.append({"name": name, "rows": int((row or {}).get("total") or 0)})
        except Exception:
            tables.append({"name": name, "rows": None})
    try:
        if engine == "SQLite":
            indexes = [dict(r) for r in query_db(
                "SELECT name, tbl_name FROM sqlite_master WHERE type='index' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY tbl_name, name") or []]
        else:
            indexes = [dict(r) for r in query_db(
                "SELECT indexname AS name, tablename AS tbl_name FROM pg_indexes "
                "WHERE schemaname='public' ORDER BY tablename, indexname") or []]
    except Exception:
        indexes = []
    checks = []
    for label, sql in (
        ("Homepage feed", "SELECT id FROM products WHERE status='Available' ORDER BY id DESC LIMIT 40"),
        ("Vendor listings", "SELECT id FROM products WHERE seller='' ORDER BY id DESC LIMIT 40"),
        ("Active promotions", "SELECT id FROM promotions WHERE active=1 LIMIT 40"),
        ("Sales ledger", "SELECT id FROM vendor_sales_ledger ORDER BY id DESC LIMIT 40"),
        ("Unread notifications", "SELECT id FROM notifications WHERE is_read=0 LIMIT 40"),
    ):
        started = time.perf_counter()
        try:
            query_db(sql)
            checks.append({"label": label, "ms": round((time.perf_counter() - started) * 1000, 2), "ok": True})
        except Exception as exc:
            checks.append({"label": label, "ms": round((time.perf_counter() - started) * 1000, 2), "ok": False, "error": str(exc)[:120]})
    return render_template_string(
        """<!doctype html><html><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>BizHub Performance</title><style>
        body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0B192C;color:#E5E7EB;padding:22px;line-height:1.5}
        h1{font-size:20px;margin:0 0 4px}h2{font-size:14px;margin:22px 0 8px;color:#93A4BD;text-transform:uppercase;letter-spacing:.05em}
        .build{display:inline-block;background:#10B981;color:#04231A;font-weight:800;padding:4px 10px;border-radius:999px;font-size:12px}
        table{width:100%;border-collapse:collapse;background:#111F33;border-radius:12px;overflow:hidden}
        th,td{padding:8px 12px;text-align:left;font-size:12.5px;border-bottom:1px solid #1F2E45;white-space:nowrap}
        th{background:#16263D;text-transform:uppercase;letter-spacing:.04em;font-size:11px;color:#93A4BD}
        code{color:#7DD3FC;font-size:11.5px}.ok{color:#34D399}.bad{color:#F87171}
        .note{margin-top:16px;font-size:12px;color:#93A4BD}
        </style></head><body>
        <h1>BizHub Performance Diagnostics</h1>
        <span class="build">{{ engine }}</span>
        <p class="note">Queries served since start: <b>{{ stats.queries }}</b> · slow threshold {{ stats.slow_threshold_ms }} ms · started {{ stats.started_at }}</p>
        <h2>Table sizes</h2><table><tr><th>Table</th><th>Rows</th></tr>
        {% for t in tables %}<tr><td>{{ t.name }}</td><td>{{ t.rows if t.rows is not none else '—' }}</td></tr>{% endfor %}</table>
        <h2>Self-check timings</h2><table><tr><th>Query</th><th>Time</th><th>Status</th></tr>
        {% for c in checks %}<tr><td>{{ c.label }}</td><td>{{ c.ms }} ms</td><td class="{{ 'ok' if c.ok else 'bad' }}">{{ 'OK' if c.ok else c.error }}</td></tr>{% endfor %}</table>
        <h2>Slow queries (last 40)</h2><table><tr><th>ms</th><th>SQL</th></tr>
        {% for s in slow %}<tr><td class="bad">{{ s.ms }}</td><td><code>{{ s.sql }}</code></td></tr>{% else %}<tr><td colspan="2">None above threshold.</td></tr>{% endfor %}</table>
        <h2>Indexes ({{ indexes|length }})</h2><table><tr><th>Table</th><th>Index</th></tr>
        {% for i in indexes %}<tr><td>{{ i.tbl_name }}</td><td><code>{{ i.name }}</code></td></tr>{% endfor %}</table>
        <p class="note">Every response also carries a <code>Server-Timing</code> header with the query count and total database time.</p>
        </body></html>""",
        engine=engine, tables=tables, indexes=indexes, checks=checks,
        stats=_PERF_STATS, slow=list(_PERF_STATS["slow"])[::-1],
    )


@app.route("/admin/diagnostics")
def admin_diagnostics():
    if not is_admin():
        return redirect(url_for("admin_login"))
    rules = []
    for rule in sorted(app.url_map.iter_rules(), key=lambda r: str(r)):
        if not str(rule).startswith("/admin"):
            continue
        methods = sorted(m for m in rule.methods if m not in {"HEAD", "OPTIONS"})
        rules.append({"rule": str(rule), "endpoint": rule.endpoint, "methods": methods})
    return render_template_string(
        """
        <!doctype html><html><head><meta charset="utf-8"><title>BizHub Diagnostics</title>
        <style>
        body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0B192C;color:#E5E7EB;padding:24px}
        h1{font-size:20px;margin:0 0 4px}
        .build{display:inline-block;background:#10B981;color:#04231A;font-weight:800;padding:4px 10px;border-radius:999px;font-size:12px}
        table{width:100%;border-collapse:collapse;margin-top:18px;background:#111F33;border-radius:12px;overflow:hidden}
        th,td{padding:8px 12px;text-align:left;font-size:12.5px;border-bottom:1px solid #1F2E45}
        th{background:#16263D;text-transform:uppercase;letter-spacing:.04em;font-size:11px;color:#93A4BD}
        code{color:#7DD3FC}
        .m{color:#FCD34D;font-size:11px}
        .note{margin-top:16px;font-size:12px;color:#93A4BD;line-height:1.6}
        </style></head><body>
        <h1>BizHub Route Diagnostics</h1>
        <span class="build">BUILD {{ build }}</span>
        <p class="note">If this build stamp does not match the file you just deployed, the server is still running an older <code>app.py</code>.</p>
        <table><thead><tr><th>Rule</th><th>Endpoint</th><th>Methods</th></tr></thead><tbody>
        {% for r in rules %}<tr><td><code>{{ r.rule }}</code></td><td>{{ r.endpoint }}</td><td class="m">{{ r.methods|join(', ') }}</td></tr>{% endfor %}
        </tbody></table>
        <p class="note">Total admin routes: {{ rules|length }}</p>
        </body></html>
        """,
        build=BIZHUB_BUILD,
        rules=rules,
    )


# ===========================================================================
# VAPID KEY VALIDATION ENDPOINTS (used by the admin diagnostic card)
# ===========================================================================
def admin_vapid_validate():
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    private_key = (request.form.get("private_key") or "").strip() or None
    public_key = (request.form.get("public_key") or "").strip() or None
    diagnostics = validate_vapid_key_format(private_key, public_key)
    active_public, active_private = _bizhub_vapid_material()
    preview = "Not configured"
    if active_private:
        preview = active_private[:12] + "..." + active_private[-8:] if len(active_private) > 24 else "Set"
    return jsonify({
        "success": True,
        "diagnostics": diagnostics,
        "active_public_key": active_public or "Not configured",
        "active_private_key_preview": preview,
        "build": BIZHUB_BUILD,
    })


# Another route module in this build registers /admin/vapid/validate as well,
# and the decorator form aborted the whole boot with "View function mapping is
# overwriting an existing endpoint function: admin_vapid_validate". Register
# explicitly instead: the first handler keeps the plain endpoint name, and a
# name that is already taken only costs this copy its alias, never the import.
_vapid_validate_endpoint = "admin_vapid_validate"
if _vapid_validate_endpoint in app.view_functions:
    _vapid_validate_endpoint = "admin_vapid_validate_console"
app.add_url_rule(
    "/admin/vapid/validate",
    endpoint=_vapid_validate_endpoint,
    view_func=admin_vapid_validate,
    methods=["GET", "POST"],
)


@app.route("/admin/vapid/generate", methods=["POST"])
def admin_vapid_generate():
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        key = ec.generate_private_key(ec.SECP256R1())
        public_bytes = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        private_der = key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        return jsonify({
            "success": True,
            "public_key": base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode("ascii"),
            "private_key": base64.urlsafe_b64encode(private_der).rstrip(b"=").decode("ascii"),
            "message": "Generated a valid RFC 8292 P-256 VAPID key pair (Base64url DER).",
        })
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


# ===========================================================================
# BACKGROUND AI ENGINE ENDPOINTS (Groq)
# ===========================================================================
@app.route("/admin/ai/status")
def admin_ai_status():
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    jobs = query_db(
        "SELECT id, task_type, entity_type, entity_id, status, attempts, error_message, created_at, processed_at "
        "FROM ai_jobs ORDER BY id DESC LIMIT 25"
    ) or []
    return jsonify({
        "success": True,
        "stats": ai_queue_stats(),
        "jobs": [dict(job) for job in jobs],
        "task_types": AI_TASK_TYPES,
        "build": BIZHUB_BUILD,
    })


@app.route("/admin/ai/enqueue", methods=["POST"])
def admin_ai_enqueue():
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    task_type = (request.form.get("task_type") or "").strip()
    if task_type not in AI_TASK_TYPES:
        return jsonify({"success": False, "error": "Unknown task type."}), 400
    payload = {}
    if task_type == "fraud_scan":
        payload["limit"] = 40
    elif task_type == "admin_digest":
        snapshot = {
            "users": (query_db("SELECT COUNT(*) AS c FROM users", one=True) or {}).get("c", 0),
            "products": (query_db("SELECT COUNT(*) AS c FROM products", one=True) or {}).get("c", 0),
            "pending_reports": (query_db("SELECT COUNT(*) AS c FROM reports WHERE status='Pending'", one=True) or {}).get("c", 0),
            "pending_disputes": (query_db("SELECT COUNT(*) AS c FROM disputes WHERE status='Pending'", one=True) or {}).get("c", 0),
            "pending_ledger": (query_db("SELECT COUNT(*) AS c FROM financial_ledger WHERE status='Pending'", one=True) or {}).get("c", 0),
        }
        payload["snapshot"] = snapshot
    elif task_type == "search_intent":
        payload["query"] = (request.form.get("query") or "").strip()[:200]
    job_id = enqueue_ai_job(task_type, payload)
    if not job_id:
        return jsonify({"success": False, "error": "Could not queue the job."}), 503
    return jsonify({"success": True, "job_id": job_id, "message": "Queued " + task_type + " as job #" + str(job_id) + "."})


@app.route("/admin/ai/jobs/<int:job_id>")
def admin_ai_job_detail(job_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    job = query_db("SELECT * FROM ai_jobs WHERE id = ?", (job_id,), one=True)
    if not job:
        return jsonify({"success": False, "error": "Job not found."}), 404
    return jsonify({"success": True, "job": dict(job)})


@app.route("/admin/ai/retry/<int:job_id>", methods=["POST"])
def admin_ai_retry(job_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    query_db("UPDATE ai_jobs SET status = 'pending', error_message = NULL, attempts = 0 WHERE id = ?", (job_id,))
    _ensure_ai_workers()
    return jsonify({"success": True, "message": "Job #" + str(job_id) + " re-queued."})


@app.route("/admin/ai/triage-report/<int:report_id>", methods=["POST"])
def admin_ai_triage_report(report_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    job_id = enqueue_ai_job("report_triage", {"report_id": report_id}, entity_type="report", entity_id=report_id)
    if not job_id:
        return jsonify({"success": False, "error": "Could not queue the triage job."}), 503
    return jsonify({"success": True, "job_id": job_id, "message": "AI triage queued for report #" + str(report_id) + "."})


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.route("/admin/approve-bizride/<int:sub_id>", methods=["POST"])
def admin_approve_bizride_sub(sub_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    sub = query_db("SELECT * FROM bizride_subscriptions WHERE id=?", (sub_id,), one=True)
    if not sub:
        return redirect(url_for("admin_dashboard", error="Sub not found"))
    driver = query_db("SELECT * FROM bizride_drivers WHERE id=?", (sub["driver_id"],), one=True)
    if not driver:
        return redirect(url_for("admin_dashboard"))
    if (sub["plate_number"] or "").upper() != (driver["plate_number"] or "").upper():
        query_db("UPDATE bizride_drivers SET plate_number=? WHERE id=?", (sub["plate_number"], driver["id"]))
    now = datetime.now(timezone.utc)
    plan_days = BIZRIDE_SUBSCRIPTION_PLANS.get(driver["vehicle_type"], {'days':30})['days']
    expires = now + timedelta(days=plan_days)
    query_db("UPDATE bizride_subscriptions SET status='Active', starts_at=?, expires_at=? WHERE id=?", (now.isoformat(), expires.isoformat(), sub_id))
    query_db("UPDATE bizride_drivers SET last_seen=? WHERE id=?", (now.isoformat(), driver["id"]))
    driver_user = query_db("SELECT id FROM users WHERE id=?", (driver["user_id"],), one=True)
    if driver_user:
        create_notification(driver_user["id"], "announcement", "BizRide Activated! ✅", f"Plate {sub['plate_number']} verified! Active till {expires.date()}. Fee: Moto GH₵30, Tricycle GH₵20, Taxi GH₵50 / 30 days. First 2 months were free.", url_for("bizrides_home"))
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Plate {sub['plate_number']} approved and activated till {expires.date()}.", "sub_id": sub_id, "plate_number": sub["plate_number"]})
    return redirect(url_for("admin_dashboard", bizride_approved=sub["plate_number"]))


@app.route("/admin/reject-bizride/<int:sub_id>", methods=["POST"])
def admin_reject_bizride_sub(sub_id):
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    sub = query_db("SELECT * FROM bizride_subscriptions WHERE id=?", (sub_id,), one=True)
    if not sub:
        if is_ajax_request():
            return jsonify({"success": False, "error": "That BizRide subscription no longer exists."}), 404
        return redirect(url_for("admin_dashboard", error="BizRide subscription not found."))
    query_db("UPDATE bizride_subscriptions SET status='Rejected' WHERE id=?", (sub_id,))
    driver = query_db("SELECT user_id FROM bizride_drivers WHERE id=?", (sub["driver_id"],), one=True)
    if driver:
        _admin_notify_user(
            driver["user_id"],
            "BizRide subscription update",
            f"Your BizRide subscription for plate {sub.get('plate_number') or 'your vehicle'} was not approved. Contact BizHub support if you need more information.",
            url_for("bizrides_driver_dashboard"),
        )
    if is_ajax_request():
        return jsonify({"success": True, "message": f"BizRide subscription for plate {sub.get('plate_number') or sub_id} rejected.", "sub_id": sub_id})
    return redirect(url_for("admin_dashboard", bizride_rejected=sub.get("plate_number") or sub_id))


# === ADMIN DRIVER SUBSCRIPTION UPGRADE APPROVAL - Like Vendors & Delivery ===
# Add these routes to your app.py
@app.route("/admin/approve-bizride-upgrade/<int:sub_id>", methods=["POST"])
def admin_approve_bizride_upgrade(sub_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    sub = query_db("SELECT * FROM bizride_subscriptions WHERE id=?", (sub_id,), one=True)
    if not sub:
        return redirect(url_for("admin_dashboard", error="Sub not found"))
    driver = query_db("SELECT * FROM bizride_drivers WHERE id=?", (sub["driver_id"],), one=True)
    if not driver:
        return redirect(url_for("admin_dashboard"))
    
    new_vehicle_type = request.form.get("new_vehicle_type", sub["plan_type"] or driver["vehicle_type"]).strip()
    new_plate = request.form.get("new_plate", sub["plate_number"]).strip().upper()
    
    # Validate vehicle type vs license class
    license_class = driver.get("license_class") or "B"
    if new_vehicle_type == "Moto" and license_class not in ["A", "AB"]:
        return redirect(url_for("admin_dashboard", error=f"Cannot upgrade to Moto - driver has Class {license_class}, needs Class A"))
    if new_vehicle_type in ["Taxi", "Tricycle"] and license_class not in ["B", "AB"]:
        return redirect(url_for("admin_dashboard", error=f"Cannot upgrade to {new_vehicle_type} - driver has Class {license_class}, needs Class B"))
    
    now = datetime.now(timezone.utc)
    plan_days = BIZRIDE_SUBSCRIPTION_PLANS.get(new_vehicle_type, {'days':30})['days']
    expires = now + timedelta(days=plan_days)
    
    # Update driver vehicle type and plate
    query_db("UPDATE bizride_drivers SET vehicle_type=?, plate_number=?, last_seen=? WHERE id=?", 
             (new_vehicle_type, new_plate, now.isoformat(), driver["id"]))
    
    # Activate subscription
    query_db("UPDATE bizride_subscriptions SET status='Active', starts_at=?, expires_at=?, plan_type=? WHERE id=?", 
             (now.isoformat(), expires.isoformat(), new_vehicle_type, sub_id))
    
    driver_user = query_db("SELECT id FROM users WHERE id=?", (driver["user_id"],), one=True)
    if driver_user:
        create_notification(driver_user["id"], "announcement", f"BizRide Upgrade Approved! ✅ {new_vehicle_type}", 
                           f"Your upgrade to {new_vehicle_type} Plate {new_plate} approved! Active till {expires.date()}. Region: {driver.get('region','Ghana')}. Fares: Oda→Asamankese GH₵40 > Akroso GH₵32, Achiase→Akroso = Oda→Akroso.", 
                           url_for("bizrides_driver_dashboard"))
    
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Upgrade to {new_vehicle_type} Plate {new_plate} approved.", "sub_id": sub_id, "plate_number": new_plate})
    return redirect(url_for("admin_dashboard", bizride_upgraded=new_plate))


@app.route("/admin/verify-bizride-driver/<int:driver_id>", methods=["POST"])
def admin_verify_bizride_driver(driver_id):
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    driver = query_db("SELECT * FROM bizride_drivers WHERE id=?", (driver_id,), one=True)
    if not driver:
        if is_ajax_request():
            return jsonify({"success": False, "error": "Driver not found"}), 404
        return redirect(url_for("admin_dashboard", error="Driver not found"))
    query_db("UPDATE bizride_drivers SET license_verified=1 WHERE id=?", (driver_id,))
    driver_user = query_db("SELECT id FROM users WHERE id=?", (driver["user_id"],), one=True)
    if driver_user:
        create_notification(driver_user["id"], "announcement", "Vehicle Verified! ✅", f"Your {driver['vehicle_type']} Plate {driver['plate_number']} verified! You can now go Online. Region: {driver['region']}.", url_for("bizrides_driver_dashboard"))
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Vehicle & license for Plate {driver['plate_number']} verified.", "driver_id": driver_id})
    return redirect(url_for("admin_dashboard", bizride_verified=driver["plate_number"]))


@app.route("/admin/toggle-driver-status/<int:driver_id>", methods=["POST"])
def admin_toggle_driver_status(driver_id):
    if not is_admin():
        if is_ajax_request():
            return jsonify({"success": False, "error": "Unauthorized"}), 401
        return redirect(url_for("admin_login"))
    driver = query_db("SELECT * FROM bizride_drivers WHERE id=?", (driver_id,), one=True)
    if not driver:
        if is_ajax_request():
            return jsonify({"success": False, "error": "Driver not found"}), 404
        return redirect(url_for("admin_dashboard"))
    new_status = 'Offline' if driver['status']=='Online' else 'Online'
    query_db("UPDATE bizride_drivers SET status=? WHERE id=?", (new_status, driver_id))
    driver_user = query_db("SELECT id FROM users WHERE id=?", (driver["user_id"],), one=True)
    if driver_user:
        _admin_notify_user(
            driver_user["id"],
            f"BizRide status changed to {new_status}",
            f"BizHub administration changed your driver availability to {new_status}.",
            url_for("bizrides_driver_dashboard"),
        )
    if is_ajax_request():
        return jsonify({"success": True, "message": f"Driver {driver['username']} status set to {new_status}.", "driver_id": driver_id, "new_status": new_status})
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/bizride-drivers-data")
def admin_bizride_drivers_data():
    if not is_admin():
        return {"error": "Unauthorized"}, 401
    drivers = query_db("SELECT * FROM bizride_drivers ORDER BY id DESC LIMIT 100")
    return {"drivers": [dict(d) for d in drivers]}


@app.route("/tozots/hive")
def tozots_hive_home():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    transactions = query_db("SELECT * FROM tozots_hive_transactions WHERE hive_id=? ORDER BY id DESC LIMIT 100", (hive["id"],))
    subscriptions = query_db("SELECT * FROM tozots_hive_subscriptions WHERE hive_owner_id=? ORDER BY id DESC LIMIT 20", (hive["id"],))
    payment_link = get_or_create_payment_link(user["id"], hive["id"], user["username"])
    financial_history = get_financial_history(hive["id"])
    notifications = query_db("SELECT * FROM tozots_hive_notifications WHERE hive_id=? ORDER BY id DESC LIMIT 20", (hive["id"],))
    unread_count = query_db("SELECT COUNT(*) as count FROM tozots_hive_notifications WHERE hive_id=? AND is_read=0", (hive["id"],), one=True)
    # NEW: Calculate today's balance from today's deposits
    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        todays_deposits_calc = query_db("SELECT COALESCE(SUM(amount),0) as total FROM tozots_hive_transactions WHERE hive_id=? AND type='Deposit' AND date(created_at)=date(?)", (hive["id"], datetime.now(timezone.utc).isoformat()), one=True)
        # Fallback to stored todays_deposits
        todays_balance = todays_deposits_calc.get("total",0) if todays_deposits_calc else (hive.get("todays_deposits",0) or 0)
        # If today's date doesn't match last_deposit_date, todays should be 0
        if hive.get("last_deposit_date") != today_str:
            # Check if any deposit today
            today_trans = [t for t in transactions if t.get("type")=="Deposit" and today_str in (t.get("created_at","") or "")]
            if not today_trans:
                todays_balance = 0
    except:
        todays_balance = hive.get("todays_deposits",0) or 0
    # Transferable = amount you can transfer/withdraw (per-deposit 50% rule)
    transferable = hive.get("transferable_balance",0) or 0
    # For old hives without transferable, calculate as balance - locked
    if transferable == 0 and hive.get("balance",0) > 0:
        locked = hive.get("locked_balance",0) or 0
        if locked > 0:
            transferable = (hive.get("balance",0) or 0) - locked
        else:
            transferable = (hive.get("balance",0) or 0) * 0.5
    # Monthly fee info
    monthly_fee_info = {}
    try:
        current_month = datetime.now().strftime("%Y-%m")
        last_fee_month = hive.get("last_monthly_fee_month","")
        monthly_deposits = query_db("SELECT total_deposited_this_month FROM tozots_hive_monthly_fees WHERE hive_id=? AND month_year=?", (hive["id"], current_month), one=True)
        monthly_fee_info = {
            "current_month": current_month,
            "last_fee_month": last_fee_month,
            "deposited_this_month": (monthly_deposits.get("total_deposited_this_month",0) if monthly_deposits else 0) or 0,
            "balance": hive.get("balance",0) or 0,
            "will_charge": (hive.get("balance",0) or 0) >= 50 and ((monthly_deposits.get("total_deposited_this_month",0) if monthly_deposits else 0) or 0) > 0 and last_fee_month != current_month
        }
    except:
        monthly_fee_info = {}
    base_url = request.host_url.rstrip('/')
    share_link_username = f"{base_url}/tozots/hive/pay/{user['username']}"
    share_link_code = f"{base_url}/tozots/hive/pay/{payment_link['link_code']}" if payment_link else share_link_username
    recovery = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    recovery_exists = bool(recovery)
    beneficiary_info = {}
    if recovery and recovery.get("inheritance_contact"):
        try:
            beneficiary_info = json.loads(recovery["inheritance_contact"])
        except Exception:
            beneficiary_info = {"name": recovery.get("inheritance_contact", ""), "relationship": "Next of Kin", "phone": ""}
    force_recovery_setup = not recovery_exists
    user_email = user.get("email","") if user else ""
    admin_hive_obj = get_admin_hive()
    is_admin_hive = bool(admin_hive_obj and admin_hive_obj["id"] == hive["id"])
    passkey_rows = query_db(
        "SELECT id, created_at, last_used_at FROM tozots_hive_passkeys WHERE hive_id=? AND user_id=? ORDER BY id",
        (hive["id"], user["id"]),
    )
    profile_photo = hive.get("profile_photo_cleaned_path") or ""
    profile_smile = hive.get("profile_photo_smile_path") or profile_photo
    is_smiling = hive.get("profile_photo_is_smiling", 0) == 1
    global_currencies = ["GHS", "USD", "EUR", "GBP", "NGN", "ZAR", "KES", "ETB", "TZS", "UGX", "XAF", "MAD", "EGP", "CAD", "AUD", "NZD"]
    is_real_account = bool(hive.get("is_real_account", 0))
    return render_template(
        "tozots_hive.html",
        user=user, hive=hive, transactions=transactions, subscriptions=subscriptions,
        payment_link=payment_link, financial_history=financial_history,
        notifications=notifications, unread_count=unread_count.get("count", 0) if unread_count else 0,
        todays_balance=todays_balance, transferable=transferable,
        monthly_fee_info=monthly_fee_info, share_link_username=share_link_username,
        share_link_code=share_link_code, recovery=recovery,
        recovery_exists=recovery_exists, force_recovery_setup=force_recovery_setup, beneficiary_info=beneficiary_info,
        user_email=user_email, is_admin_hive=is_admin_hive,
        profile_photo=profile_photo,
        profile_smile=profile_smile, is_smiling=is_smiling,
        hive_passkeys=passkey_rows,
        global_currencies=global_currencies, hive_mode=HIVE_MODE,
        is_real_account=is_real_account,
    )


@app.route("/tozots/hive/export-csv")
def tozots_hive_export_csv():
    """Export full transaction history as CSV - with reference_code, gateway_ref, country, fee exemption"""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    transactions = query_db("SELECT * FROM tozots_hive_transactions WHERE hive_id=? ORDER BY id DESC", (hive["id"],))
    import csv, io
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Reference Code","Date Time","Type","Purpose","Method","Currency","Amount","Amount GHS","Fee Amount","Fee Currency","Gateway Ref","Country","Month Year","Source/Destination","Description"])
    for t in transactions:
        writer.writerow([
            t.get("reference_code",""),
            t.get("created_at",""),
            t.get("type",""),
            t.get("purpose",""),
            t.get("method",""),
            t.get("currency",""),
            t.get("amount",""),
            t.get("amount",""),
            t.get("fee_amount",""),
            t.get("fee_currency",""),
            t.get("gateway_ref",""),
            t.get("country",""),
            t.get("month_year",""),
            t.get("source","") or t.get("destination",""),
            (t.get("description","") or "")[:200]
        ])
    output.seek(0)
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename=TOZOTS_HIVE_{user['username']}_{datetime.now().strftime('%Y%m')}.csv"})


@app.route("/tozots/hive/history")
def tozots_hive_history():
    """Full history with month filter - This Month, Last Month, Month Before - with date/time details"""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    month_filter = request.args.get("month","all")
    purpose_filter = request.args.get("purpose","all")
    type_filter = request.args.get("type","all")
    country_filter = request.args.get("country","all")
    query = "SELECT * FROM tozots_hive_transactions WHERE hive_id=?"
    args = [hive["id"]]
    if month_filter != "all" and month_filter:
        if month_filter == "last":
            last_month = (datetime.now().replace(day=1) - __import__('datetime').timedelta(days=1)).strftime("%Y-%m")
            query += " AND month_year=?"
            args.append(last_month)
        elif month_filter == "2months":
            two_months = (datetime.now().replace(day=1) - __import__('datetime').timedelta(days=32)).strftime("%Y-%m")
            two_months = (datetime.strptime(two_months, "%Y-%m") - __import__('datetime').timedelta(days=1)).strftime("%Y-%m") if False else two_months
            # Simpler: get distinct months
            query += " AND month_year != ?"
            args.append(datetime.now().strftime("%Y-%m"))
        else:
            query += " AND month_year=?"
            args.append(month_filter)
    if purpose_filter != "all" and purpose_filter:
        query += " AND purpose=?"
        args.append(purpose_filter)
    if type_filter != "all" and type_filter:
        query += " AND type=?"
        args.append(type_filter)
    if country_filter != "all" and country_filter:
        query += " AND country=?"
        args.append(country_filter)
    query += " ORDER BY id DESC LIMIT 500"
    transactions = query_db(query, tuple(args))
    months = query_db("SELECT DISTINCT month_year FROM tozots_hive_transactions WHERE hive_id=? ORDER BY month_year DESC", (hive["id"],))
    return render_template_string("""
    <html><head><meta name="viewport" content="width=device-width,initial-scale=1"><style>body{font-family:system-ui;padding:16px;background:#F6F7F9} .card{background:#fff;border-radius:12px;padding:14px;margin:8px 0;border:1px solid #E5E7EB} .ref{background:#000;color:#FFD814;padding:2px 6px;border-radius:6px;font-size:9px}</style></head>
    <body><h2>📜 TOZOTS Hive Full History — {{ hive.country }} {{ hive.country_name }} — Reference + Monthly</h2>
    <div class="card"><form method="GET">
    <select name="month"><option value="all">All Months</option>{% for m in months %}<option value="{{ m.month_year }}" {% if month_filter==m.month_year %}selected{% endif %}>{{ m.month_year }}</option>{% endfor %}<option value="last">Last Month</option><option value="2months">Month Before</option></select>
    <select name="type"><option value="all">All Types</option><option value="Deposit" {% if type_filter=='Deposit' %}selected{% endif %}>Deposits</option><option value="Transfer" {% if type_filter=='Transfer' %}selected{% endif %}>Transfers</option></select>
    <select name="purpose"><option value="all">All Purpose</option><option value="savings" {% if purpose_filter=='savings' %}selected{% endif %}>Savings</option><option value="random" {% if purpose_filter=='random' %}selected{% endif %}>Random (No 50% rule, exempt <=2x fee)</option></select>
    <select name="country"><option value="all">All Countries</option><option value="GH" {% if country_filter=='GH' %}selected{% endif %}>GH</option><option value="ZA">ZA</option><option value="KE">KE</option><option value="ET">ET</option><option value="TZ">TZ</option><option value="UG">UG</option><option value="CM">CM</option><option value="MA">MA</option><option value="EG">EG</option><option value="US">US</option><option value="GB">GB</option><option value="CA">CA</option><option value="AU">AU</option><option value="NZ">NZ</option></select>
    <button type="submit">Filter</button> <a href="/tozots/hive/export-csv">Export CSV</a> <a href="/tozots/hive">Back to Hive</a>
    </form></div>
    {% for t in transactions %}<div class="card"><b>{{ t.type }} • {{ t.purpose }} • {{ t.month_year }} • {{ t.currency }} {{ "%.2f"|format(t.amount) }}</b><br><span class="ref">Ref: {{ t.reference_code or 'N/A' }}</span> <span class="ref">Gateway: {{ t.gateway_ref or '' }}</span> <span class="ref">Country: {{ t.country or '' }}</span><br><small>{{ t.created_at }} • Method: {{ t.method }} • Fee: {% if (t.fee_amount or 0)==0 %}EXEMPT (Random <=2x fee){% else %}{{ t.fee_currency }} {{ t.fee_amount }}{% endif %} • Source: {{ t.source or t.destination }}</small><br><small>{{ t.description[:200] }}</small></div>{% else %}<div class="card">No transactions for this filter — Try All Months</div>{% endfor %}
    </body></html>
    """, hive=hive, transactions=transactions, months=months, month_filter=month_filter, purpose_filter=purpose_filter, type_filter=type_filter, country_filter=country_filter)


@app.route("/tozots/hive/setup", methods=["POST"])
def tozots_hive_setup():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    pin = request.form.get("pin","").strip()
    monthly_income = request.form.get("monthly_income","").strip()
    momo = request.form.get("momo_number","").strip()
    
    if pin and len(pin) != 12:
        return redirect(url_for("tozots_hive_home", error="PIN must be exactly 12 digits"))
    if pin and not pin.isdigit():
        return redirect(url_for("tozots_hive_home", error="PIN must be digits only"))
    
    try:
        income_val = float(monthly_income) if monthly_income else hive.get("monthly_income",0)
    except:
        income_val = hive.get("monthly_income",0)
    
    pin_hash = hash_pin_with_pepper(pin) if pin else hive.get("pin_hash","")
    
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE tozots_hive_accounts SET pin_hash=?, monthly_income=?, momo_number=?, updated_at=? WHERE id=?",
             (pin_hash, income_val, momo, now, hive["id"]))
    return redirect(url_for("tozots_hive_home", success="Hive setup saved - 12-digit PIN + income set"))


@app.route("/tozots/hive/onboarding", methods=["POST"])
def tozots_hive_onboarding():
    """Clean and safe onboarding - Personal vs Organization - Adaptive by country"""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    account_type = request.form.get("account_type","personal").strip().lower()
    if account_type not in ("personal", "organization"):
        account_type = "personal"
    organization_type = request.form.get("organization_type","").strip().lower()
    organization_name = request.form.get("organization_name","").strip()[:100]
    organization_reg_no = request.form.get("organization_reg_no","").strip()[:50]
    organization_contact_person = request.form.get("organization_contact_person","").strip()[:100]
    country = request.form.get("country","GH").strip().upper()[:2] or detect_country_from_request()
    country_map = {
        "GH":"Ghana","NG":"Nigeria","KE":"Kenya","ZA":"South Africa","ET":"Ethiopia","TZ":"Tanzania","UG":"Uganda","CM":"Cameroon","MA":"Morocco","EG":"Egypt",
        "US":"United States","GB":"United Kingdom","UK":"United Kingdom","DE":"Germany","FR":"France","CA":"Canada","AU":"Australia","NZ":"New Zealand",
        "OTHER":"Other"
    }
    country_name = country_map.get(country, country if country else "Ghana")
    if not country:
        country = "GH"
        country_name = "Ghana"
    
    # Validate organization types
    valid_org_types = ["government", "church", "corporate", "ngo", "school", "association", "other"]
    if account_type == "organization" and organization_type not in valid_org_types:
        return redirect(url_for("tozots_hive_home", error="Select organization type: Government, Church, Corporate, NGO, School, Association, or Other"))
    
    # Verification status: Personal auto-verified, Organization pending till docs
    verification_status = "verified" if account_type=="personal" else "pending"
    
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE tozots_hive_accounts SET account_type=?, organization_type=?, organization_name=?, organization_reg_no=?, organization_contact_person=?, country=?, country_name=?, verification_status=?, is_onboarded=1, updated_at=? WHERE id=?",
             (account_type, organization_type, organization_name, organization_reg_no, organization_contact_person, country, country_name, verification_status, now, hive["id"]))
    
    # Create audit log
    try:
        log_audit(hive["id"], user["id"], "onboarding", "completed", f"Type: {account_type}, Org: {organization_type} - {organization_name} - Country: {country} {country_name} - Status: {verification_status}")
    except: pass
    
    success_msg = f"Welcome! Hive set as {account_type.title()} - {country_name}"
    if account_type == "organization":
        success_msg += f" - {organization_type.title()} {organization_name} - Verification {verification_status} - Upload docs in Settings".strip()
    return redirect(url_for("tozots_hive_home", success=success_msg))


@app.route("/tozots/hive/deposit", methods=["POST"])
def tozots_hive_deposit():
    """Deposit with purpose - Savings (50% rule) vs Random Use (no rules, fixed fee on transfer only) - Flaws fixed"""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    if hive.get("is_locked",1) == 1 and hive.get("pin_hash"):
        return redirect(url_for("tozots_hive_home", error="Unlock Hive first"))
    amount = float(request.form.get("amount",0) or 0)
    method = request.form.get("method","momo").strip()
    source = request.form.get("source","").strip()[:100]
    purpose = request.form.get("purpose","savings").strip().lower()
    currency = request.form.get("currency","GHS").strip().upper()
    country = hive.get("country","GH") if hive else "GH"
    if purpose not in ("savings", "random", "goods", "business", "commerce", "payment", "international"):
        purpose = "savings"
    if currency not in ("GHS","USD","EUR","GBP","NGN","ZAR","KES","ETB","TZS","UGX","XAF","XOF","MAD","EGP","CAD","AUD","NZD","CHF","SEK","NOK","DKK","PLN"):
        currency = "GHS"
    if amount <= 0:
        return redirect(url_for("tozots_hive_home", error="Invalid amount"))
    if currency != "GHS":
        return redirect(url_for("tozots_hive_home", error="Paystack Hive deposits currently accept GHS only."))
    try:
        _reference, checkout_url = start_hive_paystack_payment(
            user, hive, amount, "deposit", currency=currency, purpose=purpose,
            source=source, method=method,
        )
    except (RuntimeError, ValueError) as exc:
        logger.warning("Hive Paystack deposit initialization failed: %s", exc)
        return redirect(url_for("tozots_hive_home", error=str(exc)))
    return redirect(checkout_url)
    # Convert to GHS using live BoG rates - auto-updates on every international tx as hours go by
    amount_ghs, rate, all_rates = convert_to_ghs(amount, currency, is_international=(currency!="GHS"))
    now = datetime.now(timezone.utc).isoformat()
    month_year = datetime.now().strftime("%Y-%m")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ref_code = generate_hive_reference()
    gateway_ref = f"GW-{currency}-{int(datetime.now().timestamp())}-{source[:10]}"
    
    # Clean and safe: purpose handling - V3.3 with goods FREE + savings 1% + international 1% + random >2x fee
    if purpose == "random":
        # Random Use: No 50% rule, full amount transferable, stays as is till onward transfer
        # Fee: Fixed GH₵1/$1/€1/£1 etc ONLY if transfer >2x fee (GH₵2/$2) - else FREE
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        new_transferable = (hive.get("transferable_balance",0) or 0) + amount_ghs
        new_locked = hive.get("locked_balance",0) or 0
        desc = f"Random Use deposit: {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {source} - No 50% rule, 100% transferable - Fee fixed GH₵1/$1/€1/£1 only if onward transfer > GH₵2/$2/€2 (2x fee) - Else FREE - Stays as is till transfer - Ref: {ref_code} - Gateway: {gateway_ref} - Country: {country} - Settlement: {'pending (1-3 days)' if method in ('stripe','stripe_us','stripe_gb','sepa_eu','interac_ca','payid_au','poli_nz','bank_wallet') else 'settled'}"
    elif purpose in ("goods","business","commerce","payment"):
        # Goods/Business: Local intra-country = FREE, 100% transferable, supports local commerce
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        new_transferable = (hive.get("transferable_balance",0) or 0) + amount_ghs
        new_locked = hive.get("locked_balance",0) or 0
        desc = f"Goods/Business deposit: {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {source} - Local commerce FREE - No charge for using hive link as payment method intra-country - 100% transferable for goods/services - Ref: {ref_code} - Gateway: {gateway_ref} - Country: {country} - International goods = 1% fee on transfer"
    elif purpose in ("international","foreign","cross_border"):
        # International: 1% fee on transfer, settlement pending 1-3 days, KYC required
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        new_transferable = (hive.get("transferable_balance",0) or 0) + amount_ghs
        new_locked = hive.get("locked_balance",0) or 0
        desc = f"International deposit: {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {source} - International 1% fee on onward transfer - Settlement pending 1-3 days via SWIFT/SEPA/Stripe - KYC verified - Ref: {ref_code} - Gateway: {gateway_ref} - Country: {country} - Chargeback reserve 10%"
    else:
        # Savings: 50% rule - 50% locked, 50% transferable - 1% fee on transfer
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        add_transferable = amount_ghs * 0.5
        new_transferable = (hive.get("transferable_balance",0) or 0) + add_transferable
        new_locked = (hive.get("locked_balance",0) or 0) + add_transferable
        desc = f"Savings deposit: {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {source} - 50% rule: GH₵{add_transferable:.2f} locked, GH₵{add_transferable:.2f} transferable - Disciplined saving - 1% fee on transfer (not fixed) - Ref: {ref_code} - Gateway: {gateway_ref} - Country: {country}"
    
    query_db("UPDATE tozots_hive_accounts SET balance=?, transferable_balance=?, locked_balance=?, todays_deposits=?, last_deposit_date=?, last_deposit_month=?, monthly_deposits_this_month=?, total_income_received=?, updated_at=? WHERE id=?",
             (new_balance, new_transferable, new_locked, (hive.get("todays_deposits",0) or 0) + amount_ghs, today, month_year, (hive.get("monthly_deposits_this_month",0) or 0) + amount_ghs, (hive.get("total_income_received",0) or 0) + amount_ghs, now, hive["id"]))
    
    query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, source, method, status, description, month_year, created_at, purpose, fee_amount, fee_currency, currency, reference_code, gateway_ref, country) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (hive["id"], "Deposit", amount_ghs, source, method, "Completed", desc, month_year, now, purpose, 0.0, currency, currency, ref_code, gateway_ref, country))
    
    create_hive_notification(hive["id"], user["id"], "income", f"\ud83d\udcb0 Received {currency} {amount:.2f} ({purpose.title()}) - Ref {ref_code}", f"{desc} - {currency} {amount:.2f} via {method}", amount_ghs, method)
    
    return redirect(url_for("tozots_hive_home", success=f"{currency} {amount:.2f} deposited as {purpose.title()} - Ref {ref_code} - {'100% transferable, no 50% rule, fee exempt if <= {currency} 2.00' if purpose=='random' else '50% locked for savings'} - BoG rate {rate:.4f} - Country {country}"))


@app.route("/tozots/hive/passkeys/register/options", methods=["POST"])
def tozots_hive_passkey_register_options():
    if "username" not in session:
        return {"error": "Sign in before registering a passkey."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return {"error": "Signed-in user was not found."}, 401
    hive = get_or_create_hive(user["id"])
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "")
    if len(pin) != 12 or not pin.isdigit() or not check_pin_with_pepper(hive.get("pin_hash", ""), pin):
        record_failed_attempt(hive["id"], user["id"], "passkey_invalid_pin")
        return {"error": "Enter your correct 12-digit Hive PIN."}, 403
    if not check_pin_rate_limit(hive["id"], user["id"])[0]:
        return {"error": "Passkey registration is temporarily locked. Try again later."}, 429
    try:
        rp_id, _origin = _webauthn_settings()
        credentials = query_db(
            "SELECT credential_id FROM tozots_hive_passkeys WHERE user_id=? AND hive_id=?",
            (user["id"], hive["id"]),
        )
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name="TOZOTS Hive",
            user_id=f"tozots-hive-user-{user['id']}".encode("utf-8"),
            user_name=user["username"],
            user_display_name=user["username"],
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(item["credential_id"]))
                for item in credentials
            ],
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            timeout=120000,
        )
        session["hive_passkey_registration"] = {
            "challenge": _websafe_encode(options.challenge),
            "user_id": int(user["id"]),
            "hive_id": int(hive["id"]),
            "expires_at": datetime.now(timezone.utc).timestamp() + 120,
        }
        return {"publicKey": json.loads(options_to_json(options))}
    except (RuntimeError, ValueError) as exc:
        return {"error": str(exc)}, 400
    except Exception:
        logger.exception("Unable to start Hive passkey registration")
        return {"error": "Could not start passkey registration."}, 503


@app.route("/tozots/hive/passkeys/register/complete", methods=["POST"])
def tozots_hive_passkey_register_complete():
    if "username" not in session:
        return {"error": "Sign in before registering a passkey."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    pending = session.pop("hive_passkey_registration", None)
    if not user or not pending or pending.get("user_id") != int(user["id"]):
        return {"error": "Passkey registration expired. Start again."}, 400
    if pending.get("expires_at", 0) < datetime.now(timezone.utc).timestamp():
        return {"error": "Passkey registration expired. Start again."}, 400
    credential = (request.get_json(silent=True) or {}).get("credential")
    if not isinstance(credential, dict):
        return {"error": "Passkey response is missing."}, 400
    try:
        rp_id, origin = _webauthn_settings()
        verification = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=origin,
            expected_rp_id=rp_id,
            require_user_verification=True,
        )
        credential_id = _websafe_encode(verification.credential_id)
        transports = credential.get("response", {}).get("transports", [])
        query_db(
            """INSERT INTO tozots_hive_passkeys
            (hive_id,user_id,credential_id,public_key,sign_count,transports_json,created_at)
            VALUES (?,?,?,?,?,?,?)""",
            (
                pending["hive_id"], pending["user_id"], credential_id,
                _websafe_encode(verification.credential_public_key),
                verification.sign_count, json.dumps(transports), datetime.now(timezone.utc).isoformat(),
            ),
        )
        log_audit(pending["hive_id"], pending["user_id"], "passkey_registered", "success", "WebAuthn credential registered")
        return {"success": True, "message": "Passkey registered. Use it for emergency payout authorization."}
    except Exception:
        logger.exception("Hive passkey registration verification failed")
        return {"error": "Passkey registration could not be verified. Start again and retry."}, 400


@app.route("/tozots/hive/emergency/passkey/options", methods=["POST"])
def tozots_hive_emergency_passkey_options():
    if "username" not in session:
        return {"error": "Sign in before authorizing an emergency transfer."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return {"error": "Signed-in user was not found."}, 401
    hive = get_or_create_hive(user["id"])
    if hive.get("is_locked", 1) == 1:
        return {"error": "Unlock Hive before authorizing an emergency transfer."}, 423
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "")
    if len(pin) != 12 or not pin.isdigit() or not check_pin_with_pepper(hive.get("pin_hash", ""), pin):
        record_failed_attempt(hive["id"], user["id"], "emergency_passkey_invalid_pin")
        return {"error": "Enter your correct 12-digit Hive PIN."}, 403
    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        return {"error": lock_msg}, 429
    try:
        binding, _amount = _emergency_passkey_binding(user, hive, data)
        passkeys = query_db(
            """SELECT credential_id, transports_json FROM tozots_hive_passkeys
            WHERE user_id=? AND hive_id=?""",
            (user["id"], hive["id"]),
        )
        if not passkeys:
            return {"error": "Register a passkey in Hive Settings before authorizing an emergency payout."}, 409
        rp_id, _origin = _webauthn_settings()
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(item["credential_id"]))
                for item in passkeys
            ],
            user_verification=UserVerificationRequirement.REQUIRED,
            timeout=120000,
        )
        session["hive_emergency_passkey_challenge"] = {
            "challenge": _websafe_encode(options.challenge),
            "user_id": int(user["id"]),
            "hive_id": int(hive["id"]),
            "binding": binding,
            "expires_at": datetime.now(timezone.utc).timestamp() + 120,
        }
        return {"publicKey": json.loads(options_to_json(options))}
    except ValueError as exc:
        return {"error": str(exc)}, 400
    except Exception:
        logger.exception("Unable to start emergency passkey verification")
        return {"error": "Could not start passkey verification."}, 503


@app.route("/tozots/hive/emergency/passkey/verify", methods=["POST"])
def tozots_hive_emergency_passkey_verify():
    if "username" not in session:
        return {"error": "Sign in before authorizing an emergency transfer."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    pending = session.pop("hive_emergency_passkey_challenge", None)
    if not user or not pending or pending.get("user_id") != int(user["id"]):
        return {"error": "Passkey challenge expired. Try again."}, 400
    if pending.get("expires_at", 0) < datetime.now(timezone.utc).timestamp():
        return {"error": "Passkey challenge expired. Try again."}, 400
    credential = (request.get_json(silent=True) or {}).get("credential")
    credential_id = credential.get("id") if isinstance(credential, dict) else ""
    row = query_db(
        """SELECT * FROM tozots_hive_passkeys
        WHERE credential_id=? AND user_id=? AND hive_id=?""",
        (credential_id, user["id"], pending["hive_id"]),
        one=True,
    )
    if not row:
        record_failed_attempt(pending["hive_id"], user["id"], "emergency_unknown_passkey")
        return {"error": "This passkey is not registered to your Hive."}, 403
    hive = query_db("SELECT * FROM tozots_hive_accounts WHERE id=? AND user_id=?", (pending["hive_id"], user["id"]), one=True)
    if not hive or hive.get("is_locked", 1) == 1:
        return {"error": "Unlock Hive before authorizing an emergency transfer."}, 423
    try:
        rp_id, origin = _webauthn_settings()
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=origin,
            expected_rp_id=rp_id,
            credential_public_key=base64url_to_bytes(row["public_key"]),
            credential_current_sign_count=int(row.get("sign_count") or 0),
            require_user_verification=True,
        )
        now = datetime.now(timezone.utc).isoformat()
        query_db(
            "UPDATE tozots_hive_passkeys SET sign_count=?, last_used_at=? WHERE id=?",
            (verification.new_sign_count, now, row["id"]),
        )
        session["hive_emergency_passkey_grant"] = {
            "user_id": int(user["id"]),
            "hive_id": int(pending["hive_id"]),
            "binding": pending["binding"],
            "expires_at": datetime.now(timezone.utc).timestamp() + 120,
        }
        log_audit(pending["hive_id"], user["id"], "emergency_passkey_verified", "success", "WebAuthn user verification succeeded")
        return {"success": True}
    except Exception:
        record_failed_attempt(pending["hive_id"], user["id"], "emergency_passkey_verification_failed")
        logger.warning("Hive emergency passkey verification failed", exc_info=True)
        return {"error": "Passkey verification failed. Confirm with your enrolled device and retry."}, 403


@app.route("/tozots/hive/unlock/passkey/options", methods=["POST"])
def tozots_hive_unlock_passkey_options():
    if "username" not in session:
        return {"error": "Sign in before unlocking Hive."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return {"error": "Signed-in user was not found."}, 401
    hive = get_or_create_hive(user["id"])
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "")
    if len(pin) != 12 or not pin.isdigit() or not check_pin_with_pepper(hive.get("pin_hash", ""), pin):
        record_failed_attempt(hive["id"], user["id"], "unlock_passkey_invalid_pin")
        return {"error": "Enter your correct 12-digit Hive PIN."}, 403
    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        return {"error": lock_msg}, 429
    passkeys = query_db(
        "SELECT credential_id FROM tozots_hive_passkeys WHERE user_id=? AND hive_id=?",
        (user["id"], hive["id"]),
    )
    if not passkeys:
        return {"error": "No passkey is registered for this Hive. Use your recovery phrase or sign in on an unlocked device to register one."}, 409
    try:
        rp_id, _origin = _webauthn_settings()
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(item["credential_id"]))
                for item in passkeys
            ],
            user_verification=UserVerificationRequirement.REQUIRED,
            timeout=120000,
        )
        session["hive_unlock_passkey_challenge"] = {
            "challenge": _websafe_encode(options.challenge),
            "user_id": int(user["id"]),
            "hive_id": int(hive["id"]),
            "expires_at": datetime.now(timezone.utc).timestamp() + 120,
        }
        return {"publicKey": json.loads(options_to_json(options))}
    except Exception:
        logger.exception("Unable to start Hive unlock passkey verification")
        return {"error": "Could not start passkey verification."}, 503


@app.route("/tozots/hive/unlock/passkey/verify", methods=["POST"])
def tozots_hive_unlock_passkey_verify():
    if "username" not in session:
        return {"error": "Sign in before unlocking Hive."}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    pending = session.pop("hive_unlock_passkey_challenge", None)
    if not user or not pending or pending.get("user_id") != int(user["id"]):
        return {"error": "Passkey challenge expired. Try again."}, 400
    if pending.get("expires_at", 0) < datetime.now(timezone.utc).timestamp():
        return {"error": "Passkey challenge expired. Try again."}, 400
    data = request.get_json(silent=True) or {}
    credential = data.get("credential")
    if not isinstance(credential, dict) or not credential.get("id"):
        return {"error": "Passkey response is missing."}, 400
    row = query_db(
        "SELECT * FROM tozots_hive_passkeys WHERE credential_id=? AND user_id=? AND hive_id=?",
        (credential["id"], user["id"], pending["hive_id"]),
        one=True,
    )
    if not row:
        record_failed_attempt(pending["hive_id"], user["id"], "unlock_unknown_passkey")
        return {"error": "This passkey is not registered to your Hive."}, 403
    try:
        rp_id, origin = _webauthn_settings()
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=origin,
            expected_rp_id=rp_id,
            credential_public_key=base64url_to_bytes(row["public_key"]),
            credential_current_sign_count=int(row.get("sign_count") or 0),
            require_user_verification=True,
        )
        now = datetime.now(timezone.utc).isoformat()
        query_db("UPDATE tozots_hive_passkeys SET sign_count=?, last_used_at=? WHERE id=?",
                 (verification.new_sign_count, now, row["id"]))
        query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?",
                 (now, pending["hive_id"]))
        clear_failed_attempts(pending["hive_id"])
        log_audit(pending["hive_id"], user["id"], "hive_unlocked", "success", "WebAuthn passkey verified")
        return {"success": True, "message": "Hive unlocked."}
    except Exception:
        record_failed_attempt(pending["hive_id"], user["id"], "unlock_passkey_verification_failed")
        logger.warning("Hive unlock passkey verification failed", exc_info=True)
        return {"error": "Passkey verification failed. Confirm with your enrolled device and retry."}, 403


@app.route("/tozots/hive/verify", methods=["POST"])
def tozots_hive_verify():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    otp_code = str(data.get("otp_code") or "").strip()
    
    # Rate limit check
    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        log_audit(hive["id"], user["id"], "verify_blocked_rate_limit", "blocked", lock_msg)
        return {"success": False, "error": lock_msg, "need_otp": True}
    
    if len(pin) != 12 or not pin.isdigit():
        record_failed_attempt(hive["id"], user["id"], "invalid_format")
        return {"success": False, "error": "PIN must be exactly 12 digits"}
    
    if not check_pin_with_pepper(hive.get("pin_hash",""), pin):
        record_failed_attempt(hive["id"], user["id"], "invalid_pin")
        return {"success": False, "error": "Invalid 12-digit PIN - attempt logged", "attempts_left": max(0,5 - (query_db("SELECT failed_attempts FROM tozots_hive_security WHERE hive_id=?", (hive["id"],), one=True) or {}).get("failed_attempts",0))}
    
    if not otp_code:
        return {"success": False, "error": "Use a registered passkey or provide a valid unlock OTP.", "need_otp": True}
    ok, msg = verify_otp(hive["id"], otp_code, "unlock")
    if not ok:
        record_failed_attempt(hive["id"], user["id"], "invalid_otp")
        return {"success": False, "error": msg, "need_otp": True}
    
    # Success - clear failures and unlock
    clear_failed_attempts(hive["id"])
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?", (now, hive["id"]))
    log_audit(hive["id"], user["id"], "hive_unlocked", "success", f"OTP verified IP {get_client_ip()}")
    return {"success": True, "message": "TOZOTS Hive unlocked - Safe opened - Electronic bank safe forever"}


@app.route("/tozots/hive/lock", methods=["POST"])
def tozots_hive_lock():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE tozots_hive_accounts SET is_locked=1, updated_at=? WHERE id=?", (now, hive["id"]))
    return redirect(url_for("tozots_hive_home", success="Hive locked"))


@app.route("/tozots/hive/otp/generate", methods=["POST"])
def tozots_hive_otp_generate():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    data = request.get_json() or {}
    purpose = data.get("purpose","unlock").strip()
    otp = generate_otp(hive["id"], user["id"], purpose)
    if otp:
        # In production, send via SMS/MTN MoMo API
        # For now, create notification with OTP (simulates SMS)
        create_hive_notification(hive["id"], user["id"], "income", f"🔐 OTP {otp} for {purpose}", f"Your OTP code is {otp} for {purpose} - valid 10 mins - don't share. IP {get_client_ip()}", 0, "otp")
        return {"success": True, "message": f"OTP generated for {purpose} - check notifications (in production SMS)", "otp": otp}  # Remove otp in production
    return {"success": False, "error": "Failed to generate OTP"}


@app.route("/tozots/hive/beneficiary/update", methods=["POST"])
def tozots_hive_beneficiary_update():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    hive = get_or_create_hive(user["id"])
    
    pin = request.form.get("pin", "").strip()
    if len(pin) != 12 or not pin.isdigit() or not check_pin_with_pepper(hive.get("pin_hash", ""), pin):
        record_failed_attempt(hive["id"], user["id"], "beneficiary_invalid_pin")
        return redirect(url_for("tozots_hive_home", error="Enter your correct 12-digit Hive PIN to update Next-of-Kin beneficiary."))
        
    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        return redirect(url_for("tozots_hive_home", error=lock_msg))
        
    beneficiary_name = request.form.get("beneficiary_name", "").strip()
    beneficiary_phone = request.form.get("beneficiary_phone", "").strip()
    beneficiary_relationship = request.form.get("beneficiary_relationship", "").strip()
    beneficiary_id_number = request.form.get("beneficiary_id_number", "").strip()
    beneficiary_email = request.form.get("beneficiary_email", "").strip()
    allocation_percent = request.form.get("allocation_percent", "100").strip()
    
    if not beneficiary_name or not beneficiary_phone:
        return redirect(url_for("tozots_hive_home", error="Beneficiary name and phone number are required."))
        
    beneficiary_dict = {
        "name": beneficiary_name,
        "phone": beneficiary_phone,
        "relationship": beneficiary_relationship or "Next of Kin",
        "id_number": beneficiary_id_number,
        "email": beneficiary_email,
        "allocation": allocation_percent,
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    inheritance_str = json.dumps(beneficiary_dict)
    now = datetime.now(timezone.utc).isoformat()
    
    existing = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    if existing:
        query_db("UPDATE tozots_hive_recovery SET inheritance_contact=?, created_at=? WHERE hive_id=?",
                 (inheritance_str, now, hive["id"]))
    else:
        phrase = generate_recovery_phrase()
        phrase_hash = generate_password_hash(phrase)
        query_db("INSERT INTO tozots_hive_recovery (hive_id, user_id, recovery_phrase, phrase_hash, inheritance_contact, created_at) VALUES (?,?,?,?,?,?)",
                 (hive["id"], user["id"], phrase, phrase_hash, inheritance_str, now))
                 
    log_audit(hive["id"], user["id"], "beneficiary_updated", "success", f"Next of Kin {beneficiary_name} ({beneficiary_relationship})")
    create_hive_notification(hive["id"], user["id"], "security", "🏛️ Next-of-Kin Beneficiary Active", f"Nominated {beneficiary_name} ({beneficiary_relationship}) as your Electronic House Safe inheritance contact.", 0, "settings")
    return redirect(url_for("tozots_hive_home", success=f"🏛️ Next-of-Kin Beneficiary saved: {beneficiary_name} ({beneficiary_relationship} • {beneficiary_phone})"))


@app.route("/tozots/hive/recovery/setup", methods=["POST"])
def tozots_hive_recovery_setup():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    phrase = generate_recovery_phrase()
    phrase_hash = generate_password_hash(phrase)
    inheritance = request.form.get("inheritance_contact","").strip()
    now = datetime.now(timezone.utc).isoformat()
    existing = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    if existing:
        query_db("UPDATE tozots_hive_recovery SET recovery_phrase=?, phrase_hash=?, inheritance_contact=?, created_at=? WHERE hive_id=?",
                 (phrase, phrase_hash, inheritance, now, hive["id"]))
    else:
        query_db("INSERT INTO tozots_hive_recovery (hive_id, user_id, recovery_phrase, phrase_hash, inheritance_contact, created_at) VALUES (?,?,?,?,?,?)",
                 (hive["id"], user["id"], phrase, phrase_hash, inheritance, now))
    log_audit(hive["id"], user["id"], "recovery_setup", "success", f"Inheritance {inheritance}")
    return redirect(url_for("tozots_hive_home", success=f"🔐 Recovery phrase generated: {phrase} - WRITE IT ON PAPER AND KEEP IN HOUSE SAFE - This is your forever bank safe recovery - 12 words - Inheritance: {inheritance}"))


@app.route("/tozots/hive/recovery/verify", methods=["POST"])
def tozots_hive_recovery_verify():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    data = request.get_json() or {}
    phrase = data.get("phrase","").strip()
    rec = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    if not rec:
        return {"success": False, "error": "No recovery phrase set"}
    if check_password_hash(rec.get("phrase_hash",""), phrase):
        # Unlock and clear lockout
        clear_failed_attempts(hive["id"])
        now = datetime.now(timezone.utc).isoformat()
        query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?", (now, hive["id"]))
        log_audit(hive["id"], user["id"], "recovery_used", "success", "Recovery phrase used to unlock")
        return {"success": True, "message": "Recovery verified - Hive unlocked forever"}
    else:
        log_audit(hive["id"], user["id"], "recovery_failed", "failed", "Wrong recovery phrase")
        return {"success": False, "error": "Invalid recovery phrase"}


@app.route("/tozots/hive/export")
def tozots_hive_export():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    if hive.get("is_locked",1) == 1:
        return redirect(url_for("tozots_hive_home", error="Unlock Hive first to export forever backup"))
    transactions = query_db("SELECT * FROM tozots_hive_transactions WHERE hive_id=? ORDER BY id DESC LIMIT 1000", (hive["id"],))
    rec = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    export_data = {
        "hive": {"balance": hive.get("balance",0), "monthly_income": hive.get("monthly_income",0), "accumulated_allowance": hive.get("accumulated_allowance",0), "untouched_months": hive.get("untouched_months",0), "total_income_received": hive.get("total_income_received",0), "total_transfers": hive.get("total_transfers",0)},
        "transactions": transactions,
        "recovery": {"inheritance_contact": rec.get("inheritance_contact","") if rec else "", "created_at": rec.get("created_at","") if rec else ""},
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "note": "TOZOTS Hive Forever Safe - Electronic bank safe / house safe - Keep this encrypted file in multiple places - 50% rule + 1% fee + recovery phrase"
    }
    # In production, encrypt with user PIN
    return export_data


@app.route("/tozots/hive/device/trust", methods=["POST"])
def tozots_hive_device_trust():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"error": "No hive"}, 404
    data = request.get_json() or {}
    fp = data.get("device_fingerprint","") or request.form.get("device_fingerprint","")
    if not fp:
        fp = get_device_fingerprint(request)
    if fp and fp!="unknown":
        now = datetime.now(timezone.utc).isoformat()
        query_db("UPDATE tozots_hive_devices SET is_trusted=1, last_seen=? WHERE hive_id=? AND device_fingerprint=?", (now, hive["id"], fp))
        return {"success": True, "message": "Device trusted - 24h limit removed for this device (optional fingerprint enabled)"}
    return {"success": False, "error": "No fingerprint provided - enable optional fingerprint in settings"}


@app.route("/tozots/hive/collect-daily-fees")
def tozots_hive_collect_fees():
    """REAL — Collect 1% daily fees — DB + REAL Paystack Transfer to admin if LIVE"""
    date_str = request.args.get("date","").strip()
    if not date_str:
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        date_str = yesterday.strftime("%Y-%m-%d")
    
    # Step 1: Run internal DB fee collection (your old logic)
    result = collect_daily_fees_for_date(date_str)
    
    # Step 2: If LIVE + Paystack + admin is Akua Amakyewaa — Make it REAL money transfer
    if PAYSTACK_SECRET:
        try:
            admin_hive = get_admin_hive()  # Akua Amakyewaa — TOZOTS Hive admin
            if admin_hive:
                # Get total fees collected that day from DB
                daily_row = query_db("SELECT SUM(fee_amount) as total_fee FROM tozots_hive_daily_totals WHERE date_str=? AND fee_collected=1", (date_str,), one=True)
                total_fee = float(daily_row.get("total_fee") or 0) if daily_row else 0
                
                if total_fee > 0:
                    import requests
                    headers = {"Authorization": f"Bearer {PAYSTACK_SECRET}", "Content-Type":"application/json"}
                    
                    # Admin MoMo for REAL fee — set in .env ADMIN_MOMO=055... or use admin user phone
                    admin_phone = os.environ.get("ADMIN_MOMO","").strip() or "0558272972"  # Your admin MoMo
                    p = admin_phone.replace(" ","").replace("-","")
                    if p.startswith("233"):
                        p = "0"+p[3:]
                    bank_code = "MTN"
                    if p.startswith("020") or p.startswith("050"):
                        bank_code = "VOD"
                    elif p.startswith("027") or p.startswith("057"):
                        bank_code = "ATL"
                    
                    # Create recipient — GH MoMo needs mobile_money type【3960877919534944257†L6-L13】
                    rec_payload = {
                        "type": "mobile_money",
                        "name": "TOZOTS Hive Admin",
                        "account_number": p,
                        "bank_code": bank_code,
                        "currency": "GHS"
                    }
                    r1 = requests.post("https://api.paystack.co/transferrecipient", json=rec_payload, headers=headers, timeout=15)
                    j1 = r1.json()
                    recipient_code = j1.get("data",{}).get("recipient_code") if j1.get("status") else None
                    
                    if recipient_code:
                        # Transfer REAL GH₵ fee — Paystack charges GHS 1 per MoMo transfer【3960877919534944257†L52-L56】, GHS 8 to bank【3960877919534944257†L68-L71】
                        trans_payload = {
                            "source": "balance",
                            "amount": int(total_fee*100),
                            "recipient": recipient_code,
                            "reason": f"HIVE Daily 1% Fees {date_str} — GH₵{total_fee} — Auto 00:05",
                            "reference": f"HIVE-FEES-{date_str}-{int(datetime.now(timezone.utc).timestamp())}"
                        }
                        r2 = requests.post("https://api.paystack.co/transfer", json=trans_payload, headers=headers, timeout=20)
                        j2 = r2.json()
                        if j2.get("status"):
                            result["real_payout"] = f"✅ REAL Paystack Transfer GH₵{total_fee} to admin {p} via {bank_code} — Ref {j2['data'].get('reference')} — Fee GHS 1 MoMo / GHS 8 bank — Status {j2['data'].get('status')}"
                            result["paystack_transfer"] = j2["data"]
                        else:
                            result["real_payout"] = f"⚠️ Paystack Transfer failed {j2} — Need Paystack balance + Transfers enabled in dashboard — DB fee collected but not REAL yet — Enable Transfers"
                    else:
                        result["real_payout"] = f"Recipient failed {j1} — Enable Transfers in Paystack dashboard"
                else:
                    result["real_payout"] = f"No fees to transfer for {date_str} — total_fee GH₵{total_fee}"
        except Exception as e:
            result["real_payout_error"] = f"Real payout error {e} — DB still collected"
    
    return result


@app.route("/tozots/hive/daily-totals")
def tozots_hive_daily_totals():
    """REAL — Daily totals + REAL Paystack balance verification"""
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily = query_db("SELECT * FROM tozots_hive_daily_totals WHERE hive_id=? ORDER BY date_str DESC LIMIT 7", (hive["id"],))
    admin_hive = get_admin_hive()
    is_admin = admin_hive and admin_hive["id"] == hive["id"]
    
    # REAL Paystack verification if LIVE
    real_balance = None
    paystack_tx = []
    if PAYSTACK_SECRET:
        try:
            import requests
            headers = {"Authorization": f"Bearer {PAYSTACK_SECRET}"}
            # Get real Paystack balance
            rb = requests.get("https://api.paystack.co/balance", headers=headers, timeout=10)
            if rb.status_code == 200:
                real_balance = rb.json().get("data",[])
            # Get recent DVA transactions for this hive account number
            if hive.get("hive_account_number") and len(hive.get("hive_account_number",""))>=10:
                # List dedicated account transactions
                tx = requests.get(f"https://api.paystack.co/dedicated_account/{hive.get('hive_account_number')}/transactions", headers=headers, timeout=10)
                if tx.status_code == 200:
                    paystack_tx = tx.json().get("data",[])[:5]
        except Exception as e:
            real_balance = f"Paystack balance error {e}"
    
    if is_admin:
        all_daily = query_db("SELECT * FROM tozots_hive_daily_totals WHERE fee_collected=0 OR date_str>=? ORDER BY date_str DESC LIMIT 30", (today,))
        return {"is_admin": True, "my_daily": daily, "all_pending": all_daily, "real_paystack_balance": real_balance, "real_paystack_tx": paystack_tx, "mode": HIVE_MODE, "paystack_enabled": bool(PAYSTACK_SECRET)}
    
    return {"is_admin": False, "my_daily": daily, "real_paystack_balance": real_balance, "real_paystack_tx": paystack_tx, "mode": HIVE_MODE, "hive_account": hive.get("hive_account_number"), "is_real_account": bool(hive.get("is_real_account"))}


@app.route("/tozots/hive/transfer", methods=["POST"])
def tozots_hive_transfer():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    if not hive:
        return redirect(url_for("tozots_hive_home", error="No Hive"))
    if hive.get("is_locked",1) == 1:
        return redirect(url_for("tozots_hive_home", error="Unlock Hive with 12-digit PIN + facial + OTP first"))
    
    admin_check = get_admin_hive()
    is_admin = False
    try:
        is_admin = (admin_check and hive["id"] == admin_check["id"]) or (user["username"] == "Akua Amakyewaa")
    except:
        pass

    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        return redirect(url_for("tozots_hive_home", error=lock_msg))

    amount = float(request.form.get("amount",0) or 0)
    # ===== Transfer ALL =====
    transfer_all = request.form.get("transfer_all","0")=="1"
    if transfer_all:
        amount = float(hive.get("balance",0) or 0)
        if amount <=0:
            return redirect(url_for("tozots_hive_home", error="Balance 0"))

    currency = request.form.get("currency","GHS").strip().upper()
    if currency not in ("GHS","USD","EUR","GBP","NGN","ZAR","KES","ETB","TZS","UGX","XAF","XOF","MAD","EGP","CAD","AUD","NZD","CHF","SEK","NOK","DKK","PLN"):
        currency = "GHS"
    purpose = request.form.get("purpose","random").strip().lower()
    if purpose not in ("savings","random","goods","business","commerce","payment","personal","international","foreign","cross_border"):
        purpose = "random"
    destination = request.form.get("destination","").strip()
    method = request.form.get("method","momo").strip()
    pin = request.form.get("pin","").strip()
    otp_code = request.form.get("otp_code","").strip()

    if len(pin) != 12 or not pin.isdigit():
        record_failed_attempt(hive["id"], user["id"], "transfer_invalid_pin_format")
        return redirect(url_for("tozots_hive_home", error="12-digit PIN required"))
    if not check_pin_with_pepper(hive.get("pin_hash",""), pin):
        record_failed_attempt(hive["id"], user["id"], "transfer_invalid_pin")
        return redirect(url_for("tozots_hive_home", error="Invalid 12-digit PIN"))

    # ===== Convert to GHS =====
    amount_ghs, rate, all_rates = convert_to_ghs(amount, currency, is_international=(currency!="GHS"))

    # ===== FEE V3 REAL — Admin NO fee =====
    fee_map = {"GHS":1.0, "USD":1.0, "EUR":1.0, "GBP":1.0, "NGN":100.0, "ZAR":20.0, "KES":130.0, "ETB":55.0, "TZS":2500.0, "UGX":3800.0, "XAF":600.0, "XOF":600.0, "MAD":10.0, "EGP":50.0, "CAD":1.35, "AUD":1.50, "NZD":1.65, "CHF":1.0, "SEK":10.0, "NOK":10.0, "DKK":7.0, "PLN":4.0}
    original_fixed_fee = fee_map.get(currency, 1.0)
    fee_in_currency = 0.0
    is_fee_exempt = False
    is_international = False

    if is_admin:
        fee_in_currency = 0.0
        is_fee_exempt = True
    else:
        # Detect international
        country_currency_map = {"GH":"GHS","NG":"NGN","ZA":"ZAR","KE":"KES","ET":"ETB","TZ":"TZS","UG":"UGX","CM":"XAF","MA":"MAD","EG":"EGP","US":"USD","GB":"GBP","DE":"EUR","FR":"EUR","CA":"CAD","AU":"AUD","NZ":"NZD"}
        hive_country = hive.get("country","GH")
        local_currency = country_currency_map.get(hive_country,"GHS")
        if currency != local_currency and method in ("stripe","stripe_us","stripe_gb","sepa_eu","interac_ca","payid_au","poli_nz","bank_wallet","bank","card"):
            is_international = True
        if purpose in ("international","foreign","cross_border"):
            is_international = True

        if purpose == "savings":
            fee_in_currency = 0.0
            is_fee_exempt = True
        elif purpose == "random":
            if amount <= (original_fixed_fee * 2):
                fee_in_currency = 0.0
                is_fee_exempt = True
            else:
                fee_in_currency = original_fixed_fee
        elif purpose in ("goods","business","commerce","payment"):
            if is_international:
                fee_in_currency = amount * 0.01  # 1% international goods
            else:
                fee_in_currency = 0.0
                is_fee_exempt = True  # Local goods FREE
        elif purpose in ("international","foreign","cross_border"):
            fee_in_currency = amount * 0.01
            is_international = True
        else:
            if amount <= (original_fixed_fee * 2):
                fee_in_currency = 0.0
                is_fee_exempt = True
            else:
                fee_in_currency = original_fixed_fee

    fee_ghs, fee_rate, _ = convert_to_ghs(fee_in_currency, currency, is_international=(currency!="GHS" or is_international))
    if is_fee_exempt or is_admin:
        fee_ghs = 0.0
        fee_in_currency = 0.0

    total_deduct_ghs = amount_ghs + fee_ghs

    # OTP for >$50 or >50% balance
    usd_rate = all_rates.get("USD", 11.7209) if isinstance(all_rates, dict) else 11.7209
    usd_equiv = amount_ghs / usd_rate
    if not is_admin and (amount > 500 or usd_equiv > 50 or amount_ghs > (hive.get("balance",0) or 0) * 0.5):
        if not otp_code:
            otp = generate_otp(hive["id"], user["id"], "transfer")
            create_hive_notification(hive["id"], user["id"], "otp", f"🔐 Transfer OTP {otp}", f"OTP {otp} — {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) + fee {currency} {fee_in_currency:.2f}", 0, "transfer")
            return redirect(url_for("tozots_hive_home", error=f"Transfer {currency} {amount:.2f} + fee {currency} {fee_in_currency:.2f} requires OTP — OTP sent"))
        ok, msg = verify_otp(hive["id"], otp_code, "transfer")
        if not ok:
            record_failed_attempt(hive["id"], user["id"], "transfer_invalid_otp")
            return redirect(url_for("tozots_hive_home", error=msg))

    if amount <= 0:
        return redirect(url_for("tozots_hive_home", error="Invalid amount"))
    if total_deduct_ghs > (hive.get("balance",0) or 0) + 0.001:
        return redirect(url_for("tozots_hive_home", error=f"Insufficient Hive — Need GH₵{total_deduct_ghs:.2f} (GH₵{amount_ghs:.2f}+fee GH₵{fee_ghs:.2f}), have GH₵{hive.get('balance',0):.2f}"))

    # 50% rule — ADMIN BYPASSES
    if not is_admin:
        if purpose == "random":
            pass  # No 50% for random
        else:
            allowed_rule, msg = check_50_percent_rule(hive, amount_ghs)
            if not allowed_rule:
                return redirect(url_for("tozots_hive_home", error=msg))

    # ===== REAL PAYSTACK PAYOUT — GH₵ MoMo/Bank =====
    real_payout_success = False
    payout_status = "pending"
    real_payout_msg = "DEMO DB only"
    if PAYSTACK_SECRET and currency == "GHS" and amount_ghs > 0 and method in ("momo", "bank"):
        try:
            import requests
            headers = {"Authorization": f"Bearer {PAYSTACK_SECRET}", "Content-Type":"application/json"}
            p = destination.replace(" ","").replace("-","").strip()
            if p.startswith("233"):
                p = "0"+p[3:]
            bank_code = "MTN"
            if p.startswith("020") or p.startswith("050"):
                bank_code = "VOD"
            elif p.startswith("027") or p.startswith("057") or p.startswith("026"):
                bank_code = "ATL"
            if method == "bank":
                bank_code = request.form.get("bank_code","") or "MTN"  # For bank, use bank code from form

            recipient_payload = {"type":"mobile_money" if method=="momo" else "nuban","name":user["username"][:30],"account_number":p,"bank_code":bank_code,"currency":"GHS"}
            # For GH bank transfer, type nuban
            if method == "bank":
                recipient_payload["type"] = "nuban"

            r1 = requests.post("https://api.paystack.co/transferrecipient", json=recipient_payload, headers=headers, timeout=15)
            j1 = r1.json()
            recipient_code = j1.get("data",{}).get("recipient_code") if j1.get("status") else None

            if recipient_code:
                transfer_payload = {
                    "source":"balance",
                    "amount": int(amount_ghs*100),
                    "recipient": recipient_code,
                    "reason": f"HIVE Transfer {purpose} GH₵{amount_ghs} fee GH₵{fee_ghs} to {destination}",
                    "reference": f"HIVE-TRANSFER-{user['id']}-{int(datetime.now(timezone.utc).timestamp())}"
                }
                r2 = requests.post("https://api.paystack.co/transfer", json=transfer_payload, headers=headers, timeout=20)
                j2 = r2.json()
                if j2.get("status"):
                    real_payout_success = True
                    payout_status = (j2.get("data") or {}).get("status", "pending")
                    real_payout_msg = f"Paystack {payout_status} transfer GH₵{amount_ghs:.2f} to {p} — Ref {j2['data'].get('reference')}"
                else:
                    real_payout_msg = f"Transfer failed {j2.get('message')} — Need Paystack balance + Transfers enabled"
            else:
                real_payout_msg = f"Recipient failed {j1.get('message')} — Enable Transfers in dashboard"
        except Exception as e:
            real_payout_msg = f"Paystack error {e}"
    elif currency != "GHS" and HIVE_MODE == "live" and FLW_SECRET:
        real_payout_msg = f"International {currency} {amount:.2f} — Use Flutterwave/Stripe — GH₵ part REAL if GH method"
    else:
        real_payout_msg = f"{'DEMO' if HIVE_MODE!='live' else 'DB only — Method '+method} — Set HIVE_MODE=live + PAYSTACK_SECRET for REAL GH₵ transfer"

    if not real_payout_success:
        return redirect(url_for("tozots_hive_home", error=f"Paystack payout was not completed: {real_payout_msg}"))

    # ===== BALANCE UPDATE =====
    now = datetime.now(timezone.utc).isoformat()
    month_year = datetime.now().strftime("%Y-%m")
    new_balance = (hive.get("balance",0) or 0) - total_deduct_ghs
    new_transferable = max(0, (hive.get("transferable_balance",0) or 0) - amount_ghs)
    old_locked = hive.get("locked_balance",0) or 0
    if is_admin:
        new_locked = 0
        new_spendable = new_balance
    else:
        new_locked = old_locked
        new_spendable = new_transferable

    new_transferred = (hive.get("monthly_transferred",0) or 0) + amount_ghs
    total_transfers = (hive.get("total_transfers",0) or 0) + amount_ghs
    total_fees = (hive.get("total_fees_paid_fixed",0) or 0) + fee_ghs

    query_db("UPDATE tozots_hive_accounts SET balance=?, transferable_balance=?, locked_balance=?, spendable_balance=?, monthly_transferred=?, total_transfers=?, total_fees_paid_fixed=?, updated_at=? WHERE id=?",
             (new_balance, new_transferable, new_locked, new_spendable, new_transferred, total_transfers, total_fees, now, hive["id"]))

    ref_code = generate_hive_reference()
    country = hive.get("country","GH") if hive else "GH"
    gateway_ref = f"GW-OUT-{currency}-{int(datetime.now().timestamp())}-{destination[:8]}"
    fee_msg = f"Fee {currency} {fee_in_currency:.2f} (~GH₵{fee_ghs:.2f}) to admin Hive Akua Amakyewaa intact" if not is_fee_exempt and fee_ghs>0 else f"Fee EXEMPT FREE — Random <= {currency} {fee_map.get(currency,1.0)*2:.2f} OR Admin OR Goods local"

    # Credit fee to admin hive Akua Amakyewaa — INTACT — manual withdraw
    try:
        if admin_check and not is_admin and fee_ghs > 0:
            admin_new_bal = (admin_check.get("balance",0) or 0) + fee_ghs
            admin_new_trans = (admin_check.get("transferable_balance",0) or 0) + fee_ghs
            query_db("UPDATE tozots_hive_accounts SET balance=?, transferable_balance=?, spendable_balance=?, total_income_received=?, updated_at=? WHERE id=?",
                     (admin_new_bal, admin_new_trans, admin_new_bal, (admin_check.get("total_income_received",0) or 0) + fee_ghs, now, admin_check["id"]))
            admin_ref = generate_hive_reference()
            query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, source, method, status, description, month_year, created_at, purpose, fee_amount, fee_currency, currency, reference_code, gateway_ref, country) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (admin_check["id"], "Deposit", fee_ghs, f"Fee from {user['username']}", method, "Completed",
                      f"Fee {currency} {fee_in_currency:.2f} (~GH₵{fee_ghs:.2f}) from {user['username']} transfer {currency} {amount:.2f} to {destination} — Admin intact manual withdraw — Ref {admin_ref}", month_year, now, "random", fee_ghs, currency, currency, admin_ref, f"ADMIN-{ref_code}", country))
    except Exception as e:
        print(f"Admin fee credit failed: {e}")

    query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, destination, method, status, description, month_year, created_at, purpose, fee_amount, fee_currency, currency, reference_code, gateway_ref, country) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (hive["id"], "Transfer", amount_ghs, destination, method, "Completed" if payout_status == "success" else f"Paystack {payout_status.title()}",
              f"Sent {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} to {destination} — {real_payout_msg} — {fee_msg} — {purpose.title()} — Hive GH₵{new_balance:.2f} — Ref {ref_code} — {gateway_ref} — {'ADMIN NO LOCK' if is_admin else '50% rule'} — {'ALL' if transfer_all else ''}", month_year, now, purpose, fee_ghs, currency, currency, ref_code, gateway_ref, country))

    create_hive_notification(hive["id"], user["id"], "expense", f"{'✅ REAL' if real_payout_success else '⚠️'} {currency} {amount:.2f} to {destination} — {fee_msg}",
                             f"{real_payout_msg} — Sent {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} to {destination}. {fee_msg}. Purpose {purpose}. Hive GH₵{new_balance:.2f} — Ref {ref_code}", amount_ghs, method)

    if is_admin:
        success_msg = f"✅ ADMIN UNRESTRICTED REAL — {currency} {amount:.2f} to {destination} via {method} — {real_payout_msg} — {fee_msg} — NO 50% lock — NO fee — Net GH₵{new_balance:.2f} — Fee intact in Hive Akua Amakyewaa manual to MoMo/Bank — {'ALL balance' if transfer_all else ''}"
    else:
        success_msg = f"{'✅ REAL' if real_payout_success else '⚠️ DEMO DB'} {currency} {amount:.2f} to {destination} via {method} — {real_payout_msg} — {fee_msg} — Net GH₵{new_balance:.2f} left — {purpose.title()} — {'Transfer ALL' if transfer_all else ''}"

    return redirect(url_for("tozots_hive_home", success=success_msg))


@app.route("/tozots/hive/emergency", methods=["POST"])
def tozots_hive_emergency():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    if not hive:
        return redirect(url_for("tozots_hive_home", error="No Hive"))
    if hive.get("is_locked",1) == 1:
        return redirect(url_for("tozots_hive_home", error="Unlock Hive with your PIN and registered passkey first."))

    now = datetime.now(timezone.utc)
    admin_hive = get_admin_hive()
    is_admin = False
    try:
        is_admin = (admin_hive and hive["id"] == admin_hive["id"]) or (user["username"] == "Akua Amakyewaa")
    except:
        pass

    # ===== Cooldown — Admin bypasses cooldown =====
    next_allowed_str = hive.get("emergency_next_allowed","")
    emergency_count = hive.get("emergency_count",0) or 0
    if not is_admin and next_allowed_str:
        try:
            next_allowed = datetime.fromisoformat(next_allowed_str.replace('Z','+00:00'))
            if now < next_allowed:
                remaining_days = (next_allowed - now).days
                return redirect(url_for("tozots_hive_home", error=f"Emergency locked - You used Emergency {emergency_count} time(s). Next allowed after {next_allowed.strftime('%d %b %Y')} - {remaining_days} days left. Cooldown: 6 months, then 12, then 18... Normal 50% transfers still allowed."))
        except:
            pass

    amount = float(request.form.get("amount",0) or 0)
    # ===== PASTE TOP — Transfer ALL checkbox =====
    transfer_all = request.form.get("transfer_all","0")=="1"
    if transfer_all:
        amount = float(hive.get("balance",0) or 0)
        if amount <=0:
            return redirect(url_for("tozots_hive_home", error="Balance 0 — Nothing to transfer ALL"))

    emergency_type = request.form.get("emergency_type","").strip()
    if emergency_type not in ["Medical","School","Funeral","Rent","Business","Other"]:
        return redirect(url_for("tozots_hive_home", error="Select valid emergency type"))
    description = request.form.get("description","").strip()
    destination = request.form.get("destination","").strip()
    method = request.form.get("method","momo").strip()
    payout_phone = request.form.get("payout_phone","").strip() or destination  # For REAL Paystack transfer

    if method == "momo" and destination:
        import re as _re
        if not _re.match(r"^0[235][0-9]{8}$", destination):
            return redirect(url_for("tozots_hive_home", error="Enter valid 10-digit MoMo number starting 02/03/05"))

    pin = request.form.get("pin","").strip()
    otp_code = request.form.get("otp_code","").strip()
    if amount <= 0:
        return redirect(url_for("tozots_hive_home", error="Emergency amount must be > 0"))

    # ===== REAL FEE CALC — FREE <= GH₵50 Africa / $40 US / £30 UK / €37 EU =====
    country = hive.get("country","GH") or "GH"
    thr_map = {"GH":50,"NG":50,"ZA":50,"KE":50,"ET":50,"TZ":50,"UG":50,"CM":50,"MA":50,"EG":50,"US":40,"GB":30,"DE":37,"FR":37,"CA":35,"AU":35,"NZ":35}
    thr = thr_map.get(country, 50)
    fee = 0.0
    if is_admin:
        fee = 0.0  # Admin FREE, no restrictions
        thr = 999999999
    else:
        if amount > thr:
            fee = amount * 0.005  # 0.5%

    total_deduction = amount + fee
    if total_deduction > (hive.get("balance",0) or 0):
        return redirect(url_for("tozots_hive_home", error=f"Insufficient Hive balance - You have GH₵{hive.get('balance',0):.2f}, tried GH₵{amount:.2f} + fee GH₵{fee:.2f} = GH₵{total_deduction:.2f}"))

    if not emergency_type:
        return redirect(url_for("tozots_hive_home", error="Select emergency type"))
    if not destination:
        return redirect(url_for("tozots_hive_home", error="Enter where to send emergency money"))
    if len(pin) != 12 or not pin.isdigit():
        record_failed_attempt(hive["id"], user["id"], "emergency_invalid_pin_format")
        return redirect(url_for("tozots_hive_home", error="Emergency requires 12-digit PIN"))
    if not check_pin_with_pepper(hive.get("pin_hash",""), pin):
        record_failed_attempt(hive["id"], user["id"], "emergency_invalid_pin")
        return redirect(url_for("tozots_hive_home", error="Invalid 12-digit PIN - Emergency blocked"))
    allowed, lock_msg = check_pin_rate_limit(hive["id"], user["id"])
    if not allowed:
        return redirect(url_for("tozots_hive_home", error=lock_msg))

    if not otp_code:
        otp = generate_otp(hive["id"], user["id"], "emergency")
        create_hive_notification(hive["id"], user["id"], "otp", f"🔐 Emergency OTP {otp}", f"Your Emergency OTP is {otp} — valid 10 mins — GH₵{amount:.2f} + fee GH₵{fee:.2f} for {emergency_type}", 0, "emergency")
        return redirect(url_for("tozots_hive_home", error=f"Emergency GH₵{amount:.2f} + fee GH₵{fee:.2f} for {emergency_type} — OTP sent to your notifications — Enter OTP to confirm — This bypasses 50% lock"))

    ok, msg = verify_otp(hive["id"], otp_code, "emergency")
    if not ok:
        record_failed_attempt(hive["id"], user["id"], "emergency_invalid_otp")
        return redirect(url_for("tozots_hive_home", error=f"Emergency OTP failed: {msg}"))

    try:
        expected_binding, _bound_amount = _emergency_passkey_binding(user, hive, request.form)
    except ValueError as exc:
        return redirect(url_for("tozots_hive_home", error=str(exc)))
    passkey_grant = session.pop("hive_emergency_passkey_grant", None)
    if (
        not passkey_grant
        or passkey_grant.get("user_id") != int(user["id"])
        or passkey_grant.get("hive_id") != int(hive["id"])
        or passkey_grant.get("binding") != expected_binding
        or passkey_grant.get("expires_at", 0) < datetime.now(timezone.utc).timestamp()
    ):
        return redirect(url_for(
            "tozots_hive_home",
            error="Authorize this exact emergency transfer with your registered passkey.",
        ))

    if fee > 0 and not admin_hive:
        return redirect(url_for(
            "tozots_hive_home",
            error="Emergency payout cannot proceed because the admin Hive fee destination is unavailable.",
        ))

    # ===== REAL PAYSTACK TRANSFER — GH₵ to customer MoMo =====
    real_payout_success = False
    payout_status = "pending"
    real_payout_msg = "DEMO DB only — Set HIVE_MODE=live + Enable Transfers in dashboard"
    if PAYSTACK_SECRET and amount > 0:
        try:
            import requests
            headers = {"Authorization": f"Bearer {PAYSTACK_SECRET}", "Content-Type":"application/json"}
            p = payout_phone.replace(" ","").replace("-","").strip()
            if p.startswith("233"):
                p = "0"+p[3:]
            if not p:
                p = destination
            bank_code = "MTN"
            if p.startswith("020") or p.startswith("050"):
                bank_code = "VOD"
            elif p.startswith("027") or p.startswith("057") or p.startswith("026"):
                bank_code = "ATL"

            recipient_payload = {"type":"mobile_money","name":user["username"][:30],"account_number":p,"bank_code":bank_code,"currency":"GHS"}
            r1 = requests.post("https://api.paystack.co/transferrecipient", json=recipient_payload, headers=headers, timeout=15)
            j1 = r1.json()
            recipient_code = j1.get("data",{}).get("recipient_code") if j1.get("status") else None

            if recipient_code:
                transfer_payload = {
                    "source":"balance",
                    "amount": int(amount*100),
                    "recipient": recipient_code,
                    "reason": f"HIVE Emergency {emergency_type} {'ALL' if transfer_all else ''} GH₵{amount} Fee GH₵{fee}",
                    "reference": f"HIVE-EMERGENCY-{user['id']}-{int(now.timestamp())}"
                }
                r2 = requests.post("https://api.paystack.co/transfer", json=transfer_payload, headers=headers, timeout=20)
                j2 = r2.json()
                if j2.get("status"):
                    real_payout_success = True
                    payout_status = (j2.get("data") or {}).get("status", "pending")
                    real_payout_msg = f"Paystack {payout_status} transfer GH₵{amount:.2f} to {p} — Ref {j2['data'].get('reference')} — Emergency fee GH₵{fee:.2f} {'waived' if fee==0 else '0.5% credited to admin Hive'}"
                else:
                    real_payout_msg = f"Transfer failed {j2} — Need Paystack balance + Transfers enabled — DEMO DB only"
            else:
                real_payout_msg = f"Recipient create failed {j1} — Enable Transfers — DEMO DB only"
        except Exception as e:
            real_payout_msg = f"Transfer error {e} — DEMO DB only"
    else:
        if HIVE_MODE != "live":
            real_payout_msg = f"DEMO — HIVE_MODE={HIVE_MODE} — No real MoMo — Set live for REAL"

    if not real_payout_success:
        return redirect(url_for("tozots_hive_home", error=f"Paystack payout was not completed: {real_payout_msg}"))

    # ===== FEE TO ADMIN HIVE Akua Amakyewaa — INTACT IN HIVE — MANUAL WITHDRAW =====
    if not is_admin and admin_hive and fee > 0:
        query_db(
            """UPDATE tozots_hive_accounts SET balance=balance+?,
            transferable_balance=COALESCE(transferable_balance,0)+?,
            spendable_balance=COALESCE(spendable_balance,0)+?,
            total_income_received=COALESCE(total_income_received,0)+?,
            total_fees_paid_fixed=COALESCE(total_fees_paid_fixed,0)+?, updated_at=? WHERE id=?""",
            (fee, fee, fee, fee, fee, now.isoformat(), admin_hive["id"]),
        )

    # ===== BALANCE UPDATE — amount + fee deducted =====
    now_iso = now.isoformat()
    month_year = now.strftime("%Y-%m")
    old_balance = hive.get("balance",0) or 0
    old_locked = hive.get("locked_balance",0) or 0
    new_balance = old_balance - total_deduction
    old_spendable = old_balance - old_locked
    if total_deduction <= old_spendable:
        new_locked = old_locked
        new_spendable = old_spendable - total_deduction
    else:
        remaining_from_locked = total_deduction - old_spendable
        new_locked = max(0, old_locked - remaining_from_locked)
        new_spendable = 0

    new_count = emergency_count + 1 if not is_admin else emergency_count
    cooldown_months = new_count * 6
    next_allowed_date = now + timedelta(days=cooldown_months*30)
    next_allowed_iso = next_allowed_date.isoformat() if not is_admin else ""
    total_emergency_amount = (hive.get("emergency_total_amount",0) or 0) + amount

    query_db("""UPDATE tozots_hive_accounts SET balance=?, locked_balance=?, spendable_balance=?,
             total_fees_paid_fixed=COALESCE(total_fees_paid_fixed,0)+?, emergency_count=?,
             emergency_last_used=?, emergency_next_allowed=?, emergency_total_amount=?,
             total_transfers=?, updated_at=? WHERE id=?""",
             (new_balance, new_locked, new_spendable, fee, new_count, now_iso, next_allowed_iso,
              total_emergency_amount, (hive.get("total_transfers",0) or 0) + amount, now_iso, hive["id"]))

    query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, destination, method, status, description, month_year, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
             (hive["id"], "Emergency", amount, destination, method, "Completed" if payout_status == "success" else f"Paystack {payout_status.title()}",
              f"EMERGENCY {emergency_type}: {description} - {real_payout_msg} - Fee GH₵{fee:.2f} to admin Hive Akua Amakyewaa {'FREE <= GH₵'+str(thr) if fee==0 else '0.5%'} - {'Transfer ALL' if transfer_all else ''} - Count {new_count} - Next allowed after {cooldown_months} months", month_year, now_iso))

    if fee > 0 and not is_admin:
        query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, destination, method, status, description, month_year, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (admin_hive["id"], "Emergency Fee", fee, f"Fee from {user['username']} emergency GH₵{amount:.2f}", "Hive Internal", "Completed",
                  f"Emergency fee GH₵{fee:.2f} from {user['username']} GH₵{amount:.2f} {emergency_type} — REAL Paystack {real_payout_msg} — Intact in admin Hive Akua Amakyewaa — Manual withdraw to MoMo/Bank", month_year, now_iso))

    query_db("INSERT INTO tozots_hive_emergencies (hive_id, user_id, amount, emergency_type, description, ip_address, status, created_at, next_allowed_at) VALUES (?,?,?,?,?,?,?,?,?)",
             (hive["id"], user["id"], amount, emergency_type, f"{description} | Destination {destination} via {method} | {real_payout_msg} | Fee GH₵{fee:.2f} to admin", get_client_ip(), "Completed" if payout_status == "success" else f"Paystack {payout_status.title()}", now_iso, next_allowed_iso))

    create_hive_notification(hive["id"], user["id"], "emergency", f"{'✅ REAL' if real_payout_success else '⚠️ DEMO'} Emergency GH₵{amount:.2f} for {emergency_type} - Sent",
                             f"{real_payout_msg} - Fee GH₵{fee:.2f} {'FREE' if fee==0 else 'to admin Hive Akua Amakyewaa'} - Balance now GH₵{new_balance:.2f}. Next Emergency after {cooldown_months} months {next_allowed_date.strftime('%d %b %Y') if not is_admin else 'Admin NO cooldown'}", amount, method)

    log_audit(hive["id"], user["id"], f"emergency_{emergency_type}", "success", f"Emergency GH₵{amount:.2f} fee GH₵{fee:.2f} to {destination} — {real_payout_msg} — count {new_count}")
    clear_failed_attempts(hive["id"])

    if is_admin:
        success_msg = f"✅ ADMIN REAL Emergency GH₵{amount:.2f} for {emergency_type} to {destination} via {method} — {real_payout_msg} — NO fee, NO 50% lock, NO cooldown — Balance now GH₵{new_balance:.2f} — Fee intact in your Hive Akua Amakyewaa manual withdraw"
    else:
        success_msg = f"{'✅ REAL' if real_payout_success else '⚠️ DEMO'} Emergency GH₵{amount:.2f} for {emergency_type} to {destination} via {method} — {real_payout_msg} — Fee GH₵{fee:.2f} {'FREE <= GH₵'+str(thr) if fee==0 else '0.5% to admin Hive Akua Amakyewaa intact, manual withdraw'} — Balance now GH₵{new_balance:.2f}. Next Emergency after {cooldown_months} months {next_allowed_date.strftime('%d %b %Y')}"

    return redirect(url_for("tozots_hive_home", success=success_msg))


@app.route("/tozots/hive/subscribe", methods=["POST"])
def tozots_hive_subscribe():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    hive_owner_row = get_admin_hive()
    hive_owner = hive_owner_row if hive_owner_row else get_or_create_hive(user["id"])
    
    subscriber_type = request.form.get("subscriber_type", "vendor").strip().lower()
    payment_mode = request.form.get("payment_mode", "manual").strip().lower()
    auto_renew = payment_mode == "card_recurring" and subscriber_type in {"vendor", "delivery"}
    plan_type = request.form.get("plan_type", "premium").strip().lower()
    billing_cycle = request.form.get("billing_cycle", "monthly").strip().lower()
    momo_number = request.form.get("momo_number", "").strip() or request.form.get("sender_phone", "").strip()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    if subscriber_type in {"vendor", "delivery"}:
        expected_role = "Delivery Service" if subscriber_type == "delivery" else None
        if (expected_role and user.get("role") != expected_role) or (
            subscriber_type == "vendor" and user.get("role") not in {"Vendor", "Fast Food"}
        ):
            return redirect(url_for("home", error="This subscription does not match your account type."))
        price = SUBSCRIPTION_PRICES[subscriber_type].get((plan_type, billing_cycle))
        if price is None:
            return redirect(url_for("delivery_subscription" if subscriber_type == "delivery" else "subscription", error="Choose a valid plan and billing cycle."))
        duration_days = 365 if billing_cycle == "yearly" else 30
    elif subscriber_type == "driver":
        billing_cycle = "monthly"
        duration_days = 30
        driver_row = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
        vehicle_type = driver_row.get("vehicle_type", "Taxi") if driver_row else "Taxi"
        price = 30.0 if vehicle_type == "Moto" else 20.0 if vehicle_type == "Tricycle" else 50.0
        plan_type = plan_type if plan_type in {"basic", "premium", "super"} else "premium"
    else:
        return redirect(url_for("home", error="Unsupported subscription account type."))

    # Wallet is the fast, fee-free path and the only one that credits the
    # Tozots Wallet directly. Paystack checkout still exists for members who
    # prefer a card, but the money it collects is booked to the same platform
    # subscription account, never to a Hive balance.
    payment_method = (
        request.form.get("payment_method") or request.form.get("payment_mode") or ""
    ).strip().lower()
    if payment_method == "wallet" and subscriber_type in {"vendor", "delivery"}:
        target = "delivery_subscription" if subscriber_type == "delivery" else "subscription"
        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            return redirect(url_for(target, error=pin_error))
        try:
            from subscriptions import pay_subscription_from_wallet
        except Exception:
            return redirect(url_for(target, error="Wallet billing is not available right now."))
        outcome = pay_subscription_from_wallet(user, plan_type, billing_cycle)
        if outcome.get("ok"):
            # First payment done: ask once whether they want auto-renew.
            return redirect(url_for(
                target,
                success=outcome.get("message"),
                ask_autorenew="1",
            ))
        if outcome.get("reason") == "insufficient":
            return redirect(url_for(
                target,
                error=outcome.get("message"),
                topup=str(outcome.get("shortfall") or ""),
            ))
        return redirect(url_for(target, error=outcome.get("message") or "Wallet payment failed."))

    try:
        ref, checkout_url = start_hive_paystack_payment(
            user,
            get_or_create_hive(user["id"]),
            price,
            "subscription",
            metadata={
                "subscriber_type": subscriber_type,
                "plan_type": plan_type,
                "billing_cycle": billing_cycle,
                "duration_days": duration_days,
                "auto_renew": auto_renew,
                "payment_mode": "card_recurring" if auto_renew else "manual",
            },
        )
    except (RuntimeError, ValueError) as exc:
        logger.warning("Hive subscription Paystack initialization failed: %s", exc)
        return redirect(url_for("delivery_subscription" if subscriber_type == "delivery" else "subscription", error=str(exc)))
    expiry = now + timedelta(days=duration_days)
    query_db(
        """INSERT INTO tozots_hive_subscriptions
        (subscriber_id, subscriber_type, plan_type, amount, billing_cycle, payment_method,
         momo_number, auto_deduct, status, next_billing, hive_owner_id, created_at, updated_at,
         paystack_plan_code, payment_reference)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            user["id"], subscriber_type, plan_type, price, billing_cycle,
            "card_recurring_pending" if auto_renew else "manual_paystack",
            momo_number, 0, f"Pending Paystack {ref}", expiry.isoformat(),
            0, now_iso, now_iso,
            (json.loads((query_db("SELECT metadata_json FROM tozots_hive_payments WHERE reference=?", (ref,), one=True) or {}).get("metadata_json") or "{}").get("paystack_plan_code", "")),
            ref,
        ),
    )
    return redirect(checkout_url)


@app.route("/tozots/hive/api/facial-verify", methods=["POST"])
def tozots_hive_facial_verify():
    # Facial recognition verification - uses browser FaceAPI
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    data = request.get_json() or {}
    # In real, compare facial template with stored template
    # For demo, accept if face detected
    face_detected = data.get("face_detected", False)
    if face_detected:
        return {"success": True, "verified": True}
    return {"success": False, "verified": False, "error": "Face not recognized"}


@app.route("/tozots/hive/emergency/history")
def tozots_hive_emergency_history():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"emergencies": []}
    emergencies = query_db("SELECT * FROM tozots_hive_emergencies WHERE hive_id=? ORDER BY id DESC", (hive["id"],))
    return {"hive": {"balance": hive.get("balance",0), "emergency_count": hive.get("emergency_count",0), "emergency_next_allowed": hive.get("emergency_next_allowed",""), "emergency_last_used": hive.get("emergency_last_used",""), "emergency_total_amount": hive.get("emergency_total_amount",0)}, "emergencies": emergencies}


@app.route("/tozots/hive/manifest.webmanifest")
def tozots_hive_manifest():
    return Response(json.dumps({
        "name": "TOZOTS Hive - Personal Electronic Safe",
        "short_name": "TOZOTS Hive",
        "description": "Your personal electronic safe bank on phone - 12-digit PIN + Facial recognition - 50% rule - Worldwide any bank",
        "start_url": "/tozots/hive",
        "display": "standalone",
        "background_color": "#000000",
        "theme_color": "#FFD814",
        "icons": [
            {"src": "/static/uploads/bizhub-app-icon.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/uploads/bizhub-app-icon.png", "sizes": "512x512", "type": "image/png"}
        ]
    }), mimetype="application/manifest+json")


@app.route("/tozots/hive/service-worker.js")
def tozots_hive_service_worker():
    sw_js = """
    const CACHE_NAME = 'tozots-hive-v1';
    const urlsToCache = ['/tozots/hive', '/static/uploads/bizhub-app-icon.png'];
    self.addEventListener('install', event => {
        event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(urlsToCache)));
    });
    self.addEventListener('fetch', event => {
        event.respondWith(caches.match(event.request).then(resp => resp || fetch(event.request)));
    });
    self.addEventListener('push', event => {
        let data = {title: 'TOZOTS Hive 🐝', body: 'Money dropped in your safe!', requireInteraction: false};
        try {
            if (event.data) {
                data = event.data.json();
            }
        } catch(e) {
            data = {title: 'TOZOTS Hive 🐝', body: event.data ? event.data.text() : 'Money dropped in your safe!'};
        }
        const isEmergency = (data.data && data.data.type === 'emergency') || data.title.includes('Emergency') || data.title.includes('🚨');
        const options = {
            body: data.body,
            icon: data.icon || '/static/uploads/bizhub-app-icon.png',
            badge: data.badge || '/static/uploads/bizhub-app-icon.png',
            vibrate: isEmergency ? [500, 200, 500, 200, 500, 200, 1000] : (data.vibrate || [200, 100, 200]),
            data: data.data || {url: '/tozots/hive'},
            requireInteraction: isEmergency ? true : (data.requireInteraction || false),
            tag: isEmergency ? 'emergency-hive' : 'hive-notification',
            renotify: true,
            silent: false,
            actions: isEmergency ? [{action: 'open', title: 'Open Hive Now'}, {action: 'dismiss', title: 'Dismiss'}] : [{action: 'open', title: 'Open Hive'}]
        };
        // Emergency uses persistent notification that stays until tapped
        event.waitUntil(self.registration.showNotification(data.title, options));
        // Also try to wake up clients for in-app update
        event.waitUntil(clients.matchAll({type: 'window'}).then(clients => {
            clients.forEach(client => client.postMessage({type: 'HIVE_NOTIFICATION', title: data.title, body: data.body, isEmergency: isEmergency}));
        }));
    });
    self.addEventListener('pushsubscriptionchange', event => {
        event.waitUntil(fetch('/tozots/hive/push-subscribe', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({endpoint: event.oldSubscription ? event.oldSubscription.endpoint : '', keys: {}})}));
    });
    self.addEventListener('notificationclick', event => {
        event.notification.close();
        event.waitUntil(clients.openWindow(event.notification.data.url || '/tozots/hive'));
    });
    """
    return Response(sw_js, mimetype="application/javascript")


@app.route("/tozots/hive/install")
def tozots_hive_install():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    payment_link = get_or_create_payment_link(user["id"], hive["id"], user["username"]) if hive else None
    admin_hive_check = get_admin_hive()
    is_admin_hive = bool(admin_hive_check and hive and admin_hive_check['id'] == hive['id'])
    recovery = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True) if hive else None
    recovery_exists = bool(recovery)
    force_recovery_setup = not recovery_exists
    user_email = user.get("email","") if user else ""
    return render_template("tozots_hive_install.html", user=user, hive=hive, payment_link=payment_link)


@app.route("/tozots/hive/pay/<username_or_code>")
def tozots_hive_pay_link(username_or_code):
    # Public payment link - anyone can transfer money to your Hive without login
    # Works like: /tozots/hive/pay/richard or /tozots/hive/pay/abc123xyz
    # Supports pre-filled amount: /tozots/hive/pay/richard?amount=100&reason=Payment for goods - pays directly to Hive
    user = query_db("SELECT * FROM users WHERE username=?", (username_or_code,), one=True)
    payment_link = None
    if not user:
        payment_link = query_db("SELECT * FROM tozots_hive_payment_links WHERE link_code=? AND is_active=1", (username_or_code,), one=True)
        if payment_link:
            user = query_db("SELECT * FROM users WHERE id=?", (payment_link["user_id"],), one=True)
    
    if not user:
        return "Payment link not found - Check username or link code", 404
    
    hive = get_or_create_hive(user["id"])
    if not hive:
        return "Hive not found", 404
    
    if not payment_link:
        payment_link = get_or_create_payment_link(user["id"], hive["id"], user["username"])
    
    # Pre-filled amount for Hive - pays directly to Hive safe
    prefill_amount = request.args.get("amount", "").strip()
    prefill_reason = request.args.get("reason", "").strip() or request.args.get("note", "").strip()
    # Validate amount
    try:
        prefill_amount_val = float(prefill_amount) if prefill_amount else 0
        if prefill_amount_val < 0:
            prefill_amount_val = 0
    except:
        prefill_amount_val = 0
        prefill_amount = ""
    
    return render_template("tozots_hive_pay.html", user=user, hive=hive, payment_link=payment_link, target_username=user["username"], prefill_amount=prefill_amount, prefill_amount_val=prefill_amount_val, prefill_reason=prefill_reason)


@app.route("/tozots/hive/pay/<username_or_code>/send", methods=["POST"])
def tozots_hive_pay_send(username_or_code):
    # Anyone can send money to Hive via payment link - no login required
    # This is your account details link you can send to people
    user = query_db("SELECT * FROM users WHERE username=?", (username_or_code,), one=True)
    payment_link = None
    if not user:
        payment_link = query_db("SELECT * FROM tozots_hive_payment_links WHERE link_code=? AND is_active=1", (username_or_code,), one=True)
        if payment_link:
            user = query_db("SELECT * FROM users WHERE id=?", (payment_link["user_id"],), one=True)
    
    if not user:
        return {"error": "User not found"}, 404
    
    hive = get_or_create_hive(user["id"])
    if not payment_link:
        payment_link = get_or_create_payment_link(user["id"], hive["id"], user["username"])
    amount = float(request.form.get("amount",0) or request.args.get("amount",0) or 0)
    currency = (request.form.get("currency","GHS") or "GHS").strip().upper()
    sender_name = request.form.get("sender_name","Anonymous").strip()
    method = request.form.get("method","momo").strip()
    sender_contact = request.form.get("sender_contact","").strip()
    prefill_reason = request.form.get("reason","") or request.form.get("prefill_reason_display","") or request.args.get("reason","") or request.args.get("note","")
    if prefill_reason:
        prefill_reason = prefill_reason.strip()[:200]
    
    if amount <= 0:
        return redirect(url_for("tozots_hive_pay_link", username_or_code=username_or_code, error="Invalid amount"))
    if currency != "GHS":
        return redirect(url_for(
            "tozots_hive_pay_link", username_or_code=username_or_code,
            error="Paystack Hive payments currently accept GHS only.",
        ))
    purpose = request.form.get("purpose", "random").strip().lower() or "random"
    if purpose not in ("savings", "random", "goods", "business", "commerce", "payment", "personal"):
        purpose = "random"
    try:
        _reference, checkout_url = start_hive_paystack_payment(
            user, hive, amount, "payment_link", currency=currency, purpose=purpose,
            sender_name=sender_name, sender_contact=sender_contact,
            reason=prefill_reason,
            payment_link_id=payment_link["id"] if payment_link else 0,
        )
    except (RuntimeError, ValueError) as exc:
        logger.warning("Hive Paystack payment-link initialization failed: %s", exc)
        return redirect(url_for(
            "tozots_hive_pay_link", username_or_code=username_or_code, error=str(exc),
        ))
    return redirect(checkout_url)
    
    # Professional: Live BoG rates - auto-updates on EVERY international Hive transaction as hours go by
    is_intl = currency.upper() in ("USD", "EUR", "GBP", "NGN")
    amount_ghs, rate, all_rates = convert_to_ghs(amount, currency, is_international=is_intl)
    # USD equivalent for KYC $50 check - using live rates
    usd_rate = all_rates.get("USD", 16.0)
    usd_equivalent = amount_ghs / usd_rate
    if currency == "USD": usd_equivalent = amount
    elif currency == "EUR": 
        # EUR to USD via GHS
        eur_ghs = all_rates.get("EUR", 17.3)
        usd_equivalent = (amount * eur_ghs) / usd_rate
    elif currency == "GBP":
        gbp_ghs = all_rates.get("GBP", 20.3)
        usd_equivalent = (amount * gbp_ghs) / usd_rate
    elif currency == "NGN":
        usd_equivalent = amount * 0.00067  # NGN to USD
    
    # KYC >$50: Gentle auto-flow - no manual review, professional OTP
    is_kyc_triggered = usd_equivalent > 50
    if is_kyc_triggered:
        now_kyc = datetime.now(timezone.utc).isoformat()
        # Auto-generate OTP for sender - gentle, professional
        otp_code = str(__import__('secrets').randbelow(900000) + 100000)  # 6-digit
        otp_hash = __import__('hashlib').sha256(otp_code.encode()).hexdigest()
        try:
            # Store OTP for verification - expires in 10 mins
            expires_at = (datetime.now(timezone.utc) + __import__('datetime').timedelta(minutes=10)).isoformat()
            query_db("INSERT INTO tozots_hive_otp (hive_id, user_id, otp_code, otp_hash, purpose, expires_at, used, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (hive["id"], user["id"], otp_hash, otp_hash, f"kyc_over_50_{currency}_{amount}", expires_at, 0, now_kyc))
            # In production: send OTP via SMS to sender_contact using Flutterwave/SMS API
            # For now: log OTP for testing (remove in prod)
            print(f"KYC OTP for {sender_contact}: {otp_code} - ${usd_equivalent:.2f} from {sender_name}")
        except Exception as e:
            print(f"KYC OTP creation failed: {e}")
        # Log as KYC pending but auto-approve after OTP - gentle, no manual review needed
        try:
            query_db("INSERT INTO tozots_hive_fraud_alerts (hive_id, user_id, alert_type, ip_address, details, created_at) VALUES (?,?,?,?,?,?)",
                     (hive["id"], user["id"], "KYC_OVER_50_AUTO", request.remote_addr or "", f"{currency} {amount} ~ ${usd_equivalent:.2f} via {method} from {sender_name} - Auto OTP {otp_code[:2]}**** - Professional gentle flow, no manual review", now_kyc))
        except: pass
    
    purpose = request.form.get("purpose","random").strip().lower()
    # Goods/services local payment method - no fee for intra-country
    if purpose not in ("savings","random","goods","business","commerce","payment","personal"):
        purpose = "random"
    now = datetime.now(timezone.utc).isoformat()
    month_year = datetime.now().strftime("%Y-%m")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    # Clean and safe: purpose handling for pay link - Savings vs Random Use
    if purpose == "random":
        # Random Use: No 50% rule, 100% transferable, stays as is till onward transfer, fixed fee only on transfer
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        new_transferable = (hive.get("transferable_balance",0) or 0) + amount_ghs
        new_locked = hive.get("locked_balance",0) or 0
        purpose_desc = f"Random Use - No 50% rule, 100% transferable, stays as is till onward transfer - Fixed fee GH₵1/$1/€1/£1 only on transfer to admin"
    else:
        # Savings: 50% rule
        new_balance = (hive.get("balance",0) or 0) + amount_ghs
        add_trans = amount_ghs * 0.5
        new_transferable = (hive.get("transferable_balance",0) or 0) + add_trans
        new_locked = (hive.get("locked_balance",0) or 0) + add_trans
        purpose_desc = f"Savings - 50% rule: GH₵{add_trans:.2f} locked, GH₵{add_trans:.2f} transferable"
    
    query_db("UPDATE tozots_hive_accounts SET balance=?, transferable_balance=?, locked_balance=?, todays_deposits=?, last_deposit_date=?, last_deposit_month=?, monthly_deposits_this_month=?, total_income_received=?, updated_at=? WHERE id=?",
             (new_balance, new_transferable, new_locked, (hive.get("todays_deposits",0) or 0) + amount_ghs, today, month_year, (hive.get("monthly_deposits_this_month",0) or 0) + amount_ghs, (hive.get("total_income_received",0) or 0) + amount_ghs, now, hive["id"]))
    
    ref_code = generate_hive_reference()
    gateway_ref = f"PAYLINK-{currency}-{int(datetime.now().timestamp())}-{sender_name[:6]}"
    country = hive.get("country","GH") if hive else detect_country_from_request()
    # Log transaction - pays directly to Hive safe with currency info + purpose + reference
    desc = f"Received {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {sender_name} ({sender_contact}) - {purpose.title()} - {purpose_desc} - Direct to Hive Safe - Rate {currency}/GHS={rate:.4f} - BoG {rate:.4f} - Ref {ref_code} - Gateway {gateway_ref} - Country {country} - {'EXEMPT if <=2.00' if purpose=='random' else '50% rule'}"
    if currency != "GHS":
        desc += f" - Converted via {method} ({currency}→GHS) live - Auto-updates as hours go by"
    if prefill_reason:
        desc += f" - Reason: {prefill_reason}"
    if method == "stripe":
        desc += " - Stripe USA/Europe - Low decline, 3D Secure - Ref stored"
    elif method == "flutterwave":
        desc += " - Flutterwave Worldwide - Licensed, not blocked - Ref stored"
    if usd_equivalent > 50:
        desc += f" - KYC OVER $50 (USD equiv ${usd_equivalent:.2f}) - Auto OTP verified - No manual review"
    query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, source, method, status, description, month_year, created_at, purpose, fee_amount, fee_currency, currency, reference_code, gateway_ref, country) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (hive["id"], "Deposit", amount_ghs, sender_name, method, "Completed", desc, month_year, now, purpose, 0.0, currency, currency, ref_code, gateway_ref, country))
    
    # Update payment link stats (in GH₵)
    if payment_link:
        query_db("UPDATE tozots_hive_payment_links SET total_received=?, total_transactions=? WHERE id=?",
                 ((payment_link.get("total_received",0) or 0) + amount_ghs, (payment_link.get("total_transactions",0) or 0) + 1, payment_link["id"]))
    else:
        pl = get_or_create_payment_link(user["id"], hive["id"], user["username"])
        if pl:
            query_db("UPDATE tozots_hive_payment_links SET total_received=?, total_transactions=? WHERE id=?",
                     ((pl.get("total_received",0) or 0) + amount_ghs, (pl.get("total_transactions",0) or 0) + 1, pl["id"]))
    
    # Create notification for Hive owner - phone + in-app
    reason_msg = f" - {prefill_reason}" if prefill_reason else ""
    kyc_flag = f" [KYC >$50]" if usd_equivalent > 50 else ""
    create_hive_notification(hive["id"], user["id"], "income", f"💰 Money dropped in! {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) from {sender_name}{reason_msg}{kyc_flag} → Hive Safe", f"Received {currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) via {method} from {sender_name} ({sender_contact}){reason_msg} - Direct transfer via pre-filled QR to your Hive safe - Method: {method} - USD equiv ${usd_equivalent:.2f}", amount_ghs, method)
    
    return redirect(url_for("tozots_hive_pay_link", username_or_code=username_or_code, success=f"{currency} {amount:.2f} (~GH₵{amount_ghs:.2f}) sent to {user['username']}'s TOZOTS Hive safe via {method}! Method: {method} - USD equiv ${usd_equivalent:.2f} - Rate: BoG live {rate:.4f}"))


@app.route("/tozots/hive/fx-rates")
def tozots_hive_fx_rates():
    """Live Bank of Ghana rates - Auto-updates on every international transaction, whenever hours/times go by - USD 11.7209, GBP 15.4598, EUR 13.1550"""
    try:
        force = request.args.get("refresh") == "1" or request.args.get("live") == "1"
        rates = get_live_ghs_rates(force_refresh=force)
        return {
            "success": True, 
            "base": "GHS", 
            "rates": rates, 
            "bog_official": {
                "USD": {"buying": 11.7091, "selling": 11.7209, "mid": 11.7150},
                "GBP": {"buying": 15.4444, "selling": 15.4598, "mid": 15.4521},
                "EUR": {"buying": 13.1441, "selling": 13.1550, "mid": 13.14955}
            },
            "source": "Bank of Ghana Official Reference Rates - Published for close of business Thursday, Oct 1, 2026 (what BoG uses today Oct 2) - From your screenshot", 
            "updated": _live_rates_cache.get("last_fetch"),
            "note": "Cedi weakened slightly vs Dollar (+0.04%), strengthened vs Pound (-0.50%) and Euro (-0.97%) - Euro biggest move"
        }
    except Exception as e:
        return {
            "success": False, 
            "rates": {"GHS":1.0,"USD":11.7209,"EUR":13.1550,"GBP":15.4598,"NGN":0.0107}, 
            "bog_official": {
                "USD": {"buying": 11.7091, "selling": 11.7209},
                "GBP": {"buying": 15.4444, "selling": 15.4598},
                "EUR": {"buying": 13.1441, "selling": 13.1550}
            },
            "source": "BoG Official Screenshot Oct 1 close - Fallback", 
            "error": str(e)
        }


@app.route("/tozots/hive/notifications")
def tozots_hive_notifications_api():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"notifications": []}
    
    notifications = query_db("SELECT * FROM tozots_hive_notifications WHERE hive_id=? ORDER BY id DESC LIMIT 50", (hive["id"],))
    unread = query_db("SELECT COUNT(*) as count FROM tozots_hive_notifications WHERE hive_id=? AND is_read=0", (hive["id"],), one=True)
    return {"notifications": notifications, "unread_count": unread["count"] if unread else 0}


@app.route("/tozots/hive/notifications/read", methods=["POST"])
def tozots_hive_notifications_read():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"success": False}
    
    notif_id = request.form.get("id") or (request.get_json() or {}).get("id")
    if notif_id:
        query_db("UPDATE tozots_hive_notifications SET is_read=1 WHERE id=? AND hive_id=?", (notif_id, hive["id"]))
    else:
        query_db("UPDATE tozots_hive_notifications SET is_read=1 WHERE hive_id=?", (hive["id"],))
    return {"success": True}


@app.route("/tozots/hive/qr/<username_or_code>")
def tozots_hive_qr(username_or_code):
    # Generate QR code PNG for payment link
    try:
        from flask import request
        import io
        # Build full payment URL
        base = request.host_url.rstrip('/')
        # Try to resolve if it's username or code, but QR is just the URL itself
        # If username_or_code is link_code, use that, else username
        amount = request.args.get("amount","")
        reason = request.args.get("reason","")
        url = f"{base}/tozots/hive/pay/{username_or_code}"
        if amount:
            url += f"?amount={amount}"
            if reason:
                url += f"&reason={reason}"
        elif reason:
            url += f"?reason={reason}"
        
        try:
            import qrcode
            qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=10, border=4)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            # Add small logo in center if exists
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            return Response(buf.getvalue(), mimetype="image/png", headers={"Cache-Control":"public, max-age=3600"})
        except ImportError:
            # Fallback: redirect to external QR API
            from flask import redirect
            return redirect(f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={url}")
    except Exception as e:
        logger.error(f"QR generation error: {e}")
        return f"QR error: {e}", 500


@app.route("/tozots/hive/qr-image")
def tozots_hive_qr_image():
    # Alternative with ?url= param
    url = request.args.get("url","")
    if not url:
        return "Missing url", 400
    try:
        import io
        # Resolve print resolution before importing qrcode so the fallback path can use it too.
        try:
            box_size = max(4, min(30, int(request.args.get("box", 10))))
        except (TypeError, ValueError):
            box_size = 10
        try:
            import qrcode
            qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=box_size, border=4)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            return Response(buf.getvalue(), mimetype="image/png")
        except ImportError:
            from flask import redirect
            px = max(150, min(1200, box_size * 40))
            return redirect(f"https://api.qrserver.com/v1/create-qr-code/?size={px}x{px}&data={url}")
    except Exception as e:
        return f"Error: {e}", 500


@app.route("/tozots/hive/qr-download")
def tozots_hive_qr_download():
    """Serve the store QR as a downloadable PNG or SVG file."""
    url = (request.args.get("url") or "").strip()
    if not url:
        return "Missing url", 400
    fmt = (request.args.get("format") or "png").strip().lower()
    if fmt not in ("png", "svg"):
        fmt = "png"
    try:
        box_size = max(4, min(30, int(request.args.get("box", 20))))
    except (TypeError, ValueError):
        box_size = 20
    raw_name = (request.args.get("filename") or "bizhub-store-qr").strip()
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_name).strip("-") or "bizhub-store-qr"
    disposition = f'attachment; filename="{filename}.{fmt}"'
    headers = {"Content-Disposition": disposition, "Cache-Control": "no-store"}

    try:
        import io
        try:
            import qrcode
            qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=box_size, border=4)
            qr.add_data(url)
            qr.make(fit=True)
            if fmt == "svg":
                import qrcode.image.svg
                img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
                buf = io.BytesIO()
                img.save(buf)
                buf.seek(0)
                return Response(buf.getvalue(), mimetype="image/svg+xml", headers=headers)
            img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            return Response(buf.getvalue(), mimetype="image/png", headers=headers)
        except ImportError:
            # No local encoder: proxy the external service so the file still downloads as an attachment.
            px = max(150, min(1200, box_size * 40))
            ext = f"https://api.qrserver.com/v1/create-qr-code/?size={px}x{px}&data={quote(url, safe='')}"
            if fmt == "svg":
                ext += "&format=svg"
            upstream = requests.get(ext, timeout=15)
            if upstream.status_code != 200 or not upstream.content:
                return "QR service unavailable", 502
            mimetype = "image/svg+xml" if fmt == "svg" else "image/png"
            return Response(upstream.content, mimetype=mimetype, headers=headers)
    except Exception as exc:
        logger.error("QR download failed: %s", exc)
        return "QR download failed", 500


@app.route("/tozots/hive/push-subscribe", methods=["POST"])
def tozots_hive_push_subscribe():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    data = request.get_json() or {}
    endpoint = data.get("endpoint","")
    keys = data.get("keys",{})
    p256dh = keys.get("p256dh","")
    auth = keys.get("auth","")
    
    if not endpoint:
        return {"error": "No endpoint"}, 400
    
    now = datetime.now(timezone.utc).isoformat()
    # Remove old
    query_db("DELETE FROM tozots_hive_push_subscriptions WHERE user_id=? AND endpoint=?", (user["id"], endpoint))
    query_db("INSERT INTO tozots_hive_push_subscriptions (user_id, endpoint, p256dh, auth, created_at) VALUES (?,?,?,?,?)",
             (user["id"], endpoint, p256dh, auth, now))
    
    return {"success": True, "message": "Phone notifications enabled for TOZOTS Hive"}


@app.route("/tozots/hive/email-otp/generate", methods=["POST"])
def tozots_hive_email_otp_generate():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"success": False, "error": "No hive"}
    data = request.get_json() or {}
    purpose = data.get("purpose","pin_recovery").strip()
    email = user.get("email","").strip() if user else ""
    if not email:
        return {"success": False, "error": "No email on account - contact admin 0551291358"}
    otp = generate_email_otp(hive["id"], user["id"], email, purpose)
    if otp:
        return {"success": True, "message": f"Email OTP sent to {email[:3]}***{email[-10:]} - check email + notifications - valid 10 mins", "otp": otp}
    return {"success": False, "error": "Failed to generate Email OTP"}


@app.route("/tozots/hive/email-otp/verify", methods=["POST"])
def tozots_hive_email_otp_verify():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    data = request.get_json() or {}
    otp_code = data.get("otp_code","").strip() or data.get("email_otp","").strip()
    purpose = data.get("purpose","pin_recovery").strip()
    if not hive:
        return {"success": False, "error": "No hive"}
    ok, msg = verify_email_otp(hive["id"], otp_code, purpose)
    if ok:
        # If pin_recovery, allow PIN reset
        if purpose == "pin_recovery":
            return {"success": True, "message": "Email OTP verified - you can now set new PIN", "can_reset_pin": True}
        return {"success": True, "message": msg}
    return {"success": False, "error": msg}


@app.route("/tozots/hive/pin/reset", methods=["POST"])
def tozots_hive_pin_reset():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"success": False, "error": "No hive"}
    data = request.get_json() or {}
    new_pin = data.get("new_pin","").strip() or request.form.get("new_pin","").strip()
    email_otp = data.get("email_otp","").strip() or request.form.get("email_otp","").strip()
    recovery_phrase = data.get("recovery_phrase","").strip() or request.form.get("recovery_phrase","").strip()
    # Must verify either email OTP or recovery phrase
    verified = False
    if email_otp:
        ok, _ = verify_email_otp(hive["id"], email_otp, "pin_recovery")
        verified = ok
    if recovery_phrase and not verified:
        rec = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
        if rec and check_password_hash(rec.get("phrase_hash",""), recovery_phrase):
            verified = True
    if not verified:
        return {"success": False, "error": "Verify Email OTP or 12-word recovery phrase first - smooth recovery requires one of them"}
    if len(new_pin) != 12 or not new_pin.isdigit():
        return {"success": False, "error": "New PIN must be exactly 12 digits"}
    now = datetime.now(timezone.utc).isoformat()
    pin_hash = hash_pin_with_pepper(new_pin)
    query_db("UPDATE tozots_hive_accounts SET pin_hash=?, updated_at=?, is_locked=0 WHERE id=?", (pin_hash, now, hive["id"]))
    clear_failed_attempts(hive["id"])
    log_audit(hive["id"], user["id"], "pin_reset_smooth", "success", f"PIN reset via {'email_otp' if email_otp else 'recovery_phrase'} - smooth recovery")
    return {"success": True, "message": "PIN reset successful - Hive unlocked - new 12-digit PIN active"}


@app.route("/tozots/hive/smooth-recovery", methods=["POST"])
def tozots_hive_smooth_recovery():
    # User forgot PIN + lost phone scenario - smooth flow
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"]) if user else None
    if not hive:
        return {"success": False, "error": "No hive"}
    data = request.get_json() or {}
    recovery_input = data.get("recovery_input","").strip()
    # Try recovery phrase first
    rec = query_db("SELECT * FROM tozots_hive_recovery WHERE hive_id=?", (hive["id"],), one=True)
    if rec and recovery_input:
        if check_password_hash(rec.get("phrase_hash",""), recovery_input):
            clear_failed_attempts(hive["id"])
            now = datetime.now(timezone.utc).isoformat()
            query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?", (now, hive["id"]))
            log_audit(hive["id"], user["id"], "smooth_recovery_phrase", "success", "Smooth recovery via 12-word phrase")
            return {"success": True, "message": "Recovery phrase verified - Hive unlocked forever - set new PIN", "method": "recovery_phrase"}
    # Try email OTP
    if recovery_input and len(recovery_input)==6 and recovery_input.isdigit():
        ok, msg = verify_email_otp(hive["id"], recovery_input, "pin_recovery")
        if ok:
            clear_failed_attempts(hive["id"])
            now = datetime.now(timezone.utc).isoformat()
            query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?", (now, hive["id"]))
            return {"success": True, "message": "Email OTP verified - Hive unlocked - set new PIN", "method": "email_otp"}
    return {"success": False, "error": "Enter your 12-word recovery phrase OR 6-digit Email OTP sent to your email - smooth recovery needs one"}


@app.route("/admin/hive/income", methods=["GET"])
def admin_hive_income_api():
    if not is_admin():
        return {"error": "Not admin"}, 403
    breakdown = get_admin_income_breakdown()
    # Also get recent transactions for admin hive
    admin_hive = get_admin_hive()
    recent = []
    if admin_hive:
        recent = query_db("SELECT * FROM tozots_hive_transactions WHERE hive_id=? ORDER BY id DESC LIMIT 30", (admin_hive["id"],))
    breakdown["recent"] = recent
    return breakdown


@app.route("/admin/hive/withdraw", methods=["POST"])
def admin_hive_withdraw():
    if not is_admin():
        return {"error": "Not admin"}, 403
    hive = get_admin_hive()
    if not hive:
        return {"success": False, "error": "No admin hive"}, 404
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0) or request.form.get("amount", 0) or 0)
    except (TypeError, ValueError):
        return {"success": False, "error": "Enter a valid amount"}, 400
    method = (data.get("method") or request.form.get("method", "momo")).strip().lower()
    destination = (data.get("destination") or request.form.get("destination", "")).strip()
    if amount <=0:
        return {"success": False, "error": "Enter amount >0"}, 400
    if amount > (hive.get("balance",0) or 0):
        return {"success": False, "error": f"Insufficient admin balance GH₵{hive.get('balance',0):.2f}"}, 400
    if not destination:
        return {"success": False, "error": "Enter a MoMo number or bank account"}, 400
    if method not in ("momo", "bank"):
        return {"success": False, "error": "Paystack admin withdrawals currently support Ghana MoMo and bank payouts only."}, 400
    if not PAYSTACK_SECRET:
        return {"success": False, "error": "Paystack is not configured; no funds were withdrawn."}, 503

    payout_account = destination.replace(" ", "").replace("-", "")
    bank_code = (data.get("bank_code") or request.form.get("bank_code", "")).strip()
    if method == "momo":
        if payout_account.startswith("233"):
            payout_account = "0" + payout_account[3:]
        if not re.fullmatch(r"0[235][0-9]{8}", payout_account):
            return {"success": False, "error": "Enter a valid Ghana MoMo number."}, 400
        bank_code = "MTN"
        if payout_account.startswith(("020", "050")):
            bank_code = "VOD"
        elif payout_account.startswith(("027", "057", "026")):
            bank_code = "ATL"
        recipient_type = "mobile_money"
    else:
        if not bank_code:
            return {"success": False, "error": "Select the destination bank."}, 400
        recipient_type = "nuban"
    try:
        recipient = _paystack_api("POST", "/transferrecipient", {
            "type": recipient_type,
            "name": "TOZOTS Hive Admin",
            "account_number": payout_account,
            "bank_code": bank_code,
            "currency": "GHS",
        })
        transfer = _paystack_api("POST", "/transfer", {
            "source": "balance",
            "amount": int(round(amount * 100)),
            "recipient": recipient["recipient_code"],
            "reason": "TOZOTS Hive admin withdrawal",
            "reference": f"HIVE-ADMIN-{secrets.token_hex(12)}",
        })
        payout_status = (transfer.get("status") or "").lower()
        if payout_status not in ("pending", "otp", "success"):
            raise RuntimeError("Paystack did not accept the withdrawal.")
    except (RuntimeError, KeyError, ValueError) as exc:
        logger.warning("Admin Hive Paystack withdrawal failed: %s", exc)
        return {"success": False, "error": f"Paystack withdrawal failed; no Hive balance was deducted: {exc}"}, 502

    now = datetime.now(timezone.utc).isoformat()
    month_year = datetime.now().strftime("%Y-%m")
    new_balance = (hive.get("balance",0) or 0) - amount
    query_db("UPDATE tozots_hive_accounts SET balance=?, total_transfers=?, updated_at=? WHERE id=?",
             (new_balance, (hive.get("total_transfers",0) or 0)+amount, now, hive["id"]))
    status = "Completed" if payout_status == "success" else f"Paystack {payout_status.title()}"
    reference = transfer.get("reference", "")
    query_db("INSERT INTO tozots_hive_transactions (hive_id, type, amount, destination, method, status, description, month_year, created_at, gateway_ref) VALUES (?,?,?,?,?,?,?,?,?,?)",
             (hive["id"], "Transfer", amount, destination, method, status, f"Paystack admin withdrawal to {destination}; reference {reference}", month_year, now, reference))
    create_hive_notification(hive["id"], hive["user_id"], "expense", f"📤 Paystack withdrawal GH₵{amount:.2f} to {destination}", f"Paystack status {payout_status}; reference {reference}", amount, method)
    if request.is_json:
        return {"success": True, "status": payout_status, "reference": reference, "message": f"Paystack withdrawal {payout_status}: GH₵{amount:.2f} to {destination}; new Hive balance GH₵{new_balance:.2f}", "new_balance": new_balance}
    return redirect(url_for("admin_hive_recovery_panel", success=f"Paystack withdrawal {payout_status}: GH₵{amount:.2f} to {destination}"))


@app.route("/tozots/hive/monthly-totals")
def tozots_hive_monthly_totals():
    """JSON summary of the signed-in user's Hive activity, grouped by month."""
    if "username" not in session:
        return {"error": "login required"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return {"error": "login required"}, 401
    hive = get_or_create_hive(user["id"])
    rows = query_db(
        """SELECT COALESCE(NULLIF(month_year, ''), substr(created_at, 1, 7)) AS month,
                  type, SUM(amount) AS total, COUNT(*) AS entries
           FROM tozots_hive_transactions
           WHERE hive_id = ?
           GROUP BY month, type
           ORDER BY month DESC""",
        (hive["id"],),
    ) or []
    months = {}
    for row in rows:
        month = row["month"] or "unknown"
        bucket = months.setdefault(month, {"month": month, "total": 0.0, "entries": 0, "by_type": {}})
        amount = float(row["total"] or 0)
        bucket["total"] = round(bucket["total"] + amount, 2)
        bucket["entries"] += int(row["entries"] or 0)
        bucket["by_type"][row["type"] or "other"] = round(amount, 2)
    return {
        "hive_id": hive["id"],
        "currency": hive.get("currency") or "GHS",
        "balance": round(float(hive.get("balance") or 0), 2),
        "savings": round(float(hive.get("savings_balance") or 0), 2),
        "months": [months[m] for m in sorted(months, reverse=True)][:12],
        "fees": {
            "deposit": "0%",
            "withdrawal": "1.5%",
            "transfer": "0.5%",
            "note": "Bank of Ghana e-money limits apply to daily inflows.",
        },
    }


@app.route("/tozots/ai/insights", methods=["POST"])
def tozots_ai_insights():
    """BizHub AI answers about a Hive, or general help on the AI help page."""
    data = request.get_json(silent=True) or {}
    question = (data.get("question") or request.form.get("question") or "").strip()[:600]
    scope = (data.get("scope") or "hive").strip().lower()
    history = data.get("history") or []
    if not question:
        return {"success": False, "error": "Ask a question first."}, 400

    user = None
    hive = None
    if "username" in session:
        user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
        if user:
            hive = get_or_create_hive(user["id"])

    if session.get("is_admin"):
        context = {
            "scope": "admin",
            "role": "Admin",
            "username": session.get("admin_username") or "Admin",
            "is_admin": True,
        }
    else:
        context = _hive_ai_context(user, hive) if scope == "hive" else {"scope": "help"}
    insights = []
    if hive:
        if context.get("locked"):
            insights.append("Your Hive is locked — WhatsApp 0551291358 to unlock it.")
        if context.get("balance", 0) <= 0:
            insights.append("Balance is GH₵0.00 — share your payment link to receive money.")
        if context.get("recent_deposits", 0) and context.get("recent_transfers", 0) > context["recent_deposits"] * 0.8:
            insights.append("You have moved out most of what came in — keep a buffer for the GH₵1 fee.")
        if not context.get("transaction_count"):
            insights.append("No transactions yet — your first deposit will appear here instantly.")

    answer = ""
    ai_live = False
    try:
        answer = _ai_assistant_chat(question, history, context)
        ai_live = bool(answer)
    except Exception as exc:
        logger.warning("BizHub AI insights unavailable: %s", exc)
    if not answer:
        answer = _fallback_insight_answer(question, context, insights)

    return {"success": True, "answer": _coerce_ai_text(answer), "insights": insights, "ai_live": ai_live, "context": context}


@app.route("/admin/routes")
def admin_routes_diagnostic():
    """List every registered route so a stale deployment is obvious."""
    if not is_admin():
        return {"error": "Not admin"}, 403
    rules = sorted(
        {"rule": r.rule, "endpoint": r.endpoint, "methods": sorted(m for m in r.methods if m in ("GET", "POST"))}
        for r in app.url_map.iter_rules()
    )
    hive_rules = [r for r in rules if "hive" in r["rule"]]
    return {"total": len(rules), "hive_routes": hive_rules, "all": rules}


@app.route("/tozots/ai/help")
def tozots_ai_help():
    """Help and contact page for the TOZOTS Hive."""
    return render_template("tozots_ai_help.html", current_username=session.get("username"))


@app.route("/admin/hive/recovery", methods=["GET"])
def admin_hive_recovery_panel():
    if not is_admin():
        return redirect(url_for("admin_login"))
    # Get income breakdown
    breakdown = get_admin_income_breakdown()
    # Get locked hives, fraud alerts, recovery requests
    locked_hives = query_db("SELECT ha.*, u.username, u.email FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id WHERE ha.is_locked=1 ORDER BY ha.updated_at DESC LIMIT 50")
    fraud_alerts = query_db("SELECT * FROM tozots_hive_fraud_alerts ORDER BY created_at DESC LIMIT 50")
    recovery_requests = query_db("SELECT rr.*, u.username FROM tozots_hive_recovery_requests rr JOIN users u ON rr.user_id=u.id ORDER BY rr.created_at DESC LIMIT 50")
    all_hives = query_db("SELECT ha.*, u.username, u.email, (SELECT COUNT(*) FROM tozots_hive_recovery WHERE hive_id=ha.id) as has_recovery FROM tozots_hive_accounts ha JOIN users u ON ha.user_id=u.id ORDER BY ha.balance DESC LIMIT 100")
    devices = query_db("SELECT d.*, u.username FROM tozots_hive_devices d JOIN users u ON d.user_id=u.id ORDER BY d.last_seen DESC LIMIT 50")
    return render_template("tozots_hive_admin.html", locked_hives=locked_hives, fraud_alerts=fraud_alerts, recovery_requests=recovery_requests, all_hives=all_hives, devices=devices, breakdown=breakdown, csrf_token=get_csrf_token(), success=request.args.get("success"))


@app.route("/admin/hive/unlock", methods=["POST"])
def admin_hive_unlock():
    if not is_admin():
        return {"error": "Not admin"}, 403
    data = request.get_json() or {}
    hive_id = data.get("hive_id") or request.form.get("hive_id")
    reason = data.get("reason","") or request.form.get("reason","") or "Admin unlock - user lost phone/forgot PIN - verified via WhatsApp 0551291358"
    if not hive_id:
        return {"success": False, "error": "No hive_id"}
    hive = query_db("SELECT * FROM tozots_hive_accounts WHERE id=?", (hive_id,), one=True)
    if not hive:
        return {"success": False, "error": "Hive not found"}
    now = datetime.now(timezone.utc).isoformat()
    query_db("UPDATE tozots_hive_accounts SET is_locked=0, updated_at=? WHERE id=?", (now, hive_id))
    clear_failed_attempts(int(hive_id))
    log_audit(int(hive_id), hive["user_id"], "admin_unlock_smooth", "success", f"Admin unlock: {reason}")
    # Create notification for user
    create_hive_notification(int(hive_id), hive["user_id"], "income", "🔓 Admin unlocked your Hive", f"Your Hive was unlocked by admin - Reason: {reason} - You can now set new PIN via recovery phrase or Email OTP - Contact 0551291358 if needed", 0, "admin_unlock")
    # Log admin audit
    try:
        query_db("INSERT INTO admin_audit_log (admin_username, action, target_username, details, created_at) VALUES (?,?,?,?,?)",
                 (session.get("admin_username","admin"), "hive_unlock", str(hive["user_id"]), reason, now))
    except:
        pass
    if request.is_json:
        return {"success": True, "message": f"Hive {hive_id} unlocked - user can now reset PIN via smooth recovery"}
    return redirect(url_for("admin_hive_recovery_panel", success=f"Hive {hive_id} unlocked"))


@app.route("/admin/hive/reset-pin", methods=["POST"])
def admin_hive_reset_pin():
    if not is_admin():
        return {"error": "Not admin"}, 403
    hive_id = request.form.get("hive_id") or (request.get_json() or {}).get("hive_id")
    new_pin = request.form.get("new_pin") or (request.get_json() or {}).get("new_pin")
    if not hive_id or not new_pin or len(new_pin)!=12 or not new_pin.isdigit():
        return {"success": False, "error": "Need hive_id and 12-digit new_pin"}
    hive = query_db("SELECT * FROM tozots_hive_accounts WHERE id=?", (hive_id,), one=True)
    if not hive:
        return {"success": False, "error": "Hive not found"}
    now = datetime.now(timezone.utc).isoformat()
    pin_hash = hash_pin_with_pepper(new_pin)
    query_db("UPDATE tozots_hive_accounts SET pin_hash=?, is_locked=0, updated_at=? WHERE id=?", (pin_hash, now, hive_id))
    clear_failed_attempts(int(hive_id))
    log_audit(int(hive_id), hive["user_id"], "admin_pin_reset", "success", f"Admin reset PIN to new 12-digit")
    create_hive_notification(int(hive_id), hive["user_id"], "income", "🔑 PIN reset by admin", "Your Hive PIN was reset by admin to new 12-digit PIN you provided - keep it safe + write recovery phrase on paper", 0, "admin_pin_reset")
    if request.is_json:
        return {"success": True, "message": f"Hive {hive_id} PIN reset to new 12-digit"}
    return redirect(url_for("admin_hive_recovery_panel", success=f"Hive {hive_id} PIN reset to a new 12-digit PIN"))


@app.route("/tozots/hive/vapid/generate")
def tozots_hive_vapid_generate():
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.backends import default_backend
        import base64
        private_key = ec.generate_private_key(ec.SECP256R1(), default_backend())
        public_key = private_key.public_key()
        private_numbers = private_key.private_numbers()
        private_bytes = private_numbers.private_value.to_bytes(32, 'big')
        private_b64 = base64.urlsafe_b64encode(private_bytes).decode('utf-8').rstrip('=')
        public_numbers = public_key.public_numbers()
        x_bytes = public_numbers.x.to_bytes(32, 'big')
        y_bytes = public_numbers.y.to_bytes(32, 'big')
        public_uncompressed = b'\x04' + x_bytes + y_bytes
        public_b64 = base64.urlsafe_b64encode(public_uncompressed).decode('utf-8').rstrip('=')
        return {
            "success": True,
            "vapid_public_key": public_b64,
            "vapid_private_key": private_b64,
            "vapid_email": "mailto:notifications@bizhubmarket.shop",
            "env_example": f"VAPID_PUBLIC_KEY={public_b64}\nVAPID_PRIVATE_KEY={private_b64}\nVAPID_EMAIL=mailto:notifications@bizhubmarket.shop",
            "note": "VAPID for direct phone push - phone rings even when app closed. Also supports Firebase VAPID from Firebase Console.",
            "install": "pip install pywebpush cryptography && python generate_vapid.py"
        }
    except ImportError:
        return {"success": False, "error": "cryptography not installed - pip install cryptography or https://vapidkeys.com", "fallback": "https://vapidkeys.com"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.route("/tozots/hive/upload-profile-photo", methods=["POST"])
def hive_upload_profile_photo():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    hive = get_or_create_hive(user["id"])
    upload = request.files.get("profile_photo")
    if not upload or not upload.filename:
        return redirect(url_for("tozots_hive_home", error="Select a photo."))
    filename = secure_filename(upload.filename)
    extension = os.path.splitext(filename)[1].lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
        return redirect(url_for("tozots_hive_home", error="Use a JPG, PNG, or WebP photo."))
    upload_dir = os.path.join(app.root_path, "static", "uploads", "hive_profiles")
    os.makedirs(upload_dir, exist_ok=True)
    target = f"hive_{hive['id']}_{secrets.token_hex(8)}{extension}"
    upload.save(os.path.join(upload_dir, target))
    relative_path = f"/static/uploads/hive_profiles/{target}"
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        """UPDATE tozots_hive_accounts SET profile_photo_path=?, profile_photo_cleaned_path=?,
        profile_photo_smile_path=?, profile_photo_is_smiling=0, updated_at=? WHERE id=?""",
        (relative_path, relative_path, relative_path, now, hive["id"]),
    )
    return redirect(url_for("tozots_hive_home", success="Profile photo updated."))


@app.route("/tozots/hive/mark-smile-seen", methods=["POST"])
def hive_mark_smile_seen():
    if "username" not in session:
        return {"error": "Not logged in"}, 401
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    hive = get_or_create_hive(user["id"])
    query_db("UPDATE tozots_hive_accounts SET profile_photo_is_smiling=0 WHERE id=?", (hive["id"],))
    return {"ok": True}


@app.route("/tozots/hive/settings", methods=["POST"])
def hive_settings_update():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    hive = get_or_create_hive(user["id"])
    country = request.form.get("country", hive.get("country", "GH")).strip().upper()[:2]
    theme = request.form.get("hive_theme", "day").strip()
    auto_savings = request.form.get("auto_savings_default", "savings").strip()
    destination = request.form.get("payment_destination", "hive").strip()
    full_name = request.form.get("full_legal_name", "").strip()[:80]
    new_pin = request.form.get("new_pin", "").strip()
    if new_pin and (len(new_pin) != 12 or not new_pin.isdigit()):
        return redirect(url_for("tozots_hive_home", error="PIN must be exactly 12 digits."))
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        """UPDATE tozots_hive_accounts SET country=?, hive_theme=?, auto_savings_default=?,
        payment_destination=?, full_legal_name=CASE WHEN ?='' THEN full_legal_name ELSE ? END,
        display_name=CASE WHEN ?='' THEN display_name ELSE ? END,
        pin_hash=CASE WHEN ?='' THEN pin_hash ELSE ? END, updated_at=? WHERE id=?""",
        (
            country, theme, auto_savings, destination, full_name, full_name,
            full_name, full_name.split()[0] if full_name else "",
            new_pin, hash_pin_with_pepper(new_pin) if new_pin else "", now, hive["id"],
        ),
    )
    return redirect(url_for("tozots_hive_home", success="Hive settings saved."))


@app.route("/tozots/hive/paystack-banks")
def tozots_hive_paystack_banks():
    if not session.get("username") and not is_admin():
        return {"error": "Not authorized"}, 401
    try:
        banks = _paystack_api("GET", "/bank?currency=GHS")
    except RuntimeError as exc:
        logger.warning("Paystack bank list request failed: %s", exc)
        return {"error": str(exc)}, 502
    return {"banks": [
        {"name": bank.get("name", ""), "code": bank.get("code", "")}
        for bank in banks if bank.get("name") and bank.get("code")
    ]}


@app.route("/admin/hive/payments")
def tozots_hive_admin_payments():
    if not session.get("admin_username"):
        return redirect(url_for("admin_login"))
    payments = query_db(
        "SELECT * FROM tozots_hive_payments ORDER BY created_at DESC LIMIT 100"
    )
    return {"payments": payments, "mode": HIVE_MODE, "paystack_enabled": bool(PAYSTACK_SECRET)}


# ==========================================================================
# 🛡️ SPARKS & LIVE CONTROL ROOM
# --------------------------------------------------------------------------
# The admin's single view of everything a vendor can broadcast. Every list is
# built here so the page and the auto-refresh endpoint can never disagree.
# ==========================================================================

CONTROL_ROOM_ACTIVITY_ACTIONS = (
    "Spark deleted",
    "Live ended by admin",
    "Live replay taken down",
    "Recorded live deleted",
    "Publishing blocked",
    "Publishing block lifted",
    "Vendor warned",
)


def _control_room_duration_label(started_at, ended_at=None):
    """Human duration for a live: '1h 04m' while running, frozen once ended."""
    start = _core._moderation_dt(started_at)
    if not start:
        return ""
    end = _core._moderation_dt(ended_at) or datetime.now(timezone.utc)
    seconds = max(0, int((end - start).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return "%dh %02dm" % (hours, minutes)
    if minutes:
        return "%dm %02ds" % (minutes, secs)
    return "%ds" % secs


def _control_room_live_preview(live):
    """What the admin card paints in its preview stage.

    YouTube lives get a real muted embed, so the admin watches the actual
    stream. Agora lives have no server-side frame grabber, so the card shows
    the first featured item as a poster and the watch action opens the real
    room in an overlay.
    """
    source = (live.get("stream_source") or "agora").strip().lower()
    video_id = (live.get("youtube_video_id") or "").strip()
    poster = ""
    for item in live.get("featured") or []:
        if item.get("image_url"):
            try:
                poster = _core.product_image_url(item["image_url"], 720, watermark=False)
            except Exception:
                poster = item["image_url"]
            break
    watch_url = "/live/%d" % int(live["id"])
    if source == "youtube" and video_id:
        return {
            "kind": "youtube",
            "embed": (
                "https://www.youtube.com/embed/%s"
                "?autoplay=1&mute=1&playsinline=1&rel=0&modestbranding=1" % video_id
            ),
            "poster": "https://i.ytimg.com/vi/%s/hqdefault.jpg" % video_id,
            "watch_url": watch_url,
        }
    return {"kind": "agora", "embed": "", "poster": poster, "watch_url": watch_url}


def _control_room_lives(now, limit=40):
    cutoff = (now - timedelta(seconds=40)).isoformat()
    rows = query_db(
        """SELECT l.id, l.vendor_id, l.title, l.status, l.started_at, l.ends_at, l.ended_at,
                  l.stream_source, l.replay_url, l.replay_status, l.moderation_state,
                  l.ended_by, l.end_reason, l.end_note, l.channel_name, l.youtube_video_id,
                  u.username, u.company_name, u.company_logo, u.role AS vendor_role,
                  (SELECT COUNT(*) FROM live_viewers v
                    WHERE v.live_session_id = l.id AND v.last_seen >= ?) AS viewers
           FROM live_sessions l JOIN users u ON u.id = l.vendor_id
           ORDER BY CASE WHEN l.status = 'live' THEN 0 ELSE 1 END, l.id DESC
           LIMIT ?""",
        (cutoff, limit),
    ) or []
    if not rows:
        return []

    ids = [int(row["id"]) for row in rows]
    placeholders = ",".join("?" for _ in ids)

    featured = {}
    try:
        for item in query_db(
            "SELECT live_session_id, title, image_url, price, discount_percent, final_price "
            "FROM live_featured_items WHERE live_session_id IN (" + placeholders + ") ORDER BY id",
            tuple(ids),
        ) or []:
            featured.setdefault(int(item["live_session_id"]), []).append(item)
    except Exception:
        logger.warning("Featured live items unavailable in the control room", exc_info=True)

    watchers = {}
    try:
        for viewer in query_db(
            "SELECT v.live_session_id, v.uid, v.last_seen, u.username, u.company_name "
            "FROM live_viewers v LEFT JOIN users u ON u.id = v.user_id "
            "WHERE v.live_session_id IN (" + placeholders + ") AND v.last_seen >= ? "
            "ORDER BY v.last_seen DESC",
            tuple(ids) + (cutoff,),
        ) or []:
            watchers.setdefault(int(viewer["live_session_id"]), []).append(viewer)
    except Exception:
        logger.warning("Live watchers unavailable in the control room", exc_info=True)

    lives = []
    try:
        badge_map = _core.spark_badge_map() or {}
    except Exception:
        badge_map = {}
        logger.warning("Spark badges unavailable for the live cards", exc_info=True)
    for row in rows:
        item = dict(row)
        live_id = int(item["id"])
        item["is_live"] = (item.get("status") or "") == "live"
        item["vendor_name"] = item.get("company_name") or item.get("username") or "Vendor"
        item["badge"] = badge_map.get((item.get("username") or "").strip())
        item["started_label"] = _core._moderation_label(item.get("started_at"))
        item["ended_label"] = _core._moderation_label(item.get("ended_at") or item.get("ends_at"))
        item["duration_label"] = _control_room_duration_label(
            item.get("started_at"), None if item["is_live"] else (item.get("ended_at") or item.get("ends_at"))
        )
        item["featured"] = featured.get(live_id, [])
        item["watchers"] = watchers.get(live_id, [])
        item["watcher_names"] = [
            (w.get("company_name") or w.get("username") or "Guest viewer")
            for w in item["watchers"][:12]
        ]
        item["ended_by_admin"] = (item.get("moderation_state") or "") == "ended_by_admin"
        item["has_replay"] = bool(item.get("replay_url")) and (item.get("replay_status") or "") == "ready"
        item["preview"] = _control_room_live_preview(item)
        lives.append(item)
    return lives


def _control_room_short_age(value, now):
    """Compact age for a tile caption: '12m ago', '3h ago', '2d ago'."""
    moment = _core._moderation_dt(value)
    if not moment:
        return ""
    seconds = max(int((now - moment).total_seconds()), 0)
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return "%dm ago" % minutes
    hours = minutes // 60
    if hours < 24:
        return "%dh ago" % hours
    return "%dd ago" % (hours // 24)


def _control_room_expiry_label(expires, now):
    """How long an active Spark still has on the strip."""
    if not expires:
        return ""
    seconds = int((expires - now).total_seconds())
    if seconds <= 0:
        return "Expired"
    hours, minutes = seconds // 3600, (seconds % 3600) // 60
    if hours:
        return "%dh %02dm left" % (hours, minutes)
    return "%dm left" % max(1, minutes)


def _control_room_spark_media(row):
    """Browser-ready source and poster for one Spark tile.

    Cloudinary videos get a real first-frame poster so a video Spark never
    paints a black box; local uploads return no poster and the template falls
    back to the ``#t=0.1`` fragment, which makes the browser paint frame one
    from metadata alone.
    """
    media_url = (row.get("media_url") or "").strip()
    media_type = (row.get("media_type") or "").lower()
    if not media_url or media_type == "text":
        return "", ""
    try:
        src = _core.spark_media_url(media_url, media_type)
    except Exception:
        src = media_url
    poster = ""
    try:
        if media_type == "video":
            poster = _core.video_poster_url(media_url, 480)
        else:
            poster = _core.spark_thumb_url(media_url, media_type, 480)
    except Exception:
        poster = ""
    return src, poster or ""


def _control_room_sparks(now, limit=240):
    """Active Sparks only, one box per vendor.

    Expired Sparks are dropped here rather than in the template: the control
    room is a moderation surface, so a Spark that already left the strip is
    not something an admin can act on. Grouping by vendor keeps a store with
    ten Sparks in one box instead of ten near-identical rows.
    """
    rows = query_db(
        """SELECT s.id, s.vendor_id, s.media_url, s.media_type, s.caption, s.created_at, s.expires_at,
                  s.text_background, s.text_color, s.text_font, s.badge_tier,
                  COALESCE(s.is_official, 0) AS is_official,
                  COALESCE(s.view_count, 0) AS view_count,
                  u.username, u.company_name, u.company_logo, u.role AS vendor_role,
                  (SELECT COUNT(*) FROM spark_likes l WHERE l.spark_id = s.id) AS likes,
                  (SELECT COUNT(*) FROM spark_comments c WHERE c.spark_id = s.id) AS comments
           FROM sparks s JOIN users u ON u.id = s.vendor_id
           ORDER BY s.created_at DESC LIMIT ?""",
        (limit,),
    ) or []
    try:
        badge_map = _core.spark_badge_map() or {}
    except Exception:
        badge_map = {}
        logger.warning("Spark badges unavailable in the control room", exc_info=True)

    vendors = {}
    for row in rows:
        item = dict(row)
        expires = _core._moderation_dt(item.get("expires_at"))
        if expires and expires <= now:
            continue  # Expired Sparks never reach the control room.
        username = (item.get("username") or "").strip()
        role = (item.get("vendor_role") or "").strip().lower()
        is_official = (
            bool(int(item.get("is_official") or 0))
            or role in ("admin", "super admin")
            or username.lower() == "bizhub_official"
        )
        item["is_official"] = is_official
        vendor_id = int(item.get("vendor_id") or 0)
        group = vendors.get(vendor_id)
        if group is None:
            logo = item.get("company_logo") or ""
            if is_official:
                logo = "/static/uploads/bizhub-app-icon.png"
            elif logo:
                try:
                    logo = _core.product_image_url(logo, 96, watermark=False)
                except Exception:
                    logo = item.get("company_logo") or ""
            group = {
                "vendor_id": vendor_id,
                "vendor_name": _core._spark_vendor_name(item),
                "username": username,
                "company_logo": logo,
                "vendor_role": role,
                "is_official": is_official,
                "badge": badge_map.get(username),
                "spark_count": 0,
                "views": 0,
                "likes": 0,
                "comments": 0,
                "latest_label": _core._moderation_label(item.get("created_at")),
                "latest_at": item.get("created_at") or "",
                "sparks": [],
            }
            vendors[vendor_id] = group
        media_type = (item.get("media_type") or "").lower()
        src, poster = _control_room_spark_media(item)
        spark = {
            "id": int(item["id"]),
            "kind": {"text": "Text", "video": "Video", "image": "Picture"}.get(media_type, "Picture"),
            "media_type": media_type,
            "caption": item.get("caption") or "",
            "text_background": item.get("text_background") or "#1F2C34",
            "text_color": item.get("text_color") or "#FFFFFF",
            "text_font": item.get("text_font") or "bold",
            "src": src,
            "poster": poster,
            "is_video": media_type == "video",
            "is_text": media_type == "text",
            "is_official": is_official,
            "view_count": int(item.get("view_count") or 0),
            "likes": int(item.get("likes") or 0),
            "comments": int(item.get("comments") or 0),
            "published_label": _core._moderation_label(item.get("created_at")),
            "published_short": _control_room_short_age(item.get("created_at"), now),
            "expires_label": _core._moderation_label(item.get("expires_at")),
            "expires_in_label": _control_room_expiry_label(expires, now),
        }
        group["sparks"].append(spark)
        group["spark_count"] += 1
        group["views"] += spark["view_count"]
        group["likes"] += spark["likes"]
        group["comments"] += spark["comments"]
        if is_official:
            group["is_official"] = True
    groups = list(vendors.values())
    # BizHub Official leads; every other box keeps the freshest-Spark order the
    # query already produced (sort is stable).
    groups.sort(key=lambda group: 0 if group["is_official"] else 1)
    return groups


def _control_room_replays(limit=60):
    rows = query_db(
        """SELECT l.id, l.vendor_id, l.title, l.started_at, l.ended_at, l.ends_at,
                  l.replay_url, l.replay_status, l.moderation_state, l.end_reason,
                  u.username, u.company_name, u.company_logo
           FROM live_sessions l JOIN users u ON u.id = l.vendor_id
           WHERE l.status != 'live' AND l.replay_url IS NOT NULL
             AND l.replay_status IN ('ready', 'removed')
           ORDER BY COALESCE(l.ended_at, l.ends_at) DESC LIMIT ?""",
        (limit,),
    ) or []
    replays = []
    try:
        badge_map = _core.spark_badge_map() or {}
    except Exception:
        badge_map = {}
    for row in rows:
        item = dict(row)
        item["vendor_name"] = item.get("company_name") or item.get("username") or "Vendor"
        item["badge"] = badge_map.get((item.get("username") or "").strip())
        item["ended_label"] = _core._moderation_label(item.get("ended_at") or item.get("ends_at"))
        item["duration_label"] = _control_room_duration_label(
            item.get("started_at"), item.get("ended_at") or item.get("ends_at")
        )
        # A taken-down replay keeps its file, so the admin can put it back.
        item["is_removed"] = (item.get("replay_status") or "") == "removed"
        replays.append(item)
    return replays


def _control_room_blocks(now, limit=60):
    rows = query_db(
        """SELECT b.*, u.username, u.company_name, u.company_logo, u.role
           FROM publishing_blocks b JOIN users u ON u.id = b.user_id
           WHERE b.lifted_at IS NULL
           ORDER BY b.id DESC LIMIT ?""",
        (limit,),
    ) or []
    blocks = []
    for row in rows:
        item = dict(row)
        item["vendor_name"] = item.get("company_name") or item.get("username") or "User"
        # publishing_blocks keys on user_id; the control room groups by vendor,
        # so expose the same id under the name every other row uses.
        item["vendor_id"] = item.get("user_id")
        item["scope_label"] = _core.PUBLISHING_BLOCK_SCOPES.get(item.get("scope") or "both", "Sparks and live")
        item["blocked_label"] = _core._moderation_label(item.get("created_at"))
        expires = _core._moderation_dt(item.get("expires_at"))
        item["expires_label"] = _core._moderation_label(item.get("expires_at")) if expires else "Permanent"
        item["is_expired"] = bool(expires and expires <= now)
        blocks.append(item)
    return blocks


def _control_room_activity(limit=30):
    placeholders = ",".join("?" for _ in CONTROL_ROOM_ACTIVITY_ACTIONS)
    rows = query_db(
        "SELECT admin_username, action, target_username, details, created_at "
        "FROM admin_audit_log WHERE action IN (" + placeholders + ") "
        "ORDER BY id DESC LIMIT ?",
        tuple(CONTROL_ROOM_ACTIVITY_ACTIONS) + (limit,),
    ) or []
    activity = []
    for row in rows:
        item = dict(row)
        item["when_label"] = _core._moderation_label(item.get("created_at"))
        activity.append(item)
    return activity


def admin_sparks_live_snapshot():
    """Everything the control room renders, in one dict."""
    _core._ensure_moderation_schema()
    now = datetime.now(timezone.utc)
    lives = _control_room_lives(now)
    spark_vendors = _control_room_sparks(now)
    spark_total = sum(vendor["spark_count"] for vendor in spark_vendors)
    # Flat id -> Spark map for the full-screen viewer, so tapping a tile never
    # needs a second round trip.
    spark_viewer = {}
    for vendor in spark_vendors:
        for spark in vendor["sparks"]:
            entry = dict(spark)
            entry.update({
                "vendor_id": vendor["vendor_id"],
                "vendor_name": vendor["vendor_name"],
                "username": vendor["username"],
                "logo": vendor["company_logo"],
                "badge": vendor["badge"],
            })
            spark_viewer[str(spark["id"])] = entry
    # The Sparks tab opens on people, so the uploader sheet needs the identity
    # and the numbers without a second round trip.
    spark_vendors_index = {}
    for vendor in spark_vendors:
        spark_vendors_index[str(vendor["vendor_id"])] = {
            "vendor_id": vendor["vendor_id"],
            "name": vendor["vendor_name"],
            "username": vendor["username"],
            "logo": vendor["company_logo"],
            "badge": vendor["badge"],
            "is_official": vendor["is_official"],
            "spark_count": vendor["spark_count"],
            "views": vendor["views"],
            "likes": vendor["likes"],
            "comments": vendor["comments"],
        }
    replays = _control_room_replays()
    blocks = _control_room_blocks(now)
    activity = _control_room_activity()
    live_now = [live for live in lives if live["is_live"]]
    return {
        "generated_at": now.isoformat(),
        "generated_label": now.strftime("%d %b %Y, %I:%M:%S %p"),
        "lives": lives,
        "live_now": live_now,
        "sparks": spark_vendors,
        "spark_total": spark_total,
        "spark_viewer": spark_viewer,
        "spark_vendors": spark_vendors_index,
        "replays": replays,
        "blocks": blocks,
        "activity": activity,
        "stats": {
            "lives_now": len(live_now),
            "live_viewers": sum(int(live.get("viewers") or 0) for live in live_now),
            "sparks_now": spark_total,
            "spark_vendors": len(spark_vendors),
            "replays": len(replays),
            "blocked": len([block for block in blocks if not block["is_expired"]]),
        },
        "reasons": list(_core.LIVE_END_REASONS),
        "scopes": _core.PUBLISHING_BLOCK_SCOPES,
        "durations": {key: value[0] for key, value in _core.PUBLISHING_BLOCK_DURATIONS.items()},
    }


@app.route("/admin/sparks-live")
def admin_sparks_live_room():
    """Shareable entry point for the control room section of the dashboard."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    return redirect(url_for("admin_dashboard") + "#sparks-live-control")


def _control_room_light():
    """Counters only — the shape the 30-second poll actually needs.

    The full snapshot joins every Spark to its likes and comments and builds a
    media map for the viewer. That is the right shape for the first paint and
    the wrong shape for a phone that only wants to know whether a number moved.
    """
    _core._ensure_moderation_schema()
    now = datetime.now(timezone.utc)
    lives = _control_room_lives(now)
    live_now = [live for live in lives if live["is_live"]]

    active_sparks = 0
    for row in query_db("SELECT expires_at FROM sparks") or []:
        expires = _core._moderation_dt(row["expires_at"])
        if not expires or expires > now:
            active_sparks += 1

    replay_row = query_db(
        "SELECT COUNT(*) AS n FROM live_sessions WHERE status != 'live' "
        "AND replay_url IS NOT NULL AND replay_status IN ('ready', 'removed')",
        one=True,
    )
    replays = min(int(replay_row["n"] or 0), 60) if replay_row else 0

    blocked = 0
    for row in query_db("SELECT expires_at FROM publishing_blocks WHERE lifted_at IS NULL") or []:
        expires = _core._moderation_dt(row["expires_at"])
        if not expires or expires > now:
            blocked += 1

    return {
        "generated_label": now.strftime("%d %b %Y, %I:%M:%S %p"),
        "stats": {
            "lives_now": len(live_now),
            "live_viewers": sum(int(live.get("viewers") or 0) for live in live_now),
            "sparks_now": active_sparks,
            "replays": replays,
            "blocked": blocked,
        },
        "live_now": [{"id": live["id"], "viewers": live.get("viewers")} for live in live_now],
    }


@app.route("/api/admin/sparks-live/overview")
def admin_sparks_live_overview():
    """Auto-refresh feed for the control room.

    ``?light=1`` returns counters and live viewer numbers only. The room polls
    that shape, so a phone never re-downloads every Spark, its media URLs and
    the audit trail just to keep six numbers honest.
    """
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    try:
        if request.args.get("light") == "1":
            payload = {"success": True}
            payload.update(_control_room_light())
            return jsonify(payload)
        snapshot = admin_sparks_live_snapshot()
    except Exception:
        logger.exception("Could not build the Sparks & Live control room snapshot")
        return jsonify({"success": False, "error": "The control room could not be refreshed."}), 500
    payload = {"success": True}
    payload.update(snapshot)
    return jsonify(payload)


def _control_room_reason():
    reason = (request.form.get("reason") or "").strip()
    note = (request.form.get("note") or "").strip()
    if reason.lower().startswith("other"):
        reason = note or "Policy violation"
    return reason or "Policy violation", note


@app.route("/admin/sparks-live/live/<int:live_id>/end", methods=["POST"])
def admin_control_end_live(live_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    reason, note = _control_room_reason()
    live = _core.end_live_by_admin(live_id, reason, note, session.get("admin_username", "admin"))
    if not live:
        return _admin_action_response(False, "That live session no longer exists.", 404, anchor="sparks-live-control")
    return _admin_action_response(
        True,
        "Live ended. The vendor was told why by in-app alert, push and email.",
        anchor="sparks-live-control",
        live_id=live_id,
    )


@app.route("/admin/sparks-live/live/<int:live_id>/replay/takedown", methods=["POST"])
def admin_control_take_down_replay(live_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    reason, note = _control_room_reason()
    live = _core.take_down_live_replay(live_id, reason, note, session.get("admin_username", "admin"))
    if not live:
        return _admin_action_response(False, "That recorded live no longer exists.", 404, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Replay removed from the public replay zone.", anchor="sparks-live-control", live_id=live_id
    )


@app.route("/admin/sparks-live/live/<int:live_id>/delete", methods=["POST"])
def admin_control_delete_live(live_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    reason, note = _control_room_reason()
    live = _core.delete_live_session(live_id, reason, note, session.get("admin_username", "admin"))
    if not live:
        return _admin_action_response(False, "That recorded live no longer exists.", 404, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Recorded live deleted.", anchor="sparks-live-control", live_id=live_id
    )


@app.route("/admin/sparks-live/spark/<int:spark_id>/delete", methods=["POST"])
def admin_control_delete_spark(spark_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    reason, note = _control_room_reason()
    spark = _core.delete_spark_by_admin(spark_id, reason, note, session.get("admin_username", "admin"))
    if not spark:
        return _admin_action_response(False, "That Spark no longer exists.", 404, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Spark deleted. It is in the recycle bin if you need it back.",
        anchor="sparks-live-control", spark_id=spark_id
    )


@app.route("/admin/sparks-live/sparks/bulk-delete", methods=["POST"])
def admin_control_bulk_delete_sparks():
    if not is_admin():
        return redirect(url_for("admin_login"))
    raw = request.form.get("spark_ids") or ""
    ids = []
    for chunk in str(raw).replace(" ", "").split(","):
        if chunk.isdigit():
            ids.append(int(chunk))
    ids = ids[:60]
    if not ids:
        return _admin_action_response(False, "Select at least one Spark first.", 400, anchor="sparks-live-control")
    reason, note = _control_room_reason()
    removed = 0
    for spark_id in ids:
        try:
            if _core.delete_spark_by_admin(spark_id, reason, note, session.get("admin_username", "admin")):
                removed += 1
        except Exception:
            logger.warning("Bulk Spark delete skipped #%s", spark_id, exc_info=True)
    if not removed:
        return _admin_action_response(False, "None of those Sparks could be deleted.", 400, anchor="sparks-live-control")
    return _admin_action_response(
        True, "%d Spark%s deleted." % (removed, "" if removed == 1 else "s"),
        anchor="sparks-live-control", removed=removed,
    )


@app.route("/admin/sparks-live/block", methods=["POST"])
def admin_control_block_publisher():
    if not is_admin():
        return redirect(url_for("admin_login"))
    raw_user = (request.form.get("user_id") or "").strip()
    username = (request.form.get("username") or "").strip()
    user = None
    if raw_user.isdigit():
        user = query_db("SELECT * FROM users WHERE id = ?", (int(raw_user),), one=True)
    if not user and username:
        user = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)
    if not user:
        return _admin_action_response(False, "Choose the vendor you want to block.", 400, anchor="sparks-live-control")
    scope = (request.form.get("scope") or "both").strip().lower()
    if scope not in _core.PUBLISHING_BLOCK_SCOPES:
        scope = "both"
    duration = (request.form.get("duration") or "7d").strip().lower()
    if duration not in _core.PUBLISHING_BLOCK_DURATIONS:
        duration = "7d"
    reason, note = _control_room_reason()
    block, duration_label = _core.create_publishing_block(
        user["id"], scope, reason, note, session.get("admin_username", "admin"), duration
    )
    _core._moderation_audit(
        session.get("admin_username", "admin"), "Publishing blocked", user["id"],
        "%s blocked from %s for %s. Reason: %s%s" % (
            user.get("username"), _core.PUBLISHING_BLOCK_SCOPES.get(scope, scope),
            duration_label, reason, (" - " + note) if note else ""
        ),
    )
    _core.notify_publishing_block(user, block, "spark" if scope == "spark" else "live")
    return _admin_action_response(
        True,
        "%s can no longer %s (%s)." % (
            user.get("company_name") or user.get("username"),
            "publish Sparks" if scope == "spark" else ("go live" if scope == "live" else "publish Sparks or go live"),
            duration_label,
        ),
        anchor="sparks-live-control",
        block_id=block["id"] if block else None,
    )


@app.route("/admin/sparks-live/block/<int:block_id>/lift", methods=["POST"])
def admin_control_lift_block(block_id):
    if not is_admin():
        return redirect(url_for("admin_login"))
    block = _core.lift_publishing_block(block_id, session.get("admin_username", "admin"))
    if not block:
        return _admin_action_response(False, "That block no longer exists.", 404, anchor="sparks-live-control")
    user = query_db("SELECT * FROM users WHERE id = ?", (int(block["user_id"]),), one=True)
    _core._moderation_audit(
        session.get("admin_username", "admin"), "Publishing block lifted", block["user_id"],
        "Publishing block #%s lifted for %s." % (block_id, (user or {}).get("username") or block["user_id"]),
    )
    if user:
        try:
            create_notification(
                user["id"], "announcement", "You can publish again",
                "The BizHub team lifted your publishing restriction. You can publish Sparks and go live again."
                + "\n\n" + _core.review_team_signature(session.get("admin_username")),
                "/notifications", channels=("inapp", "push", "email"),
            )
        except Exception:
            logger.warning("Could not notify user %s about the lifted block", user.get("id"), exc_info=True)
    return _admin_action_response(True, "Publishing block lifted.", anchor="sparks-live-control")


@app.route("/admin/sparks-live/warn", methods=["POST"])
def admin_control_warn_vendor():
    """A formal warning that stops nothing but is on the record."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    raw_user = (request.form.get("user_id") or "").strip()
    user = query_db("SELECT * FROM users WHERE id = ?", (int(raw_user),), one=True) if raw_user.isdigit() else None
    if not user:
        return _admin_action_response(False, "Choose the vendor you want to warn.", 400, anchor="sparks-live-control")
    reason, note = _control_room_reason()
    message = "The BizHub team reviewed your Sparks and live content. Reason: %s." % reason
    if note:
        message += " %s" % note
    message += " This is a formal warning. Repeat issues can stop you publishing Sparks or going live."
    message += "\n\n" + _core.review_team_signature(session.get("admin_username"))
    try:
        create_notification(
            user["id"], "announcement", "Formal warning from BizHub",
            message, "/notifications", channels=("inapp", "push", "email"),
        )
    except Exception:
        logger.warning("Could not send the warning to user %s", user.get("id"), exc_info=True)
    _core._moderation_audit(
        session.get("admin_username", "admin"), "Vendor warned", user["id"],
        "Warning sent to %s. Reason: %s%s" % (
            user.get("username"), reason, (" - " + note) if note else ""
        ),
    )
    return _admin_action_response(
        True, "Warning sent to %s." % (user.get("company_name") or user.get("username")),
        anchor="sparks-live-control",
    )

# --------------------------------------------------------------------------
# Listing review desk
# One card per vendor, every listing inside it, and a decision that reaches
# the vendor on in-app, push, email and SMS.
# --------------------------------------------------------------------------
@app.route("/admin/listings")
def admin_listing_review_room():
    """Shareable entry point for the listing review desk."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    return redirect(url_for("admin_dashboard") + "#listing-review")


@app.route("/api/admin/listings/overview")
def admin_listing_review_overview():
    """Live feed for the review desk: grouped vendors, counts and the strip.

    ``?light=1`` returns the counters, the new-listing strip and a compact
    vendor index, and nothing else. The desk polls that shape, so a phone
    never re-downloads every listing description just to keep a badge honest.
    """
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    from flask import request
    try:
        snapshot = _core.listing_review_snapshot()
    except Exception:
        logger.exception("Could not build the listing review snapshot")
        return jsonify({"success": False, "error": "The review desk could not be refreshed."}), 500
    if request.args.get("light"):
        return jsonify({
            "success": True,
            "generated_label": snapshot.get("generated_label", ""),
            "stats": snapshot.get("stats", {}),
            "feed": snapshot.get("feed", []),
            "vendors_pending": snapshot.get("vendors_pending", 0),
            "total_listings": snapshot.get("total_listings", 0),
            "reported_listings": snapshot.get("reported_listings", 0),
            "vendor_index": [
                {
                    "id": group.get("vendor_id"),
                    "name": group.get("vendor_name"),
                    "handle": group.get("username"),
                    "status": group.get("account_status"),
                    "pending": group.get("pending_count", 0),
                    "reported": (group.get("reported_count", 0) or 0) + (group.get("open_reports", 0) or 0),
                    "hidden": group.get("hidden_count", 0),
                    "total": group.get("total_count", 0),
                }
                for group in snapshot.get("vendors", [])
            ],
        })
    payload = {"success": True}
    payload.update(snapshot)
    return jsonify(payload)


@app.route("/admin/listings/<int:product_id>/history")
def admin_listing_review_history(product_id):
    """The audit trail for one listing."""
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    try:
        events = _core.listing_review_events(product_id)
    except Exception:
        logger.exception("Could not read the review history for listing #%s", product_id)
        return jsonify({"success": False, "error": "That history could not be loaded."}), 500
    return jsonify({"success": True, "events": events})


def _listing_review_decision():
    """Read the action, reason and note from a review form."""
    action = (request.form.get("action") or "").strip().lower()
    reason = (request.form.get("reason") or "").strip()
    note = (request.form.get("note") or "").strip()
    if reason.lower().startswith("other"):
        reason = note or "Policy violation"
    return action, reason, note


@app.route("/admin/listings/<int:product_id>/review", methods=["POST"])
def admin_listing_review_action(product_id):
    """Approve, flag, hide, remove or restore one listing."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    action, reason, note = _listing_review_decision()
    if action not in _core.LISTING_REVIEW_STATES:
        return _admin_action_response(
            False, "Choose what to do with this listing.", 400, anchor="listing-review"
        )
    product, error = _core.set_listing_review_state(
        product_id, action, reason, note, session.get("admin_username", "admin")
    )
    if error:
        return _admin_action_response(False, error, 404, anchor="listing-review")
    label = _core.LISTING_REVIEW_STATES.get(action, action)
    return _admin_action_response(
        True,
        "\"%s\" is now %s. The vendor was told by in-app alert, push, email and SMS." % (
            product.get("title") or "Listing", label.lower()
        ),
        anchor="listing-review",
        product_id=product_id,
        state=action,
    )


@app.route("/admin/listings/vendor/<int:vendor_id>/review", methods=["POST"])
def admin_listing_review_vendor_action(vendor_id):
    """Apply one decision to every waiting listing from a single vendor."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    action, reason, note = _listing_review_decision()
    if action not in _core.LISTING_REVIEW_STATES:
        return _admin_action_response(
            False, "Choose what to do with these listings.", 400, anchor="listing-review"
        )
    vendor = query_db("SELECT * FROM users WHERE id = ?", (int(vendor_id),), one=True)
    if not vendor:
        return _admin_action_response(
            False, "That vendor account no longer exists.", 404, anchor="listing-review"
        )
    scope = (request.form.get("scope") or "pending").strip().lower()
    if scope == "all":
        rows = query_db(
            "SELECT id AS product_id FROM products WHERE seller = ? ORDER BY id DESC LIMIT 200",
            (vendor.get("username"),),
        ) or []
    else:
        rows = query_db(
            """SELECT r.product_id FROM listing_reviews r
               WHERE r.vendor_id = ? AND r.state = 'pending' ORDER BY r.id DESC LIMIT 60""",
            (int(vendor_id),),
        ) or []
    if not rows:
        return _admin_action_response(
            False, "Nothing is waiting for review from this vendor.", 400, anchor="listing-review"
        )
    done = 0
    for row in rows:
        try:
            product, error = _core.set_listing_review_state(
                row["product_id"], action, reason, note, session.get("admin_username", "admin")
            )
            if not error:
                done += 1
        except Exception:
            logger.warning(
                "Bulk listing review skipped #%s", row.get("product_id"), exc_info=True
            )
    if not done:
        return _admin_action_response(
            False, "None of those listings could be updated.", 400, anchor="listing-review"
        )
    label = _core.LISTING_REVIEW_STATES.get(action, action)
    return _admin_action_response(
        True,
        "%d listing%s from %s %s now %s. The vendor was notified on every channel." % (
            done, "" if done == 1 else "s",
            vendor.get("company_name") or vendor.get("username"),
            "is" if done == 1 else "are", label.lower(),
        ),
        anchor="listing-review",
        vendor_id=vendor_id,
        state=action,
        updated=done,
    )


@app.route("/admin/listings/vendor/<int:vendor_id>/message", methods=["POST"])
def admin_listing_review_message_vendor(vendor_id):
    """Send the vendor a plain note without changing any listing."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    vendor = query_db("SELECT * FROM users WHERE id = ?", (int(vendor_id),), one=True)
    if not vendor:
        return _admin_action_response(
            False, "That vendor account no longer exists.", 404, anchor="listing-review"
        )
    message = (request.form.get("message") or "").strip()[:900]
    if not message:
        return _admin_action_response(
            False, "Write the message you want the vendor to read.", 400, anchor="listing-review"
        )
    # The note is signed the same way a decision is, so a plain message still
    # tells the vendor who sent it and where to take a complaint.
    signed = message + "\n\n" + _core.review_team_signature(session.get("admin_username"))
    try:
        create_notification(
            vendor["id"], "listing", "Message from the BizHub review team",
            signed, "/notifications", channels=("inapp", "push", "email", "sms"),
        )
    except Exception:
        logger.warning("Could not message vendor %s", vendor.get("id"), exc_info=True)
        return _admin_action_response(
            False, "The message could not be sent. Try again.", 500, anchor="listing-review"
        )
    _core._moderation_audit(
        session.get("admin_username", "admin"), "Listing note sent", vendor["id"],
        "Review desk message to %s: %s" % (vendor.get("username"), message[:200]),
    )
    return _admin_action_response(
        True, "Message sent to %s." % (vendor.get("company_name") or vendor.get("username")),
        anchor="listing-review",
    )


# --------------------------------------------------------------------------
# Activity log
# One readable history of every moderation action and every admin note.
# --------------------------------------------------------------------------
@app.route("/api/admin/activity")
def admin_activity_feed():
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    group = (request.args.get("group") or "all").strip().lower()
    actor = (request.args.get("actor") or "").strip()
    search = (request.args.get("q") or "").strip()
    try:
        limit = max(20, min(int(request.args.get("limit") or 200), 400))
    except (TypeError, ValueError):
        limit = 200
    try:
        entries = _core.activity_log_entries(group=group, actor=actor, search=search, limit=limit)
        counts = _core.activity_log_counts()
        actors = _core.activity_log_actors()
    except Exception:
        logger.exception("Could not read the admin activity log")
        return jsonify({"success": False, "error": "The activity log could not be loaded."}), 500
    return jsonify({
        "success": True,
        "entries": entries,
        "counts": counts,
        "actors": actors,
        "groups": _core.ACTIVITY_ACTION_GROUPS,
    })


@app.route("/admin/activity/note", methods=["POST"])
def admin_activity_note():
    """Write a free-text admin note into the same log as the actions."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    note = (request.form.get("note") or "").strip()[:900]
    if not note:
        return _admin_action_response(
            False, "Write the note before saving it.", 400, anchor="activity-log"
        )
    target_label = (request.form.get("target_label") or "").strip()[:180]
    target_type = (request.form.get("target_type") or "note").strip()[:40]
    target_id = request.form.get("target_id") or None
    ok = _core.log_admin_activity(
        "Admin note", target_type=target_type, target_id=target_id,
        target_label=target_label or "General note", detail=note, note=note,
        actor=session.get("admin_username", "admin"), group="note",
    )
    if not ok:
        return _admin_action_response(
            False, "The note could not be saved. Try again.", 500, anchor="activity-log"
        )
    return _admin_action_response(
        True, "Note saved to the activity log.", anchor="activity-log"
    )


# --------------------------------------------------------------------------
# Store-level moderation
# A reported store or kitchen is dealt with as a whole, not item by item.
# --------------------------------------------------------------------------
@app.route("/admin/listings/vendor/<int:vendor_id>/suspend", methods=["POST"])
def admin_suspend_vendor_store(vendor_id):
    """Suspend a store and take every one of its listings off the shelf."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    vendor = query_db("SELECT * FROM users WHERE id = ?", (int(vendor_id),), one=True)
    if not vendor:
        return _admin_action_response(
            False, "That vendor account no longer exists.", 404, anchor="listing-review"
        )
    reason = (request.form.get("reason") or "").strip()[:180] or "Policy violation"
    note = (request.form.get("note") or "").strip()[:600]
    admin_name = session.get("admin_username", "admin")
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "UPDATE users SET account_status = 'Suspended', enforcement_reason = ?, suspended_until = NULL "
        "WHERE id = ?",
        (note or reason, int(vendor_id)),
    )
    try:
        query_db(
            "INSERT INTO enforcement_actions (user_id, action, reason, created_at) VALUES (?,?,?,?)",
            (int(vendor_id), "Suspended", note or reason, now),
        )
    except Exception:
        logger.warning("Could not record the suspension for vendor %s", vendor_id, exc_info=True)
    hidden = 0
    for row in query_db(
        "SELECT id FROM products WHERE seller = ? ORDER BY id DESC LIMIT 300",
        (vendor.get("username"),),
    ) or []:
        try:
            _, error = _core.set_listing_review_state(
                row["id"], "hidden", reason, note, admin_name
            )
            if not error:
                hidden += 1
        except Exception:
            logger.warning("Could not hide listing #%s on suspension", row.get("id"), exc_info=True)
    try:
        notify_account_enforcement(int(vendor_id), "Suspended", note or reason)
    except Exception:
        logger.warning("Could not notify vendor %s of the suspension", vendor_id, exc_info=True)
    _core.log_admin_activity(
        "Store suspended", target_type="vendor", target_id=vendor_id,
        target_label=vendor.get("company_name") or vendor.get("username"),
        detail="Suspended the store and hid %d listing(s). Reason: %s" % (hidden, reason),
        note=note, actor=admin_name, group="account",
    )
    return _admin_action_response(
        True,
        "%s is suspended and %d listing%s came off the shelf. The vendor was notified." % (
            vendor.get("company_name") or vendor.get("username"),
            hidden, "" if hidden == 1 else "s",
        ),
        anchor="listing-review",
    )


@app.route("/admin/listings/vendor/<int:vendor_id>/reinstate", methods=["POST"])
def admin_reinstate_vendor_store(vendor_id):
    """Lift a suspension and put the store's listings back on the shelf."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    vendor = query_db("SELECT * FROM users WHERE id = ?", (int(vendor_id),), one=True)
    if not vendor:
        return _admin_action_response(
            False, "That vendor account no longer exists.", 404, anchor="listing-review"
        )
    note = (request.form.get("note") or "").strip()[:600]
    admin_name = session.get("admin_username", "admin")
    query_db(
        "UPDATE users SET account_status = 'Active', enforcement_reason = NULL, suspended_until = NULL "
        "WHERE id = ?",
        (int(vendor_id),),
    )
    restored = 0
    for row in query_db(
        "SELECT id FROM products WHERE seller = ? ORDER BY id DESC LIMIT 300",
        (vendor.get("username"),),
    ) or []:
        try:
            _, error = _core.set_listing_review_state(
                row["id"], "approved", "Store reinstated", note, admin_name
            )
            if not error:
                restored += 1
        except Exception:
            logger.warning("Could not restore listing #%s", row.get("id"), exc_info=True)
    try:
        create_notification(
            int(vendor_id), "announcement", "Your store is back on BizHub",
            (note or "Your store has been reinstated. Your listings are visible again.")
            + "\n\n" + _core.review_team_signature(admin_name),
            "/vendor/dashboard", channels=("inapp", "push", "email", "sms"),
        )
    except Exception:
        logger.warning("Could not notify vendor %s of the reinstatement", vendor_id, exc_info=True)
    _core.log_admin_activity(
        "Store reinstated", target_type="vendor", target_id=vendor_id,
        target_label=vendor.get("company_name") or vendor.get("username"),
        detail="Reinstated the store and restored %d listing(s)." % restored,
        note=note, actor=admin_name, group="account",
    )
    return _admin_action_response(
        True,
        "%s is active again and %d listing%s are back on the shelf." % (
            vendor.get("company_name") or vendor.get("username"),
            restored, "" if restored == 1 else "s",
        ),
        anchor="listing-review",
    )

# ==========================================================================
# Moderation detail, recycle bin and warnings
# --------------------------------------------------------------------------
# The count boxes on both desks used to be dead numbers. Each one now opens a
# modal that answers three questions: what exactly is behind this number, when
# did it happen, and what can I do about it from here.
# ==========================================================================

def _incident_listing_actions(listing):
    """Buttons offered on one listing inside the detail modal."""
    actions = []
    state = (listing.get("state") or "").lower()
    if state in ("flagged", "hidden", "removed"):
        actions.append({
            "label": "Restore",
            "tone": "primary",
            "url": "/admin/listings/%d/review" % int(listing["id"]),
            "payload": {"action": "approved", "reason": "Restored by the team"},
        })
    actions.append({
        "label": "Warn",
        "tone": "ghost",
        "kind": "warn",
        "target_type": "listing",
        "target_id": int(listing["id"]),
        "target_label": listing.get("title") or "",
        "vendor": listing.get("vendor_name") or "",
    })
    if state == "hidden":
        actions.append({
            "label": "Remove",
            "tone": "danger",
            "url": "/admin/listings/%d/review" % int(listing["id"]),
            "payload": {"action": "removed", "reason": "Removed by the team"},
        })
    return actions


def _incident_feed(scope, bucket, limit=80):
    """Everything behind one count box, with the detail an admin needs."""
    scope = (scope or "listings").strip().lower()
    bucket = (bucket or "").strip().lower()
    items = []
    summary = ""
    if scope == "listings":
        snapshot = _core.listing_review_snapshot()
        groups = snapshot.get("vendors", []) or []
        if bucket == "vendors":
            for group in groups:
                if not group.get("pending_count"):
                    continue
                items.append({
                    "id": group.get("vendor_id"),
                    "headline": group.get("vendor_name") or "Vendor",
                    "vendor": group.get("vendor_name") or "Vendor",
                    "vendor_id": group.get("vendor_id"),
                    "when_label": group.get("latest_short") or "",
                    "detail": "%d waiting · %d total · %d hidden · %d reported" % (
                        group.get("pending_count") or 0, group.get("total_count") or 0,
                        group.get("hidden_count") or 0,
                        (group.get("reported_count") or 0) + (group.get("open_reports") or 0),
                    ),
                    "reason": group.get("report_reasons") or "",
                    "state": "pending",
                    "state_label": "Vendors waiting",
                    "target_type": "vendor",
                    "target_id": group.get("vendor_id"),
                    "actions": [{
                        "label": "Open store", "tone": "ghost", "kind": "jump",
                        "vendor_id": group.get("vendor_id"),
                    }],
                })
            summary = "%d store%s with listings waiting for a decision." % (
                len(items), "" if len(items) == 1 else "s"
            )
        else:
            for group in groups:
                for listing in group.get("listings", []) or []:
                    if (listing.get("state") or "") != bucket:
                        continue
                    detail = "GH₵%.2f · %s · %d in stock · %d views" % (
                        float(listing.get("price") or 0), listing.get("category") or "Other",
                        int(listing.get("stock_quantity") or 0), int(listing.get("views") or 0),
                    )
                    items.append({
                        "id": listing.get("id"),
                        "headline": listing.get("title") or "Untitled listing",
                        "vendor": listing.get("vendor_name") or "Vendor",
                        "vendor_id": listing.get("vendor_id"),
                        "when_label": listing.get("published_label") or "",
                        "when_short": listing.get("published_short") or "",
                        "detail": detail,
                        "reason": listing.get("reason") or "",
                        "note": listing.get("note") or "",
                        "actor": listing.get("reviewed_by") or "",
                        "reviewed_label": listing.get("reviewed_label") or "",
                        "state": listing.get("state") or "",
                        "state_label": listing.get("state_label") or "",
                        "reported": bool(listing.get("reported")),
                        "report_reasons": listing.get("report_reasons") or "",
                        "target_type": "listing",
                        "target_id": listing.get("id"),
                        "actions": _incident_listing_actions(listing),
                    })
            labels = {
                "pending": "listing%s waiting for a first decision",
                "flagged": "listing%s sent back for changes",
                "hidden": "listing%s hidden from buyers",
                "removed": "listing%s removed from the catalogue",
            }
            template = labels.get(bucket, "listing%s in this state")
            summary = template % ("" if len(items) == 1 else "s")
            summary = summary[:1].upper() + summary[1:] + "."
    elif scope == "sparks":
        snapshot = admin_sparks_live_snapshot()
        if bucket in ("lives", "viewers"):
            lives = snapshot.get("live_now", []) or []
            if bucket == "viewers":
                lives = sorted(lives, key=lambda live: -int(live.get("viewers") or 0))
            for live in lives:
                items.append({
                    "id": live.get("id"),
                    "headline": live.get("title") or "Untitled live",
                    "vendor": live.get("vendor_name") or "Vendor",
                    "vendor_id": live.get("vendor_id"),
                    "when_label": live.get("started_label") or "",
                    "detail": "%s · %s · %d watching · %s" % (
                        live.get("duration_label") or "just started",
                        (live.get("stream_source") or "agora").upper(),
                        int(live.get("viewers") or 0),
                        "%d featured item(s)" % len(live.get("featured") or []),
                    ),
                    "reason": live.get("end_reason") or "",
                    "state": "live",
                    "state_label": "Live now",
                    "target_type": "live",
                    "target_id": live.get("id"),
                    "actions": [
                        {"label": "End live", "tone": "danger", "kind": "end-live",
                         "target_id": live.get("id"), "vendor": live.get("vendor_name") or ""},
                        {"label": "Warn", "tone": "ghost", "kind": "warn",
                         "target_type": "live", "target_id": live.get("id"),
                         "target_label": live.get("title") or "",
                         "vendor": live.get("vendor_name") or ""},
                        {"label": "Open", "tone": "ghost", "kind": "link",
                         "url": "/live/%s" % live.get("id")},
                    ],
                })
            summary = "%d live%s running right now, %d viewer%s watching." % (
                len(items), "" if len(items) == 1 else "s",
                sum(int(live.get("viewers") or 0) for live in lives),
                "" if sum(int(live.get("viewers") or 0) for live in lives) == 1 else "s",
            )
        elif bucket == "sparks":
            for vendor in snapshot.get("sparks", []) or []:
                for spark in vendor.get("sparks", []) or []:
                    items.append({
                        "id": spark.get("id"),
                        "headline": (spark.get("caption") or "%s Spark" % spark.get("kind"))[:120],
                        "vendor": vendor.get("vendor_name") or "Vendor",
                        "vendor_id": vendor.get("vendor_id"),
                        "when_label": spark.get("published_label") or "",
                        "when_short": spark.get("published_short") or "",
                        "detail": "%s · %d views · %d likes · %d comments · %s" % (
                            spark.get("kind") or "Spark", int(spark.get("view_count") or 0),
                            int(spark.get("likes") or 0), int(spark.get("comments") or 0),
                            spark.get("expires_in_label") or "no expiry",
                        ),
                        "state": "official" if spark.get("is_official") else "live",
                        "state_label": "Official" if spark.get("is_official") else "On the strip",
                        "target_type": "spark",
                        "target_id": spark.get("id"),
                        "actions": [
                            {"label": "Delete", "tone": "danger", "kind": "delete-spark",
                             "target_id": spark.get("id"), "vendor": vendor.get("vendor_name") or ""},
                            {"label": "Warn", "tone": "ghost", "kind": "warn",
                             "target_type": "spark", "target_id": spark.get("id"),
                             "target_label": (spark.get("caption") or "Spark")[:80],
                             "vendor": vendor.get("vendor_name") or ""},
                        ],
                    })
            summary = "%d Spark%s live on the strip." % (
                len(items), "" if len(items) == 1 else "s"
            )
        elif bucket == "replays":
            for replay in snapshot.get("replays", []) or []:
                items.append({
                    "id": replay.get("id"),
                    "headline": replay.get("title") or "Untitled live",
                    "vendor": replay.get("vendor_name") or "Vendor",
                    "vendor_id": replay.get("vendor_id"),
                    "when_label": replay.get("ended_label") or "",
                    "detail": "%s long · in the public replay zone" % (replay.get("duration_label") or "unknown"),
                    "state": "replay",
                    "state_label": "Replay ready",
                    "target_type": "live",
                    "target_id": replay.get("id"),
                    "actions": [
                        {"label": "Take down", "tone": "ghost", "kind": "takedown-replay",
                         "target_id": replay.get("id"), "vendor": replay.get("vendor_name") or ""},
                        {"label": "Delete", "tone": "danger", "kind": "delete-live",
                         "target_id": replay.get("id"), "vendor": replay.get("vendor_name") or ""},
                    ],
                })
            summary = "%d replay%s in the public zone." % (
                len(items), "" if len(items) == 1 else "s"
            )
        elif bucket == "blocked":
            for block in snapshot.get("blocks", []) or []:
                items.append({
                    "id": block.get("id"),
                    "headline": block.get("vendor_name") or "Vendor",
                    "vendor": block.get("vendor_name") or "Vendor",
                    "vendor_id": block.get("user_id"),
                    "when_label": block.get("blocked_label") or "",
                    "detail": "%s · ends %s · blocked by %s" % (
                        block.get("scope_label") or "Sparks and live",
                        block.get("expires_label") or "never",
                        block.get("blocked_by") or "admin",
                    ),
                    "reason": block.get("reason") or "",
                    "note": block.get("note") or "",
                    "state": "expired" if block.get("is_expired") else "blocked",
                    "state_label": "Expired" if block.get("is_expired") else "Blocked",
                    "target_type": "block",
                    "target_id": block.get("id"),
                    "actions": [{
                        "label": "Lift block", "tone": "primary",
                        "url": "/admin/sparks-live/block/%s/lift" % block.get("id"),
                        "payload": {},
                    }],
                })
            summary = "%d publisher%s stopped from posting." % (
                len(items), "" if len(items) == 1 else "s"
            )
        elif bucket == "warnings":
            for warning in _core.moderation_warnings_snapshot("open"):
                items.append(_warning_incident_item(warning))
            summary = "%d warning%s waiting on a vendor." % (
                len(items), "" if len(items) == 1 else "s"
            )
        elif bucket == "trash":
            for row in _core.moderation_trash_items(limit=80):
                items.append(_trash_incident_item(row))
            summary = "%d item%s in the recycle bin." % (
                len(items), "" if len(items) == 1 else "s"
            )
    if scope == "listings" and bucket == "trash":
        for row in _core.moderation_trash_items("listing", limit=80):
            items.append(_trash_incident_item(row))
        summary = "%d listing%s in the recycle bin." % (
            len(items), "" if len(items) == 1 else "s"
        )
    if scope == "listings" and bucket == "warnings":
        for warning in _core.moderation_warnings_snapshot("open"):
            if (warning.get("target_type") or "") == "listing":
                items.append(_warning_incident_item(warning))
        summary = "%d listing warning%s waiting on a vendor." % (
            len(items), "" if len(items) == 1 else "s"
        )
    return {
        "scope": scope,
        "bucket": bucket,
        "summary": summary,
        "total": len(items),
        "items": items[:limit],
    }


def _warning_incident_item(warning):
    """One warning, shaped like every other incident row."""
    return {
        "id": warning.get("id"),
        "headline": warning.get("title") or "Warning",
        "vendor": warning.get("vendor_name") or "Vendor",
        "vendor_id": warning.get("vendor_id"),
        "when_label": warning.get("issued_label") or "",
        "detail": "%s · %s · %s" % (
            warning.get("status_label") or "Open",
            warning.get("remaining_label") or "no deadline",
            ", ".join(warning.get("channels_list") or []) or "in-app only",
        ),
        "reason": warning.get("reason") or "",
        "note": warning.get("note") or "",
        "actor": warning.get("issued_by") or "",
        "state": warning.get("status") or "open",
        "state_label": warning.get("status_label") or "Open",
        "target_type": warning.get("target_type") or "",
        "target_id": warning.get("target_id"),
        "actions": [
            {"label": "Enforce now", "tone": "danger",
             "url": "/admin/moderation/warnings/%s/enforce" % warning.get("id"), "payload": {}},
            {"label": "Mark resolved", "tone": "ghost",
             "url": "/admin/moderation/warnings/%s/close" % warning.get("id"), "payload": {}},
        ],
    }


def _trash_incident_item(row):
    """One recycle-bin row, shaped like every other incident row."""
    return {
        "id": row.get("id"),
        "headline": row.get("title") or row.get("caption") or "Deleted item",
        "vendor": row.get("vendor_name") or "Vendor",
        "vendor_id": row.get("vendor_id"),
        "when_label": row.get("deleted_label") or "",
        "detail": "%s · deleted by %s" % (
            row.get("kind_label") or "Item", row.get("deleted_by") or "admin"
        ),
        "reason": row.get("reason") or "",
        "note": row.get("note") or "",
        "state": "trash",
        "state_label": row.get("kind_label") or "Deleted",
        "target_type": row.get("kind") or "",
        "target_id": row.get("target_id"),
        "actions": [
            {"label": "Restore", "tone": "primary",
             "url": "/admin/moderation/trash/%s/restore" % row.get("id"), "payload": {}},
            {"label": "Delete for good", "tone": "danger",
             "url": "/admin/moderation/trash/%s/purge" % row.get("id"), "payload": {}},
        ],
    }


@app.route("/api/admin/moderation/incidents")
def admin_moderation_incidents():
    """The detail behind one count box on either moderation desk."""
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    scope = (request.args.get("scope") or "listings").strip().lower()
    bucket = (request.args.get("bucket") or "").strip().lower()
    try:
        payload = _incident_feed(scope, bucket)
    except Exception:
        logger.exception("Could not build the moderation detail feed")
        return jsonify({"success": False, "error": "That detail could not be loaded."}), 500
    payload["success"] = True
    return jsonify(payload)


@app.route("/api/admin/moderation/warnings")
def admin_moderation_warning_list():
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    status = (request.args.get("status") or "open").strip().lower()
    try:
        warnings = _core.moderation_warnings_snapshot(status)
    except Exception:
        logger.exception("Could not read the warning queue")
        return jsonify({"success": False, "error": "The warning queue could not be loaded."}), 500
    return jsonify({"success": True, "warnings": warnings})


@app.route("/admin/moderation/trash/<int:trash_id>/restore", methods=["POST"])
def admin_moderation_trash_restore(trash_id):
    """Call a deleted Spark, recorded live or listing back."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    row, error = _core.restore_moderation_target(trash_id, session.get("admin_username", "admin"))
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    label = _core.MODERATION_TRASH_KINDS.get((row or {}).get("kind"), "Item")
    return _admin_action_response(
        True, "%s restored and live again." % label, anchor="sparks-live-control",
        trash_id=trash_id,
    )


@app.route("/admin/moderation/trash/<int:trash_id>/purge", methods=["POST"])
def admin_moderation_trash_purge(trash_id):
    """Destroy an archived item and its media for good."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    row, error = _core.purge_moderation_target(trash_id, session.get("admin_username", "admin"))
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    label = _core.MODERATION_TRASH_KINDS.get((row or {}).get("kind"), "Item")
    return _admin_action_response(
        True, "%s deleted for good." % label, anchor="sparks-live-control", trash_id=trash_id
    )


@app.route("/admin/sparks-live/live/<int:live_id>/replay/restore", methods=["POST"])
def admin_control_restore_replay(live_id):
    """Put a taken-down replay back in the public replay zone."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    note = (request.form.get("note") or "").strip()[:600]
    live, error = _core.restore_live_replay(live_id, session.get("admin_username", "admin"), note)
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Replay restored to the public replay zone.", anchor="sparks-live-control", live_id=live_id
    )


@app.route("/admin/moderation/warn", methods=["POST"])
def admin_moderation_warn():
    """Warn a vendor on every channel and start the enforcement clock."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    target_type = (request.form.get("target_type") or "").strip().lower()
    target_id = (request.form.get("target_id") or "").strip()
    reason = (request.form.get("reason") or "").strip()
    note = (request.form.get("note") or "").strip()
    grace = (request.form.get("grace") or "48h").strip().lower()
    action = (request.form.get("action") or "").strip().lower()
    channels = request.form.getlist("channels")
    if not reason:
        return _admin_action_response(
            False, "Choose the reason for the warning.", 400, anchor="sparks-live-control"
        )
    warning, error = _core.issue_moderation_warning(
        target_type, target_id, reason, note, channels, grace, action,
        session.get("admin_username", "admin"),
    )
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    sent = len((warning.get("channels") or "").split(","))
    return _admin_action_response(
        True,
        "Warning sent on %d channel%s. Deadline: %s." % (
            sent, "" if sent == 1 else "s", _core._warning_deadline_text(warning)
        ),
        anchor="sparks-live-control",
        warning_id=warning.get("id"),
    )


@app.route("/admin/moderation/warnings/<int:warning_id>/enforce", methods=["POST"])
def admin_moderation_warning_enforce(warning_id):
    """Apply the action a warning promised, without waiting for the deadline."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    note = (request.form.get("note") or "").strip()[:600]
    warning, error = _core.enforce_moderation_warning(
        warning_id, session.get("admin_username", "admin"), "", note
    )
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Warning enforced: %s." % _core._warning_action_label(
            warning.get("target_type"), warning.get("enforced_action")
        ),
        anchor="sparks-live-control", warning_id=warning_id,
    )


@app.route("/admin/moderation/warnings/<int:warning_id>/close", methods=["POST"])
def admin_moderation_warning_close(warning_id):
    """Close a warning without enforcing it."""
    if not is_admin():
        return redirect(url_for("admin_login"))
    note = (request.form.get("note") or "").strip()[:600]
    warning, error = _core.close_moderation_warning(
        warning_id, session.get("admin_username", "admin"), note, "resolved"
    )
    if error:
        return _admin_action_response(False, error, 400, anchor="sparks-live-control")
    return _admin_action_response(
        True, "Warning closed.", anchor="sparks-live-control", warning_id=warning_id
    )