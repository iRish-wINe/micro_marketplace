import logging
import uuid
from datetime import datetime, timedelta, timezone


logger = logging.getLogger(__name__)


SUBSCRIPTION_PRICES = {
    "vendor": {
        ("premium", "monthly"): 35.0,
        ("premium", "yearly"): 378.0,
        ("super", "monthly"): 65.0,
        ("super", "yearly"): 663.0,
    },
    "delivery": {
        ("premium", "monthly"): 25.0,
        ("premium", "yearly"): 270.0,
        ("super", "monthly"): 45.0,
        ("super", "yearly"): 459.0,
    },
}

# Free trial granted at signup. The trial converts to Premium monthly unless the
# member turns auto-renew off, so the handover is a charge, not a silent lapse.
TRIAL_DAYS = 90
TRIAL_WARNING_DAYS = 3
TRIAL_PLAN = "premium"
ELIGIBLE_ROLES = {"Vendor", "Fast Food", "Delivery Service"}


def parse_subscription_expiry(raw):
    """Parse legacy and ISO subscription timestamps as timezone-aware values."""
    if not raw:
        return None
    value = str(raw).strip()
    if not value:
        return None
    value = value.replace("Z", "+00:00").replace(" ", "T")
    try:
        if "+" not in value and value.count("T") == 1:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        return datetime.fromisoformat(value)
    except Exception:
        formats = (
            "%Y-%m-%dT%H:%M:%S.%f%z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d",
        )
        for date_format in formats:
            try:
                parsed = datetime.strptime(
                    value.split("+")[0].split(".")[0][:19],
                    date_format.split("%z")[0].strip(),
                )
                return parsed.replace(tzinfo=timezone.utc)
            except Exception:
                continue
        return None


