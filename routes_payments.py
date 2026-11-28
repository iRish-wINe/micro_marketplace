import json

"""BizHub Market - Paystack, subscriptions and sponsorships routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403
from core import (  # noqa: F401
    _complete_live_gift_payment,
    _complete_marketplace_order_payment,
    _paystack_initialize_transaction,
    _paystack_verify_transaction,
    _sponsor_target,
    _update_live_payout_from_paystack,
)


@app.route("/sponsor/initialize", methods=["POST"])
def sponsor_initialize():
    """Create a pending sponsorship and hand the vendor to Paystack checkout."""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return jsonify({"success": False, "error": "Sign in as a vendor or kitchen to sponsor a listing."}), 401
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return jsonify({"success": False, "error": "Your vendor account could not be found."}), 401
    payload = request.get_json(silent=True) or request.form
    try:
        product_id = int(payload.get("product_id") or 0) or None
    except (TypeError, ValueError):
        product_id = None
    try:
        promotion_id = int(payload.get("promotion_id") or 0) or None
    except (TypeError, ValueError):
        promotion_id = None
    product, promotion, error = _sponsor_target(vendor, product_id, promotion_id)
    if error:
        return jsonify({"success": False, "error": error}), 400
    if not (vendor.get("email") or "").strip():
        return jsonify({"success": False, "error": "Add an email address to your account before paying."}), 400
    reference = f"SPONSOR-{uuid.uuid4().hex[:18].upper()}"
    query_db(
        """INSERT INTO sponsored_listings (vendor_id, product_id, promotion_id, amount, reference, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
        (vendor["id"], product["id"], promotion["id"] if promotion else None,
         SPONSOR_PRICE_GHS, reference, datetime.now(timezone.utc).isoformat()),
    )
    try:
        payment = _paystack_initialize_transaction(
            vendor["email"],
            SPONSOR_PRICE_GHS,
            reference,
            {
                "purpose": "sponsored_listing",
                "vendor": vendor["username"],
                "product_id": product["id"],
                "promotion_id": promotion["id"] if promotion else None,
            },
            channels=["mobile_money", "card"],
            callback_url=url_for("sponsor_callback", _external=True),
        )
    except (RuntimeError, ValueError) as exc:
        query_db("UPDATE sponsored_listings SET status = 'failed' WHERE reference = ?", (reference,))
        return jsonify({"success": False, "error": str(exc)}), 502
    authorization_url = payment.get("authorization_url")
    if not authorization_url:
        query_db("UPDATE sponsored_listings SET status = 'failed' WHERE reference = ?", (reference,))
        return jsonify({"success": False, "error": "Paystack did not return a checkout link. Please try again."}), 502
    return jsonify({
        "success": True,
        "reference": reference,
        "authorization_url": authorization_url,
        "amount": SPONSOR_PRICE_GHS,
        "days": SPONSOR_DURATION_DAYS,
    })


@app.route("/sponsor/callback")
def sponsor_callback():
    """Verify the Paystack charge and activate the featured window."""
    reference = request.args.get("reference") or request.args.get("trxref") or ""
    row = query_db("SELECT * FROM sponsored_listings WHERE reference = ?", (reference,), one=True)
    if not row:
        return redirect(url_for("featured_products_page", sponsor="missing"))
    if row.get("status") == "paid":
        return redirect(url_for("featured_products_page", sponsor="success"))
    ok, payment = _paystack_verify_transaction(reference)
    if not ok:
        query_db("UPDATE sponsored_listings SET status = 'failed' WHERE id = ?", (row["id"],))
        return redirect(url_for("featured_products_page", sponsor="failed"))
    paid_amount = float(payment.get("amount") or 0) / 100.0
    if abs(paid_amount - float(row.get("amount") or 0)) > 0.01 or (payment.get("currency") or "GHS") != "GHS":
        query_db("UPDATE sponsored_listings SET status = 'failed' WHERE id = ?", (row["id"],))
        return redirect(url_for("featured_products_page", sponsor="failed"))
    starts_at, ends_at = sponsor_window()
    query_db(
        "UPDATE sponsored_listings SET status = 'paid', starts_at = ?, ends_at = ?, paid_at = ? WHERE id = ?",
        (starts_at, ends_at, datetime.now(timezone.utc).isoformat(), row["id"]),
    )
    try:
        product = query_db("SELECT title FROM products WHERE id = ?", (row.get("product_id"),), one=True)
        create_notification(
            row["vendor_id"], "sponsorship",
            "Your featured listing is live",
            f"{product['title'] if product else 'Your listing'} is now featured in BizHub Brands for {SPONSOR_DURATION_DAYS} days.",
            url_for("featured_products_page"),
        )
    except Exception:
        logger.exception("Could not notify vendor about sponsorship")
    return redirect(url_for("featured_products_page", sponsor="success"))


