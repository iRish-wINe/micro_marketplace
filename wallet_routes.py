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
import re
import uuid

from flask import (
    Blueprint,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
)

from datetime import datetime, timezone
from urllib.parse import urlencode

from payments import PaymentError, to_major, to_minor

try:  # same constants engine.py posts with
    from ledger import CREDIT, DEBIT
except Exception:  # pragma: no cover - ledger always ships with payments
    DEBIT, CREDIT = "debit", "credit"

CLEARING = "1000"
WALLET_LIABILITY = "2000"
# The platform wallet is modelled as equity, not revenue: a top-up is the
# owner putting money in, a withdrawal is the owner taking money out. Booking
# either one against a revenue account is what made "fees collected" grow
# every time the admin withdrew.
PLATFORM_CONTRIBUTIONS = "3010"
PLATFORM_DRAWINGS = "3020"
PLATFORM_REVENUE_CODES = ("4000", "4010", "4020")
# Payout fee on money leaving the Tozots wallet. Same rule the member wallet
# uses for transfers, so the platform is not inventing a second schedule.
PLATFORM_PAYOUT_FEE_MINOR = 100
PLATFORM_PAYOUT_FEE_THRESHOLD_MINOR = 1200
from paystack_config import active_paystack_secret_key
from werkzeug.security import generate_password_hash

try:
    import subscriptions as subscription_rules
except Exception:  # pragma: no cover - the module ships with the app
    subscription_rules = None

BLUEPRINT_NAME = "bizhub_wallet"

logger = logging.getLogger(__name__)

# Paystack refuses the whole charge with "Invalid email address passed" when
# the field is blank or malformed, so every charge needs a real address.
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
DEFAULT_BILLING_EMAIL = (
    os.environ.get("TOZOTS_BILLING_EMAIL", "").strip() or "billing@bizhubmarket.shop"
)

CATEGORY_LABELS = {
    "wallet_funding": "Top-up",
    "wallet_transfer": "Transfer",
    "subscription": "Subscription",
    "marketplace": "Marketplace payment",
    "platform_fee": "Platform fee",
    "service": "Service payment",
    "withdrawal": "Withdrawal",
    "payout": "Payout",
    "admin_withdrawal": "Platform withdrawal",
    "tozots_topup": "Platform top-up",
}

# Every transfer of GH₵12.00 or more carries a flat GH₵1.00 BizHub fee. The
# threshold and the fee live here so the form notice, the ledger line and the
# receipt can never disagree.
TRANSFER_FEE_THRESHOLD_MINOR = 1200
TRANSFER_FEE_MINOR = 100


def transfer_fee_minor(amount_minor):
    """The flat fee charged on one transfer, in minor units."""
    try:
        amount = int(amount_minor or 0)
    except (TypeError, ValueError):
        amount = 0
    return TRANSFER_FEE_MINOR if amount >= TRANSFER_FEE_THRESHOLD_MINOR else 0


def paystack_email(user):
    """A valid email for Paystack, whatever the account happens to hold.

    Admin accounts are created without an email and members can sign up by
    phone, so the charge falls back to the platform billing address instead of
    failing the top-up outright.
    """
    getter = getattr(user, "get", None)
    candidates = []
    if callable(getter):
        candidates.extend([getter("email"), getter("username")])
    candidates.extend([os.environ.get("TOZOTS_BILLING_EMAIL"), DEFAULT_BILLING_EMAIL])
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value and EMAIL_PATTERN.match(value):
            return value
    return DEFAULT_BILLING_EMAIL


NETWORK_LABELS = {
    "mtn": "MTN MoMo",
    "telecel": "Telecel Cash",
    "vodafone": "Telecel Cash",
    "airteltigo": "AirtelTigo Money",
    "airtel": "AirtelTigo Money",
    "tigo": "AirtelTigo Money",
}


def wallet_network_label(value):
    """Human label for a stored mobile-money network code.

    Defined here rather than imported from core: core defines its copy after
    the wallet blueprint is built, so importing it raised ImportError and took
    every wallet route down with it.
    """
    key = str(value or "").strip().lower()
    if key in NETWORK_LABELS:
        return NETWORK_LABELS[key]
    return str(value or "").strip() or "Mobile money"