def _countdown_fields(expiry, now=None):
    """Countdown data for the wallet card.

    The timer is only surfaced inside the last three days, so a plan with 27
    days left does not nag the member with a ticking clock. ``expiry_ts`` is
    epoch milliseconds so the browser can tick it without a page reload.
    """
    now = now or datetime.now(timezone.utc)
    if not expiry:
        return {
            "hours_left": 0,
            "minutes_left": 0,
            "expiry_ts": None,
            "renewal_due_soon": False,
        "expiry_note_due": False,
            "countdown_label": "",
            "countdown_urgent": False,
        }
    delta = expiry - now
    total_minutes = max(0, int(delta.total_seconds() // 60))
    hours_left = total_minutes // 60
    minutes_left = total_minutes % 60
    days_left = max(0, delta.days)
    due_soon = 0 < total_minutes <= 3 * 24 * 60
    if not due_soon:
        label = ""
    elif hours_left >= 24:
        label = f"{days_left}d {hours_left % 24}h left"
    elif hours_left >= 1:
        label = f"{hours_left}h {minutes_left}m left"
    else:
        label = f"{minutes_left}m left"
    return {
        "hours_left": hours_left,
        "minutes_left": minutes_left,
        "expiry_ts": int(expiry.timestamp() * 1000),
        "renewal_due_soon": due_soon,
        # The cockpit note is a 7-day warning; the countdown stays at 3 days.
        "expiry_note_due": 0 < total_minutes <= 7 * 24 * 60,
        "countdown_label": label,
        "countdown_urgent": 0 < total_minutes <= 24 * 60,
    }


def subscription_status(user):
    """Return the active Basic, Premium, or Super entitlement for an account."""
    inactive = {
        "name": "Basic",
        "code": "basic",
        "is_premium": False,
        "is_super": False,
        "trial": False,
        "expires": None,
        "expires_iso": None,
        "expires_time": None,
        "start_date": None,
        "start_time": None,
        "start_iso": None,
        "days_left": 0,
        "auto_renew": False,
        "next_billing": None,
        "hours_left": 0,
        "minutes_left": 0,
        "expiry_ts": None,
        "renewal_due_soon": False,
        "expiry_note_due": False,
        "countdown_label": "",
        "countdown_urgent": False,
    }
    if not user:
        return inactive

    now = datetime.now(timezone.utc)
    expiry = parse_subscription_expiry(user.get("subscription_expires_at"))
    has_time_left = bool(expiry and expiry > now)
    days_left = (expiry - now).days if has_time_left else 0
    trial_start = parse_subscription_expiry(user.get("trial_started_at"))
    countdown = _countdown_fields(expiry, now)

    # --- auto_renew + next_billing from the billing row ---
    auto_renew = False
    next_billing = None
    billing_started = None
    try:
        query_db = _query_db()
        uid = user.get("id")
        if uid:
            # Two bugs lived here: the import said ``app`` while the module is
            # ``core``, and the SELECT asked for an ``expires_at`` column this
            # table has never had. Both raised, and the bare except below
            # reported auto-renew as off for every member on the platform.
            row = query_db(
                "SELECT auto_deduct, next_billing, created_at FROM tozots_hive_subscriptions "
                "WHERE subscriber_id = ? ORDER BY id DESC LIMIT 1",
                (uid,),
                one=True,
            )
            if row:
                auto_renew = bool(row.get("auto_deduct"))
                next_billing = row.get("next_billing")
                billing_started = parse_subscription_expiry(row.get("created_at"))
    except Exception:
        # Fallback if the billing table is not ready yet
        auto_renew = bool(user.get("auto_deduct") or user.get("auto_renew"))
        next_billing = user.get("next_billing")

    started = trial_start or billing_started
    time_fields = {
        "expires_time": expiry.strftime("%H:%M UTC") if expiry else None,
        "start_date": started.strftime("%d %b %Y") if started else None,
        "start_time": started.strftime("%H:%M UTC") if started else None,
        "start_iso": started.isoformat() if started else None,
    }

    eligible_role = user.get("role") in {
        "Vendor",
        "Fast Food",
        "Delivery Service",
    }
    if eligible_role and has_time_left:
        plan = (user.get("plan") or "").lower()
        if plan in {"premium", "super"}:
            is_delivery = user.get("role") == "Delivery Service"
            tier_name = "Super" if plan == "super" else "Premium"
            label = f"{tier_name} Delivery" if is_delivery else f"{tier_name} Store"
            is_trial = bool(trial_start)
            return {
                "name": f"{label} trial" if is_trial else label,
                "code": plan,
                "is_premium": True,
                "is_super": plan == "super",
                "trial": is_trial,
                "expires": expiry.strftime("%d %b %Y"),
                "expires_iso": expiry.isoformat(),
                "days_left": days_left,
                "auto_renew": auto_renew,
                "next_billing": next_billing,
                **time_fields,
                **countdown,
            }
        # A trial is any eligible account still inside its window that has not
        # paid yet. The legacy backfill wrote plan='basic', so keying off the
        # plan name alone hid the trial from the very users who were in it.
        if plan == "trial" or trial_start:
            return {
                "name": "Free trial",
                "code": "premium",
                "is_premium": True,
                "is_super": False,
                "trial": True,
                "expires": expiry.strftime("%d %b %Y"),
                "expires_iso": expiry.isoformat(),
                "days_left": days_left,
                "auto_renew": auto_renew,
                "next_billing": next_billing,
                **time_fields,
                **countdown,
            }
    return inactive



def is_premium_vendor(user):
    return bool(
        user
        and user.get("role") in {"Vendor", "Fast Food"}
        and subscription_status(user)["is_premium"]
    )


# ---------------------------------------------------------------------------
# Wallet billing for vendor and delivery subscriptions
# ---------------------------------------------------------------------------
# Vendors and delivery partners asked to renew from their BizHub Wallet instead
# of a MoMo prompt: it is instant, fee-free, and the collection account is
# already linked, so nobody has to search for the Tozots wallet by name.
#
# Every wallet user also gets a stable, human-readable wallet ID that carries
# their name, user type and store/kitchen name. Collections quote that ID
# instead of a bare username.

TOZOTS_COLLECTION_WALLET_ID = "TZ-0000-0001"
TOZOTS_COLLECTION_LABEL = "Tozots Collections (BizHub)"

# Ledger account codes. Every subscription cedi lands in 4000, which is the
# Tozots Wallet's own subscription line — the Hive is no longer a recipient.
TOZOTS_WALLET_ACCOUNT = "2000"          # member wallets (owner_id = user id)
TOZOTS_SUBSCRIPTION_ACCOUNT = "4000"    # Tozots Wallet · subscriptions
TOZOTS_COMMISSION_ACCOUNT = "4010"      # Tozots Wallet · 2% commission
TOZOTS_OTHER_FEES_ACCOUNT = "4020"      # Tozots Wallet · other fees

# The wallet engine is built by the wallet blueprint, which imports this
# module. Registering it here keeps the dependency one-way.
_WALLET_ENGINE = None


def register_wallet_engine(engine):
    """Hand the wallet engine to the subscription rules.

    Called once from ``build_wallet_blueprint``. Without it, subscription
    charges cannot reach the ledger and every renewal reports "not configured".
    """
    global _WALLET_ENGINE
    _WALLET_ENGINE = engine
    return engine is not None


def wallet_id_for(user):
    """Stable wallet ID for a user: ``BH-<TYPE>-<zero-padded id>``.

    The ID is derived from the primary key so it never changes, and the type
    segment tells a payer at a glance whether they are paying a store, a
    kitchen, a delivery partner or a customer.
    """
    if not user:
        return ""
    existing = (user.get("wallet_id") or "").strip() if hasattr(user, "get") else ""
    if existing:
        return existing
    role = (user.get("role") or "Customer") if hasattr(user, "get") else "Customer"
    prefix = {
        "Vendor": "STR",
        "Fast Food": "KIT",
        "Delivery Service": "DLV",
        "Admin": "ADM",
    }.get(role, "CUS")
    uid = user.get("id") if hasattr(user, "get") else None
    if not uid:
        return ""
    return f"BH-{prefix}-{int(uid):06d}"


def wallet_identity(user):
    """Everything a payer needs to recognise who they are paying."""
    if not user:
        return {}
    role = user.get("role") or "Customer"
    store = (user.get("company_name") or "").strip()
    return {
        "wallet_id": wallet_id_for(user),
        "username": user.get("username") or "",
        "display_name": store or user.get("username") or "",
        "store_name": store,
        "user_type": role,
        "user_type_label": {
            "Vendor": "Store",
            "Fast Food": "Kitchen",
            "Delivery Service": "Delivery partner",
            "Admin": "BizHub admin",
        }.get(role, "Customer"),
        "location": ", ".join(
            part for part in ((user.get("delivery_town") or "").strip(), (user.get("delivery_region") or "").strip()) if part
        ),
    }


def tozots_collection_account():
    """The linked Tozots wallet that collects subscription money.

    Vendors and delivery partners never type a recipient: the collection
    account is resolved server-side from this single constant.
    """
    return {
        "wallet_id": TOZOTS_COLLECTION_WALLET_ID,
        "label": TOZOTS_COLLECTION_LABEL,
        "locked": True,
    }


def subscription_price(role, plan, cycle):
    """Price for a role/plan/cycle, or ``None`` when the combination is invalid.

    A trial row carries ``billing_cycle='trial'`` so reports never mistake a
    90-day trial for a monthly plan. It is priced as the monthly equivalent,
    which is what the member pays if they renew.
    """
    role_key = "delivery" if role == "Delivery Service" else "vendor"
    plan_key = (plan or "").strip().lower()
    cycle_key = (cycle or "monthly").strip().lower()
    if cycle_key == "trial":
        cycle_key = "monthly"
    return SUBSCRIPTION_PRICES.get(role_key, {}).get((plan_key, cycle_key))


# ---------------------------------------------------------------------------
# Free trial → paid handover
# ---------------------------------------------------------------------------
# A trial is only real if something is scheduled to end it. ``due_subscriptions``
# reads ``tozots_hive_subscriptions`` and nothing else, so a trial that exists
# only as a date on the users row expires in silence: no charge, no notice, no
# prompt. ``grant_trial`` therefore writes both halves — the entitlement and the
# billing row that converts it.


def grant_trial(user_id, role=None, days=TRIAL_DAYS, now=None):
    """Start the free trial and open the billing row that hands it over to paid.

    Idempotent enough to call from a request hook: it only ever writes the
    trial window and the matching billing row.
    """
    if not user_id:
        return False
    now = now or datetime.now(timezone.utc)
    expires = now + timedelta(days=days)
    try:
        query_db = _query_db()
    except Exception:
        return False

    try:
        query_db(
            "UPDATE users SET plan = 'trial', trial_started_at = ?, "
            "subscription_expires_at = ? WHERE id = ?",
            (now.isoformat(), expires.isoformat(), int(user_id)),
        )
    except Exception:
        logger.debug("Could not start the trial for user %s", user_id, exc_info=True)
        return False

    amount = subscription_price(role, TRIAL_PLAN, "monthly") or 0.0
    try:
        existing = query_db(
            "SELECT id FROM tozots_hive_subscriptions WHERE subscriber_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (int(user_id),),
            one=True,
        )
        if existing:
            query_db(
                "UPDATE tozots_hive_subscriptions SET subscriber_type = ?, plan_type = ?, "
                "amount = ?, billing_cycle = 'trial', payment_method = 'wallet', "
                "auto_deduct = 0, status = 'Non-renewing', next_billing = ?, "
                "hive_owner_id = 0, updated_at = ? "
                "WHERE id = ?",
                (
                    role or "Vendor",
                    TRIAL_PLAN,
                    amount,
                    expires.isoformat(),
                    now.isoformat(),
                    existing["id"],
                ),
            )
        else:
            query_db(
                "INSERT INTO tozots_hive_subscriptions "
                "(subscriber_id, subscriber_type, plan_type, amount, billing_cycle, payment_method, auto_deduct, status, next_billing, hive_owner_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'trial', 'wallet', 0, 'Non-renewing', ?, 0, ?, ?)",
                (
                    int(user_id),
                    role or "Vendor",
                    TRIAL_PLAN,
                    amount,
                    expires.isoformat(),
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
    except Exception:
        logger.debug(
            "Could not open the trial billing row for user %s", user_id, exc_info=True
        )
    return True


def ensure_trial_for_user(username):
    """Grant the trial to a signed-in vendor or courier who has never had one."""
    if not username:
        return False
    try:
        query_db = _query_db()
    except Exception:
        return False
    try:
        row = query_db(
            "SELECT id, role, plan, trial_started_at, subscription_expires_at "
            "FROM users WHERE lower(username) = lower(?)",
            (username,),
            one=True,
        )
    except Exception:
        return False
    if not row:
        return False
    if (row.get("role") or "") not in ELIGIBLE_ROLES:
        return False
    if row.get("trial_started_at"):
        return False  # already used their trial
    if row.get("subscription_expires_at"):
        return False  # already paid
    return grant_trial(row["id"], row.get("role"))


def grant_missing_trials(now=None):
    """Backfill: every eligible account with no trial and no paid plan gets one.

    Covers members who registered before the trial existed and anyone who never
    loads a page after signing up.
    """
    try:
        query_db = _query_db()
    except Exception:
        return 0
    try:
        rows = query_db(
            "SELECT id, role FROM users "
            "WHERE role IN ('Vendor', 'Fast Food', 'Delivery Service') "
            "AND (trial_started_at IS NULL OR trial_started_at = '') "
            "AND (subscription_expires_at IS NULL OR subscription_expires_at = '')"
        )
    except Exception:
        logger.debug("Trial backfill could not read users", exc_info=True)
        return 0
    granted = 0
    for row in rows or []:
        if grant_trial(row["id"], row.get("role"), now=now):
            granted += 1
    if granted:
        logger.info("Granted the 90-day trial to %s account(s)", granted)
    return granted


def _wallet_debit(user, amount, reference, description):
    """Move subscription money from a member wallet into the Tozots Wallet.

    One ledger transaction, two lines: the member's wallet (2000) is debited and
    the Tozots Wallet subscription account (4000) is credited. Nothing is routed
    to the Hive, so the platform wallet is the sole recipient of the fee.

    Returns ``(ok, payload)`` — a reference on success, a reason on failure.
    """
    engine = _WALLET_ENGINE
    if engine is None:
        return False, "Wallet payments are not configured on this deployment yet."
    user_id = int((user or {}).get("id") or 0)
    if not user_id:
        return False, "Sign in to pay from your wallet."
    amount_minor = int(round(float(amount or 0) * 100))
    if amount_minor <= 0:
        return False, "Enter a valid subscription amount."
    try:
        balance_minor = int(engine.wallet_balance(user_id) or 0)
    except Exception:
        logger.debug("Could not read wallet balance for %s", user_id, exc_info=True)
        return False, "Could not read your wallet balance. Try again."
    if balance_minor < amount_minor:
        return False, "insufficient"
    try:
        engine.ledger.post(
            reference=reference,
            category="subscription",
            description=description,
            lines=[
                (TOZOTS_WALLET_ACCOUNT, user_id, "debit", amount_minor),
                (TOZOTS_SUBSCRIPTION_ACCOUNT, 0, "credit", amount_minor),
            ],
            currency="GHS",
        )
    except Exception as exc:
        logger.exception("Subscription debit failed for %s", user_id)
        return False, str(exc) or "Wallet debit failed."
    return True, reference


def wallet_balance_for(user):
    """Current wallet balance in cedis, or ``None`` when no engine is wired.

    ``engine.wallet_balance`` reports minor units, so the value is divided by
    100 before it is compared with a cedi price.
    """
    engine = _WALLET_ENGINE
    if engine is None:
        return None
    user_id = int((user or {}).get("id") or 0)
    if not user_id:
        return None
    try:
        return float(engine.wallet_balance(user_id) or 0) / 100.0
    except Exception:
        logger.debug("Could not read wallet balance for %s", user_id, exc_info=True)
        return None
    return None


def pay_subscription_from_wallet(user, plan, cycle, reference=None):
    """Renew a subscription straight from the wallet.

    Returns a dict the route can flash:
    ``{"ok": bool, "reason": "insufficient"|"no_wallet"|"invalid"|"failed",
       "message": str, "shortfall": float, "amount": float}``
    """
    from datetime import datetime, timezone

    if not user:
        return {"ok": False, "reason": "invalid", "message": "Sign in to renew your subscription.", "shortfall": 0.0, "amount": 0.0}
    amount = subscription_price(user.get("role"), plan, cycle)
    if amount is None:
        return {"ok": False, "reason": "invalid", "message": "That plan is not available for your account.", "shortfall": 0.0, "amount": 0.0}

    balance = wallet_balance_for(user)
    if balance is None:
        return {
            "ok": False,
            "reason": "no_wallet",
            "message": "Your BizHub Wallet is not active yet. Top up to renew your subscription.",
            "shortfall": amount,
            "amount": amount,
        }
    if balance < amount:
        shortfall = round(amount - balance, 2)
        return {
            "ok": False,
            "reason": "insufficient",
            "message": f"Top up GH₵{shortfall:.2f} to renew your subscription. Your wallet has GH₵{balance:.2f}.",
            "shortfall": shortfall,
            "amount": amount,
        }

    ref = (reference or "").strip() or f"SUB-{user.get('id')}-{int(datetime.now(timezone.utc).timestamp())}"
    ok, payload = _wallet_debit(
        user,
        amount,
        ref,
        f"{plan.title()} {cycle} subscription to {TOZOTS_COLLECTION_LABEL}",
    )
    if not ok:
        if payload == "insufficient":
            return {
                "ok": False,
                "reason": "insufficient",
                "message": f"Top up GH₵{amount:.2f} to renew your subscription. Your wallet balance is too low.",
                "shortfall": amount,
                "amount": amount,
            }
        return {"ok": False, "reason": "failed", "message": payload, "shortfall": 0.0, "amount": amount}

    _record_wallet_subscription(user, plan, cycle, amount, ref)
    return {
        "ok": True,
        "reason": "paid",
        "message": f"Subscription renewed from your wallet. Reference {ref}.",
        "shortfall": 0.0,
        "amount": amount,
        "reference": ref,
    }


def _record_wallet_subscription(user, plan, cycle, amount, reference):
    """Extend the entitlement and log the wallet billing row."""
    from datetime import datetime, timedelta, timezone

    try:
        from core import query_db
    except Exception:
        return
    now = datetime.now(timezone.utc)
    days = 365 if (cycle or "").lower() == "yearly" else 30
    current = parse_subscription_expiry(user.get("subscription_expires_at"))
    start = current if current and current > now else now
    expires = start + timedelta(days=days)
    try:
        query_db(
            "UPDATE users SET plan = ?, subscription_expires_at = ?, "
            "trial_started_at = NULL WHERE id = ?",
            ((plan or "").lower(), expires.isoformat(), user.get("id")),
        )
        # One billing row per subscriber. Inserting a fresh row on every renewal
        # left the previous row holding a stale next_billing, so the next sweep
        # found it due again and charged the same plan twice.
        existing = query_db(
            "SELECT id FROM tozots_hive_subscriptions WHERE subscriber_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (user.get("id"),),
            one=True,
        )
        if existing:
            query_db(
                "UPDATE tozots_hive_subscriptions SET subscriber_type = ?, plan_type = ?, "
                "amount = ?, billing_cycle = ?, payment_method = 'wallet', "
                "status = 'Active', next_billing = ?, created_at = ?, updated_at = ? WHERE id = ?",
                (
                    user.get("role") or "Vendor",
                    (plan or "").lower(),
                    amount,
                    (cycle or "monthly").lower(),
                    expires.isoformat(),
                    now.isoformat(),
                    now.isoformat(),
                    existing["id"],
                ),
            )
        else:
            query_db(
                "INSERT INTO tozots_hive_subscriptions "
                "(subscriber_id, subscriber_type, plan_type, amount, billing_cycle, payment_method, auto_deduct, status, next_billing, hive_owner_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'wallet', 0, 'Active', ?, 0, ?, ?)",
                (
                    user.get("id"),
                    user.get("role") or "Vendor",
                    (plan or "").lower(),
                    amount,
                    (cycle or "monthly").lower(),
                    expires.isoformat(),
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
    except Exception:
        pass


def set_auto_renew(user_id, enabled):
    """Turn wallet auto-renew on or off for a subscriber."""
    try:
        from core import query_db
    except Exception:
        return False
    try:
        # Only the newest row is read by ``subscription_status`` and by the
        # renewal sweep, so only the newest row is written. Updating every
        # legacy duplicate left the newest disagreeing with the rest.
        newest = query_db(
            "SELECT id FROM tozots_hive_subscriptions WHERE subscriber_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (int(user_id),),
            one=True,
        )
        if not newest:
            return False
        query_db(
            "UPDATE tozots_hive_subscriptions SET auto_deduct = ?, "
            "status = CASE WHEN ? = 1 THEN 'Active' ELSE 'Non-renewing' END, "
            "updated_at = ? WHERE id = ?",
            (
                1 if enabled else 0,
                1 if enabled else 0,
                datetime.now(timezone.utc).isoformat(),
                newest["id"],
            ),
        )
        query_db("UPDATE users SET auto_deduct = ? WHERE id = ?", (1 if enabled else 0, user_id))
        return True
    except Exception:
        logger.debug("Could not set auto-renew for %s", user_id, exc_info=True)
        return False


RENEWAL_GRACE_DAYS = 3
RENEWAL_MAX_ATTEMPTS = 3
RENEWAL_LOOKAHEAD_HOURS = 24


def _query_db():
    """Resolve the shared query helper at call time.

    ``core`` imports this module, so a module-level import would be circular.
    """
    from core import query_db

    return query_db


def due_subscriptions(now=None, grace_days=RENEWAL_GRACE_DAYS, user_id=None):
    """Subscriptions whose renewal is due and that are set to auto-pay.

    ``grace_days`` keeps a plan that lapsed a day or two ago inside the sweep:
    the member keeps working while the retry runs, instead of losing the plan
    the moment the clock ticks over. ``user_id`` narrows the sweep to one
    member, which is how a top-up pays a lapsed renewal immediately.
    """
    try:
        query_db = _query_db()
    except Exception:
        return []
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(hours=RENEWAL_LOOKAHEAD_HOURS)
    floor = now - timedelta(days=grace_days)
    sql = (
        "SELECT s.*, u.username, u.role, u.company_name, u.email, u.whatsapp_number, "
        "u.wallet_balance, u.subscription_expires_at, u.plan, u.trial_started_at "
        "FROM tozots_hive_subscriptions s JOIN users u ON u.id = s.subscriber_id "
        "WHERE s.auto_deduct = 1 AND s.status IN ('Active', 'Non-renewing') "
        "AND s.next_billing IS NOT NULL AND s.next_billing != '' "
    )
    params = []
    if user_id:
        sql += "AND s.subscriber_id = ? "
        params.append(int(user_id))
    sql += "ORDER BY s.id DESC"
    try:
        rows = query_db(sql, tuple(params)) if params else query_db(sql)
    except Exception:
        logger.debug("Could not read due subscriptions", exc_info=True)
        return []
    due = []
    seen = set()
    for row in rows or []:
        subscriber_id = row.get("subscriber_id")
        # Rows are newest-first, so the first row per subscriber wins. Legacy
        # data can hold several rows for one member; charging each of them
        # would bill the same plan more than once.
        if subscriber_id in seen:
            continue
        expiry = parse_subscription_expiry(row.get("next_billing"))
        if expiry and floor <= expiry <= horizon:
            seen.add(subscriber_id)
            due.append(row)
    return due


def ensure_renewal_schema():
    """Create the renewal attempt ledger. Safe to call on every sweep."""
    try:
        query_db = _query_db()
    except Exception:
        return False
    try:
        query_db(
            """
            CREATE TABLE IF NOT EXISTS subscription_renewal_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan_type TEXT NOT NULL DEFAULT 'premium',
                billing_cycle TEXT NOT NULL DEFAULT 'monthly',
                amount_minor INTEGER NOT NULL DEFAULT 0,
                reference TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'failed',
                failure_reason TEXT,
                attempted_at TEXT NOT NULL,
                UNIQUE(reference)
            )
            """
        )
        query_db(
            "CREATE INDEX IF NOT EXISTS idx_subscription_renewal_attempts_user "
            "ON subscription_renewal_attempts (user_id, attempted_at DESC)"
        )
        # One row per (subscriber, billing period). The UNIQUE key is the lock
        # that stops two workers charging the same renewal.
        query_db(
            """
            CREATE TABLE IF NOT EXISTS subscription_renewal_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscriber_id INTEGER NOT NULL,
                billing_period TEXT NOT NULL,
                hour_bucket TEXT NOT NULL,
                reference TEXT NOT NULL,
                claimed_at TEXT NOT NULL,
                UNIQUE(subscriber_id, billing_period)
            )
            """
        )
        # Asked once, after the first successful payment. A member who never
        # answers is asked again on their next renewal, not on every page load.
        try:
            query_db(
                "ALTER TABLE tozots_hive_subscriptions "
                "ADD COLUMN auto_renew_prompted INTEGER DEFAULT 0"
            )
        except Exception:
            pass
        return True
    except Exception:
        logger.debug("Renewal schema unavailable", exc_info=True)
        return False


def needs_auto_renew_prompt(user_id):
    """True when the member has paid but has never been asked about auto-renew.

    The question is asked once, after the first successful payment, for both
    wallet and card. Answering it — either way — clears the flag.
    """
    if not user_id:
        return False
    try:
        query_db = _query_db()
        row = query_db(
            "SELECT id, auto_renew_prompted FROM tozots_hive_subscriptions "
            "WHERE subscriber_id = ? ORDER BY id DESC LIMIT 1",
            (int(user_id),),
            one=True,
        )
    except Exception:
        return False
    if not row:
        return False
    return not bool(row.get("auto_renew_prompted"))


def mark_auto_renew_prompted(user_id):
    """Record that the auto-renew question has been shown."""
    if not user_id:
        return False
    try:
        query_db = _query_db()
        query_db(
            "UPDATE tozots_hive_subscriptions SET auto_renew_prompted = 1 "
            "WHERE subscriber_id = ?",
            (int(user_id),),
        )
        return True
    except Exception:
        return False


def _failed_attempts(user_id, days=RENEWAL_GRACE_DAYS):
    """Failed charges since the last successful charge or manual resume.

    Counting inside a fixed window meant a member who topped up and paid still
    carried their old failures, so the next sweep paused them again on the
    first hiccup. The counter now resets on 'charged' and 'resumed'.
    """
    try:
        query_db = _query_db()
    except Exception:
        return 0
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        # Ordering by id, not by timestamp: two attempts inside the same second
        # share an ISO string, and a >= comparison then counted the failure that
        # the successful charge had just cleared.
        reset = query_db(
            "SELECT MAX(id) AS last_ok FROM subscription_renewal_attempts "
            "WHERE user_id = ? AND status IN ('charged', 'resumed')",
            (int(user_id),),
            one=True,
        )
        last_ok = int((reset or {}).get("last_ok") or 0)
        row = query_db(
            "SELECT COUNT(*) AS n FROM subscription_renewal_attempts "
            "WHERE user_id = ? AND status = 'failed' AND id > ? AND attempted_at >= ?",
            (int(user_id), last_ok, since),
            one=True,
        )
        return int((row or {}).get("n") or 0)
    except Exception:
        return 0


def _record_attempt(user_id, plan, cycle, amount, reference, status, reason=""):
    """Log one charge attempt so the cap survives a restart."""
    try:
        query_db = _query_db()
    except Exception:
        return
    try:
        query_db(
            "INSERT INTO subscription_renewal_attempts "
            "(user_id, plan_type, billing_cycle, amount_minor, reference, status, "
            "failure_reason, attempted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(user_id),
                (plan or "premium").lower(),
                (cycle or "monthly").lower(),
                int(round(float(amount or 0) * 100)),
                reference,
                status,
                (reason or "")[:180],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    except Exception:
        logger.debug("Could not record renewal attempt", exc_info=True)


def _pause_plan(subscription_id, reason=""):
    """Stop retrying a plan after the attempt cap is reached."""
    try:
        query_db = _query_db()
    except Exception:
        return
    try:
        query_db(
            "UPDATE tozots_hive_subscriptions SET status = 'Paused', auto_deduct = 0, "
            "updated_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), subscription_id),
        )
    except Exception:
        logger.debug("Could not pause plan %s (%s)", subscription_id, reason, exc_info=True)


def _claim_renewal(subscriber_id, billing_period, reference, stale_minutes=15):
    """Win the right to charge one billing period.

    The scheduler thread is per-process, so N workers sweep N times. The UNIQUE
    key on (subscriber, billing period) makes the insert itself the lock:
    exactly one worker charges, the rest skip. A failed charge releases the
    claim so the next tick can retry, and a claim left behind by a crashed
    worker goes stale and is taken over.
    """
    try:
        query_db = _query_db()
    except Exception:
        return False
    now = datetime.now(timezone.utc)
    period = str(billing_period or "")
    try:
        query_db(
            "INSERT INTO subscription_renewal_claims "
            "(subscriber_id, billing_period, hour_bucket, reference, claimed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                int(subscriber_id),
                period,
                now.strftime("%Y%m%d%H"),
                reference,
                now.isoformat(),
            ),
        )
        return True
    except Exception:
        pass

    # Someone holds the claim. Take it over only if it has gone stale.
    try:
        existing = query_db(
            "SELECT id, claimed_at FROM subscription_renewal_claims "
            "WHERE subscriber_id = ? AND billing_period = ?",
            (int(subscriber_id), period),
            one=True,
        )
        if not existing:
            return False
        claimed_at = parse_subscription_expiry(existing.get("claimed_at"))
        if not claimed_at or (now - claimed_at) < timedelta(minutes=stale_minutes):
            return False
        query_db(
            "UPDATE subscription_renewal_claims SET claimed_at = ?, reference = ?, "
            "hour_bucket = ? WHERE id = ?",
            (now.isoformat(), reference, now.strftime("%Y%m%d%H"), existing["id"]),
        )
        return True
    except Exception:
        return False


def _release_claim(subscriber_id, billing_period):
    """Give the claim back after a failed charge so the next tick can retry."""
    try:
        query_db = _query_db()
        query_db(
            "DELETE FROM subscription_renewal_claims "
            "WHERE subscriber_id = ? AND billing_period = ?",
            (int(subscriber_id), str(billing_period or "")),
        )
    except Exception:
        logger.debug(
            "Could not release the renewal claim for %s", subscriber_id, exc_info=True
        )


def resume_paused_plans(user_id):
    """Reopen a paused plan once the wallet can cover the next charge.

    ``_pause_plan`` clears ``auto_deduct``, which also hides the row from
    ``due_subscriptions``. Without this, "top up and it pays immediately" was
    false for every member who had already hit the attempt cap.
    """
    if not user_id:
        return 0
    try:
        query_db = _query_db()
    except Exception:
        return 0
    try:
        rows = query_db(
            "SELECT s.*, u.role FROM tozots_hive_subscriptions s "
            "JOIN users u ON u.id = s.subscriber_id "
            "WHERE s.subscriber_id = ? AND s.status = 'Paused'",
            (int(user_id),),
        )
    except Exception:
        return 0

    resumed = 0
    for row in rows or []:
        plan = (row.get("plan_type") or "premium").lower()
        cycle = (row.get("billing_cycle") or "monthly").lower()
        amount = subscription_price(row.get("role"), plan, cycle) or 0.0
        balance = wallet_balance_for({"id": row.get("subscriber_id")})
        if balance is None or balance < amount:
            continue
        try:
            query_db(
                "UPDATE tozots_hive_subscriptions SET status = 'Active', "
                "auto_deduct = 1, updated_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), row["id"]),
            )
        except Exception:
            continue
        _record_attempt(
            row.get("subscriber_id"),
            plan,
            cycle,
            amount,
            f"SUBRESUME-{row.get('subscriber_id')}-"
            f"{int(datetime.now(timezone.utc).timestamp())}",
            "resumed",
        )
        resumed += 1
    return resumed


def _warn_trial_ending(row, amount):
    """One notice before the trial converts, so the charge is never a surprise."""
    subscriber_id = row.get("subscriber_id")
    expiry = parse_subscription_expiry(row.get("next_billing"))
    if not subscriber_id or not expiry:
        return False
    now = datetime.now(timezone.utc)
    if not (now <= expiry <= now + timedelta(days=TRIAL_WARNING_DAYS)):
        return False
    reference = f"TRIALWARN-{subscriber_id}-{expiry.strftime('%Y%m%d')}"
    try:
        query_db = _query_db()
        query_db(
            "INSERT INTO subscription_renewal_attempts "
            "(user_id, plan_type, billing_cycle, amount_minor, reference, status, "
            "failure_reason, attempted_at) VALUES (?, ?, ?, ?, ?, 'trial_warning', '', ?)",
            (
                int(subscriber_id),
                row.get("plan_type") or TRIAL_PLAN,
                row.get("billing_cycle") or "monthly",
                int(round(float(amount or 0) * 100)),
                reference,
                now.isoformat(),
            ),
        )
    except Exception:
        return False  # already warned for this expiry
    _notify_subscription(
        {
            "id": subscriber_id,
            "username": row.get("username"),
            "role": row.get("role"),
            "company_name": row.get("company_name"),
            "email": row.get("email"),
            "whatsapp_number": row.get("whatsapp_number"),
        },
        "Your free trial ends in a few days",
        f"Your 90-day trial ends on {expiry.strftime('%d %b %Y')}. "
        f"Renew for GH₵{float(amount or 0):,.2f} from your BizHub Wallet to keep your plan. "
        "We will not charge you automatically — your plan simply lapses and you can "
        "renew in one tap whenever you are ready.",
        "warning",
    )
    return True


def _warn_trials_due(now=None):
    """Send the pre-conversion notice for trials ending inside the warning window.

    The charge sweep only looks 24 hours ahead, so the three-day notice needs
    its own pass or it would never fire early enough to be useful.
    """
    try:
        query_db = _query_db()
    except Exception:
        return 0
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(days=TRIAL_WARNING_DAYS)
    try:
        rows = query_db(
            "SELECT s.*, u.username, u.role, u.company_name, u.email, u.whatsapp_number "
            "FROM tozots_hive_subscriptions s JOIN users u ON u.id = s.subscriber_id "
            "WHERE s.status IN ('Active', 'Non-renewing') "
            "AND u.trial_started_at IS NOT NULL AND u.trial_started_at != '' "
            "AND s.next_billing IS NOT NULL AND s.next_billing != ''"
        )
    except Exception:
        return 0
    warned = 0
    for row in rows or []:
        expiry = parse_subscription_expiry(row.get("next_billing"))
        if not expiry or not (now <= expiry <= horizon):
            continue
        amount = (
            subscription_price(
                row.get("role"),
                row.get("plan_type") or TRIAL_PLAN,
                row.get("billing_cycle") or "monthly",
            )
            or 0.0
        )
        if _warn_trial_ending(row, amount):
            warned += 1
    return warned


def _prompt_lapsed_trials(now=None):
    """Tell a member their trial has ended and offer a one-tap renewal.

    The trial no longer auto-charges, so expiry is silent by design. This is the
    prompt that replaces the charge: one notice per lapsed trial, then the plan
    stays Basic until the member renews.
    """
    try:
        query_db = _query_db()
    except Exception:
        return 0
    now = now or datetime.now(timezone.utc)
    try:
        rows = query_db(
            "SELECT s.*, u.username, u.role, u.company_name, u.email, u.whatsapp_number "
            "FROM tozots_hive_subscriptions s JOIN users u ON u.id = s.subscriber_id "
            "WHERE s.status = 'Non-renewing' "
            "AND u.trial_started_at IS NOT NULL AND u.trial_started_at != '' "
            "AND s.next_billing IS NOT NULL AND s.next_billing != ''"
        )
    except Exception:
        return 0
    prompted = 0
    for row in rows or []:
        expiry = parse_subscription_expiry(row.get("next_billing"))
        if not expiry or expiry > now:
            continue
        subscriber_id = row.get("subscriber_id")
        amount = (
            subscription_price(
                row.get("role"),
                row.get("plan_type") or TRIAL_PLAN,
                row.get("billing_cycle") or "monthly",
            )
            or 0.0
        )
        reference = f"TRIALLAPSE-{subscriber_id}-{expiry.strftime('%Y%m%d')}"
        try:
            query_db(
                "INSERT INTO subscription_renewal_attempts "
                "(user_id, plan_type, billing_cycle, amount_minor, reference, status, "
                "failure_reason, attempted_at) VALUES (?, ?, ?, ?, ?, 'trial_lapsed', '', ?)",
                (
                    int(subscriber_id),
                    row.get("plan_type") or TRIAL_PLAN,
                    row.get("billing_cycle") or "monthly",
                    int(round(float(amount or 0) * 100)),
                    reference,
                    now.isoformat(),
                ),
            )
        except Exception:
            continue  # already prompted for this expiry
        _notify_subscription(
            {
                "id": subscriber_id,
                "username": row.get("username"),
                "role": row.get("role"),
                "company_name": row.get("company_name"),
                "email": row.get("email"),
                "whatsapp_number": row.get("whatsapp_number"),
            },
            "Your free trial has ended",
            f"Your 90-day trial ended on {expiry.strftime('%d %b %Y')} and your account is "
            f"back on Basic. Renew for GH₵{float(amount or 0):,.2f} from your BizHub Wallet "
            "to restore your plan — it takes one tap and there is no automatic charge.",
            "warning",
        )
        prompted += 1
    return prompted


def run_subscription_auto_renewals(user_id=None, reason="scheduler"):
    """Charge every due subscription from its wallet and notify the subscriber.

    Hourly, not daily: a plan that lapses at 09:00 must not wait until midnight.
    Three failed charges pause the plan instead of notifying the member every
    hour, and a top-up restarts the charge immediately through
    ``retry_subscription_shortfall_after_topup``.
    """
    ensure_renewal_schema()
    results = {"paid": 0, "shortfall": 0, "failed": 0, "paused": 0, "skipped": 0, "reason": reason}
    if not user_id:
        results["warned"] = _warn_trials_due()
        results["lapsed_prompted"] = _prompt_lapsed_trials()
    for row in due_subscriptions(user_id=user_id):
        subscriber_id = row.get("subscriber_id")
        if not subscriber_id:
            continue
        user = {
            "id": subscriber_id,
            "username": row.get("username"),
            "role": row.get("role"),
            "company_name": row.get("company_name"),
            "email": row.get("email"),
            "whatsapp_number": row.get("whatsapp_number"),
            "wallet_balance": row.get("wallet_balance"),
            "subscription_expires_at": row.get("subscription_expires_at"),
            "plan": row.get("plan"),
            "trial_started_at": row.get("trial_started_at"),
        }
        plan = (row.get("plan_type") or "premium").lower()
        cycle = (row.get("billing_cycle") or "monthly").lower()
        amount = subscription_price(user.get("role"), plan, cycle) or 0.0
        reference = (
            f"SUBRENEW-{subscriber_id}-{int(datetime.now(timezone.utc).timestamp())}"
            f"-{uuid.uuid4().hex[:6]}"
        )

        # The scheduler thread is per-process, so N workers sweep N times. The
        # claim makes the insert the lock: exactly one worker charges this
        # billing period in this hour.
        if not _claim_renewal(subscriber_id, row.get("next_billing"), reference):
            results["skipped"] += 1
            continue

        failures = _failed_attempts(subscriber_id)
        if failures >= RENEWAL_MAX_ATTEMPTS:
            _pause_plan(row.get("id"), "three_failed_charges")
            _notify_subscription(
                user,
                "Auto-renew paused",
                "We stopped retrying your subscription after three failed wallet "
                "charges. Top up your wallet and pay once to restart it.",
                "warning",
            )
            results["paused"] += 1
            continue

        outcome = pay_subscription_from_wallet(user, plan, cycle, reference=reference)
        if outcome["ok"]:
            _record_attempt(subscriber_id, plan, cycle, amount, reference, "charged")
            results["paid"] += 1
            _notify_subscription(user, "Subscription renewed", outcome["message"], "success")
            continue

        # The charge did not go through: hand the claim back so the next tick,
        # or the member's own top-up, can try again straight away.
        _release_claim(subscriber_id, row.get("next_billing"))
        _record_attempt(
            subscriber_id,
            plan,
            cycle,
            amount,
            reference,
            "failed",
            outcome.get("reason") or "failed",
        )
        if outcome["reason"] == "insufficient":
            results["shortfall"] += 1
            if failures + 1 >= RENEWAL_MAX_ATTEMPTS:
                _pause_plan(row.get("id"), "three_failed_charges")
                _notify_subscription(
                    user,
                    "Auto-renew paused",
                    "Your wallet was short three times, so we paused auto-renew. "
                    "Top up and pay once to restart it.",
                    "warning",
                )
                results["paused"] += 1
            else:
                shortfall = float(outcome.get("shortfall") or 0)
                _notify_subscription(
                    user,
                    "Top up to keep your subscription",
                    outcome["message"]
                    + " We will renew automatically the moment your wallet is funded.",
                    "warning",
                    link=(
                        f"/wallet?pay_subscription=1&topup=1&amount={shortfall:.2f}"
                        f"&due={amount:.2f}&plan={plan}&cycle={cycle}"
                    ),
                )
        else:
            results["failed"] += 1
    return results


def retry_subscription_shortfall_after_topup(user_id, amount_minor=None):
    """Charge a lapsed renewal the moment a top-up lands.

    "Top up and it pays immediately" has to be literally true, so the top-up
    callback calls this instead of waiting for the next hourly sweep. A paused
    plan is reopened first: ``_pause_plan`` clears ``auto_deduct``, which also
    hides the row from the sweep, so without this the promise was false for
    every member who had already hit the attempt cap.
    """
    if not user_id:
        return {"ok": False, "reason": "no_user"}
    try:
        resumed = resume_paused_plans(user_id)
        result = run_subscription_auto_renewals(user_id=user_id, reason="wallet_topup")
    except Exception:
        logger.exception("Post-top-up renewal retry failed for user %s", user_id)
        return {"ok": False, "reason": "error"}
    return {"ok": True, "resumed": resumed, **result}


def renewal_health():
    """Counters for the Tozots wallet auto-renew panel."""
    health = {"paused_count": 0, "failed_24h": 0, "paused": [], "recent": []}
    try:
        query_db = _query_db()
    except Exception:
        return health
    ensure_renewal_schema()
    try:
        paused = query_db(
            "SELECT s.id, s.subscriber_id, s.subscriber_type, s.plan_type, "
            "s.billing_cycle, s.amount, s.next_billing, s.updated_at, "
            "u.username, u.wallet_balance "
            "FROM tozots_hive_subscriptions s LEFT JOIN users u ON u.id = s.subscriber_id "
            "WHERE s.status = 'Paused' ORDER BY s.updated_at DESC LIMIT 20"
        ) or []
        health["paused"] = paused
        health["paused_count"] = len(paused)
    except Exception:
        logger.debug("Paused renewals unavailable", exc_info=True)
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    try:
        row = query_db(
            "SELECT COUNT(*) AS total FROM subscription_renewal_attempts "
            "WHERE status = 'failed' AND attempted_at >= ?",
            (since,),
            one=True,
        ) or {}
        health["failed_24h"] = int(row.get("total") or 0)
    except Exception:
        pass
    try:
        health["recent"] = query_db(
            "SELECT a.user_id, a.plan_type, a.billing_cycle, a.amount_minor, "
            "a.reference, a.status, a.failure_reason, a.attempted_at, u.username "
            "FROM subscription_renewal_attempts a LEFT JOIN users u ON u.id = a.user_id "
            "ORDER BY a.id DESC LIMIT 12"
        ) or []
    except Exception:
        pass
    return health


def balance_badge(balance, pending_withdrawals=0.0, low_threshold=50.0):
    """Visual status for the wallet card.

    Four states, because "low" and "empty" need different calls to action: an
    empty wallet cannot pay for anything, a low wallet can still cover a small
    order. ``available`` nets off withdrawals that are still processing, so the
    badge never promises money that is already on its way out.
    """
    try:
        amount = float(balance or 0)
    except (TypeError, ValueError):
        amount = 0.0
    try:
        pending = float(pending_withdrawals or 0)
    except (TypeError, ValueError):
        pending = 0.0
    available = max(0.0, amount - pending)
    if amount <= 0:
        return {
            "code": "empty",
            "label": "Empty",
            "icon": "🔴",
            "tone": "danger",
            "hint": "Top up to pay for orders or renew your plan.",
            "available": available,
        }
    if available < low_threshold:
        return {
            "code": "low",
            "label": "Low balance",
            "icon": "🟠",
            "tone": "warning",
            "hint": f"Under GH₵{low_threshold:.0f} left. Top up before your next order.",
            "available": available,
        }
    if available < low_threshold * 4:
        return {
            "code": "healthy",
            "label": "Healthy",
            "icon": "🟢",
            "tone": "success",
            "hint": "Enough for everyday orders and renewals.",
            "available": available,
        }
    return {
        "code": "strong",
        "label": "Well funded",
        "icon": "💎",
        "tone": "success",
        "hint": "Comfortably funded for the month.",
        "available": available,
    }


def ensure_receipt_schema():
    """Create the receipt inbox. Safe to call on every top-up."""
    try:
        query_db = _query_db()
    except Exception:
        return False
    try:
        query_db(
            """
            CREATE TABLE IF NOT EXISTS wallet_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                reference TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'topup',
                amount_minor INTEGER NOT NULL DEFAULT 0,
                balance_after_minor INTEGER NOT NULL DEFAULT 0,
                method TEXT,
                channel TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(reference)
            )
            """
        )
        query_db(
            "CREATE INDEX IF NOT EXISTS idx_wallet_receipts_user "
            "ON wallet_receipts (user_id, id DESC)"
        )
        return True
    except Exception:
        logger.debug("Receipt schema unavailable", exc_info=True)
        return False


def send_topup_receipt(user, amount, balance_after, method="card", reference="",
                       provider="paystack"):
    """Receipt for a successful wallet top-up: in-app record + phone push.

    The receipt row is written first so the in-app inbox has something to show
    even when the push provider is down; the push is best-effort on top of it.
    """
    if not user or not user.get("id"):
        return None
    try:
        amount = float(amount or 0)
        balance_after = float(balance_after or 0)
    except (TypeError, ValueError):
        return None
    if amount <= 0:
        return None

    reference = (reference or "").strip() or (
        f"TOPUP-{user['id']}-{int(datetime.now(timezone.utc).timestamp())}"
    )
    method_label = {
        "card": "bank card",
        "bank": "bank account",
        "momo": "mobile money",
    }.get((method or "card").lower(), "bank card")
    created_at = datetime.now(timezone.utc).isoformat()

    ensure_receipt_schema()
    try:
        query_db = _query_db()
        query_db(
            "INSERT OR IGNORE INTO wallet_receipts "
            "(user_id, reference, kind, amount_minor, balance_after_minor, method, "
            "channel, created_at) VALUES (?, ?, 'topup', ?, ?, ?, ?, ?)",
            (
                int(user["id"]),
                reference,
                int(round(amount * 100)),
                int(round(balance_after * 100)),
                method_label,
                provider,
                created_at,
            ),
        )
    except Exception:
        logger.debug("Could not store wallet receipt", exc_info=True)

    message = (
        f"GH₵{amount:,.2f} added to your BizHub Wallet via {method_label}. "
        f"New balance GH₵{balance_after:,.2f}. Reference {reference}."
    )
    _push(
        user["id"],
        "wallet",
        "Wallet top-up receipt",
        message,
        "/wallet#receipts",
        channels=("inapp", "push"),
    )
    return {
        "reference": reference,
        "amount": amount,
        "balance_after": balance_after,
        "method": method_label,
        "provider": provider,
        "created_at": created_at,
        "message": message,
    }


def receipts_for(user_id, limit=8):
    """Recent wallet receipts for the in-app receipt strip."""
    if not user_id:
        return []
    ensure_receipt_schema()
    try:
        query_db = _query_db()
        rows = query_db(
            "SELECT reference, kind, amount_minor, balance_after_minor, method, "
            "channel, created_at FROM wallet_receipts WHERE user_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (int(user_id), int(limit)),
        ) or []
    except Exception:
        return []
    for row in rows:
        row["amount"] = int(row.get("amount_minor") or 0) / 100.0
        row["balance_after"] = int(row.get("balance_after_minor") or 0) / 100.0
    return rows


def _push(user_id, category, title, message, link, channels=("inapp", "push")):
    """Deliver a notification on the requested channels.

    ``create_notification`` gained a ``channels`` argument later than the rest
    of the app, so the call degrades to the default channels instead of
    dropping the message when the older signature is installed.
    """
    if not user_id:
        return False
    try:
        from core import create_notification
    except Exception:
        return False
    try:
        create_notification(user_id, category, title, message, link, channels=channels)
        return True
    except TypeError:
        try:
            create_notification(user_id, category, title, message, link)
            return True
        except Exception:
            logger.debug("Notification fallback failed", exc_info=True)
            return False
    except Exception:
        logger.debug("Notification failed", exc_info=True)
        return False


def _notify_subscription(user, title, message, kind="info", link="/wallet"):
    """In-app + phone push + email for a subscription event."""
    return _push(
        user.get("id"),
        "subscription",
        title,
        message,
        link,
        channels=("inapp", "email", "push"),
    )