@app.route("/paystack/order-callback")
def paystack_order_callback():
    reference = request.args.get("reference") or request.args.get("trxref") or ""
    if not reference:
        return redirect(url_for("home", error="Missing Paystack payment reference."))
    verified, data = _paystack_verify_transaction(reference)
    if not verified:
        return redirect(url_for("order_history", error="Payment is not confirmed. You can retry from your orders."))
    completed, order = _complete_marketplace_order_payment(reference, data)
    if not order:
        return redirect(url_for("home", error="This payment reference is not linked to a marketplace order."))
    if not completed:
        return redirect(url_for("order_history", error="Payment verification did not match the order amount or currency."))
    return redirect(url_for("order_history", success=f"Payment for order #{order['id']} confirmed."))


@app.route("/subscription")
def subscription():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    if user["role"] == "Delivery Service":
        return redirect(url_for("delivery_subscription"))
    if user["role"] not in {"Vendor", "Fast Food"}:
        return redirect(url_for("home"))
        
    payment_number = normalize_whatsapp_number(os.environ.get("BIZ_HUB_PAYMENT_WHATSAPP", ""))
    upgrade_name = (user["company_name"] or user["username"]).strip()
    
    # 👑 CLEAN UNIFORM VENDOR WHATSAPP UPGRADE MESSAGE & FULL URL ENGINE
    upgrade_message = f"Hello Biz Hub, {user['username']} of {upgrade_name} wants to upgrade to the Premium Store plan. Send account details!"
    whatsapp_upgrade_url = f"https://wa.me/{payment_number}?text={quote(upgrade_message)}"
    
       # 👑 UNBREAKABLE ROUTING VARIABLE MAPS: Synchronizes backend calculations with template rendering requirements
    receipts = query_db("SELECT * FROM subscription_receipts WHERE user_id = ? ORDER BY id DESC", (user["id"],)) or []
    
    # Check your sub status calculation properties securely
    sub_status = subscription_status(user)

    # AUTO-DOWNGRADE: if trial or subscription expired, flip plan to basic in DB
    expires = parse_subscription_expiry(user.get("subscription_expires_at"))
    is_expired = False
    if expires and expires <= datetime.now(timezone.utc):
        is_expired = True
        if user.get("plan") != "basic":
            query_db("UPDATE users SET plan='basic', upgrade_requested_at=? WHERE id=?",
                    (datetime.now(timezone.utc).isoformat(), user["id"]))
            user["plan"] = "basic"
        # force status to expired for template
        sub_status = subscription_status(user)

    is_premium_active = bool(sub_status and sub_status.get("is_premium"))
    
    return render_template("subscription.html",
                            user=user,
                            subscription=sub_status,
                            receipts=receipts,
                            payment_number=payment_number,
                            upgrade_message=upgrade_message,
                            whatsapp_upgrade_url=whatsapp_upgrade_url,
                            subscription_active=is_premium_active,
                            is_expired=is_expired, # NEW
                            user_plan="premium" if is_premium_active else "basic",
                            requested=request.args.get("requested") == "1",
                            billing_subscription=query_db("SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type='vendor' ORDER BY id DESC LIMIT 1", (user["id"],), one=True))


