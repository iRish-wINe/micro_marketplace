import csv
import io
import json
import re

import requests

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


# ---------------------------------------------------------------------------
# Automated withdrawals (Paystack Transfers)
#
# A withdrawal is auto-released only when ALL of these hold:
#   * automation is switched on (WALLET_AUTO_WITHDRAW_ENABLED)
#   * the amount is at or below WALLET_AUTO_WITHDRAW_MAX_MINOR
#   * the member has at least WALLET_AUTO_WITHDRAW_TRUSTED_COUNT paid payouts
#   * the member has no other payout in flight
# Everything else stays on the manual admin queue, so a first-time or large
# request still gets a human look. The wallet is debited before the transfer is
# attempted; a failed transfer is refunded with the SAME reference so a retry
# can never pay twice.
# ---------------------------------------------------------------------------

WALLET_AUTO_WITHDRAW_ENABLED = os.environ.get("WALLET_AUTO_WITHDRAW_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
def _env_int(name, default):
    try:
        return int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return int(default)


WALLET_AUTO_WITHDRAW_MAX_MINOR = _env_int("WALLET_AUTO_WITHDRAW_MAX_MINOR", 50000)
WALLET_AUTO_WITHDRAW_TRUSTED_COUNT = _env_int("WALLET_AUTO_WITHDRAW_TRUSTED_COUNT", 1)


def _ensure_paystack_recipients_table():
    try:
        query_db(
            "CREATE TABLE IF NOT EXISTS paystack_recipients ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER NOT NULL, "
            "network TEXT NOT NULL DEFAULT '', "
            "phone TEXT NOT NULL DEFAULT '', "
            "recipient_code TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "UNIQUE(user_id, network, phone))"
        )
    except Exception:
        logger.debug("paystack_recipients table unavailable", exc_info=True)