def statement_stamp(value):
    """Readable date for the statement sheets; tolerant of every stored format."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) >= 16:
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return moment.strftime("%d %b %Y \u00b7 %H:%M")
        except ValueError:
            return raw[:16].replace("T", " ")
    return raw


def category_label(category, direction=None):
    key = str(category or "").strip().lower()
    if key in CATEGORY_LABELS:
        return CATEGORY_LABELS[key]
    if key:
        return key.replace("_", " ").title()
    return "Money in" if direction == "credit" else "Money out"


def _payout_error_message(error, destination=""):
    """Turn a provider payout error into something the admin can act on."""
    text = str(error or "").strip() or "The mobile-money transfer was rejected."
    lowered = text.lower()
    if "blacklist" in lowered:
        return (
            "Paystack has blacklisted %s as a transfer recipient, so it will not "
            "accept the payout. This normally means the number is the platform's "
            "own settlement account or was flagged after a failed or reversed "
            "transfer. Use a different mobile-money number, or ask Paystack "
            "support to clear the recipient." % (destination or "that number")
        )
    if "invalid email" in lowered:
        return (
            "Paystack rejected the payout because the account has no valid email "
            "address. Add an email to the admin account and try again."
        )
    return text


def build_wallet_blueprint(db, engine, is_admin):
    bp = Blueprint(BLUEPRINT_NAME, __name__)
    from core import verify_wallet_pin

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

    def ensure_paystack_email(user):
        """Return a Paystack-valid email and repair the account row if needed.

        Paystack builds a transfer recipient from the account email and
        rejects a blank or malformed one with "Invalid Email Address Passed".
        Admin accounts are created without an email and members can sign up by
        phone, so the payout rail failed for exactly the accounts that needed
        it. The billing address is written back once, which fixes every later
        charge and payout for that account.
        """
        if not user:
            return DEFAULT_BILLING_EMAIL
        current = str(user.get("email") or "").strip()
        if current and EMAIL_PATTERN.match(current):
            return current
        fallback = paystack_email(user)
        user_id = int(user.get("id") or 0)
        if user_id:
            try:
                db(
                    "UPDATE users SET email = ? WHERE id = ? AND COALESCE(email, '') = ?",
                    (fallback, user_id, current),
                )
            except Exception:
                logger.warning(
                    "Could not store a Paystack email for user %s", user_id, exc_info=True
                )
        try:
            user["email"] = fallback
        except Exception:
            pass
        return fallback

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
            platform_minor = platform_wallet_balance()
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

        A top-up is the owner funding the wallet, so it is booked as an owner
        contribution (3010) — never as revenue. Crediting a revenue account
        here is what made the "fees collected" figure grow with money that was
        never a fee.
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
                    (WALLET_LIABILITY, int(admin_id or 0), DEBIT, amount_minor),
                    (PLATFORM_CONTRIBUTIONS, 0, CREDIT, amount_minor),
                ]
                ref = move_ref
            else:
                lines = [
                    (CLEARING, 0, DEBIT, amount_minor),
                    (PLATFORM_CONTRIBUTIONS, 0, CREDIT, amount_minor),
                ]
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

    def platform_wallet_balance():
        """The Tozots wallet balance, computed from the ledger only.

        engine.tozots_wallet_balance() is not used here: it reported a figure
        that grew after a withdrawal, which is exactly the bug the admin saw.
        """
        try:
            return int(engine.ledger.platform_balance() or 0)
        except Exception:
            logger.exception("Could not compute the platform wallet balance")
            return 0

    def platform_payout_fee(amount_minor):
        """Flat GH₵1.00 payout fee on GH₵12.00 and above, else nothing."""
        return (
            PLATFORM_PAYOUT_FEE_MINOR
            if int(amount_minor) >= PLATFORM_PAYOUT_FEE_THRESHOLD_MINOR
            else 0
        )

    def platform_withdrawal_quote(amount_minor, method="momo"):
        """The exact numbers the confirmation step shows, from the same rules
        the posting uses — so the review can never disagree with the ledger.

        The fee is charged on top: the recipient receives the amount entered,
        and the wallet falls by amount + fee.
        """
        amount_minor = int(amount_minor or 0)
        fee_minor = platform_payout_fee(amount_minor)
        total_minor = amount_minor + fee_minor
        before = platform_wallet_balance()
        return {
            "amount_minor": amount_minor,
            "fee_minor": fee_minor,
            "net_minor": amount_minor,
            "total_minor": total_minor,
            "balance_before_minor": before,
            "balance_after_minor": before - total_minor,
            "method": method,
            "can_proceed": amount_minor > 0 and total_minor <= before,
        }

    def post_platform_withdrawal(amount_minor, destination, method, network="", payer=None):
        """Draw money out of the Tozots Wallet and prove the balance fell.

        The posting is written here rather than delegated to the engine so the
        direction is unambiguous: debit drawings (3020), credit cash (1000).
        The balance is re-read afterwards and returned, so the caller can only
        report success when the number actually moved.

        ``payer`` is the admin row the Paystack recipient is built from. It is
        passed in so a missing email can be repaired before the transfer is
        attempted, instead of failing with "Invalid Email Address Passed".
        """
        before = platform_wallet_balance()
        if amount_minor <= 0:
            raise PaymentError("Enter an amount of at least GH₵1.00.")
        if amount_minor > before:
            raise PaymentError(
                "That is more than the Tozots Wallet holds "
                f"(GH₵{to_major(before):,.2f}). No funds were moved."
            )

        fee_minor = platform_payout_fee(amount_minor)
        total_minor = amount_minor + fee_minor
        if total_minor > before:
            raise PaymentError(
                "That amount plus the GH₵%.2f payout fee is more than the Tozots "
                "Wallet holds (GH₵%s). No funds were moved."
                % (to_major(fee_minor), f"{to_major(before):,.2f}")
            )

        reference = "TZ-WDR-%s" % uuid.uuid4().hex[:12].upper()
        provider_note = ""
        if method == "momo":
            paystack = engine.providers.get("paystack")
            if not paystack or not getattr(paystack, "enabled", False):
                raise PaymentError(
                    "Mobile-money withdrawals are unavailable right now. No funds were moved."
                )
            # Paystack builds the transfer recipient from the account email.
            # An admin row without one is rejected with "Invalid Email Address
            # Passed", so make sure the row holds a usable address first.
            ensure_paystack_email(payer)
            result = paystack.transfer(
                amount_minor,
                destination,
                network=network,
                reason="Tozots Wallet withdrawal",
                reference=reference,
            )
            if not result.get("ok"):
                raise PaymentError(
                    _payout_error_message(result.get("error"), destination)
                    + " No funds were moved."
                )
            provider_note = " Paystack accepted the transfer and is settling it."
        else:
            provider_note = (
                " Recorded as a manual payout — settle it with your bank or card provider."
            )

        # The fee is a real cost of the payout rail, not platform income: it
        # leaves with the transfer. Booking it as revenue would put the money
        # straight back into the balance and make the withdrawal look free.
        lines = [
            (PLATFORM_DRAWINGS, 0, DEBIT, total_minor),
            (CLEARING, 0, CREDIT, total_minor),
        ]
        engine.ledger.post(
            reference=reference,
            category="admin_withdrawal",
            description=f"Tozots Wallet withdrawal ({method}) to {destination}",
            lines=lines,
            currency="GHS",
        )
        after = platform_wallet_balance()
        return reference, before, after, provider_note, fee_minor, total_minor

    def statement_rows(user_id, direction=None, limit=60):
        """Ledger movements for one member, newest first.

        Each row carries the other side of the posting so the sheet can say
        who sent what to whom instead of only showing an amount.
        """
        clauses = ["a.code = '2000'", "a.owner_id = ?"]
        params = [int(user_id)]
        if direction in ("credit", "debit"):
            clauses.append("e.direction = ?")
            params.append(direction)
        params.append(int(limit))
        rows = db(
            "SELECT t.reference, t.category, t.description, t.created_at, "
            "e.direction, e.amount_minor, "
            "(SELECT a2.name FROM ledger_entries e2 "
            " JOIN ledger_accounts a2 ON a2.id = e2.account_id "
            " WHERE e2.transaction_id = t.id AND e2.account_id <> e.account_id "
            " ORDER BY e2.id LIMIT 1) AS other_account, "
            "(SELECT a2.owner_id FROM ledger_entries e2 "
            " JOIN ledger_accounts a2 ON a2.id = e2.account_id "
            " WHERE e2.transaction_id = t.id AND e2.account_id <> e.account_id "
            " ORDER BY e2.id LIMIT 1) AS other_owner "
            "FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY e.id DESC LIMIT ?",
            tuple(params),
        ) or []

        owner_ids = sorted({int(r["other_owner"]) for r in rows if r.get("other_owner")})
        names = {}
        if owner_ids:
            placeholders = ",".join("?" * len(owner_ids))
            for row in db(
                f"SELECT id, username FROM users WHERE id IN ({placeholders})",
                tuple(owner_ids),
            ) or []:
                names[int(row["id"])] = row.get("username") or ""

        for row in rows:
            owner_id = int(row.get("other_owner") or 0)
            if owner_id:
                row["counterparty"] = "@" + (names.get(owner_id) or f"member {owner_id}")
            else:
                row["counterparty"] = str(row.get("other_account") or "BizHub")
            amount = to_major(int(row.get("amount_minor") or 0))
            row["amount"] = amount
            row["signed"] = amount if row.get("direction") == "credit" else -amount
            row["stamp"] = statement_stamp(row.get("created_at"))
            row["label"] = category_label(row.get("category"), row.get("direction"))
            row["status"] = "completed"
        return rows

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

    def notify_wallet_event(user_id, title, message, link="/wallet",
                            channels=("inapp", "push", "email", "sms")):
        """Tell a member about money that moved, on every channel they have.

        A wallet movement is the one alert a member must never miss, so the
        default set is all four: in-app, phone push, email and SMS.
        """
        if not user_id:
            return
        try:
            from core import create_notification

            create_notification(int(user_id), "wallet", title, message, link, channels=channels)
        except Exception:
            logger.exception("Wallet notification failed for user %s", user_id)

    def charge_transfer_fee(user_id, amount_minor, reference, label="Transfer"):
        """Post the flat GH₵1 fee for a transfer of GH₵12 or more.

        The fee is a real ledger line (member wallet -> commission revenue),
        so it shows in the activity feed and reconciles like every other cedi.
        """
        fee = transfer_fee_minor(amount_minor)
        if not fee:
            return 0
        try:
            engine.ledger.post(
                reference="%s-FEE" % reference,
                category="platform_fee",
                description="%s fee (GH\u20b51.00 on transfers of GH\u20b512.00 and above)" % label,
                lines=[
                    ("2000", int(user_id), "debit", fee),
                    ("4010", 0, "credit", fee),
                ],
                currency="GHS",
            )
        except Exception:
            logger.exception("Could not post the transfer fee for %s", reference)
            return 0
        return fee

    def vendor_earnings(user):
        """Every cedi this seller or delivery service earned, with provenance.

        One row per paid order: what was bought, who bought it, which rail the
        money came in on, when it settled, the coupon the buyer used and the 2%
        BizHub commission that was deducted. Delivery services read their own
        earnings table instead of marketplace orders.
        """
        role = str(user.get("role") or "").strip()
        result = {
            "role": role,
            "rows": [],
            "gross": 0.0,
            "discounts": 0.0,
            "fees": 0.0,
            "net": 0.0,
            "count": 0,
        }
        if role not in ("Vendor", "Fast Food", "Delivery Service"):
            return result

        if role == "Delivery Service":
            service = db(
                "SELECT id, service_name FROM delivery_services WHERE user_id = ?",
                (int(user["id"]),),
                one=True,
            )
            if not service:
                return result
            rows = db(
                "SELECT e.id, e.amount, e.source, e.note, e.earned_on, e.created_at, "
                "r.message AS run_message, r.status AS run_status, "
                "o.customer_username, o.delivery_town, o.delivery_region "
                "FROM delivery_earnings e "
                "LEFT JOIN delivery_requests r ON r.id = e.request_id "
                "LEFT JOIN orders o ON o.id = r.order_id "
                "WHERE e.service_id = ? ORDER BY e.id DESC LIMIT 200",
                (int(service["id"]),),
            ) or []
            for row in rows:
                amount = round(float(row.get("amount") or 0), 2)
                dropoff = " · ".join(
                    part for part in (
                        str(row.get("delivery_town") or "").strip(),
                        str(row.get("delivery_region") or "").strip(),
                    ) if part
                )
                result["rows"].append({
                    "order_id": "",
                    "items": row.get("note") or row.get("run_message") or "Delivery run",
                    "buyer": row.get("customer_username") or "Customer",
                    "route": "Delivery payout",
                    "route_key": "delivery",
                    "stamp": statement_stamp(row.get("created_at") or row.get("earned_on")),
                    "gross": amount,
                    "discount": 0.0,
                    "coupon_code": "",
                    "coupon_pct": 0.0,
                    "fee": 0.0,
                    "net": amount,
                    "dropoff": dropoff,
                })
                result["gross"] += amount
                result["net"] += amount
            result["count"] = len(result["rows"])
            return result

        rows = db(
            "SELECT o.id AS order_id, o.customer_username, o.payment_method, "
            "o.payment_channel, o.payment_source, o.paystack_paid_at, o.created_at, "
            "o.coupon_code, o.discount_amount, o.total, "
            "oi.title, oi.quantity, oi.price "
            "FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE oi.seller = ? AND o.payment_status = 'Paid' "
            "ORDER BY o.id DESC LIMIT 400",
            (user["username"],),
        ) or []

        codes = sorted({
            str(row.get("coupon_code") or "").strip().upper()
            for row in rows if row.get("coupon_code")
        })
        pct_by_code = {}
        if codes:
            placeholders = ",".join("?" for _ in codes)
            for row in db(
                "SELECT code, discount FROM coupons WHERE code IN (%s)" % placeholders,
                tuple(codes),
            ) or []:
                pct_by_code[str(row["code"]).upper()] = float(row["discount"] or 0)

        def route_label(row):
            channel = str(row.get("payment_channel") or "").strip().lower()
            method = str(row.get("payment_method") or "").strip().lower()
            if channel == "wallet" or method == "wallet":
                return "BizHub Wallet", "wallet"
            if channel == "momo":
                return "Mobile Money (MoMo)", "momo"
            if channel == "card":
                return "Card", "card"
            if method == "paystack":
                return "Paystack checkout", "paystack"
            return "Not recorded", "unknown"

        grouped = {}
        order_of = []
        for row in rows:
            oid = int(row["order_id"])
            bucket = grouped.get(oid)
            if bucket is None:
                bucket = {
                    "order_id": oid,
                    "buyer": row.get("customer_username") or "Customer",
                    "items": [],
                    "gross": 0.0,
                    "discount": round(float(row.get("discount_amount") or 0), 2),
                    "total": round(float(row.get("total") or 0), 2),
                    "coupon_code": str(row.get("coupon_code") or "").strip().upper(),
                    "stamp": statement_stamp(row.get("paystack_paid_at") or row.get("created_at")),
                }
                bucket["route"], bucket["route_key"] = route_label(row)
                grouped[oid] = bucket
                order_of.append(oid)
            quantity = int(row.get("quantity") or 1)
            price = float(row.get("price") or 0)
            bucket["items"].append("%s x%d" % (row.get("title") or "Item", quantity))
            bucket["gross"] += price * quantity

        for oid in order_of:
            bucket = grouped[oid]
            bucket["gross"] = round(bucket["gross"], 2)
            # The order total is what the buyer actually paid after the coupon;
            # the 2% commission is taken from that, exactly as the ledger does.
            paid = bucket["total"] or max(bucket["gross"] - bucket["discount"], 0.0)
            bucket["fee"] = round(paid * 0.02, 2)
            bucket["net"] = round(paid - bucket["fee"], 2)
            bucket["coupon_pct"] = pct_by_code.get(bucket["coupon_code"], 0.0)
            bucket["items"] = ", ".join(bucket["items"])
            result["rows"].append(bucket)
            result["gross"] += bucket["gross"]
            result["discounts"] += bucket["discount"]
            result["fees"] += bucket["fee"]
            result["net"] += bucket["net"]
        result["count"] = len(result["rows"])
        for key in ("gross", "discounts", "fees", "net"):
            result[key] = round(result[key], 2)
        return result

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

        # The Hold card must total every pending payout, not just the ten
        # rows the list happens to show.
        hold_row = db(
            "SELECT COALESCE(SUM(amount_minor), 0) AS held FROM wallet_withdrawals "
            "WHERE user_id = ? AND status IN ('pending', 'processing')",
            (user["id"],),
            one=True,
        ) or {}
        pending_withdrawals = int(hold_row.get("held") or 0)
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
            subscription=subscription,
            balance_badge=badge,
            receipts=receipts,
            tozots_collection=collection,
            wallet_pin_set=bool(user.get("wallet_pin_hash")),
            earnings=vendor_earnings(user),
            transfer_fee_threshold=to_major(TRANSFER_FEE_THRESHOLD_MINOR),
            transfer_fee=to_major(TRANSFER_FEE_MINOR),
        )

    @bp.route("/wallet/pin", methods=["POST"])
    def wallet_pin():
        user, response = require_user()
        if response:
            return response

        new_pin = request.form.get("new_pin") or ""
        confirm_pin = request.form.get("confirm_pin") or ""
        if not re.fullmatch(r"[0-9]{4}", new_pin):
            flash("Choose a PIN with exactly 4 digits.", "error")
            return redirect("/wallet?pin_form=1")
        if new_pin != confirm_pin:
            flash("The new PINs do not match.", "error")
            return redirect("/wallet?pin_form=1")

        old_hash = user.get("wallet_pin_hash")
        if old_hash:
            pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("current_pin"))
            if not pin_ok:
                flash(pin_error or "Current wallet PIN is incorrect.", "error")
                return redirect("/wallet?pin_form=1")
            changed = db(
                "UPDATE users SET wallet_pin_hash = ?, wallet_pin_failed_attempts = 0, "
                "wallet_pin_locked_until = NULL WHERE id = ? AND wallet_pin_hash = ?",
                (generate_password_hash(new_pin), user["id"], old_hash),
            )
        else:
            changed = db(
                "UPDATE users SET wallet_pin_hash = ?, wallet_pin_failed_attempts = 0, "
                "wallet_pin_locked_until = NULL WHERE id = ? "
                "AND (wallet_pin_hash IS NULL OR wallet_pin_hash = '')",
                (generate_password_hash(new_pin), user["id"]),
            )
        if changed != 1:
            flash("Your wallet PIN changed in another session. Refresh and try again.", "error")
            return redirect("/wallet?pin_form=1")
        flash("Your 4-digit wallet PIN is set. Wallet payments, transfers and withdrawals now require it; top-ups do not.", "success")
        return redirect("/wallet")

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
        ensure_paystack_email(user)
        try:
            intent = engine.create_intent(
                user["id"],
                "wallet_funding",
                to_minor(amount),
                purpose="Wallet top-up",
                channel="paystack",
                metadata={"email": paystack_email(user), "method": method},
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
            "SELECT amount_minor, metadata_json FROM payment_intents WHERE reference = ?",
            (reference,),
            one=True,
        ) or {}
        amount_minor = int(result.get("amount_minor") or intent_row.get("amount_minor") or 0)
        try:
            method = (json.loads(intent_row.get("metadata_json") or "{}") or {}).get("method") or "card"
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
        notify_wallet_event(
            user["id"],
            "Wallet topped up \u00b7 GH\u20b5%.2f" % to_major(amount_minor),
            "Your BizHub Wallet was topped up with GH\u20b5%.2f via %s.\n"
            "New balance: GH\u20b5%.2f\nReference: %s\nTime: %s"
            % (
                to_major(amount_minor),
                {"card": "Debit/Credit Card", "momo": "Mobile Money", "bank": "Bank"}.get(method, "Paystack"),
                balance_after,
                reference,
                statement_stamp(datetime.now(timezone.utc).isoformat()),
            ),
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

        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            flash(pin_error or "Wallet PIN verification failed.", "error")
            return redirect("/wallet")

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
            notify_wallet_event(
                user["id"],
                "Subscription renewed \u00b7 %s %s" % (plan.capitalize(), cycle),
                "Your %s plan (%s) was renewed from your BizHub Wallet for GH\u20b5%.2f.\n"
                "Reference: %s\nTime: %s"
                % (
                    plan.capitalize(), cycle, float(amount or 0), reference,
                    statement_stamp(datetime.now(timezone.utc).isoformat()),
                ),
            )
        else:
            flash(
                outcome.get("message") or "The wallet charge did not go through.",
                "error",
            )
        return redirect("/wallet")

    @bp.route("/wallet/subscription/auto-renew-toggle", methods=["POST"])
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
        if enabled:
            pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
            if not pin_ok:
                flash(pin_error or "Wallet PIN verification failed.", "error")
                return redirect("/wallet")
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
        secret = active_paystack_secret_key()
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
        if method != "momo":
            flash("Wallet withdrawals currently support Ghana mobile money only. No funds were moved.", "error")
            return redirect("/wallet")
        paystack = engine.providers.get("paystack")
        if not paystack or not getattr(paystack, "enabled", False):
            flash("Mobile-money withdrawals are temporarily unavailable. No funds were moved.", "error")
            return redirect("/wallet")
        destination = (request.form.get("destination") or "").strip()
        network = (request.form.get("network") or "").strip()

        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/wallet")

        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            flash(pin_error or "Wallet PIN verification failed.", "error")
            return redirect("/wallet")

        destination = destination or (user.get("momo_number") or "").strip()
        network = network or (user.get("momo_network") or "").strip()
        if not destination:
            flash("Add a mobile money number before withdrawing.", "error")
            return redirect("/wallet")
        if network.lower() not in {"mtn", "telecel", "airteltigo"}:
            flash("Choose a supported mobile-money network before withdrawing.", "error")
            return redirect("/wallet")

        # Paystack needs a valid email on the account that owns the payout.
        ensure_paystack_email(user)
        try:
            result = engine.request_withdrawal(user["id"], to_minor(amount), destination, network)
        except PaymentError as exc:
            flash(_payout_error_message(exc, destination), "error")
            return redirect("/wallet")

        transfer_status = str((result.get("transfer") or {}).get("status") or "").lower()
        if transfer_status == "otp":
            flash(
                "The withdrawal is awaiting Paystack transfer approval. It is not complete until Paystack confirms it.",
                "success",
            )
        elif result.get("status") == "processing":
            flash("Withdrawal submitted to the mobile-money provider and awaiting confirmation.", "success")
        else:
            flash("Withdrawal request recorded and awaiting provider confirmation; it is not yet paid.", "success")
        notify_wallet_event(
            user["id"],
            "Withdrawal requested \u00b7 GH\u20b5%.2f" % amount,
            "You requested a GH\u20b5%.2f withdrawal to %s on %s.\n"
            "Status: awaiting provider confirmation \u2014 it is not paid until Paystack confirms it.\n"
            "Reference: %s\nTime: %s"
            % (
                amount, destination, wallet_network_label(network),
                str((result or {}).get("reference") or "\u2014"),
                statement_stamp(datetime.now(timezone.utc).isoformat()),
            ),
        )
        return redirect("/wallet")

    @bp.route("/wallet/transfer", methods=["POST"])
    def wallet_transfer():
        user, response = require_user()
        if response:
            return response
        if not engine_ready():
            return redirect("/wallet")

        # The form posts recipient_id; older links post a username. Accept both.
        recipient_name = (
            request.form.get("recipient")
            or request.form.get("recipient_wallet_id")
            or ""
        ).strip().lstrip("@")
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
        if not recipient and recipient_name:
            # Wallet IDs are the thing people actually quote to each other.
            # find_user_by_wallet_id also recognises the shared BizHub wallet,
            # so a transfer to the platform resolves instead of 404-ing.
            try:
                from core import find_user_by_wallet_id

                recipient = find_user_by_wallet_id(recipient_name)
            except Exception:
                recipient = None
        if not recipient:
            flash("No BizHub account matches that recipient.", "error")
            return redirect("/wallet")
        if int(recipient["id"]) == int(user["id"]):
            flash("You cannot send money to your own wallet.", "error")
            return redirect("/wallet")

        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            flash(pin_error or "Wallet PIN verification failed.", "error")
            return redirect("/wallet")

        amount_minor = to_minor(amount)
        fee_minor = transfer_fee_minor(amount_minor)
        try:
            balance_minor = int(engine.wallet_balance(int(user["id"])) or 0)
        except Exception:
            balance_minor = 0
        if balance_minor < amount_minor + fee_minor:
            shortfall = to_major(amount_minor + fee_minor - balance_minor)
            flash(
                "Your balance is too low. This transfer needs GH\u20b5%.2f "
                "(GH\u20b5%.2f sent + GH\u20b5%.2f transfer fee). Top up GH\u20b5%.2f and try again."
                % (to_major(amount_minor + fee_minor), amount, to_major(fee_minor), shortfall),
                "error",
            )
            return redirect("/wallet")

        reference = "BH-TRF-%s" % uuid.uuid4().hex[:12].upper()
        try:
            engine.transfer_wallet(
                user["id"], recipient["id"], amount_minor,
                note=note or f"Transfer to @{recipient['username']}",
            )
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/wallet")

        fee_charged = charge_transfer_fee(user["id"], amount_minor, reference, label="Transfer")
        recipient_name_label = recipient.get("company_name") or recipient.get("username") or "recipient"
        if fee_charged:
            flash(
                "Sent GH\u20b5%.2f to @%s. A GH\u20b5%.2f transfer fee was deducted "
                "(all transfers of GH\u20b5%.2f and above carry a GH\u20b5%.2f fee)."
                % (amount, recipient["username"], to_major(fee_charged),
                   to_major(TRANSFER_FEE_THRESHOLD_MINOR), to_major(TRANSFER_FEE_MINOR)),
                "success",
            )
        else:
            flash(f"Sent GH\u20b5{amount:,.2f} to @{recipient['username']}.", "success")

        notify_wallet_event(
            user["id"],
            "Wallet transfer sent \u00b7 GH\u20b5%.2f" % amount,
            "You sent GH\u20b5%.2f to %s (@%s).%s\nReference: %s\nTime: %s"
            % (
                amount, recipient_name_label, recipient["username"],
                ("\nTransfer fee: GH\u20b5%.2f" % to_major(fee_charged)) if fee_charged else "",
                reference, statement_stamp(datetime.now(timezone.utc).isoformat()),
            ),
        )
        notify_wallet_event(
            recipient["id"],
            "Money received \u00b7 GH\u20b5%.2f" % amount,
            "You received GH\u20b5%.2f from @%s on BizHub Wallet.%s\nReference: %s\nTime: %s"
            % (
                amount, user["username"],
                ("\nNote: %s" % note) if note else "",
                reference, statement_stamp(datetime.now(timezone.utc).isoformat()),
            ),
        )
        return redirect("/wallet")

    @bp.route("/wallet/send-momo", methods=["POST"])
    def wallet_send_momo():
        """Send money from the wallet to any Ghana mobile-money number.

        This rides the Paystack transfer rail, the same one withdrawals use,
        so the recipient does not need a BizHub account.
        """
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
            return redirect("/wallet#walletSendMoney")

        destination = (request.form.get("destination") or "").strip()
        network = (request.form.get("network") or "").strip().lower()
        reference_note = (request.form.get("reference") or "").strip()[:60]
        note = (request.form.get("note") or "").strip()[:120]

        if not destination:
            flash("Enter the mobile-money number you are sending to.", "error")
            return redirect("/wallet#walletSendMoney")
        if network not in ("mtn", "telecel", "airteltigo"):
            flash("Choose a supported mobile-money network.", "error")
            return redirect("/wallet#walletSendMoney")

        paystack = engine.providers.get("paystack")
        if not paystack or not getattr(paystack, "enabled", False):
            flash(
                "MoMo transfers are temporarily unavailable. No funds were moved.",
                "error",
            )
            return redirect("/wallet#walletSendMoney")

        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            flash(pin_error or "Wallet PIN verification failed.", "error")
            return redirect("/wallet#walletSendMoney")

        amount_minor = to_minor(amount)
        fee_minor = transfer_fee_minor(amount_minor)
        try:
            balance_minor = int(engine.wallet_balance(int(user["id"])) or 0)
        except Exception:
            balance_minor = 0
        if balance_minor < amount_minor + fee_minor:
            flash(
                "Your balance is too low. This transfer needs GH\u20b5%.2f "
                "(GH\u20b5%.2f sent + GH\u20b5%.2f transfer fee). Top up and try again."
                % (to_major(amount_minor + fee_minor), amount, to_major(fee_minor)),
                "error",
            )
            return redirect("/wallet#walletSendMoney")

        ensure_paystack_email(user)
        try:
            result = engine.request_withdrawal(
                user["id"], amount_minor, destination, network
            )
        except PaymentError as exc:
            flash(_payout_error_message(exc, destination), "error")
            return redirect("/wallet#walletSendMoney")

        # Tag the payout so the activity feed reads "MoMo transfer" rather
        # than a withdrawal the member never asked for.
        payout_reference = str((result or {}).get("reference") or "").strip()
        if payout_reference:
            try:
                db(
                    "UPDATE wallet_withdrawals SET note = ? WHERE reference = ?",
                    (
                        f"MoMo transfer \u00b7 {reference_note or note or 'Send money'}",
                        payout_reference,
                    ),
                )
            except Exception:
                logger.debug("Could not tag the MoMo transfer", exc_info=True)

        fee_charged = charge_transfer_fee(
            user["id"], amount_minor,
            payout_reference or ("BH-MOMO-%s" % uuid.uuid4().hex[:12].upper()),
            label="MoMo transfer",
        )
        if fee_charged:
            flash(
                "GH\u20b5%.2f sent to %s on %s. A GH\u20b5%.2f transfer fee was deducted "
                "(all transfers of GH\u20b5%.2f and above carry a GH\u20b5%.2f fee). "
                "Paystack is confirming the transfer."
                % (amount, destination, wallet_network_label(network),
                   to_major(fee_charged), to_major(TRANSFER_FEE_THRESHOLD_MINOR),
                   to_major(TRANSFER_FEE_MINOR)),
                "success",
            )
        else:
            flash(
                f"GH\u20b5{amount:,.2f} sent to {destination} on "
                f"{wallet_network_label(network)}. Paystack is confirming the transfer.",
                "success",
            )
        notify_wallet_event(
            user["id"],
            "MoMo transfer sent \u00b7 GH\u20b5%.2f" % amount,
            "You sent GH\u20b5%.2f to %s on %s.%s\nReference: %s\nTime: %s"
            % (
                amount, destination, wallet_network_label(network),
                ("\nTransfer fee: GH\u20b5%.2f" % to_major(fee_charged)) if fee_charged else "",
                payout_reference or "\u2014",
                statement_stamp(datetime.now(timezone.utc).isoformat()),
            ),
        )
        return redirect("/wallet")

    @bp.route("/api/wallet/statement/<bucket>")
    def wallet_statement(bucket):
        """The detail behind each of the four wallet totals.

        Live, In, Out and Hold are the numbers a member checks first, so each
        one opens a sheet listing the movements that make it up.
        """
        user, response = require_user()
        if response:
            return jsonify({"success": False, "error": "Please sign in."}), 401
        if not engine_ready():
            return jsonify({"success": False, "error": "Wallet is unavailable."}), 503

        bucket = str(bucket or "").strip().lower()
        if bucket not in ("live", "in", "out", "hold"):
            return jsonify({"success": False, "error": "Unknown statement."}), 404

        balance = int(engine.wallet_balance(user["id"]) or 0)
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

        holds = db(
            "SELECT reference, amount_minor, destination, network, status, created_at "
            "FROM wallet_withdrawals WHERE user_id = ? "
            "AND status IN ('pending', 'processing') ORDER BY id DESC LIMIT 60",
            (int(user["id"]),),
        ) or []
        hold_minor = sum(int(h.get("amount_minor") or 0) for h in holds)

        if bucket == "hold":
            rows = []
            for hold in holds:
                amount = to_major(int(hold.get("amount_minor") or 0))
                rows.append({
                    "reference": hold.get("reference"),
                    "direction": "debit",
                    "amount": amount,
                    "signed": -amount,
                    "counterparty": hold.get("destination") or "Mobile money",
                    "category": "withdrawal",
                    "label": "Withdrawal on hold",
                    "description": "%s payout \u00b7 %s" % (
                        hold.get("network") or "MoMo",
                        str(hold.get("status") or "pending").title(),
                    ),
                    "status": str(hold.get("status") or "pending").lower(),
                    "stamp": statement_stamp(hold.get("created_at")),
                })
            summary = [
                {"label": "On hold", "value": to_major(hold_minor)},
                {"label": "Requests", "value": len(rows)},
                {"label": "Available now", "value": to_major(balance)},
            ]
            title = "Money on hold"
            subtitle = "Withdrawals waiting for the provider to confirm"
        else:
            direction = {"in": "credit", "out": "debit"}.get(bucket)
            rows = statement_rows(user["id"], direction=direction)
            if bucket == "in":
                summary = [
                    {"label": "Total in", "value": to_major(money_in)},
                    {"label": "Movements", "value": len(rows)},
                    {"label": "Available", "value": to_major(balance)},
                ]
                title = "Money in"
                subtitle = "Every credit to your BizHub Wallet"
            elif bucket == "out":
                summary = [
                    {"label": "Total out", "value": to_major(money_out)},
                    {"label": "Movements", "value": len(rows)},
                    {"label": "Available", "value": to_major(balance)},
                ]
                title = "Money out"
                subtitle = "Every debit from your BizHub Wallet"
            else:
                summary = [
                    {"label": "Available", "value": to_major(balance)},
                    {"label": "Total in", "value": to_major(money_in)},
                    {"label": "Total out", "value": to_major(money_out)},
                    {"label": "On hold", "value": to_major(hold_minor)},
                ]
                title = "Live balance"
                subtitle = "What your wallet holds right now, and how it got there"

        return jsonify({
            "success": True,
            "bucket": bucket,
            "title": title,
            "subtitle": subtitle,
            "summary": summary,
            "rows": rows,
        })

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

        balance_minor = platform_wallet_balance()
        # Every fee that was actually collected, with the payer, what it was
        # for and when. This is the detail behind the breakdown cards.
        # The fee total is filtered in an outer query on purpose: PostgreSQL
        # does not resolve a SELECT alias inside HAVING (SQLite does), and the
        # direct form failed with 'column "fee_minor" does not exist'.
        fee_rows = db(
            "SELECT reference, category, description, created_at, fee_minor, payer_id "
            "FROM ("
            "SELECT t.id AS tx_id, t.reference, t.category, t.description, t.created_at, "
            "SUM(CASE WHEN a.code IN ('4000','4010','4020') AND e.direction = 'credit' THEN e.amount_minor "
            "WHEN a.code IN ('4000','4010','4020') AND e.direction = 'debit' THEN -e.amount_minor "
            "ELSE 0 END) AS fee_minor, "
            "MAX(CASE WHEN a.code = '2000' THEN a.owner_id ELSE 0 END) AS payer_id "
            "FROM ledger_transactions t "
            "JOIN ledger_entries e ON e.transaction_id = t.id "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "GROUP BY t.id, t.reference, t.category, t.description, t.created_at"
            ") AS fee_tx "
            "WHERE fee_minor > 0 "
            "ORDER BY tx_id DESC LIMIT 100"
        ) or []
        payer_ids = sorted({int(r["payer_id"]) for r in fee_rows if r.get("payer_id")})
        payer_names = {}
        if payer_ids:
            placeholders = ",".join("?" * len(payer_ids))
            for row in db(
                f"SELECT id, username, role FROM users WHERE id IN ({placeholders})",
                tuple(payer_ids),
            ) or []:
                payer_names[int(row["id"])] = row
        for row in fee_rows:
            payer = payer_names.get(int(row.get("payer_id") or 0)) or {}
            row["payer"] = ("@" + payer["username"]) if payer.get("username") else "BizHub"
            row["payer_role"] = payer.get("role") or ""
            row["fee"] = to_major(int(row.get("fee_minor") or 0))
            row["stamp"] = statement_stamp(row.get("created_at"))
            row["label"] = category_label(row.get("category"), "credit")
        total_fees_minor = sum(int(r.get("fee_minor") or 0) for r in fee_rows)

        return render_template(
            "tozots_wallet.html",
            user=user,
            balance_minor=balance_minor,
            balance=to_major(balance_minor),
            earnings=to_major(sum(ledger.raw_net(code) for code in PLATFORM_REVENUE_CODES)),
            drawn=to_major(-ledger.raw_net(PLATFORM_DRAWINGS)),
            contributions=to_major(ledger.raw_net(PLATFORM_CONTRIBUTIONS)),
            fee_rows=fee_rows,
            total_fees=to_major(total_fees_minor),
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
            wallet_pin_set=bool(user.get("wallet_pin_hash")),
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

        ensure_paystack_email(user)
        try:
            intent = engine.create_intent(
                int(user.get("id") or 0),
                "wallet_funding",
                to_minor(amount),
                purpose="Tozots Wallet top-up",
                channel="paystack",
                metadata={
                    "email": paystack_email(user),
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

    @bp.route("/admin/tozots-wallet/withdraw/quote", methods=["POST"])
    def tozots_withdraw_quote():
        """Numbers for the confirmation step: fee, net and the balance after.

        Computed by the same helpers the posting uses, so the review screen can
        never promise a figure the ledger will not honour.
        """
        user, response = require_admin()
        if response:
            return jsonify({"ok": False, "error": "Admin sign-in required."}), 403
        if not engine_ready():
            return jsonify({"ok": False, "error": "The wallet is not ready yet."}), 503
        try:
            amount = float(request.form.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        method = (request.form.get("method") or "momo").strip().lower()
        if method not in ("bank", "card", "momo"):
            method = "momo"
        quote = platform_withdrawal_quote(to_minor(amount), method)
        return jsonify(
            {
                "ok": True,
                "amount": to_major(quote["amount_minor"]),
                "fee": to_major(quote["fee_minor"]),
                "net": to_major(quote["net_minor"]),
                "total": to_major(quote["total_minor"]),
                "balance_before": to_major(quote["balance_before_minor"]),
                "balance_after": to_major(quote["balance_after_minor"]),
                "can_proceed": quote["can_proceed"],
                "fee_rule": "GH₵1.00 fee on withdrawals of GH₵12.00 and above",
            }
        )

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

        amount_minor = to_minor(amount)
        network = (request.form.get("network") or "mtn").strip().lower()
        available = platform_wallet_balance()
        fee_minor = platform_payout_fee(amount_minor)
        if amount_minor + fee_minor > available:
            flash(
                f"That is more than the Tozots Wallet holds "
                f"(GH₵{to_major(available):,.2f}). No funds were moved.",
                "error",
            )
            return redirect("/admin/tozots-wallet")

        try:
            reference, before, after, provider_note, fee_minor, total_minor = post_platform_withdrawal(
                amount_minor, destination, method, network=network, payer=user
            )
        except PaymentError as exc:
            flash(str(exc), "error")
            return redirect("/admin/tozots-wallet")
        except Exception:
            logger.exception("Tozots Wallet withdrawal failed")
            flash("Could not record the withdrawal. No funds were moved.", "error")
            return redirect("/admin/tozots-wallet")

        if after != before - total_minor:
            # The posting is written by this module, so a mismatch means the
            # ledger was changed underneath us. Say so plainly instead of
            # reporting a success the numbers do not support.
            flash(
                "The withdrawal was recorded but the balance did not fall by the "
                f"amount withdrawn (GH₵{to_major(before):,.2f} → GH₵{to_major(after):,.2f}). "
                "Check the ledger before withdrawing again.",
                "error",
            )
            return redirect("/admin/tozots-wallet")

        fee_note = (
            f" Payout fee GH₵{to_major(fee_minor):,.2f}; total debited "
            f"GH₵{to_major(total_minor):,.2f}."
            if fee_minor
            else ""
        )
        flash(
            f"GH₵{amount:,.2f} withdrawn from the Tozots Wallet to {destination}.{fee_note} "
            f"Balance is now GH₵{to_major(after):,.2f}.{provider_note}",
            "success",
        )
        return redirect("/admin/tozots-wallet")

    # ------------------------------------------------- missing admin actions

    @bp.route("/admin/tozots-wallet/pin", methods=["POST"])
    def tozots_pin():
        """Set or change the admin wallet PIN.

        The template has always posted here, but the route was never written,
        so setting a PIN answered 404.
        """
        user, response = require_admin()
        if response:
            return response

        new_pin = (request.form.get("new_pin") or "").strip()
        confirm_pin = (request.form.get("confirm_pin") or "").strip()
        current_pin = (request.form.get("current_pin") or "").strip()

        if not re.fullmatch(r"\d{4}", new_pin or ""):
            flash("Choose a 4-digit PIN.", "error")
            return redirect("/admin/tozots-wallet")
        if new_pin != confirm_pin:
            flash("The two PINs do not match.", "error")
            return redirect("/admin/tozots-wallet")
        if user.get("wallet_pin_hash"):
            ok, error = verify_wallet_pin(user["id"], current_pin)
            if not ok:
                flash(error or "Current PIN is incorrect.", "error")
                return redirect("/admin/tozots-wallet")

        db(
            "UPDATE users SET wallet_pin_hash = ? WHERE id = ?",
            (generate_password_hash(new_pin), int(user["id"])),
        )
        flash("Admin wallet PIN saved.", "success")
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/send", methods=["POST"])
    def tozots_send():
        """Move money out of the Tozots Wallet to a member or a MoMo number."""
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/admin/tozots-wallet")

        try:
            amount = float(request.form.get("amount") or 0)
        except ValueError:
            amount = 0
        if amount < 1:
            flash("Enter an amount of at least GH₵1.00.", "error")
            return redirect("/admin/tozots-wallet")

        channel = (request.form.get("channel") or "wallet").strip().lower()
        destination = (request.form.get("destination") or "").strip()
        network = (request.form.get("network") or "mtn").strip().lower()
        note = (request.form.get("note") or "").strip()[:120]
        amount_minor = to_minor(amount)

        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            flash(pin_error or "Wallet PIN verification failed.", "error")
            return redirect("/admin/tozots-wallet")

        if amount_minor + platform_payout_fee(amount_minor) > platform_wallet_balance():
            flash(
                f"That is more than the Tozots Wallet holds "
                f"(GH₵{to_major(platform_wallet_balance()):,.2f}). No funds were moved.",
                "error",
            )
            return redirect("/admin/tozots-wallet")

        if channel == "momo":
            if not destination:
                flash("Enter the mobile-money number.", "error")
                return redirect("/admin/tozots-wallet")
            try:
                reference, before, after, provider_note, fee_minor, total_minor = post_platform_withdrawal(
                    amount_minor, destination, "momo", network=network, payer=user
                )
            except PaymentError as exc:
                flash(str(exc), "error")
                return redirect("/admin/tozots-wallet")
            except Exception:
                logger.exception("Tozots Wallet MoMo transfer failed")
                flash("Could not record the transfer. No funds were moved.", "error")
                return redirect("/admin/tozots-wallet")
            flash(
                f"GH₵{amount:,.2f} sent to {destination} on {wallet_network_label(network)}. "
                f"Payout fee GH₵{to_major(fee_minor):,.2f}; total debited "
                f"GH₵{to_major(total_minor):,.2f}. "
                f"Tozots balance is now GH₵{to_major(after):,.2f}.{provider_note}",
                "success",
            )
            return redirect("/admin/tozots-wallet")

        # Wallet transfer: accept a username, a wallet ID, or the shared
        # BizHub wallet ID. find_user_by_wallet_id also recognises the
        # platform identity, so an admin ID never answers "no account match".
        recipient = None
        lookup = destination.lstrip("@").strip()
        if lookup:
            recipient = db(
                "SELECT id, username, role, company_name, wallet_id FROM users WHERE username = ?",
                (lookup,), one=True,
            )
        if not recipient and lookup:
            try:
                from core import find_user_by_wallet_id

                recipient = find_user_by_wallet_id(lookup)
            except Exception:
                recipient = None
        if not recipient:
            flash("No BizHub account matches that username or wallet ID.", "error")
            return redirect("/admin/tozots-wallet")

        # Sending to the admin's own member wallet is a legitimate owner draw:
        # it debits platform equity (3020) and credits the personal wallet
        # (2000), so the Tozots balance really falls. Blocking it left the
        # owner unable to fund the wallet they buy from.
        is_owner_draw = int(recipient["id"]) == int(user["id"])

        before = platform_wallet_balance()
        reference = "TZ-SND-%s" % uuid.uuid4().hex[:12].upper()
        try:
            engine.ledger.post(
                reference=reference,
                category="admin_transfer",
                description=note or (
                    f"Owner draw from Tozots Wallet to @{recipient['username']}'s BizHub wallet"
                    if is_owner_draw
                    else f"Tozots Wallet transfer to @{recipient['username']}"
                ),
                lines=[
                    (PLATFORM_DRAWINGS, 0, DEBIT, amount_minor),
                    (WALLET_LIABILITY, int(recipient["id"]), CREDIT, amount_minor),
                ],
                currency="GHS",
            )
        except Exception:
            logger.exception("Tozots Wallet transfer failed")
            flash("Could not record the transfer. No funds were moved.", "error")
            return redirect("/admin/tozots-wallet")

        after = platform_wallet_balance()
        if after != before - amount_minor:
            flash(
                "The transfer was recorded but the Tozots balance did not fall by the "
                f"amount sent (GH₵{to_major(before):,.2f} → GH₵{to_major(after):,.2f}). "
                "Check the ledger before sending again.",
                "error",
            )
            return redirect("/admin/tozots-wallet")

        try:
            notify_wallet_event(
                recipient["id"],
                "Money received · GH₵%.2f" % amount,
                (
                    "You moved GH₵%.2f from the Tozots Wallet into your BizHub wallet.%s\nReference: %s\nTime: %s"
                    if is_owner_draw
                    else "BizHub sent you GH₵%.2f from the platform wallet.%s\nReference: %s\nTime: %s"
                )
                % (
                    amount,
                    ("\nNote: %s" % note) if note else "",
                    reference,
                    statement_stamp(datetime.now(timezone.utc).isoformat()),
                ),
            )
        except Exception:
            logger.debug("Recipient notification failed for %s", reference, exc_info=True)

        if is_owner_draw:
            flash(
                f"GH₵{amount:,.2f} moved into your BizHub wallet. "
                f"Tozots balance is now GH₵{to_major(after):,.2f}.",
                "success",
            )
        else:
            flash(
                f"GH₵{amount:,.2f} sent to @{recipient['username']}. "
                f"Tozots balance is now GH₵{to_major(after):,.2f}.",
                "success",
            )
        return redirect("/admin/tozots-wallet")

    @bp.route("/admin/tozots-wallet/withdrawals/<path:reference>/<action>", methods=["POST"])
    def tozots_withdrawal_action(reference, action):
        """Release or reject a member payout request."""
        user, response = require_admin()
        if response:
            return response
        if not engine_ready():
            return redirect("/admin/tozots-wallet")

        action = str(action or "").strip().lower()
        if action not in ("release", "reject"):
            flash("Unknown payout action.", "error")
            return redirect("/admin/tozots-wallet")

        row = db(
            "SELECT * FROM wallet_withdrawals WHERE reference = ?", (reference,), one=True
        )
        if not row:
            flash("That payout request no longer exists.", "error")
            return redirect("/admin/tozots-wallet")

        status = str(row.get("status") or "pending").lower()
        if status not in ("pending", "processing"):
            flash(f"That payout is already {status}.", "error")
            return redirect("/admin/tozots-wallet")

        amount_minor = int(row.get("amount_minor") or 0)
        try:
            if action == "release":
                db(
                    "UPDATE wallet_withdrawals SET status = 'paid' WHERE reference = ?",
                    (reference,),
                )
                message = f"Payout {reference} released."
            else:
                # The money left the wallet when the request was made, so a
                # rejection has to put it back.
                db(
                    "UPDATE wallet_withdrawals SET status = 'rejected' WHERE reference = ?",
                    (reference,),
                )
                engine.ledger.post(
                    reference=reference + "-REFUND",
                    category="withdrawal",
                    description=f"Refund of rejected payout {reference}",
                    lines=[
                        (WALLET_LIABILITY, int(row.get("user_id") or 0), CREDIT, amount_minor),
                        (CLEARING, 0, DEBIT, amount_minor),
                    ],
                )
                message = f"Payout {reference} rejected and refunded."
        except Exception:
            logger.exception("Could not %s payout %s", action, reference)
            flash("Could not update that payout.", "error")
            return redirect("/admin/tozots-wallet")

        flash(message, "success")
        return redirect("/admin/tozots-wallet")

    @bp.route("/wallet/history.csv")
    def wallet_history_csv():
        """Download one month of wallet movements as CSV."""
        import csv
        import io as _io

        from flask import Response

        user, response = require_user()
        if response:
            return response

        month = (request.args.get("month") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}", month or ""):
            month = datetime.now(timezone.utc).strftime("%Y-%m")

        rows = db(
            "SELECT t.reference, t.category, t.description, t.created_at, "
            "e.direction, e.amount_minor "
            "FROM ledger_entries e "
            "JOIN ledger_transactions t ON t.id = e.transaction_id "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE a.code = '2000' AND a.owner_id = ? "
            "AND substr(t.created_at, 1, 7) = ? "
            "ORDER BY e.id DESC",
            (int(user["id"]), month),
        ) or []

        buffer = _io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["Date", "Reference", "Category", "Description", "Direction", "Amount (GHS)"])
        for row in rows:
            amount = int(row.get("amount_minor") or 0) / 100.0
            writer.writerow([
                str(row.get("created_at") or "")[:19].replace("T", " "),
                row.get("reference") or "",
                row.get("category") or "",
                row.get("description") or "",
                row.get("direction") or "",
                f"{amount:.2f}",
            ])

        return Response(
            buffer.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="bizhub-wallet-{month}.csv"'
            },
        )

    return bp
