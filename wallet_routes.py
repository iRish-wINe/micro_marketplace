"""BizHub Wallet and Tozots Wallet routes.

One engine, one ledger, two labels:
  - customers see "BizHub Wallet"
  - admins see "Tozots Wallet" (the platform's own earnings account)

Both read the same double-entry books, so the two views can never disagree.
"""
import hashlib
import hmac
import json
import logging
import os

from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    session,
)

from datetime import datetime, timezone
from urllib.parse import urlencode

from payments import PaymentError, to_major, to_minor

try:
    import subscriptions as subscription_rules
except Exception:  # pragma: no cover - the module ships with the app
    subscription_rules = None

BLUEPRINT_NAME = "bizhub_wallet"

logger = logging.getLogger(__name__)


def build_wallet_blueprint(db, engine, is_admin):
    bp = Blueprint(BLUEPRINT_NAME, __name__)

    # Subscription billing debits the member wallet and credits the Tozots
    # Wallet subscription account (4000). The rules module cannot import the
    # engine without a cycle, so it is handed over here.
    try:
        from subscriptions import register_wallet_engine

        register_wallet_engine(engine)
    except Exception:
        logger.debug("Subscription wallet engine not registered", exc_info=True)

    @bp.context_processor
    def _wallet_globals():
        """Shared template globals — footer year and vendor earnings."""
        payable = 0.0
        try:
            username = session.get("username")
            if username:
                row = db(
                    "SELECT id, role FROM users WHERE username = ?", (username,), one=True
                )
                if row and row.get("role") in ("Vendor", "Fast Food"):
                    payable = engine.ledger.payable_balance(int(row["id"])) / 100.0
        except Exception:
            payable = 0.0
        return {
            "current_year": datetime.now(timezone.utc).year,
            "vendor_payable": payable,
        }

    # ------------------------------------------------------------------ helpers

    def current_user():
        username = session.get("username") or session.get("admin_username")
        if not username:
            return None
        row = db("SELECT * FROM users WHERE username = ?", (username,), one=True)
        if row:
            return row
        if session.get("is_admin"):
            return {"id": 0, "username": username, "role": "Admin", "email": ""}
        return None

    def require_user():
        user = current_user()
        if not user:
            return None, redirect("/login")
        return user, None

    def require_admin():
        user = current_user()
        if not user:
            return None, redirect("/login")
        if not is_admin():
            flash("That page is for administrators only.", "error")
            return None, redirect("/wallet")
        return user, None

    def engine_ready():
        if engine is None:
            flash("BizHub Payments is not available right now.", "error")
            return False
        return True

    def wallet_sync_status():
        """Is the member wallet ledger in step with the Tozots platform wallet?

        Two independent checks: the books must balance (debits == credits) and
        the last reconciliation must have found no drift. Both wallets render
        this strip, so the answer is the same on either page.
        """
        try:
            totals = db(
                "SELECT "
                "COALESCE(SUM(CASE WHEN direction = 'debit' THEN amount_minor ELSE 0 END), 0) AS debits, "
                "COALESCE(SUM(CASE WHEN direction = 'credit' THEN amount_minor ELSE 0 END), 0) AS credits "
                "FROM ledger_entries",
                one=True,
            ) or {}
            debits = int(totals.get("debits") or 0)
            credits = int(totals.get("credits") or 0)
            members = db(
                "SELECT COALESCE(SUM(CASE WHEN e.direction = 'credit' THEN e.amount_minor "
                "ELSE -e.amount_minor END), 0) AS net "
                "FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id "
                "WHERE a.code = '2000' AND a.owner_id > 0",
                one=True,
            ) or {}
            last = db(
                "SELECT checked, fixed, drift_total, created_at "
                "FROM wallet_reconciliation_log ORDER BY id DESC LIMIT 1",
                one=True,
            ) or {}
            platform_minor = int(engine.tozots_wallet_balance() or 0)
            last_fixed = int(last.get("fixed") or 0)
            return {
                "balanced": debits == credits,
                "difference": to_major(abs(debits - credits)),
                "member_total": to_major(int(members.get("net") or 0)),
                "platform_total": to_major(platform_minor),
                "last_run": (last.get("created_at") or "")[:16],
                "last_checked": int(last.get("checked") or 0),
                "last_fixed": last_fixed,
                "last_drift": float(last.get("drift_total") or 0),
                "up_to_date": (debits == credits) and last_fixed == 0,
            }
        except Exception:
            logger.warning("Wallet sync status unavailable", exc_info=True)
            return None

    def latest_reconcile_log():
        try:
            return db(
                "SELECT checked, fixed, drift_total, created_at "
                "FROM wallet_reconciliation_log ORDER BY id DESC LIMIT 1",
                one=True,
            )
        except Exception:
            return None

    def settle_platform_topup(reference, amount_minor, admin_id):
        """Move a confirmed top-up into the Tozots platform wallet exactly once.

        If the engine's capture already credited the admin's member wallet we
        transfer it across; otherwise the money is booked straight from cash.
        """
        if amount_minor <= 0:
            return False
        try:
            existing = db(
                "SELECT id FROM ledger_transactions WHERE reference = ?", (reference,), one=True
            )
            if existing:
                move_ref = reference + "-MOVE"
                if db("SELECT id FROM ledger_transactions WHERE reference = ?", (move_ref,), one=True):
                    return False
                lines = [
                    ("2000", int(admin_id or 0), "debit", amount_minor),
                    ("4020", 0, "credit", amount_minor),
                ]
                ref = move_ref
            else:
                lines = [("1000", 0, "debit", amount_minor), ("4020", 0, "credit", amount_minor)]
                ref = reference
            engine.ledger.post(
                reference=ref,
                category="tozots_topup",
                description="Tozots Wallet top-up from bank/card",
                lines=lines,
                currency="GHS",
            )
            return True
        except Exception:
            logger.exception("Could not settle the Tozots Wallet top-up %s", reference)
            return False

    def wallet_entries(user_id, limit=40, date_from="", date_to="", entry_type="all"):
        clauses = ["a.code = '2000'", "a.owner_id = ?"]
        params = [int(user_id)]
        if date_from:
            clauses.append("substr(t.created_at, 1, 10) >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("substr(t.created_at, 1, 10) <= ?")
            params.append(date_to)
        if entry_type == "credit":
            clauses.append("e.direction = 'credit'")
        elif entry_type == "debit":
            clauses.append("e.direction = 'debit'")
        params.append(int(limit))
        rows = db(
            "SELECT t.reference, t.category, t.description, t.created_at, "
            "e.direction, e.amount_minor "
            "FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY e.id DESC LIMIT ?",
            tuple(params),
        ) or []
        for row in rows:
            amount = int(row.get("amount_minor") or 0)
            row["signed_minor"] = amount if row.get("direction") == "credit" else -amount
        return rows

    # ------------------------------------------------------------------ customer

    @bp.route("/wallet")
    def wallet_home():
        if is_admin():
            return redirect("/admin/tozots-wallet")
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/")

        balance = engine.wallet_balance(user["id"])
        totals = db(
            "SELECT "
            "COALESCE(SUM(CASE WHEN e.direction = 'credit' THEN e.amount_minor ELSE 0 END), 0) AS money_in, "
            "COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_minor ELSE 0 END), 0) AS money_out "
            "FROM ledger_entries e "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE a.code = '2000' AND a.owner_id = ?",
            (int(user["id"]),),
            one=True,
        ) or {}
        money_in = int(totals.get("money_in") or 0)
        money_out = int(totals.get("money_out") or 0)
        intents = db(
            "SELECT reference, category, purpose, amount_minor, currency, status, created_at "
            "FROM payment_intents WHERE user_id = ? ORDER BY id DESC LIMIT 20",
            (user["id"],),
        ) or []
        withdrawals = db(
            "SELECT reference, amount_minor, destination, network, status, created_at "
            "FROM wallet_withdrawals WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (user["id"],),
        ) or []

        pending_withdrawals = sum(
            int(w["amount_minor"]) for w in withdrawals
            if w["status"] in ("pending", "processing")
        )
        location = (
            (user.get("business_location") or "").strip()
            or ", ".join(
                part for part in [
                    (user.get("delivery_town") or "").strip(),
                    (user.get("delivery_region") or "").strip(),
                ] if part
            )
            or "Ghana"
        )
        wallet_id = (
            subscription_rules.wallet_id_for(user)
            if subscription_rules
            else f"BH-W-{int(user['id']):06d}"
        )
        member_since = (user.get("registered_at") or "")[:10]
        date_from = (request.args.get("from") or "").strip()
        date_to = (request.args.get("to") or "").strip()
        entry_type = (request.args.get("type") or "all").strip().lower()
        if entry_type not in ("all", "credit", "debit"):
            entry_type = "all"

        # Wallet card: status badge, renewal countdown and the receipt inbox.
        subscription = (
            subscription_rules.subscription_status(user) if subscription_rules else {}
        )
        badge = (
            subscription_rules.balance_badge(
                to_major(balance), to_major(pending_withdrawals)
            )
            if subscription_rules
            else {}
        )
        receipts = (
            subscription_rules.receipts_for(user["id"]) if subscription_rules else []
        )
        collection = (
            subscription_rules.tozots_collection_account() if subscription_rules else {}
        )

        return render_template(
            "wallet.html",
            user=user,
            balance_minor=balance,
            balance=to_major(balance),
            entries=wallet_entries(user["id"], date_from=date_from, date_to=date_to, entry_type=entry_type),
            date_from=date_from,
            date_to=date_to,
            entry_type=entry_type,
            intents=intents,
            withdrawals=withdrawals,
            money_in=to_major(money_in),
            money_out=to_major(money_out),
            pending_withdrawals=to_major(pending_withdrawals),
            paystack_enabled=bool(getattr(engine.providers.get("paystack"), "enabled", False)),
            location=location,
            wallet_id=wallet_id,
            member_since=member_since,
            sync_status=wallet_sync_status(),
            subscription=subscription,
            balance_badge=badge,
            receipts=receipts,
            tozots_collection=collection,
        )

    @bp.route("/wallet/topup", methods=["POST"])
    def wallet_topup():
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/wallet")

        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0
        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/wallet")

        method = (request.form.get("method") or "card").strip().lower()
        if method not in ("card", "bank", "momo"):
            method = "card"
        try:
            intent = engine.create_intent(
                user["id"],
                "wallet_funding",
                to_minor(amount),
                purpose="Wallet top-up",
                channel="paystack",
                metadata={"email": user.get("email") or "", "method": method},
            )
            callback = request.url_root.rstrip("/") + "/wallet/topup/callback"
            result = engine.initialize(intent["reference"], callback_url=callback)
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/wallet")

        if result.get("ok") and result.get("authorization_url"):
            return redirect(result["authorization_url"])

        flash(result.get("error") or result.get("message") or "Could not start the payment.", "error")
        return redirect("/wallet")

    @bp.route("/wallet/topup/callback")
    def wallet_topup_callback():
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/wallet")

        reference = request.args.get("reference") or request.args.get("trxref") or ""
        if not reference:
            flash("Missing payment reference.", "error")
            return redirect("/wallet")

        result = engine.capture(reference)
        if not result.get("ok"):
            flash(result.get("error") or "Payment was not confirmed.", "error")
            return redirect("/wallet")

        # Receipt first: the member must see proof of the deposit even if the
        # renewal retry below fails.
        intent_row = db(
            "SELECT amount_minor, metadata FROM payment_intents WHERE reference = ?",
            (reference,),
            one=True,
        ) or {}
        amount_minor = int(result.get("amount_minor") or intent_row.get("amount_minor") or 0)
        try:
            method = (json.loads(intent_row.get("metadata") or "{}") or {}).get("method") or "card"
        except Exception:
            method = "card"

        balance_after = to_major(engine.wallet_balance(user["id"]))
        if subscription_rules and amount_minor:
            subscription_rules.send_topup_receipt(
                user,
                to_major(amount_minor),
                balance_after,
                method=method,
                reference=reference,
            )
        flash(
            f"Wallet topped up with GH₵{to_major(amount_minor):,.2f}. "
            "Your receipt is in the app and on your phone.",
            "success",
        )

        # "Top up and it pays immediately" has to be literally true, so a lapsed
        # renewal is retried here instead of waiting for the next hourly sweep.
        if subscription_rules:
            try:
                retry = subscription_rules.retry_subscription_shortfall_after_topup(
                    user["id"], amount_minor
                )
                if retry.get("paid"):
                    flash(
                        "Your subscription renewed automatically from the top-up.",
                        "success",
                    )
            except Exception:
                logger.exception(
                    "Post-top-up renewal retry failed for user %s", user["id"]
                )
        return redirect("/wallet")

    @bp.route("/wallet/pay-subscription", methods=["POST"])
    def wallet_pay_subscription():
        """Renew a vendor or delivery plan straight from the wallet balance."""
        user, response = require_user()
        if response:
            return response
        if not subscription_rules:
            flash("Subscription billing is not available right now.", "error")
            return redirect("/wallet")

        # The subscription pages post plan_type/billing_cycle; the wallet page
        # posts plan/cycle. Accept both so either entry point works.
        plan = (request.form.get("plan") or request.form.get("plan_type") or "premium").lower()
        cycle = (request.form.get("cycle") or request.form.get("billing_cycle") or "monthly").lower()
        if plan not in ("premium", "super"):
            plan = "premium"
        if cycle not in ("monthly", "yearly"):
            cycle = "monthly"

        amount = subscription_rules.subscription_price(user.get("role"), plan, cycle)
        if amount is None:
            flash("That plan is not available for your account.", "error")
            return redirect("/wallet")

        balance = to_major(engine.wallet_balance(user["id"])) if engine else 0.0
        if balance < amount:
            shortfall = round(amount - balance, 2)
            flash(
                f"Top up GH₵{shortfall:.2f} to renew your {plan.capitalize()} plan. "
                "The renewal is charged the moment your wallet is funded.",
                "error",
            )
            return redirect(
                f"/wallet?pay_subscription=1&topup=1&amount={shortfall:.2f}"
                f"&due={amount:.2f}&plan={plan}&cycle={cycle}"
            )

        # The reference is mandatory at the ledger layer: generate one when the
        # member leaves the field blank, never pass an empty string through.
        reference = (request.form.get("reference") or "").strip()
        if not reference:
            reference = (
                f"SUBWALLET-{user['id']}-{int(datetime.now(timezone.utc).timestamp())}"
            )

        outcome = subscription_rules.pay_subscription_from_wallet(
            user, plan, cycle, reference=reference
        )
        if outcome.get("ok"):
            flash(
                outcome.get("message") or "Subscription renewed from your wallet.",
                "success",
            )
        else:
            flash(
                outcome.get("message") or "The wallet charge did not go through.",
                "error",
            )
        return redirect("/wallet")

    @bp.route("/wallet/subscription/auto-renew", methods=["POST"])
    def wallet_subscription_autorenew():
        """Toggle wallet auto-renew for the signed-in subscriber."""
        user, response = require_user()
        if response:
            return response
        if not subscription_rules:
            flash("Subscription billing is not available right now.", "error")
            return redirect("/wallet")
        enabled = (request.form.get("enabled") or "").strip() in ("1", "true", "on", "yes")
        if subscription_rules.set_auto_renew(user["id"], enabled):
            flash(
                "Auto-renew is on. We will charge your wallet before the plan lapses."
                if enabled
                else "Auto-renew is off. Renew manually when you are ready.",
                "success",
            )
        else:
            flash("Could not update auto-renew. Try again.", "error")
        return redirect("/wallet")

    @bp.route("/wallet/paystack/webhook", methods=["POST"])
    def paystack_webhook():
        """Server-to-server confirmation so deposits settle even if the buyer
        closes the browser before the callback fires."""
        secret = os.environ.get("PAYSTACK_SECRET_KEY", "")
        if not secret:
            return ("", 503)
        signature = request.headers.get("x-paystack-signature", "")
        expected = hmac.new(secret.encode(), request.get_data(), hashlib.sha512).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return ("", 401)
        event = request.get_json(silent=True) or {}
        event_name = event.get("event")
        data = event.get("data") or {}
        reference = data.get("reference") or ""
        if event_name == "charge.success" and reference:
            engine.capture(reference, provider_name="paystack")
        elif event_name == "charge.failed" and reference:
            # Without this the intent sat pending forever: the member saw a
            # top-up that never arrived and never failed either.
            try:
                db(
                    "UPDATE payment_intents SET status = 'failed' "
                    "WHERE reference = ? AND status = 'pending'",
                    (reference,),
                )
            except Exception:
                logger.debug("Could not mark intent %s failed", reference, exc_info=True)
        elif event_name == "transfer.success" and reference:
            # Prefer the engine's settlement so the ledger stays balanced; the
            # direct UPDATE is only a fallback for older engine builds.
            settle = getattr(engine, "settle_withdrawal", None)
            if callable(settle):
                settle(reference)
            else:
                db("UPDATE wallet_withdrawals SET status = 'paid' WHERE reference = ?", (reference,))
        elif event_name == "transfer.failed" and reference:
            engine.fail_withdrawal(reference, reason="Paystack transfer failed")
        return ("", 200)

    @bp.route("/wallet/withdraw", methods=["POST"])
    def wallet_withdraw():
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/wallet")

        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0
        method = (request.form.get("method") or "momo").strip().lower()
        if method not in ("momo", "bank", "card"):
            method = "momo"
        destination = (request.form.get("destination") or "").strip()
        network = (request.form.get("network") or "").strip()

        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/wallet")

        if method == "bank":
            bank_name = (request.form.get("bank_name") or "").strip()
            if not destination or not bank_name:
                flash("Add the bank name and account number before withdrawing.", "error")
                return redirect("/wallet")
            destination = f"{bank_name} - {destination}"
            network = "Bank"
        elif method == "card":
            if not destination:
                flash("Add the card number you want to withdraw to.", "error")
                return redirect("/wallet")
            network = "Card"
        else:
            destination = destination or (user.get("momo_number") or "").strip()
            network = network or (user.get("momo_network") or "").strip()
            if not destination:
                flash("Add a mobile money number before withdrawing.", "error")
                return redirect("/wallet")

        try:
            result = engine.request_withdrawal(user["id"], to_minor(amount), destination, network)
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/wallet")

        if result.get("status") == "processing":
            flash("Withdrawal sent to your mobile money. It will confirm shortly.", "success")
        else:
            flash("Withdrawal requested. It will be paid out shortly.", "success")
        return redirect("/wallet")

    @bp.route("/wallet/transfer", methods=["POST"])
    def wallet_transfer():
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/wallet")

        # The form posts recipient_id; older links post a username. Accept both.
        recipient_name = (request.form.get("recipient") or "").strip().lstrip("@")
        recipient_id = (request.form.get("recipient_id") or "").strip()
        note = (request.form.get("note") or "").strip()[:120]
        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0

        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/wallet")

        recipient = None
        if recipient_id:
            try:
                recipient = db(
                    "SELECT id, username FROM users WHERE id = ?", (int(recipient_id),), one=True
                )
            except (TypeError, ValueError):
                recipient = None
        if not recipient and recipient_name:
            recipient = db(
                "SELECT id, username FROM users WHERE username = ?", (recipient_name,), one=True
            )
        if not recipient and recipient_name and subscription_rules:
            # Wallet IDs are the thing people actually quote to each other.
            recipient = db(
                "SELECT id, username FROM users WHERE wallet_id = ?",
                (recipient_name.upper(),),
                one=True,
            )
        if not recipient:
            flash("No BizHub account matches that recipient.", "error")
            return redirect("/wallet")
        if int(recipient["id"]) == int(user["id"]):
            flash("You cannot send money to your own wallet.", "error")
            return redirect("/wallet")

        try:
            engine.transfer_wallet(
                user["id"], recipient["id"], to_minor(amount),
                note=note or f"Transfer to @{recipient['username']}",
            )
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/wallet")

        flash(f"Sent GH₵{amount:,.2f} to @{recipient['username']}.", "success")
        return redirect("/wallet")

    # ------------------------------------------------------------------ admin

    @bp.route("/admin/tozots-wallet")
    def tozots_wallet():
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/")

        ledger = engine.ledger
        breakdown = [
            {"label": "Subscriptions", "emoji": "🔁", "code": "4000",
             "amount_minor": ledger.balance("4000")},
            {"label": "2% commission", "emoji": "🤝", "code": "4010",
             "amount_minor": ledger.balance("4010")},
            {"label": "Other fees", "emoji": "⚡", "code": "4020",
             "amount_minor": ledger.balance("4020")},
        ]
        for item in breakdown:
            item["amount"] = to_major(item["amount_minor"])

        recent = db(
            "SELECT t.reference, t.category, t.description, t.created_at, "
            "COALESCE(SUM(CASE WHEN e.direction = 'credit' THEN e.amount_minor ELSE 0 END), 0) AS credited "
            "FROM ledger_transactions t "
            "LEFT JOIN ledger_entries e ON e.transaction_id = t.id "
            "GROUP BY t.id, t.reference, t.category, t.description, t.created_at "
            "ORDER BY t.id DESC LIMIT 30"
        ) or []

        withdrawals = db(
            "SELECT reference, user_id, amount_minor, destination, network, status, created_at "
            "FROM wallet_withdrawals ORDER BY id DESC LIMIT 20"
        ) or []

        hive_rows = 0
        try:
            row = db(
                "SELECT COUNT(*) AS c FROM tozots_hive_monthly_fees WHERE fee_collected = 1",
                one=True,
            )
            hive_rows = int((row or {}).get("c") or 0)
        except Exception:
            hive_rows = 0

        start_date = (request.args.get("start_date") or "").strip()
        end_date = (request.args.get("end_date") or "").strip()
        start_time = (request.args.get("start_time") or "").strip()
        end_time = (request.args.get("end_time") or "").strip()
        category = (request.args.get("category") or "").strip()

        where = []
        params = []
        if start_date:
            where.append("t.created_at >= ?")
            params.append(start_date + "T00:00:00")
        if end_date:
            where.append("t.created_at <= ?")
            params.append(end_date + "T23:59:59.999999")
        if start_time:
            where.append("substr(t.created_at, 12, 5) >= ?")
            params.append(start_time)
        if end_time:
            where.append("substr(t.created_at, 12, 5) <= ?")
            params.append(end_time)
        if category:
            where.append("t.category = ?")
            params.append(category)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        category_rows = db(
            "SELECT DISTINCT category FROM ledger_transactions ORDER BY category"
        ) or []
        categories = [row["category"] for row in category_rows]

        try:
            page = max(1, int(request.args.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = int(request.args.get("per_page", 25))
        except (TypeError, ValueError):
            per_page = 25
        if per_page not in (10, 25, 50, 100):
            per_page = 25

        count_row = db(
            "SELECT COUNT(*) AS c FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id"
            + where_sql,
            tuple(params),
            one=True,
        ) or {}
        total_count = int(count_row.get("c") or 0)
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        page = min(page, total_pages)
        offset = (page - 1) * per_page
        page_numbers = list(range(max(1, page - 3), min(total_pages, page + 3) + 1))

        filter_params = {
            key: value for key, value in {
                "start_date": start_date,
                "end_date": end_date,
                "start_time": start_time,
                "end_time": end_time,
                "category": category,
            }.items() if value
        }
        filter_query = urlencode(filter_params)

        accounts = db(
            "SELECT a.code, a.name, a.type, a.owner_id, "
            "COALESCE(SUM(CASE WHEN e.direction = 'credit' THEN e.amount_minor ELSE -e.amount_minor END), 0) AS balance_minor "
            "FROM ledger_accounts a "
            "LEFT JOIN ledger_entries e ON e.account_id = a.id "
            "GROUP BY a.id, a.code, a.name, a.type, a.owner_id "
            "ORDER BY a.code, a.owner_id"
        ) or []
        for account in accounts:
            account["balance"] = to_major(account["balance_minor"])

        audit_entries = db(
            "SELECT t.reference, t.category, t.description, t.created_at, "
            "a.code AS account_code, a.name AS account_name, a.owner_id, "
            "e.direction, e.amount_minor "
            "FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id "
            "JOIN ledger_accounts a ON a.id = e.account_id"
            + where_sql +
            " ORDER BY e.id DESC LIMIT ? OFFSET ?",
            tuple(params) + (per_page, offset),
        ) or []
        for entry in audit_entries:
            entry["amount"] = to_major(entry["amount_minor"])

        totals = db(
            "SELECT "
            "COALESCE(SUM(CASE WHEN e.direction = 'debit' THEN e.amount_minor ELSE 0 END), 0) AS debits, "
            "COALESCE(SUM(CASE WHEN e.direction = 'credit' THEN e.amount_minor ELSE 0 END), 0) AS credits "
            "FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id"
            + where_sql,
            tuple(params),
            one=True,
        ) or {}
        total_debits = int(totals.get("debits") or 0)
        total_credits = int(totals.get("credits") or 0)
        difference = total_debits - total_credits
        total_earnings = sum(int(item["amount_minor"]) for item in breakdown)

        active_filters = []
        if start_date:
            active_filters.append({"key": "start_date", "label": f"From {start_date}"})
        if end_date:
            active_filters.append({"key": "end_date", "label": f"To {end_date}"})
        if start_time:
            active_filters.append({"key": "start_time", "label": f"After {start_time}"})
        if end_time:
            active_filters.append({"key": "end_time", "label": f"Before {end_time}"})
        if category:
            active_filters.append({"key": "category", "label": category.replace("_", " ").title()})
        has_filters = bool(active_filters)

        balance_minor = engine.tozots_wallet_balance()
        return render_template(
            "tozots_wallet.html",
            user=user,
            balance_minor=balance_minor,
            balance=to_major(balance_minor),
            earnings=to_major(engine.platform_earnings()),
            drawn=to_major(ledger.raw_net("3000")),
            breakdown=breakdown,
            total_earnings=to_major(total_earnings),
            accounts=accounts,
            audit_entries=audit_entries,
            total_debits=to_major(total_debits),
            total_credits=to_major(total_credits),
            difference=to_major(difference),
            recent=recent,
            withdrawals=withdrawals,
            hive_fee_rows=hive_rows,
            trial_balance=ledger.trial_balance(),
            filters={
                "start_date": start_date,
                "end_date": end_date,
                "start_time": start_time,
                "end_time": end_time,
                "category": category,
            },
            categories=categories,
            active_filters=active_filters,
            has_filters=has_filters,
            filtered_count=total_count,
            page=page,
            per_page=per_page,
            total_pages=total_pages,
            total_count=total_count,
            page_numbers=page_numbers,
            has_prev=page > 1,
            has_next=page < total_pages,
            filter_query=filter_query,
            reconcile_log=latest_reconcile_log(),
            sync_status=wallet_sync_status(),
            renewal_health=(
                subscription_rules.renewal_health() if subscription_rules else {}
            ),
        )

    @bp.route("/admin/tozots-wallet/topup", methods=["POST"])
    def tozots_topup():
        """Fund the Tozots Wallet from a bank account, card or mobile money."""
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/admin/tozots-wallet")

        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0
        method = (request.form.get("method") or "card").strip().lower()
        if method not in ("card", "bank", "momo"):
            method = "card"
        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/admin/tozots-wallet")

        try:
            intent = engine.create_intent(
                int(user.get("id") or 0),
                "tozots_topup",
                to_minor(amount),
                purpose="Tozots Wallet top-up",
                channel="paystack",
                metadata={
                    "email": user.get("email") or "",
                    "method": method,
                    "scope": "platform",
                },
            )
            callback = request.url_root.rstrip("/") + "/admin/tozots-wallet/topup/callback"
            result = engine.initialize(intent["reference"], callback_url=callback)
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/admin/tozots-wallet")

        if result.get("ok") and result.get("authorization_url"):
            return redirect(result["authorization_url"])

        flash(result.get("error") or result.get("message") or "Could not start the top-up.", "error")
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/topup/callback")
    def tozots_topup_callback():
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/admin/tozots-wallet")

        reference = request.args.get("reference") or request.args.get("trxref") or ""
        if not reference:
            flash("Missing payment reference.", "error")
            return redirect("/admin/tozots-wallet")

        result = engine.capture(reference)
        if not result.get("ok"):
            flash(result.get("error") or "Payment was not confirmed.", "error")
            return redirect("/admin/tozots-wallet")

        intent = db(
            "SELECT amount_minor FROM payment_intents WHERE reference = ?", (reference,), one=True
        ) or {}
        amount_minor = int(intent.get("amount_minor") or 0)
        if settle_platform_topup(reference, amount_minor, user.get("id")):
            flash(
                f"Tozots Wallet topped up with GH₵{to_major(amount_minor):,.2f}.",
                "success",
            )
        else:
            flash("Payment confirmed, but the wallet entry was already recorded.", "success")
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/reconcile", methods=["POST"])
    def tozots_reconcile():
        """Sync every member wallet with the ledger and report the drift."""
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/admin/tozots-wallet")

        try:
            from core import reconcile_wallet_balances
        except Exception:
            reconcile_wallet_balances = None
        if not callable(reconcile_wallet_balances):
            flash("Wallet reconciliation is not available on this deployment.", "error")
            return redirect("/admin/tozots-wallet")

        result = reconcile_wallet_balances() or {}
        if not result.get("ok"):
            flash(result.get("error") or "Reconciliation failed.", "error")
        elif result.get("fixed"):
            flash(
                f"Reconciled {result.get('checked', 0)} wallet(s) and corrected "
                f"{result['fixed']} balance(s).",
                "success",
            )
        else:
            flash(
                f"All {result.get('checked', 0)} wallet(s) already match the ledger — "
                "the wallet is up to date with the Tozots Wallet.",
                "success",
            )
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/sync-hive", methods=["POST"])
    def tozots_sync_hive():
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/")

        result = engine.migrate_hive_fees()
        if not result.get("available"):
            flash("The Hive fee table is not present on this database.", "error")
        elif result["migrated"]:
            flash(
                f"Moved {result['migrated']} Hive fee(s) worth "
                f"GH₵{to_major(result['total_minor']):,.2f} into the Tozots Wallet.",
                "success",
            )
        else:
            flash("Nothing new to migrate — the Tozots Wallet is already up to date.", "success")
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/withdraw", methods=["POST"])
    def tozots_withdraw():
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/")

        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0
        destination = (request.form.get("destination") or "").strip()
        method = (request.form.get("method") or "bank").strip().lower()
        if method not in ("bank", "card", "momo"):
            method = "bank"

        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/admin/tozots-wallet")

        if method == "bank":
            bank_name = (request.form.get("bank_name") or "").strip()
            if not destination or not bank_name:
                flash("Add the bank name and account number before withdrawing.", "error")
                return redirect("/admin/tozots-wallet")
            destination = f"{bank_name} - {destination}"
        elif method == "card":
            if not destination:
                flash("Add the card number you want to withdraw to.", "error")
                return redirect("/admin/tozots-wallet")
            destination = f"Card - {destination}"
        elif not destination:
            flash("Add the mobile money number before withdrawing.", "error")
            return redirect("/admin/tozots-wallet")

        try:
            engine.admin_withdraw(
                to_minor(amount),
                destination=destination,
                reason=f"Tozots Wallet withdrawal ({method}) to {destination}",
            )
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/admin/tozots-wallet")

        flash(f"GH₵{amount:,.2f} withdrawn from the Tozots Wallet.", "success")
        return redirect("/admin/tozots-wallet")

    return bp