@app.route("/request-premium", methods=["POST"])
def request_premium():
    if "username" not in session or session.get("role") not in ["Vendor", "Fast Food", "Delivery Service"]:
        return redirect(url_for("login"))
    query_db("UPDATE users SET upgrade_requested_at = ? WHERE username = ?", (datetime.now(timezone.utc).isoformat(), session["username"]))
    return redirect(url_for("delivery_subscription" if session.get("role") == "Delivery Service" else "subscription", requested="1"))


@app.route("/subscription/receipt/<int:receipt_id>")
def subscription_receipt(receipt_id):
    if "username" not in session and not is_admin():
        return redirect(url_for("login"))
    receipt = query_db("SELECT * FROM subscription_receipts WHERE id = ?", (receipt_id,), one=True)
    if not receipt:
        return redirect(url_for("subscription"))
    current_user = query_db("SELECT id FROM users WHERE username = ?", (session.get("username"),), one=True) if session.get("username") else None
    if not is_admin() and (not current_user or receipt["user_id"] != current_user["id"]):
        return redirect(url_for("subscription"))
    return render_template("subscription_receipt.html", receipt=receipt)


@app.route("/subscription/vendor")
def vendor_subscription_page():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    return render_template("vendor_subscription_hive.html", user=user)


@app.route("/subscription/driver")
def driver_subscription_page():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True) if user else None
    return render_template("driver_subscription_hive.html", user=user, driver=driver)


@app.route("/subscription/delivery")
def delivery_subscription_page():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    return render_template("delivery_subscription_hive.html", user=user)


@app.route("/paystack/callback")
def paystack_callback():
    reference = request.args.get("reference") or request.args.get("trxref") or ""
    ok, payment, error = process_paystack_reference(reference)
    if not payment:
        return redirect(url_for("home", error=error))
    if not ok:
        if payment.get("payment_type") == "payment_link":
            link = query_db("SELECT username FROM tozots_hive_payment_links WHERE id=?", (payment.get("payment_link_id"),), one=True)
            return redirect(url_for(
                "tozots_hive_pay_link", username_or_code=link["username"] if link else payment["user_id"],
                error=error,
            ))
        return redirect(url_for("tozots_hive_home", error=error))
    if payment.get("payment_type") == "payment_link":
        link = query_db("SELECT username FROM tozots_hive_payment_links WHERE id=?", (payment.get("payment_link_id"),), one=True)
        return redirect(url_for(
            "tozots_hive_pay_link", username_or_code=link["username"] if link else payment["user_id"],
            success="Paystack payment verified and received.",
        ))
    if payment.get("payment_type") == "subscription":
        # Card and MoMo both land here. Send the member back to their plan page
        # with the one-time auto-renew question, instead of dropping them home.
        try:
            meta = json.loads(payment.get("metadata_json") or "{}")
        except Exception:
            meta = {}
        target = "delivery_subscription" if meta.get("subscriber_type") == "delivery" else "subscription"
        return redirect(url_for(
            target,
            success="Paystack subscription payment verified and activated.",
            ask_autorenew="1",
        ))
    return redirect(url_for("tozots_hive_home", success="Paystack deposit verified and added to your Hive."))


@app.route("/subscription/auto-renew-choice", methods=["POST"])
def subscription_auto_renew_choice():
    """Record the member's answer to the post-payment auto-renew question.

    Asked once after the first successful payment, for wallet and card alike.
    Saying yes keeps the plan renewing; saying no leaves it running until the
    paid period ends and then lets it lapse.
    """
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    target = "delivery_subscription" if user.get("role") == "Delivery Service" else "subscription"
    choice = (request.form.get("auto_renew") or "").strip().lower()
    try:
        from subscriptions import mark_auto_renew_prompted, set_auto_renew
    except Exception:
        return redirect(url_for(target))
    if choice in {"yes", "1", "true", "on"}:
        set_auto_renew(user["id"], True)
        mark_auto_renew_prompted(user["id"])
        return redirect(url_for(
            target,
            success="Auto-renew is on. We will charge your saved method before the plan lapses.",
        ))
    set_auto_renew(user["id"], False)
    mark_auto_renew_prompted(user["id"])
    return redirect(url_for(
        target,
        success="Auto-renew is off. Your plan runs to the end of the paid period, then lapses.",
    ))