def _paystack_transfer_api(method, path, payload=None):
    """Call the Paystack Transfers API. Returns (ok, data, error)."""
    if not PAYSTACK_SECRET:
        return False, {}, "Paystack is not configured."
    url = "https://api.paystack.co" + path
    try:
        resp = requests.request(
            method, url,
            headers={
                "Authorization": "Bearer %s" % PAYSTACK_SECRET,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=25,
        )
    except Exception as exc:
        logger.warning("Paystack transfer call failed: %s", exc)
        return False, {}, "Could not reach Paystack."
    try:
        body = resp.json()
    except Exception:
        body = {}
    if resp.status_code >= 400 or not body.get("status"):
        message = body.get("message") or "Paystack rejected the transfer."
        return False, body, message
    return True, body.get("data") or {}, ""


def _paystack_recipient_code(user, network, phone):
    """Create (once) and reuse a Paystack transfer recipient for this number."""
    _ensure_paystack_recipients_table()
    phone = str(phone or "").strip()
    network = str(network or "").strip().lower()
    if not phone:
        return "", "No payout number on file."
    row = query_db(
        "SELECT recipient_code FROM paystack_recipients WHERE user_id = ? AND network = ? AND phone = ?",
        (int(user["id"]), network, phone), one=True,
    )
    if row and row.get("recipient_code"):
        return str(row["recipient_code"]), ""
    bank_code = _momo_network_bank_code(network) if "_momo_network_bank_code" in globals() else ""
    if not bank_code:
        return "", "That mobile money network is not supported for payouts."
    ok, data, error = _paystack_transfer_api("POST", "/transferrecipient", {
        "type": "mobile_money",
        "name": str(user.get("momo_name") or user.get("company_name") or user.get("username") or "BizHub member"),
        "account_number": phone,
        "bank_code": bank_code,
        "currency": "GHS",
    })
    if not ok:
        return "", error
    code = str(data.get("recipient_code") or "")
    if not code:
        return "", "Paystack did not return a recipient code."
    try:
        query_db(
            "INSERT OR REPLACE INTO paystack_recipients (user_id, network, phone, recipient_code, created_at) "
            "VALUES (?,?,?,?,?)",
            (int(user["id"]), network, phone, code, datetime.now(timezone.utc).isoformat()),
        )
    except Exception:
        logger.debug("Could not cache Paystack recipient", exc_info=True)
    return code, ""


def _auto_withdraw_eligible(user, amount_minor):
    """True when this payout can skip the manual queue."""
    if not WALLET_AUTO_WITHDRAW_ENABLED or not PAYSTACK_SECRET:
        return False, "Automation is off."
    if int(amount_minor) > WALLET_AUTO_WITHDRAW_MAX_MINOR:
        return False, "Above the automatic limit."
    try:
        paid = query_db(
            "SELECT COUNT(*) AS n FROM wallet_withdrawals WHERE user_id = ? AND status = 'paid'",
            (int(user["id"]),), one=True,
        ) or {}
        if int(paid.get("n") or 0) < WALLET_AUTO_WITHDRAW_TRUSTED_COUNT:
            return False, "First payouts are reviewed by an admin."
        inflight = query_db(
            "SELECT COUNT(*) AS n FROM wallet_withdrawals WHERE user_id = ? "
            "AND status IN ('pending','processing','queued','approved')",
            (int(user["id"]),), one=True,
        ) or {}
        if int(inflight.get("n") or 0) > 1:
            return False, "Another payout is already in flight."
    except Exception:
        return False, "Could not verify payout history."
    return True, ""


def _auto_release_withdrawal(user, reference, amount_minor, network, destination):
    """Try to pay this withdrawal immediately. Returns (released, message)."""
    eligible, reason = _auto_withdraw_eligible(user, amount_minor)
    if not eligible:
        return False, reason
    code, error = _paystack_recipient_code(user, network, destination)
    if not code:
        return False, error
    ok, data, error = _paystack_transfer_api("POST", "/transfer", {
        "source": "balance",
        "amount": int(amount_minor),
        "recipient": code,
        "reason": "BizHub wallet withdrawal %s" % reference,
        "reference": reference,
        "currency": "GHS",
    })
    if not ok:
        return False, error
    now = datetime.now(timezone.utc).isoformat()
    try:
        query_db(
            "UPDATE wallet_withdrawals SET status='processing', provider='paystack', "
            "provider_reference=?, updated_at=? WHERE reference=? AND status='pending'",
            (str(data.get("transfer_code") or data.get("reference") or ""), now, reference),
        )
    except Exception:
        logger.warning("Could not mark withdrawal %s as processing", reference, exc_info=True)
    return True, ""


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
    method = str(payload.get("method") or "paystack").strip().lower()
    reference = f"SPONSOR-{uuid.uuid4().hex[:18].upper()}"

    # Wallet first: the vendor already holds the money with us, so the
    # sponsorship can go live the moment the debit lands. Paystack (MoMo or
    # card) stays the fallback when the wallet is short.
    if method == "wallet":
        amount_minor = int(round(SPONSOR_PRICE_GHS * 100))
        balance_minor = _wallet_balance_minor(vendor["id"])
        if balance_minor < amount_minor:
            return jsonify({
                "success": False,
                "error": "Your wallet has GH₵%.2f but this sponsorship costs GH₵%.2f. Top up, or pay with MoMo/card."
                         % (balance_minor / 100.0, SPONSOR_PRICE_GHS),
                "shortfall": round((amount_minor - balance_minor) / 100.0, 2),
            }), 400
        query_db(
            """INSERT INTO sponsored_listings (vendor_id, product_id, promotion_id, amount, reference, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
            (vendor["id"], product["id"], promotion["id"] if promotion else None,
             SPONSOR_PRICE_GHS, reference, datetime.now(timezone.utc).isoformat()),
        )
        try:
            _wallet_apply(
                vendor["id"], "debit", amount_minor, reference, "sponsorship",
                "Sponsorship: %s" % (product.get("title") or "listing"),
            )
        except Exception as exc:
            query_db("UPDATE sponsored_listings SET status = 'failed' WHERE reference = ?", (reference,))
            return jsonify({"success": False, "error": str(exc)}), 400
        starts_at, ends_at = sponsor_window()
        query_db(
            "UPDATE sponsored_listings SET status = 'paid', starts_at = ?, ends_at = ?, paid_at = ? WHERE reference = ?",
            (starts_at, ends_at, datetime.now(timezone.utc).isoformat(), reference),
        )
        try:
            create_notification(
                vendor["id"], "sponsorship", "⭐ Sponsorship is live",
                "%s is now featured in BizHub Brands for %s days. Paid from your wallet."
                % (product.get("title") or "Your listing", SPONSOR_DURATION_DAYS),
                url_for("vendor_profile", username=vendor["username"]),
            )
        except Exception:
            pass
        return jsonify({
            "success": True,
            "paid": True,
            "reference": reference,
            "amount": SPONSOR_PRICE_GHS,
            "days": SPONSOR_DURATION_DAYS,
            "redirect": url_for("vendor_profile", username=vendor["username"]),
        })

    if not (vendor.get("email") or "").strip():
        return jsonify({"success": False, "error": "Add an email address to your account before paying."}), 400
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
    from subscriptions import wallet_balance_for
    subscription_wallet_balance = wallet_balance_for(user)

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
                            subscription_wallet_balance=subscription_wallet_balance,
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
            payment_success="1",
            ask_autorenew="1",
        ))
    return redirect(url_for("tozots_hive_home", success="Paystack deposit verified and added to your Hive."))


@app.route("/paystack/badge-callback")
def paystack_badge_callback():
    """Return a card / MoMo badge buyer to Sparks with the seal already live.

    Paystack used to send every badge payment to the generic callback, which
    dropped the seller on the home page with no confirmation. This route
    verifies the charge, activates the badge once, and lands on Sparks.
    """
    reference = request.args.get("reference") or request.args.get("trxref") or ""
    ok, data = _paystack_verify_transaction(reference)
    if not ok:
        return redirect(url_for("sparks_page", badge="failed"))
    settled, handled = _complete_spark_badge_payment(reference, data)
    if not handled:
        # Not a badge charge after all — let the shared callback finish it.
        return redirect(url_for("paystack_callback", reference=reference))
    return redirect(url_for("sparks_page", badge="paid" if settled else "failed"))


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
        billing = query_db(
            "SELECT payment_method FROM tozots_hive_subscriptions "
            "WHERE subscriber_id = ? ORDER BY id DESC LIMIT 1",
            (user["id"],),
            one=True,
        ) or {}
        if (billing.get("payment_method") or "").strip().lower() == "wallet":
            pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
            if not pin_ok:
                return redirect(url_for(target, error=pin_error, ask_autorenew="1"))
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


@app.route("/wallet/subscription/auto-renew-toggle", methods=["POST"])
def wallet_subscription_auto_renew_toggle():
    """Turn wallet-funded auto-renew on or off from the wallet dashboard.

    The wallet page used to post to /wallet/subscription/auto-renew, a path no
    blueprint registered, so every toggle bounced back with "could not update
    auto-renew. try again". This handler owns the switch end to end: it checks
    the wallet PIN before enabling, writes auto_deduct on the member's newest
    plan, and always redirects with a message the dashboard can show.
    """
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))

    enabled = str(request.form.get("enabled") or "").strip().lower() in {"1", "true", "yes", "on"}
    plan = query_db(
        "SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id = ? ORDER BY id DESC LIMIT 1",
        (user["id"],),
        one=True,
    )
    if not plan:
        return redirect(url_for(
            "wallet_page",
            error="Pay for a plan once before switching auto-renew on.",
        ))

    now_iso = datetime.now(timezone.utc).isoformat()
    if enabled:
        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            return redirect(url_for("wallet_page", error=pin_error))
        query_db(
            "UPDATE tozots_hive_subscriptions SET auto_deduct = 1, payment_method = 'wallet', "
            "status = CASE WHEN LOWER(COALESCE(status, '')) IN ('cancelled', 'non-renewing', 'paused') "
            "THEN 'Active' ELSE status END, updated_at = ? WHERE id = ?",
            (now_iso, plan["id"]),
        )
        message = "Auto-renew is on. We will charge your wallet before the plan lapses."
    else:
        query_db(
            "UPDATE tozots_hive_subscriptions SET auto_deduct = 0, "
            "status = CASE WHEN LOWER(COALESCE(status, '')) = 'active' THEN 'Non-renewing' ELSE status END, "
            "updated_at = ? WHERE id = ?",
            (now_iso, plan["id"]),
        )
        message = "Auto-renew is off. Your plan runs to the end of the paid period, then lapses."

    # Keep the subscriptions module in step when it is installed. The direct
    # write above is the source of truth, so a missing module is not an error.
    try:
        from subscriptions import mark_auto_renew_prompted, set_auto_renew
        set_auto_renew(user["id"], enabled)
        mark_auto_renew_prompted(user["id"])
    except Exception:
        logger.debug("subscriptions helper unavailable; auto_deduct written directly", exc_info=True)

    return redirect(url_for("wallet_page", success=message))


@app.context_processor
@app.context_processor
def _inject_pending_withdrawal_warning():
    """Warn the host on the live room when a payout is still pending.

    A large pending withdrawal means the balance on screen is not the balance
    they can spend, so the live room shows a badge before they go live.
    """
    try:
        path = request.path or ""
        if not (path.startswith("/live") or path.startswith("/vendor/live")):
            return {}
        username = session.get("username")
        if not username:
            return {}
        user = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
        if not user:
            return {}
        row = query_db(
            "SELECT COALESCE(SUM(amount_minor + fee_minor), 0) AS total FROM wallet_withdrawals "
            "WHERE user_id = ? AND status IN ('pending','processing','queued','approved')",
            (int(user["id"]),), one=True,
        ) or {}
        threshold = _env_int("WALLET_PENDING_WARN_MINOR", 20000)
        return {
            "pending_withdrawal_minor": int(row.get("total") or 0),
            "withdrawal_warn_threshold_minor": threshold,
        }
    except Exception:
        logger.debug("Pending withdrawal warning unavailable", exc_info=True)
        return {}


@app.context_processor
def _inject_wallet_renewal_history():
    """Feed the Subscription renewals tab on /wallet.

    Reads subscription_renewal_attempts, which the renewal worker already
    writes for every charge it tries, so the tab shows the real outcome
    (paid / failed / pending) with the reference and the failure reason.
    """
    try:
        if request.path.rstrip("/") != "/wallet":
            return {}
        username = session.get("username")
        if not username:
            return {}
        user = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
        if not user:
            return {}
        rows = query_db(
            "SELECT plan_type, billing_cycle, amount_minor, reference, status, "
            "failure_reason, attempted_at FROM subscription_renewal_attempts "
            "WHERE user_id = ? ORDER BY attempted_at DESC, id DESC LIMIT 40",
            (int(user["id"]),),
        ) or []
        return {"renewal_history": rows}
    except Exception:
        logger.debug("Renewal history unavailable", exc_info=True)
        return {}


def _inject_wallet_auto_renew_state():
    """Give wallet.html the real auto-renew switch.

    The payments blueprint renders wallet.html without an auto_renew flag, so
    the toggle used to read as "off" even when the plan was renewing. Reading
    auto_deduct here keeps the button honest without touching that blueprint.
    """
    try:
        if request.path.rstrip("/") != "/wallet":
            return {}
        username = session.get("username")
        if not username:
            return {}
        row = query_db(
            "SELECT hs.auto_deduct, hs.status FROM tozots_hive_subscriptions hs "
            "JOIN users u ON u.id = hs.subscriber_id WHERE u.username = ? "
            "ORDER BY hs.id DESC LIMIT 1",
            (username,),
            one=True,
        )
        if not row:
            return {"wallet_auto_renew": False}
        status = str(row.get("status") or "").strip().lower()
        return {
            "wallet_auto_renew": bool(int(row.get("auto_deduct") or 0))
            and status not in {"cancelled", "non-renewing", "paused"},
        }
    except Exception:
        return {}


def _complete_spark_badge_payment(reference, data):
    """Settle a card / mobile money Spark badge charge exactly once.

    Returns ``(ok, handled)``. ``handled`` is False for every other kind of
    payment so the webhook can fall through to gifts, orders and top-ups.
    """
    import json as _json
    meta = (data or {}).get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = _json.loads(meta)
        except Exception:
            meta = {}
    if str(meta.get("kind") or "") != "spark_badge":
        return True, False
    try:
        vendor_id = int(meta.get("vendor_id") or 0)
    except (TypeError, ValueError):
        return False, True
    if not vendor_id:
        return False, True
    from core import subscribe_spark_badge, spark_badge_row
    existing = spark_badge_row(vendor_id) or {}
    # Paystack retries a webhook until it gets a 200, so a replay must never
    # buy a second 30-day period.
    if str(existing.get("last_reference") or "") == str(reference):
        return True, True
    result = subscribe_spark_badge(
        vendor_id, "", meta.get("plan"), tier=meta.get("tier"),
        auto_renew=bool(int(meta.get("auto_renew") or 0)),
        channel="wallet", paid_reference=reference,
    )
    if not result.get("ok"):
        logger.warning("Spark badge webhook could not activate %s: %s", reference, result.get("error"))
    return bool(result.get("ok")), True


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
            handled_live_payout = _update_live_payout_from_paystack(
                transfer_reference, data, event_name=event_name
            )
            if not handled_live_payout:
                withdrawal = query_db(
                    "SELECT status FROM wallet_withdrawals WHERE reference = ?",
                    (transfer_reference,),
                    one=True,
                )
                if withdrawal:
                    if event_name == "transfer.success":
                        if payments_engine:
                            payments_engine.settle_withdrawal(transfer_reference)
                        else:
                            query_db(
                                "UPDATE wallet_withdrawals SET status='paid', processed_at=?, updated_at=? "
                                "WHERE reference=? AND status IN ('pending','processing','queued','approved')",
                                (
                                    datetime.now(timezone.utc).isoformat(),
                                    datetime.now(timezone.utc).isoformat(),
                                    transfer_reference,
                                ),
                            )
                    else:
                        # transfer.failed and transfer.reversed both mean the
                        # money never reached the member, so the debit taken at
                        # request time is returned exactly once.
                        reason = (
                            "Paystack reversed the transfer"
                            if event_name == "transfer.reversed"
                            else "Paystack transfer failed"
                        )
                        if payments_engine:
                            try:
                                payments_engine.fail_withdrawal(transfer_reference, reason=reason)
                            except Exception:
                                logger.exception("fail_withdrawal failed for %s", transfer_reference)
                        _wallet_refund_failed_transfer(transfer_reference, reason)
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
    badge_ok, badge_handled = _complete_spark_badge_payment(reference, verified_data)
    if badge_handled:
        return ({"status": "ok"} if badge_ok else {"error": "Spark badge payment verification mismatch."}), (200 if badge_ok else 502)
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


# ===========================================================================
# BizHub Wallet — self-contained backend
# ===========================================================================
# The wallet blueprint that normally ships with the payments engine is not
# present on every deployment, and the fallback in core.py only flashed
# "not configured". These routes make top-ups, withdrawals and the Tozots
# ledger work on their own, and they register only when nothing else already
# owns the endpoint, so an installed engine keeps priority.
try:
    from providers import (
        PaystackProvider,
        normalize_network,
        normalize_phone,
        resolve_email,
    )
except Exception:  # pragma: no cover - providers.py always ships with the app
    PaystackProvider = None
    resolve_email = None
    normalize_phone = None
    normalize_network = None


WALLET_MIN_TOPUP_MINOR = 100
WALLET_MIN_WITHDRAW_MINOR = 100
WALLET_WITHDRAW_FEE_MINOR = 0
_WALLET_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _wallet_provider():
    if PaystackProvider is None:
        return None
    try:
        provider = PaystackProvider()
    except Exception:
        return None
    return provider if provider.enabled else None


def _wallet_ensure_schema():
    """Add the payout columns the base schema does not carry."""
    for statement in (
        "ALTER TABLE wallet_withdrawals ADD COLUMN bank_code TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN recipient_code TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN provider TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN processed_at TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN processed_by TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN note TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN failure_reason TEXT",
        "ALTER TABLE wallet_withdrawals ADD COLUMN updated_at TEXT",
    ):
        try:
            query_db(statement)
        except Exception:
            pass


def _wallet_current_user():
    username = session.get("username") or session.get("admin_username")
    if not username:
        return None
    return query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)


def _wallet_wants_json():
    if request.is_json:
        return True
    accept = (request.headers.get("Accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


def _wallet_reply(ok, message, redirect_endpoint="wallet_page", status=200, **extra):
    if _wallet_wants_json():
        body = {"success": bool(ok), "message": message}
        body.update(extra)
        return jsonify(body), (status if ok else max(status, 400))
    flash(message, "success" if ok else "error")
    return redirect(url_for(redirect_endpoint))


def _wallet_balance_minor(user_id):
    row = query_db("SELECT wallet_balance FROM users WHERE id = ?", (int(user_id),), one=True) or {}
    return int(round(float(row.get("wallet_balance") or 0) * 100))


def _wallet_apply(user_id, direction, amount_minor, reference, category, description):
    """Move the stored balance and write the matching ledger row.

    The ledger row is written FIRST and the balance second. If the movement
    cannot be recorded the balance is never touched, so the two can no longer
    drift apart. The reference is also the idempotency key: a retried request
    (double tap, webhook replay, browser resubmit) returns the existing balance
    instead of moving the money a second time.
    """
    amount_minor = int(amount_minor)
    if amount_minor <= 0:
        raise ValueError("Amount must be greater than zero.")
    side = str(direction or "").strip().lower()
    if side not in ("credit", "debit"):
        raise ValueError("A wallet movement direction must be 'credit' or 'debit'.")
    ref = str(reference or "").strip()
    if not ref:
        raise ValueError("A wallet movement needs a reference.")
    existing = query_db(
        "SELECT id FROM wallet_movements WHERE reference = ?", (ref,), one=True
    )
    if existing:
        return _wallet_balance_minor(user_id)
    current = _wallet_balance_minor(user_id)
    if side == "debit" and current < amount_minor:
        raise ValueError("Your wallet balance is too low for this amount.")
    delta = -amount_minor if side == "debit" else amount_minor
    new_balance = current + delta
    record_wallet_movement(
        ref, int(user_id), side, amount_minor,
        category=category, description=description,
        balance_after_minor=new_balance,
    )
    query_db(
        "UPDATE users SET wallet_balance = ? WHERE id = ?",
        (round(new_balance / 100.0, 2), int(user_id)),
    )
    return new_balance


def _wallet_safe_email(user):
    """A Paystack-acceptable address for this account, always.

    Paystack rejects the whole charge with "invalid email address passed" when
    the field is empty or malformed, which is what killed Tozots top-ups for
    accounts that never set one. resolve_email already falls back, but it can
    be missing on a partial deployment, so this wraps it and validates the
    result before it ever reaches the gateway.
    """
    candidate = ""
    if resolve_email is not None:
        try:
            candidate = resolve_email(
                user.get("email"),
                username=user.get("username"),
                user_id=user.get("id"),
            ) or ""
        except Exception:
            logger.warning("resolve_email failed for user %s", user.get("id"), exc_info=True)
    candidate = str(candidate).strip()
    if _WALLET_EMAIL_RE.match(candidate):
        return candidate
    handle = re.sub(r"[^a-z0-9._-]+", "", str(user.get("username") or "").strip().lower())
    if not handle:
        handle = "user%s" % (user.get("id") if user.get("id") is not None else "guest")
    return "%s@wallet.bizhub.market" % handle


@app.route("/api/wallet/summary", methods=["GET"])
def wallet_summary_api():
    """Balance and pending payout for the signed-in member.

    The vendor cockpit card reads this so it never has to guess at numbers
    that the wallet page already knows.
    """
    username = session.get("username") or session.get("admin_username")
    user = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True) if username else None
    if not user:
        return jsonify({"success": False, "error": "Not signed in"}), 401
    pending_minor = 0
    try:
        row = query_db(
            "SELECT COALESCE(SUM(amount_minor + fee_minor), 0) AS total FROM wallet_withdrawals "
            "WHERE user_id = ? AND status IN ('pending','processing','queued','approved')",
            (int(user["id"]),),
            one=True,
        ) or {}
        pending_minor = int(row.get("total") or 0)
    except Exception:
        logger.warning("Could not total pending withdrawals for user %s", user.get("id"), exc_info=True)
    return jsonify({
        "success": True,
        "balance": round(float(user.get("wallet_balance") or 0.0), 2),
        "pending": round(pending_minor / 100.0, 2),
        "currency": "GHS",
        "withdraw_url": url_for("wallet_page") + "#withdraw",
    })


@app.route("/wallet/history.csv", methods=["GET"])
def wallet_history_csv():
    """Monthly transaction history as a CSV download.

    Defaults to the current month; pass ?month=YYYY-MM for any earlier month.
    The file is built from the ledger, so it always matches the balance shown
    on the wallet page.
    """
    username = session.get("username") or session.get("admin_username")
    user = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True) if username else None
    if not user:
        return redirect(url_for("login"))
    month = str(request.args.get("month") or "").strip()
    if not re.match(r"^\d{4}-\d{2}$", month):
        month = datetime.now(timezone.utc).strftime("%Y-%m")
    try:
        rows = query_db(
            "SELECT reference, direction, amount_minor, currency, category, description, "
            "balance_after_minor, created_at FROM wallet_movements "
            "WHERE user_id = ? AND substr(created_at, 1, 7) = ? ORDER BY created_at ASC",
            (int(user["id"]), month),
        ) or []
    except Exception:
        logger.exception("Could not read wallet movements for the CSV export")
        rows = []
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Date", "Reference", "Type", "Category", "Description",
        "Amount (GHS)", "Direction", "Balance after (GHS)", "Currency",
    ])
    for row in rows:
        amount = int(row.get("amount_minor") or 0) / 100.0
        after = row.get("balance_after_minor")
        writer.writerow([
            str(row.get("created_at") or "").replace("T", " ")[:19],
            row.get("reference") or "",
            "Credit" if str(row.get("direction") or "").lower() == "credit" else "Debit",
            row.get("category") or "",
            row.get("description") or "",
            "%.2f" % amount,
            str(row.get("direction") or "").title(),
            ("%.2f" % (int(after) / 100.0)) if after is not None else "",
            row.get("currency") or "GHS",
        ])
    writer.writerow([])
    writer.writerow(["Account", user.get("username") or "", "Month", month])
    writer.writerow(["Closing balance (GHS)", "%.2f" % float(user.get("wallet_balance") or 0.0)])
    payload = buffer.getvalue()
    filename = "bizhub-wallet-%s-%s.csv" % (
        re.sub(r"[^a-z0-9]+", "-", str(user.get("username") or "member").lower()).strip("-") or "member",
        month,
    )
    return Response(
        payload,
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="%s"' % filename},
    )


def _wallet_refund_failed_transfer(reference, reason):
    """Return a failed or reversed payout to the member's wallet.

    Paystack is the source of truth. When it reports transfer.failed or
    transfer.reversed the money never left, so the debit taken at request time
    has to be given back exactly once. The "-REFUND" reference makes the credit
    idempotent, so a replayed webhook cannot pay the member twice.
    """
    row = query_db(
        "SELECT * FROM wallet_withdrawals WHERE reference = ?", (reference,), one=True
    )
    if not row:
        return False
    status = str(row.get("status") or "").lower()
    if status not in ("pending", "processing", "queued", "approved"):
        return False
    refund_minor = int(row.get("amount_minor") or 0) + int(row.get("fee_minor") or 0)
    now = datetime.now(timezone.utc).isoformat()
    try:
        _wallet_apply(
            row["user_id"], "credit", refund_minor, reference + "-REFUND", "withdrawal",
            "Withdrawal returned: %s" % reason,
        )
    except Exception:
        logger.exception("Could not refund failed withdrawal %s", reference)
        return False
    query_db(
        "UPDATE wallet_withdrawals SET status='failed', failure_reason=?, processed_at=?, updated_at=? "
        "WHERE id=?",
        (reason, now, now, row["id"]),
    )
    try:
        create_notification(
            row["user_id"], "wallet", "Withdrawal could not be completed",
            "GH\u20b5%.2f was returned to your wallet. %s" % (refund_minor / 100.0, reason),
            url_for("wallet_page"),
            channels=("inapp", "email", "sms", "push"),
        )
    except Exception:
        pass
    return True


def _wallet_stamp(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.strftime("%d %b %Y, %I:%M %p")
    except (TypeError, ValueError):
        return str(value or "")


def _wallet_register(endpoint, rule, view, methods):
    """Register a wallet route, replacing core.py's "not configured" stub.

    core.py installs placeholder handlers when the payments engine is missing.
    Those placeholders only flash a message, so they must be replaced — but a
    real engine blueprint must never be overwritten.
    """
    existing = app.view_functions.get(endpoint)
    if existing is not None:
        if getattr(existing, "__name__", "") != "wallet_action":
            return False
        for rule_obj in list(app.url_map.iter_rules(endpoint)):
            app.url_map._rules.remove(rule_obj)
            app.url_map._rules_by_endpoint[endpoint].remove(rule_obj)
        app.view_functions.pop(endpoint, None)
    app.add_url_rule(rule, endpoint, view, methods=methods)
    return True


def _wallet_install_routes():
    _wallet_ensure_schema()

    # ---- top up -----------------------------------------------------------
    def wallet_topup():
        user = _wallet_current_user()
        if not user:
            return _wallet_reply(False, "Please sign in to top up.", "login", 401)
        payload = request.get_json(silent=True) or request.form or {}
        try:
            amount_minor = int(round(float(payload.get("amount") or 0) * 100))
        except (TypeError, ValueError):
            amount_minor = 0
        if amount_minor < WALLET_MIN_TOPUP_MINOR:
            return _wallet_reply(False, "Enter at least GH\u20b51.00 to top up.")
        method = str(payload.get("method") or "momo").strip().lower()
        if method not in ("momo", "mobile_money", "bank", "card"):
            method = "momo"
        provider = _wallet_provider()
        if provider is None:
            return _wallet_reply(
                False,
                "Card and mobile money top-ups are not connected on this deployment yet. "
                "Add PAYSTACK_SECRET_KEY to enable them.",
            )
        email = _wallet_safe_email(user)
        reference = "WTOP-%s-%s" % (int(user["id"]), uuid.uuid4().hex[:12].upper())
        now = datetime.now(timezone.utc).isoformat()
        try:
            query_db(
                "INSERT INTO payment_intents (reference, user_id, amount_minor, currency, provider, "
                "status, purpose, metadata_json, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (reference, int(user["id"]), amount_minor, "GHS", "paystack", "pending",
                 "wallet_topup", json.dumps({"method": method}), now, now),
            )
        except Exception:
            logger.warning("Could not record the top-up intent %s", reference, exc_info=True)
        result = provider.initialize(
            {
                "amount_minor": amount_minor,
                "currency": "GHS",
                "reference": reference,
                "email": email,
                "user_id": int(user["id"]),
                "metadata": {
                    "purpose": "wallet_topup",
                    "method": method,
                    "username": user.get("username"),
                    "email": email,
                },
            },
            callback_url=url_for("wallet_topup_callback", _external=True),
        )
        if not result.get("ok"):
            try:
                query_db("UPDATE payment_intents SET status='failed' WHERE reference=?", (reference,))
            except Exception:
                pass
            return _wallet_reply(False, result.get("error") or "Could not start the payment.")
        if _wallet_wants_json():
            return jsonify({
                "success": True,
                "reference": reference,
                "authorization_url": result["authorization_url"],
                "access_code": result.get("access_code"),
                "amount": round(amount_minor / 100.0, 2),
                "method": method,
            })
        return redirect(result["authorization_url"])

    def wallet_topup_callback():
        reference = request.args.get("reference") or request.args.get("trxref") or ""
        intent = query_db("SELECT * FROM payment_intents WHERE reference = ?", (reference,), one=True)
        if not intent:
            return redirect(url_for("wallet_page", topup="missing"))
        if str(intent.get("status") or "").lower() in ("captured", "settled", "success", "paid"):
            return redirect(url_for("wallet_page", topup="success"))
        provider = _wallet_provider()
        if provider is None:
            return redirect(url_for("wallet_page", topup="unconfigured"))
        ok, payment = provider.verify(reference)
        if not ok:
            query_db("UPDATE payment_intents SET status='failed', updated_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), intent["id"]))
            return redirect(url_for("wallet_page", topup="failed"))
        paid_minor = int(payment.get("amount") or 0)
        if paid_minor < int(intent.get("amount_minor") or 0):
            query_db("UPDATE payment_intents SET status='failed', updated_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), intent["id"]))
            return redirect(url_for("wallet_page", topup="mismatch"))
        now = datetime.now(timezone.utc).isoformat()
        query_db(
            "UPDATE payment_intents SET status='captured', captured_at=?, updated_at=? WHERE id=?",
            (now, now, intent["id"]),
        )
        try:
            _wallet_apply(
                intent["user_id"], "credit", paid_minor, reference, "wallet_funding",
                "Wallet top-up via %s" % (payment.get("channel") or "Paystack"),
            )
        except Exception:
            logger.exception("Could not credit wallet top-up %s", reference)
            return redirect(url_for("wallet_page", topup="failed"))
        try:
            create_notification(
                intent["user_id"], "wallet", "Wallet topped up",
                "GH\u20b5%.2f was added to your BizHub Wallet." % (paid_minor / 100.0),
                url_for("wallet_page"),
            )
        except Exception:
            pass
        return redirect(url_for("wallet_page", topup="success"))

    # ---- withdraw ---------------------------------------------------------
    def wallet_withdraw():
        user = _wallet_current_user()
        if not user:
            return _wallet_reply(False, "Please sign in to withdraw.", "login", 401)
        payload = request.get_json(silent=True) or request.form or {}
        try:
            amount_minor = int(round(float(payload.get("amount") or 0) * 100))
        except (TypeError, ValueError):
            amount_minor = 0
        if amount_minor < WALLET_MIN_WITHDRAW_MINOR:
            return _wallet_reply(False, "Enter at least GH\u20b51.00 to withdraw.")
        destination = str(payload.get("destination") or "").strip()
        network = str(payload.get("network") or "").strip()
        method = str(payload.get("method") or "momo").strip().lower()
        # Payouts are mobile money only. Bank and card rails are not offered.
        if method in ("bank", "card") or payload.get("bank_code"):
            return _wallet_reply(
                False,
                "Payouts go to mobile money only. Choose MTN MoMo, Telecel Cash or AirtelTigo Money.",
            )
        if not destination:
            return _wallet_reply(False, "Enter the mobile money number to pay out to.")
        network = normalize_network(network) if normalize_network else (network or "mtn")
        if network not in ("mtn", "telecel", "airteltigo"):
            return _wallet_reply(False, "Choose a mobile money network: MTN, Telecel or AirtelTigo.")
        pin = payload.get("wallet_pin")
        if pin is not None and str(pin).strip():
            try:
                pin_ok, pin_error = verify_wallet_pin(user["id"], pin)
            except Exception:
                pin_ok, pin_error = True, ""
            if not pin_ok:
                return _wallet_reply(False, pin_error or "That wallet PIN is not correct.")
        total_minor = amount_minor + WALLET_WITHDRAW_FEE_MINOR
        if _wallet_balance_minor(user["id"]) < total_minor:
            return _wallet_reply(
                False,
                "Your wallet balance is GH\u20b5%.2f. Reduce the amount or top up first."
                % (_wallet_balance_minor(user["id"]) / 100.0),
            )
        reference = "WWDR-%s-%s" % (int(user["id"]), uuid.uuid4().hex[:12].upper())
        now = datetime.now(timezone.utc).isoformat()
        try:
            _wallet_apply(
                user["id"], "debit", total_minor, reference, "withdrawal",
                "Withdrawal to %s" % (destination,),
            )
        except ValueError as exc:
            return _wallet_reply(False, str(exc))
        query_db(
            "INSERT INTO wallet_withdrawals (reference, user_id, amount_minor, fee_minor, currency, "
            "destination, network, bank_code, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?, 'pending', ?, ?)",
            (reference, int(user["id"]), amount_minor, WALLET_WITHDRAW_FEE_MINOR, "GHS",
             destination, network or "MoMo", None, now, now),
        )
        released, release_note = _auto_release_withdrawal(
            user, reference, amount_minor, network, destination
        )
        if released:
            return _wallet_reply(
                True,
                "GH\u20b5%.2f is on its way to %s. Paystack is processing the transfer now."
                % (amount_minor / 100.0, destination),
                reference=reference,
                status="processing",
            )
        admin_id = _tozots_admin_id()
        if admin_id:
            try:
                create_notification(
                    admin_id, "wallet", "Withdrawal awaiting release",
                    "@%s requested GH\u20b5%.2f to %s. Release it from the Tozots wallet."
                    % (user.get("username"), amount_minor / 100.0, destination),
                    url_for("tozots_wallet_page"),
                )
            except Exception:
                pass
        return _wallet_reply(
            True,
            "Withdrawal of GH\u20b5%.2f is pending. An admin releases it from the Tozots wallet."
            % (amount_minor / 100.0),
            reference=reference,
            status="pending",
        )

    # ---- admin: release / reject -----------------------------------------
    def _admin_guard():
        if not is_admin():
            return _wallet_reply(False, "Admin sign-in required.", "admin_login", 403)
        return None

    def tozots_withdrawal_release(reference):
        denied = _admin_guard()
        if denied:
            return denied
        row = query_db("SELECT * FROM wallet_withdrawals WHERE reference = ?", (reference,), one=True)
        if not row:
            return _wallet_reply(False, "That withdrawal was not found.", "tozots_wallet_page", 404)
        if str(row.get("status") or "").lower() not in ("pending", "processing"):
            return _wallet_reply(False, "This withdrawal is already %s." % (row.get("status") or "closed"))
        provider = _wallet_provider()
        transfer_note = "Released manually by an admin."
        if provider is not None:
            recipient_code = row.get("recipient_code")
            if not recipient_code:
                recipient = provider.create_transfer_recipient(
                    name=str(row.get("destination") or "BizHub member"),
                    destination=row.get("destination"),
                    network=row.get("network"),
                )
                if recipient.get("ok"):
                    recipient_code = recipient["recipient_code"]
                    query_db("UPDATE wallet_withdrawals SET recipient_code=? WHERE id=?",
                             (recipient_code, row["id"]))
            if recipient_code:
                transfer = provider.initiate_transfer(
                    int(row.get("amount_minor") or 0), recipient_code,
                    reason="BizHub withdrawal %s" % reference, reference=reference,
                )
                if transfer.get("ok"):
                    transfer_note = "Paystack transfer %s started." % (transfer.get("status") or "pending")
                else:
                    transfer_note = "Paystack transfer failed: %s" % (transfer.get("error") or "unknown")
        now = datetime.now(timezone.utc).isoformat()
        query_db(
            "UPDATE wallet_withdrawals SET status='paid', provider='paystack', processed_at=?, "
            "processed_by=?, note=?, updated_at=? WHERE id=?",
            (now, session.get("admin_username") or session.get("username") or "admin",
             transfer_note, now, row["id"]),
        )
        try:
            create_notification(
                row["user_id"], "wallet", "Withdrawal released",
                "GH\u20b5%.2f was released to %s. %s"
                % (int(row.get("amount_minor") or 0) / 100.0, row.get("destination") or "your account", transfer_note),
                url_for("wallet_page"),
                channels=("inapp", "email", "sms", "push"),
            )
        except Exception:
            pass
        return _wallet_reply(True, "Withdrawal released. " + transfer_note, "tozots_wallet_page")

    def tozots_withdrawal_reject(reference):
        denied = _admin_guard()
        if denied:
            return denied
        row = query_db("SELECT * FROM wallet_withdrawals WHERE reference = ?", (reference,), one=True)
        if not row:
            return _wallet_reply(False, "That withdrawal was not found.", "tozots_wallet_page", 404)
        if str(row.get("status") or "").lower() not in ("pending", "processing"):
            return _wallet_reply(False, "This withdrawal is already %s." % (row.get("status") or "closed"))
        payload = request.get_json(silent=True) or request.form or {}
        reason = str(payload.get("reason") or "Rejected by an admin.").strip()
        refund_minor = int(row.get("amount_minor") or 0) + int(row.get("fee_minor") or 0)
        try:
            _wallet_apply(
                row["user_id"], "credit", refund_minor, reference + "-REFUND", "withdrawal",
                "Withdrawal returned: %s" % reason,
            )
        except Exception:
            logger.exception("Could not refund withdrawal %s", reference)
            return _wallet_reply(False, "The refund could not be written. Check the wallet ledger.")
        now = datetime.now(timezone.utc).isoformat()
        query_db(
            "UPDATE wallet_withdrawals SET status='rejected', failure_reason=?, processed_at=?, "
            "processed_by=?, updated_at=? WHERE id=?",
            (reason, now, session.get("admin_username") or session.get("username") or "admin", now, row["id"]),
        )
        try:
            create_notification(
                row["user_id"], "wallet", "Withdrawal returned",
                "GH\u20b5%.2f was returned to your wallet. %s" % (refund_minor / 100.0, reason),
                url_for("wallet_page"),
                channels=("inapp", "email", "sms", "push"),
            )
        except Exception:
            pass
        return _wallet_reply(True, "Withdrawal rejected and the money returned to the member.", "tozots_wallet_page")

    # ---- admin: draw from the Tozots wallet (a DEBIT) ---------------------
    def tozots_wallet_withdraw():
        denied = _admin_guard()
        if denied:
            return denied
        admin_username = session.get("admin_username") or os.environ.get("TOZOTS_ADMIN_USERNAME")
        admin_user = query_db("SELECT * FROM users WHERE username = ?", (admin_username,), one=True)
        if not admin_user:
            return _wallet_reply(False, "The Tozots wallet owner could not be found.", "tozots_wallet_page")
        payload = request.get_json(silent=True) or request.form or {}
        try:
            amount_minor = int(round(float(payload.get("amount") or 0) * 100))
        except (TypeError, ValueError):
            amount_minor = 0
        if amount_minor <= 0:
            return _wallet_reply(False, "Enter the amount to draw.")
        if str(payload.get("method") or "momo").strip().lower() in ("bank", "card"):
            return _wallet_reply(
                False,
                "Platform draws go to mobile money only. Choose MTN MoMo, Telecel Cash or AirtelTigo Money.",
                "tozots_wallet_page",
            )
        destination = str(payload.get("destination") or "").strip() or "Tozots platform draw"
        draw_network = normalize_network(payload.get("network")) if normalize_network else (payload.get("network") or "MoMo")
        reference = "TDRAW-%s" % uuid.uuid4().hex[:14].upper()
        try:
            # A draw always REDUCES the platform balance. The old handler added
            # to it, which is why withdrawing looked like a top-up.
            _wallet_apply(
                admin_user["id"], "debit", amount_minor, reference, "payout",
                "Tozots platform draw to %s" % destination,
            )
        except ValueError as exc:
            return _wallet_reply(False, str(exc), "tozots_wallet_page")
        now = datetime.now(timezone.utc).isoformat()
        query_db(
            "INSERT INTO wallet_withdrawals (reference, user_id, amount_minor, fee_minor, currency, "
            "destination, network, status, provider, processed_at, processed_by, note, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?, 'paid', 'manual', ?, ?, ?, ?, ?)",
            (reference, int(admin_user["id"]), amount_minor, 0, "GHS", destination, draw_network or "MoMo",
             now, admin_username, "Platform draw recorded by admin", now, now),
        )
        return _wallet_reply(
            True,
            "GH\u20b5%.2f drawn from the Tozots wallet." % (amount_minor / 100.0),
            "tozots_wallet_page",
            reference=reference,
        )

    # ---- transaction detail ----------------------------------------------
    def wallet_transaction_detail(reference):
        user = _wallet_current_user()
        if not user:
            return jsonify({"success": False, "error": "Please sign in."}), 401
        admin = is_admin()
        detail = {"reference": reference, "kind": "movement"}

        movement = query_db(
            "SELECT * FROM wallet_movements WHERE reference = ? ORDER BY id DESC LIMIT 1",
            (reference,), one=True,
        )
        if movement:
            if not admin and int(movement.get("user_id") or 0) != int(user["id"]):
                return jsonify({"success": False, "error": "That transaction is not yours."}), 403
            owner = query_db("SELECT id, username, company_name, role FROM users WHERE id = ?",
                             (movement.get("user_id"),), one=True) or {}
            detail.update({
                "kind": "movement",
                "direction": movement.get("direction"),
                "amount": round(int(movement.get("amount_minor") or 0) / 100.0, 2),
                "category": movement.get("category"),
                "description": movement.get("description"),
                "status": "completed",
                "created_at": movement.get("created_at"),
                "created_label": _wallet_stamp(movement.get("created_at")),
                "balance_after": round(int(movement.get("balance_after_minor") or 0) / 100.0, 2),
                "payer": owner.get("company_name") or owner.get("username") or "—",
                "payer_username": owner.get("username"),
                "payee": "BizHub Wallet" if str(movement.get("direction")) == "credit" else "Payout",
                "channel": "Wallet",
            })

        intent = query_db("SELECT * FROM payment_intents WHERE reference = ?", (reference,), one=True)
        if intent:
            if not admin and int(intent.get("user_id") or 0) != int(user["id"]):
                return jsonify({"success": False, "error": "That transaction is not yours."}), 403
            owner = query_db("SELECT id, username, company_name FROM users WHERE id = ?",
                             (intent.get("user_id"),), one=True) or {}
            detail.update({
                "kind": "topup",
                "direction": "credit",
                "amount": round(int(intent.get("amount_minor") or 0) / 100.0, 2),
                "category": "wallet_funding",
                "description": "Wallet top-up",
                "status": intent.get("status"),
                "created_at": intent.get("created_at"),
                "created_label": _wallet_stamp(intent.get("created_at")),
                "payer": owner.get("company_name") or owner.get("username") or "—",
                "payer_username": owner.get("username"),
                "payee": "BizHub Wallet",
                "channel": intent.get("provider") or "Paystack",
            })

        withdrawal = query_db("SELECT * FROM wallet_withdrawals WHERE reference = ?", (reference,), one=True)
        if withdrawal:
            if not admin and int(withdrawal.get("user_id") or 0) != int(user["id"]):
                return jsonify({"success": False, "error": "That transaction is not yours."}), 403
            owner = query_db("SELECT id, username, company_name FROM users WHERE id = ?",
                             (int(withdrawal.get("user_id")),), one=True) or {}
            detail.update({
                "kind": "withdrawal",
                "direction": "debit",
                "amount": round(int(withdrawal.get("amount_minor") or 0) / 100.0, 2),
                "fee": round(int(withdrawal.get("fee_minor") or 0) / 100.0, 2),
                "category": "withdrawal",
                "description": "Withdrawal to %s" % (withdrawal.get("destination") or "account"),
                "status": withdrawal.get("status"),
                "created_at": withdrawal.get("created_at"),
                "created_label": _wallet_stamp(withdrawal.get("created_at")),
                "processed_label": _wallet_stamp(withdrawal.get("processed_at")) if withdrawal.get("processed_at") else "",
                "payer": owner.get("company_name") or owner.get("username") or "—",
                "payer_username": owner.get("username"),
                "payee": withdrawal.get("destination") or "—",
                "channel": withdrawal.get("network") or "MoMo",
                "note": withdrawal.get("note") or withdrawal.get("failure_reason") or "",
                "processed_by": withdrawal.get("processed_by") or "",
            })

        if detail.get("kind") == "movement" and not movement:
            return jsonify({"success": False, "error": "That transaction was not found."}), 404
        return jsonify({"success": True, "transaction": detail})

    _wallet_register("wallet_topup", "/wallet/topup", wallet_topup, ["POST"])
    _wallet_register("wallet_topup_callback", "/wallet/topup/callback", wallet_topup_callback, ["GET"])
    _wallet_register("wallet_withdraw", "/wallet/withdraw", wallet_withdraw, ["POST"])
    _wallet_register("tozots_wallet_withdraw", "/admin/tozots-wallet/withdraw", tozots_wallet_withdraw, ["POST"])
    _wallet_register(
        "tozots_withdrawal_release",
        "/admin/tozots-wallet/withdrawals/<reference>/release",
        tozots_withdrawal_release, ["POST"],
    )
    _wallet_register(
        "tozots_withdrawal_reject",
        "/admin/tozots-wallet/withdrawals/<reference>/reject",
        tozots_withdrawal_reject, ["POST"],
    )
    _wallet_register(
        "wallet_transaction_detail",
        "/api/wallet/transactions/<reference>",
        wallet_transaction_detail, ["GET"],
    )


try:
    _wallet_install_routes()
except Exception:  # pragma: no cover - never break the app on a route clash
    logger.exception("BizHub Wallet routes could not be installed")