@app.route("/paystack/webhook", methods=["POST"])
def paystack_webhook():
    signature = request.headers.get("x-paystack-signature", "")
    expected = hmac.new(PAYSTACK_SECRET.encode("utf-8"), request.get_data(), hashlib.sha512).hexdigest() if PAYSTACK_SECRET else ""
    if not signature or not expected or not hmac.compare_digest(signature, expected):
        return {"error": "Invalid Paystack signature"}, 401
    event = request.get_json(silent=True) or {}
    event_name = event.get("event", "")
    data = event.get("data") or {}
    if event_name in {"transfer.success", "transfer.failed", "transfer.reversed"}:
        transfer_reference = data.get("reference", "")
        if transfer_reference:
            _update_live_payout_from_paystack(transfer_reference, data, event_name=event_name)
        return {"status": "ok"}, 200
    if event_name == "charge.failed":
        failed_reference = data.get("reference", "")
        if failed_reference:
            query_db("UPDATE live_gifts SET status='failed' WHERE reference=? AND status='pending'", (failed_reference,))
        return {"status": "ok"}, 200
    if event_name == "refund.processed":
        refund_tx = data.get("transaction") or {}
        refund_reference = (refund_tx.get("reference") if isinstance(refund_tx, dict) else None) or data.get("reference", "")
        if refund_reference:
            refunded_gift = query_db("SELECT * FROM live_gifts WHERE reference=? AND status='completed'", (refund_reference,), one=True)
            if refunded_gift:
                query_db("UPDATE live_gifts SET status='refunded' WHERE reference=? AND status='completed'", (refund_reference,))
                create_notification(
                    refunded_gift["vendor_id"], "live", "A live gift was refunded",
                    f"A GH₵{refunded_gift['amount_pesewas']/100:.2f} live gift was refunded. Its host share has been reversed in your available earnings. If that share was already paid out, future earnings will first offset the refunded amount.",
                    url_for("live_earnings"),
                )
        return {"status": "ok"}, 200
    if event_name in {"subscription.create", "subscription.not_renew", "subscription.disable", "invoice.payment_failed"}:
        try:
            handled = handle_paystack_subscription_event(event_name, data)
        except Exception as exc:
            logger.exception("Paystack subscription event %s failed", event_name)
            return {"error": str(exc)}, 502
        return ({"status": "ok"} if handled else {"status": "unmatched"}), 200
    if event_name != "charge.success":
        return {"status": "ignored"}, 200
    reference = data.get("reference", "")
    verified, verified_data = _paystack_verify_transaction(reference)
    if not verified:
        return {"error": "Paystack transaction verification failed."}, 502
    live_gift_ok, live_gift = _complete_live_gift_payment(reference, verified_data)
    if live_gift:
        return ({"status": "ok"} if live_gift_ok else {"error": "Live gift payment verification mismatch."}), (200 if live_gift_ok else 502)
    marketplace_ok, marketplace_order = _complete_marketplace_order_payment(reference, verified_data)
    if marketplace_order:
        return ({"status": "ok"} if marketplace_ok else {"error": "Marketplace order payment verification mismatch."}), (200 if marketplace_ok else 502)
    ok, _payment, error = process_paystack_reference(reference)
    if ok:
        return {"status": "ok"}, 200
    # Later automatic renewals are not represented by an initial checkout row.
    try:
        recurring_data = dict(verified_data or {})
        if not recurring_data.get("subscription") and data.get("subscription"):
            recurring_data["subscription"] = data.get("subscription")
        if not recurring_data.get("reference"):
            recurring_data["reference"] = data.get("reference", "")
        if not recurring_data.get("amount"):
            recurring_data["amount"] = data.get("amount", 0)
        if not recurring_data.get("currency"):
            recurring_data["currency"] = data.get("currency", "GHS")
        if apply_paystack_recurring_charge(recurring_data):
            return {"status": "ok"}, 200
    except Exception as exc:
        logger.exception("Paystack recurring charge could not be applied: %s", reference)
        return {"error": str(exc)}, 502
    logger.warning("Paystack webhook could not complete %s: %s", reference, error)
    return {"error": error or "Payment reference was not found."}, 502
