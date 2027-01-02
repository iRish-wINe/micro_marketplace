"""BizHub loyalty engine — earning rules, benefit ladder, streaks and leaderboards.

This module owns everything the loyalty programme needs beyond the plain
"1 point per GH₵1 of a completed order" rule that already lives in core:

* the five-tier benefit ladder (500 / 1000 / 1500 / 2500 / 3000) with a
  different benefit set per role,
* the claim → issue → redeem → expire lifecycle for those benefits,
* the seven-day purchase streak, its milestone popup and its quarterly award,
* points for referrals, app activity and ratings,
* the vendor and delivery-service ratings leaderboards,
* the quarterly vendor leaderboard.

It is imported by core.py at the very end of that module, so every helper here
imports core lazily. Nothing in this file may import core at module level.
"""

import json
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for

loyalty_bp = Blueprint("loyalty", __name__)

_CORE = None


def core():
    """The core module, imported on first use to avoid a circular import."""
    global _CORE
    if _CORE is None:
        import core as _module

        _CORE = _module
    return _CORE


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
# "Fast Food" is a vendor in every other part of the app, so it is a vendor
# here too. Anything unrecognised is treated as a customer.
VENDOR_ROLES = ("Vendor", "Fast Food")
DELIVERY_ROLES = ("Delivery Service",)


def role_bucket(role):
    role = (role or "").strip()
    if role in VENDOR_ROLES:
        return "vendor"
    if role in DELIVERY_ROLES:
        return "delivery"
    return "customer"


def role_label(bucket):
    return {"vendor": "Vendor", "delivery": "Delivery service"}.get(bucket, "Customer")


# ---------------------------------------------------------------------------
# The benefit ladder
# ---------------------------------------------------------------------------
# Every percentage discount is capped in cedis and never touches delivery fees.
# The caps roughly mirror the cash the old ladder used to pay out, so the
# programme costs the same while giving the member something they can spend
# inside the marketplace.
TIER_POINTS = (500, 1000, 1500, 2500, 3000)

TIER_TITLES = {
    500: "Starter",
    1000: "Bronze",
    1500: "Silver",
    2500: "Gold",
    3000: "Platinum",
}

# benefit dict keys:
#   key      stable identifier stored on the claim
#   type     discount | window | sponsor | subscription | bundle
#   percent  discount percentage (discount / window)
#   cap      maximum cedis the discount may remove
#   days     length of a discount window
#   weeks    length of a free featured-product sponsorship
#   months   length of a free subscription extension
#   max_items  how many items a window may cover
#   label    what the member reads
TIER_BENEFITS = {
    500: {
        "customer": [
            {"key": "disc_5", "type": "discount", "percent": 5, "cap": 50,
             "label": "5% off any one item you choose"},
        ],
        "vendor": [
            {"key": "disc_5", "type": "discount", "percent": 5, "cap": 50,
             "label": "5% off any one item you choose"},
        ],
        "delivery": [
            {"key": "disc_5", "type": "discount", "percent": 5, "cap": 50,
             "label": "5% off any one item you choose"},
        ],
    },
    1000: {
        "customer": [
            {"key": "disc_10", "type": "discount", "percent": 10, "cap": 100,
             "label": "10% off any one item you choose"},
        ],
        "vendor": [
            {"key": "disc_10", "type": "discount", "percent": 10, "cap": 100,
             "label": "10% off any one item you choose"},
        ],
        "delivery": [
            {"key": "disc_10", "type": "discount", "percent": 10, "cap": 100,
             "label": "10% off any one item you choose"},
        ],
    },
    1500: {
        "customer": [
            {"key": "disc_15", "type": "discount", "percent": 15, "cap": 150,
             "label": "15% off any one item you choose"},
        ],
        "vendor": [
            {"key": "disc_15", "type": "discount", "percent": 15, "cap": 150,
             "label": "15% off any one item you choose"},
            {"key": "sponsor_1w", "type": "sponsor", "weeks": 1,
             "label": "One free featured-product sponsorship for a week"},
        ],
        "delivery": [
            {"key": "disc_15", "type": "discount", "percent": 15, "cap": 150,
             "label": "15% off any one item you choose"},
            {"key": "sub_1m", "type": "subscription", "months": 1,
             "label": "One month free on your current subscription"},
        ],
    },
    2500: {
        "customer": [
            {"key": "disc_25", "type": "discount", "percent": 25, "cap": 250,
             "label": "25% off any one item you choose"},
        ],
        "vendor": [
            {"key": "disc_25", "type": "discount", "percent": 25, "cap": 250,
             "label": "25% off any one item you choose"},
            {"key": "sponsor_1w_sub_1m", "type": "bundle", "weeks": 1, "months": 1,
             "label": "One free featured product for a week plus one month free subscription"},
        ],
        "delivery": [
            {"key": "disc_25", "type": "discount", "percent": 25, "cap": 250,
             "label": "25% off any one item you choose"},
            {"key": "sub_2m", "type": "subscription", "months": 2,
             "label": "Two months free on your current subscription"},
        ],
    },
    3000: {
        "customer": [
            {"key": "disc_30", "type": "discount", "percent": 30, "cap": 300,
             "label": "30% off any one item you choose"},
            {"key": "window_10_3d", "type": "window", "percent": 10, "days": 3,
             "cap": 200, "max_items": 10,
             "label": "10% off everything you buy for 3 days"},
        ],
        "vendor": [
            {"key": "window_10_3d", "type": "window", "percent": 10, "days": 3,
             "cap": 200, "max_items": 10,
             "label": "10% off one item every day for 3 days"},
            {"key": "sub_2m_premium", "type": "subscription", "months": 2,
             "label": "Two months free premium subscription"},
        ],
        "delivery": [
            {"key": "window_10_3d", "type": "window", "percent": 10, "days": 3,
             "cap": 200, "max_items": 10,
             "label": "10% off one item every day for 3 days"},
            {"key": "sub_3m_super", "type": "subscription", "months": 3,
             "label": "Three months free super subscription"},
        ],
    },
}

# Bonuses that ride along with the top tier. They are granted automatically
# when the 3000 tier is claimed and are not a choice.
TIER_BONUSES = {
    "customer": [
        {"key": "badge_ultra", "type": "badge", "badge": "ultra_verified",
         "label": "Ultra black-and-white verification check, permanent"},
    ],
    "vendor": [
        {"key": "featured_2", "type": "sponsor", "weeks": 1, "count": 2,
         "label": "Two extra products featured free for a week"},
    ],
    "delivery": [
        {"key": "badge_recommended", "type": "badge", "badge": "recommended",
         "days": 30, "label": "Green “Recommended” badge for one month"},
    ],
}

BENEFIT_EXPIRY_DAYS = 30

# Earning rules, kept in one place so the UI and the engine can never disagree.
EARN_REFERRAL_CAP = 500
EARN_STREAK_POINTS = 100
EARN_STREAK_DAYS = 7
EARN_ACTIVITY_DAILY = 5
EARN_ACTIVITY_MONTHLY_CAP = 30
EARN_RATING_POINTS = {5: 5, 4: 3, 3: 1, 2: 0, 1: 0}
EARN_RATING_MONTHLY_CAP = 50
QUARTERLY_AWARDS = {1: 300, 2: 200, 3: 100}

# Referral milestones: the more people a member brings, the bigger the bonus.
# Five rewarded referrals pay 50, ten pay 100, fifteen pay 150, twenty pay 200
# — 500 in total, which is the "up to 500" the member is promised.
REFERRAL_MILESTONES = ((20, 200), (15, 150), (10, 100), (5, 50))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
_SCHEMA_READY = False


def ensure_schema(force=False):
    global _SCHEMA_READY
    if _SCHEMA_READY and not force:
        return
    q = core().query_db
    statements = [
        """CREATE TABLE IF NOT EXISTS loyalty_benefits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            tier_points INTEGER NOT NULL,
            benefit_key TEXT NOT NULL,
            benefit_type TEXT NOT NULL,
            role_bucket TEXT NOT NULL,
            label TEXT NOT NULL,
            percent REAL NOT NULL DEFAULT 0,
            cap REAL NOT NULL DEFAULT 0,
            days INTEGER NOT NULL DEFAULT 0,
            weeks INTEGER NOT NULL DEFAULT 0,
            months INTEGER NOT NULL DEFAULT 0,
            max_items INTEGER NOT NULL DEFAULT 0,
            token TEXT UNIQUE,
            status TEXT NOT NULL DEFAULT 'issued',
            issued_at TEXT NOT NULL,
            expires_at TEXT,
            used_at TEXT,
            order_id INTEGER,
            meta TEXT,
            UNIQUE(user_id, tier_points, benefit_key)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_streaks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            days INTEGER NOT NULL,
            order_ids TEXT,
            items TEXT,
            points_awarded INTEGER NOT NULL DEFAULT 0,
            quarter TEXT,
            awarded_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, start_date)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_streak_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            run_start TEXT NOT NULL,
            day_count INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'milestone',
            message TEXT,
            seen INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, run_start, day_count)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            activity_date TEXT NOT NULL,
            kind TEXT NOT NULL,
            points INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, activity_date, kind)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_rating_points (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            ref_id INTEGER NOT NULL,
            stars INTEGER NOT NULL DEFAULT 0,
            points INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(source, ref_id)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_quarterly (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quarter TEXT NOT NULL,
            rank INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            sales REAL NOT NULL DEFAULT 0,
            points_awarded INTEGER NOT NULL DEFAULT 0,
            awarded_at TEXT,
            UNIQUE(quarter, user_id)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_badges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            badge TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            expires_at TEXT,
            UNIQUE(user_id, badge)
        )""",
        """CREATE TABLE IF NOT EXISTS loyalty_subscription_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            benefit_id INTEGER,
            months INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending',
            applied_at TEXT,
            created_at TEXT NOT NULL
        )""",
    ]
    for sql in statements:
        try:
            q(sql)
        except Exception:
            core().logger.warning("Loyalty schema statement skipped", exc_info=True)
    # Orders gain two columns so a redeemed benefit is auditable on the order.
    for column, ddl in (
        ("loyalty_discount", "REAL NOT NULL DEFAULT 0"),
        ("loyalty_token", "TEXT"),
    ):
        try:
            q(f"ALTER TABLE orders ADD COLUMN {column} {ddl}")
        except Exception:
            pass
    _SCHEMA_READY = True


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _now():
    return datetime.now(timezone.utc)


def _iso(moment=None):
    return (moment or _now()).isoformat()


def _parse_day(value):
    """Turn a stored timestamp into a UTC date, or None when unreadable."""
    if not value:
        return None
    text = str(value).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:26], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except Exception:
        return None


def _quarter_of(day):
    return "%d-Q%d" % (day.year, (day.month - 1) // 3 + 1)


def _token():
    return "BH" + secrets.token_hex(3).upper()


def _member(user_id):
    return core().query_db(
        "SELECT id, username, role, company_name, email, phone_number, whatsapp_number "
        "FROM users WHERE id = ?",
        (user_id,), one=True,
    )


def balance_of(user_id):
    row = core().query_db(
        "SELECT points FROM loyalty_accounts WHERE user_id = ?", (user_id,), one=True
    )
    return int((row or {}).get("points") or 0)


def award_points(user_id, points, transaction_type, order_id=None, notify=None):
    """Credit points once and re-run the tier check.

    ``loyalty_transactions`` is UNIQUE(user_id, order_id, transaction_type), so
    a repeated call with the same reference is a no-op instead of a double
    credit. ``order_id`` is reused as the reference for non-order awards by
    passing a negative synthetic id.
    """
    points = int(points or 0)
    if not user_id or points <= 0:
        return 0
    ensure_schema()
    q = core().query_db
    now = _iso()
    reference = order_id if order_id is not None else -int(_now().timestamp() * 1000)
    existing = q(
        "SELECT id FROM loyalty_transactions WHERE user_id = ? AND order_id = ? "
        "AND transaction_type = ?",
        (user_id, reference, transaction_type), one=True,
    )
    if existing:
        return 0
    q("INSERT OR IGNORE INTO loyalty_accounts (user_id, points, updated_at) VALUES (?, 0, ?)",
      (user_id, now))
    q("INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
      "VALUES (?, ?, ?, ?, ?)", (user_id, reference, points, transaction_type, now))
    q("UPDATE loyalty_accounts SET points = COALESCE(points, 0) + ?, updated_at = ? WHERE user_id = ?",
      (points, now, user_id))
    try:
        core()._loyalty_gift_check(user_id)
    except Exception:
        core().logger.warning("Tier check after award failed", exc_info=True)
    try:
        announce_tier_milestones(user_id)
    except Exception:
        core().logger.warning("Tier milestone announcement failed", exc_info=True)
    if notify:
        try:
            core().create_notification(
                user_id, "announcement", notify.get("title") or "Loyalty points earned",
                notify.get("message") or f"You earned {points} loyalty points.",
                notify.get("link"), channels=notify.get("channels") or ("inapp", "push"),
            )
        except Exception:
            core().logger.warning("Loyalty award notification failed", exc_info=True)
    return points


# ---------------------------------------------------------------------------
# Tier state
# ---------------------------------------------------------------------------
def tier_state(user_id, role=None):
    """Everything the loyalty panel needs about one member's ladder."""
    ensure_schema()
    q = core().query_db
    member = _member(user_id) or {}
    bucket = role_bucket(role or member.get("role"))
    points = balance_of(user_id)
    claims = q(
        "SELECT * FROM loyalty_benefits WHERE user_id = ? ORDER BY tier_points ASC, id ASC",
        (user_id,),
    ) or []
    claimed = {}
    for claim in claims:
        claimed.setdefault(int(claim["tier_points"]), []).append(claim)
    tiers = []
    for tier in TIER_POINTS:
        options = TIER_BENEFITS[tier].get(bucket) or TIER_BENEFITS[tier]["customer"]
        rows = claimed.get(tier, [])
        tiers.append({
            "points": tier,
            "title": TIER_TITLES[tier],
            "reached": points >= tier,
            "claimed": bool(rows),
            "benefits": [
                {
                    "key": option["key"],
                    "label": option["label"],
                    "type": option["type"],
                    "percent": option.get("percent", 0),
                    "cap": option.get("cap", 0),
                    "days": option.get("days", 0),
                    "weeks": option.get("weeks", 0),
                    "months": option.get("months", 0),
                }
                for option in options
            ],
            "bonuses": [
                {"key": bonus["key"], "label": bonus["label"]}
                for bonus in (TIER_BONUSES.get(bucket, []) if tier == 3000 else [])
            ],
            "claims": [
                {
                    "id": row["id"],
                    "key": row["benefit_key"],
                    "label": row["label"],
                    "status": row["status"],
                    "token": row["token"],
                    "expires_at": row["expires_at"],
                    "used_at": row["used_at"],
                    "order_id": row["order_id"],
                }
                for row in rows
            ],
        })
    next_tier = next((t for t in TIER_POINTS if points < t), None)
    spent_on_rewards = 0
    try:
        _spent = q(
            "SELECT COALESCE(SUM(points), 0) AS spent FROM loyalty_transactions "
            "WHERE user_id = ? AND transaction_type = 'Reward claimed'",
            (user_id,), one=True,
        ) or {}
        spent_on_rewards = abs(int(_spent.get("spent") or 0))
    except Exception:
        spent_on_rewards = 0
    return {
        "points": points,
        "spent_on_rewards": spent_on_rewards,
        "lifetime_points": points + spent_on_rewards,
        "role": bucket,
        "role_label": role_label(bucket),
        "tiers": tiers,
        "next_tier": next_tier,
        "to_next": (next_tier - points) if next_tier else 0,
        "badges": badges_of(user_id),
        "streak": streak_summary(user_id),
    }


def badges_of(user_id):
    rows = core().query_db(
        "SELECT badge, granted_at, expires_at FROM loyalty_badges WHERE user_id = ?",
        (user_id,),
    ) or []
    now = _now()
    live = []
    for row in rows:
        expires = row.get("expires_at")
        if expires:
            try:
                if datetime.fromisoformat(str(expires).replace("Z", "+00:00")) < now:
                    continue
            except Exception:
                pass
        live.append({"badge": row["badge"], "granted_at": row["granted_at"],
                     "expires_at": expires})
    return live


def grant_badge(user_id, badge, days=None):
    ensure_schema()
    now = _now()
    expires = (now + timedelta(days=days)).isoformat() if days else None
    core().query_db(
        "INSERT INTO loyalty_badges (user_id, badge, granted_at, expires_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, badge) DO UPDATE SET granted_at = excluded.granted_at, "
        "expires_at = excluded.expires_at",
        (user_id, badge, now.isoformat(), expires),
    )
    return {"badge": badge, "expires_at": expires}


# ---------------------------------------------------------------------------
# Claiming a tier
# ---------------------------------------------------------------------------

def _ensure_note_column():
    """Add loyalty_transactions.note once, on SQLite and Postgres alike."""
    q = core().query_db
    for sql in (
        "ALTER TABLE loyalty_transactions ADD COLUMN IF NOT EXISTS note TEXT",
        "ALTER TABLE loyalty_transactions ADD COLUMN note TEXT",
    ):
        try:
            q(sql)
            return True
        except Exception:
            continue
    return False



def _reconcile_claims(user_id):
    """Charge points for any claim that was issued before claiming spent them.

    Idempotent: it compares what the member's claims cost against what the
    ledger already shows as spent, and only deducts the shortfall.
    """
    q = core().query_db
    try:
        claims = q(
            "SELECT tier_points FROM loyalty_benefits WHERE user_id = ?", (user_id,)
        ) or []
    except Exception:
        return 0
    if not claims:
        return 0
    claimed_total = sum(int(c["tier_points"] or 0) for c in claims)
    try:
        spent_row = q(
            "SELECT COALESCE(SUM(points), 0) AS spent FROM loyalty_transactions "
            "WHERE user_id = ? AND transaction_type = 'Reward claimed'",
            (user_id,), one=True,
        ) or {}
    except Exception:
        return 0
    spent_total = abs(int(spent_row.get("spent") or 0))
    missing = claimed_total - spent_total
    if missing <= 0:
        return 0
    now = _now().isoformat()
    left = max(0, balance_of(user_id) - missing)
    q("UPDATE loyalty_accounts SET points = ?, updated_at = ? WHERE user_id = ?",
      (left, now, user_id))
    try:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, note, created_at) "
            "VALUES (?, NULL, ?, 'Reward claimed', ?, ?)",
            (user_id, -missing, "Points spent on rewards already claimed", now),
        )
    except Exception:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, NULL, ?, 'Reward claimed', ?)",
            (user_id, -missing, now),
        )
    return missing


def claim_tier(user_id, tier_points, benefit_key=None):
    """Issue one benefit from a tier the member has actually reached."""
    ensure_schema()
    q = core().query_db
    tier_points = int(tier_points or 0)
    if tier_points not in TIER_POINTS:
        return {"success": False, "error": "That reward tier does not exist."}
    member = _member(user_id)
    if not member:
        return {"success": False, "error": "Sign in first."}
    bucket = role_bucket(member.get("role"))
    points = balance_of(user_id)
    if points < tier_points:
        return {"success": False,
                "error": f"You need {tier_points - points} more points to unlock this reward."}
    existing = q(
        "SELECT id, status FROM loyalty_benefits WHERE user_id = ? AND tier_points = ?",
        (user_id, tier_points), one=True,
    )
    if existing:
        if (existing.get("status") or "issued") in ("issued", "used"):
            return {"success": False, "error": "You have already claimed this reward."}
        # An expired claim was refunded, so the tier is claimable again.
        q("DELETE FROM loyalty_benefits WHERE id = ?", (existing["id"],))
    options = TIER_BENEFITS[tier_points].get(bucket) or TIER_BENEFITS[tier_points]["customer"]
    chosen = None
    if benefit_key:
        chosen = next((o for o in options if o["key"] == benefit_key), None)
        if not chosen:
            return {"success": False, "error": "That benefit is not available on your account."}
    elif len(options) == 1:
        chosen = options[0]
    else:
        return {"success": False, "error": "Choose which benefit you want first."}

    now = _now()
    expires = now + timedelta(days=BENEFIT_EXPIRY_DAYS)
    token = _token() if chosen["type"] in ("discount", "sponsor", "subscription", "bundle") else None
    q(
        "INSERT INTO loyalty_benefits (user_id, tier_points, benefit_key, benefit_type, role_bucket, "
        "label, percent, cap, days, weeks, months, max_items, token, status, issued_at, expires_at, meta) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued', ?, ?, ?)",
        (
            user_id, tier_points, chosen["key"], chosen["type"], bucket, chosen["label"],
            float(chosen.get("percent") or 0), float(chosen.get("cap") or 0),
            int(chosen.get("days") or 0), int(chosen.get("weeks") or 0),
            int(chosen.get("months") or 0), int(chosen.get("max_items") or 0),
            token, now.isoformat(), expires.isoformat(), json.dumps(chosen),
        ),
    )
    # Claiming spends the points, so the balance falls the moment the reward
    # is issued. The ledger row is what the member sees in their history.
    # Postgres has no scalar MAX(), so the floor is applied in Python.
    _left = max(0, balance_of(user_id) - tier_points)
    q(
        "UPDATE loyalty_accounts SET points = ?, updated_at = ? WHERE user_id = ?",
        (_left, now.isoformat(), user_id),
    )
    try:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, note, created_at) "
            "VALUES (?, NULL, ?, 'Reward claimed', ?, ?)",
            (user_id, -tier_points, chosen["label"], now.isoformat()),
        )
    except Exception:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, NULL, ?, 'Reward claimed', ?)",
            (user_id, -tier_points, now.isoformat()),
        )
    granted = []
    # Bonuses that come with the top tier are applied immediately.
    if tier_points == 3000:
        for bonus in TIER_BONUSES.get(bucket, []):
            if bonus["type"] == "badge":
                grant_badge(user_id, bonus["badge"], bonus.get("days"))
                granted.append(bonus["label"])
            elif bonus["type"] == "sponsor":
                granted.append(bonus["label"] + " — choose the products from your dashboard")
    try:
        core().create_notification(
            user_id, "announcement", "Reward unlocked 🎁",
            f"Your {tier_points}-point reward is ready: {chosen['label']}. "
            f"It stays valid until {expires.date().isoformat()}.",
            "/features#tab-loyalty", channels=("inapp", "push", "email"),
        )
    except Exception:
        core().logger.warning("Claim notification failed", exc_info=True)
    return {
        "success": True,
        "tier": tier_points,
        "benefit": chosen["label"],
        "token": token,
        "expires_at": expires.isoformat(),
        "bonuses": granted,
    }


def _refund_claim(user_id, tier, label):
    """Give the points back when a claimed reward expires without being used."""
    tier = int(tier or 0)
    if tier <= 0:
        return
    q = core().query_db
    now = _iso()
    q("UPDATE loyalty_accounts SET points = ?, updated_at = ? WHERE user_id = ?",
      (balance_of(user_id) + tier, now, user_id))
    try:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, note, created_at) "
            "VALUES (?, NULL, ?, 'Reward refunded', ?, ?)",
            (user_id, tier, f"{label or 'Reward'} expired unused", now),
        )
    except Exception:
        q(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, NULL, ?, 'Reward refunded', ?)",
            (user_id, tier, now),
        )


def expire_stale_benefits(user_id=None):
    """Flip anything past its expiry date so the UI never shows a dead reward."""
    ensure_schema()
    now = _iso()
    try:
        _sql = ("SELECT id, user_id, tier_points, label FROM loyalty_benefits "
                "WHERE status = 'issued' AND expires_at IS NOT NULL AND expires_at < ?")
        _args = [now]
        if user_id:
            _sql += " AND user_id = ?"
            _args.append(user_id)
        for _row in core().query_db(_sql, tuple(_args)) or []:
            _refund_claim(_row["user_id"], _row["tier_points"], _row["label"])
    except Exception:
        core().logger.warning("Benefit refund sweep failed", exc_info=True)
    sql = ("UPDATE loyalty_benefits SET status = 'expired' "
           "WHERE status = 'issued' AND expires_at IS NOT NULL AND expires_at < ?")
    args = [now]
    if user_id:
        sql += " AND user_id = ?"
        args.append(user_id)
    try:
        core().query_db(sql, tuple(args))
    except Exception:
        core().logger.warning("Benefit expiry sweep failed", exc_info=True)


def benefits_of(user_id):
    expire_stale_benefits(user_id)
    rows = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE user_id = ? ORDER BY id DESC", (user_id,)
    ) or []
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Redemption at checkout
# ---------------------------------------------------------------------------
def active_token(user_id):
    """The benefit the member chose to spend at checkout, if it is still good."""
    token = (session.get("loyalty_token") or "").strip()
    if not token:
        return None
    ensure_schema()
    row = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE token = ? AND user_id = ?",
        (token, user_id), one=True,
    )
    if not row or row.get("status") != "issued":
        session.pop("loyalty_token", None)
        return None
    expires = row.get("expires_at")
    if expires:
        try:
            if datetime.fromisoformat(str(expires).replace("Z", "+00:00")) < _now():
                session.pop("loyalty_token", None)
                return None
        except Exception:
            pass
    return dict(row)


def active_window(user_id):
    """A 3-day all-items discount window that is running right now."""
    ensure_schema()
    row = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE user_id = ? AND benefit_type = 'window' "
        "AND status = 'issued' ORDER BY id DESC",
        (user_id,), one=True,
    )
    if not row:
        return None
    started = row.get("used_at") or row.get("issued_at")
    days = int(row.get("days") or 0)
    if not started or days <= 0:
        return None
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
    except Exception:
        return None
    end = start + timedelta(days=days)
    if _now() > end:
        return None
    return {"benefit": dict(row), "ends_at": end.isoformat()}


def pick_discount_target(cart_items):
    """The single most valuable line in the basket — the one a reward applies to."""
    best = None
    for item in cart_items or []:
        try:
            value = float(item.get("discounted_line_total") or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            continue
        if best is None or value > best[1]:
            best = (item, value)
    return best


def preview_cart_discount(user_id, cart_items):
    """What the member would save right now, for the cart page."""
    if not user_id or not cart_items:
        return None
    target = pick_discount_target(cart_items)
    if not target:
        return None
    item, value = target
    token = active_token(user_id)
    if token and token["benefit_type"] == "discount":
        amount = min(value * float(token.get("percent") or 0) / 100.0,
                     float(token.get("cap") or 0) or value)
        return {
            "kind": "token",
            "label": token["label"],
            "percent": float(token.get("percent") or 0),
            "amount": round(amount, 2),
            "item_id": item.get("id"),
            "item_title": item.get("title"),
            "token": token["token"],
        }
    window = active_window(user_id)
    if window:
        benefit = window["benefit"]
        amount = min(value * float(benefit.get("percent") or 0) / 100.0,
                     float(benefit.get("cap") or 0) or value)
        return {
            "kind": "window",
            "label": benefit["label"],
            "percent": float(benefit.get("percent") or 0),
            "amount": round(amount, 2),
            "item_id": item.get("id"),
            "item_title": item.get("title"),
            "ends_at": window["ends_at"],
        }
    return None


def redeem_on_order(user_id, order_id, amount, token=None):
    """Mark a benefit spent against an order. Called inside the checkout."""
    ensure_schema()
    q = core().query_db
    now = _iso()
    if token:
        q("UPDATE loyalty_benefits SET status = 'used', used_at = ?, order_id = ? "
          "WHERE token = ? AND user_id = ? AND status = 'issued'",
          (now, order_id, token, user_id))
        session.pop("loyalty_token", None)
        return True
    window = active_window(user_id)
    if window:
        benefit = window["benefit"]
        q("UPDATE loyalty_benefits SET used_at = COALESCE(used_at, ?), order_id = ? WHERE id = ?",
          (now, order_id, benefit["id"]))
        return True
    return False


def release_order_benefit(order_id):
    """Give a benefit back when its order is cancelled or refunded."""
    ensure_schema()
    q = core().query_db
    row = q("SELECT * FROM loyalty_benefits WHERE order_id = ? AND status = 'used'",
            (order_id,), one=True)
    if not row:
        return False
    if row.get("benefit_type") == "window":
        q("UPDATE loyalty_benefits SET order_id = NULL WHERE id = ?", (row["id"],))
    else:
        q("UPDATE loyalty_benefits SET status = 'issued', used_at = NULL, order_id = NULL "
          "WHERE id = ?", (row["id"],))
    return True


# ---------------------------------------------------------------------------
# Purchase streak
# ---------------------------------------------------------------------------
def _paid_days(username, lookback_days=120):
    """Every day this member paid for something, with the orders behind it."""
    since = (_now() - timedelta(days=lookback_days)).date().isoformat()
    rows = core().query_db(
        "SELECT id, total, COALESCE(paystack_paid_at, created_at) AS paid_at "
        "FROM orders WHERE customer_username = ? AND payment_status = 'Paid' "
        "AND COALESCE(paystack_paid_at, created_at) >= ? ORDER BY id DESC",
        (username, since),
    ) or []
    days = {}
    for row in rows:
        day = _parse_day(row.get("paid_at"))
        if day:
            days.setdefault(day, []).append(dict(row))
    return days


def _current_run(days):
    """The consecutive run that is still alive (it may end today or yesterday)."""
    today = _now().date()
    start = None
    if today in days:
        start = today
    elif (today - timedelta(days=1)) in days:
        start = today - timedelta(days=1)
    if not start:
        return []
    run = []
    cursor = start
    while cursor in days:
        run.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(run))


def streak_summary(user_id):
    member = _member(user_id) or {}
    days = _paid_days(member.get("username") or "")
    run = _current_run(days)
    quarter = _quarter_of(_now().date())
    awarded = core().query_db(
        "SELECT id FROM loyalty_streaks WHERE user_id = ? AND quarter = ?",
        (user_id, quarter), one=True,
    )
    return {
        "days": len(run),
        "target": EARN_STREAK_DAYS,
        "points": EARN_STREAK_POINTS,
        "awarded_this_quarter": bool(awarded),
        "last_day": run[-1].isoformat() if run else None,
    }


def _streak_items(days, run):
    """Titles bought on each day of the run, for the admin record."""
    detail = []
    for day in run:
        orders = days.get(day) or []
        ids = [int(o["id"]) for o in orders]
        titles = []
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = core().query_db(
                f"SELECT title, quantity FROM order_items WHERE order_id IN ({placeholders})",
                tuple(ids),
            ) or []
            titles = [f"{r['title']} ×{r['quantity']}" for r in rows]
        detail.append({"date": day.isoformat(), "orders": ids, "items": titles})
    return detail


def refresh_streak(user_id, notify=True):
    """Recompute one member's streak, record milestones and pay the 7-day award.

    Safe to call on every page load: every write is guarded by a UNIQUE key, so
    a member can never be paid twice for the same run or the same quarter.
    """
    ensure_schema()
    q = core().query_db
    member = _member(user_id)
    if not member:
        return {"days": 0}
    username = member.get("username") or ""
    days = _paid_days(username)
    run = _current_run(days)
    if not run:
        return {"days": 0, "target": EARN_STREAK_DAYS}
    run_start = run[0].isoformat()
    count = len(run)
    now = _iso()

    # Milestone popups for days 2..6 — the "you're two days locked in" nudge.
    if 2 <= count < EARN_STREAK_DAYS:
        q(
            "INSERT OR IGNORE INTO loyalty_streak_events "
            "(user_id, run_start, day_count, kind, message, seen, created_at) "
            "VALUES (?, ?, ?, 'milestone', ?, 0, ?)",
            (user_id, run_start, count,
             f"You're {count} days locked in the {EARN_STREAK_DAYS}-day shopping streak, keep on!",
             now),
        )

    if count < EARN_STREAK_DAYS:
        return {"days": count, "target": EARN_STREAK_DAYS, "run_start": run_start}

    quarter = _quarter_of(run[-1])
    already = q("SELECT id FROM loyalty_streaks WHERE user_id = ? AND quarter = ?",
                (user_id, quarter), one=True)
    if already:
        return {"days": count, "target": EARN_STREAK_DAYS, "awarded": False}

    detail = _streak_items(days, run)
    order_ids = [oid for entry in detail for oid in entry["orders"]]
    q(
        "INSERT OR IGNORE INTO loyalty_streaks (user_id, username, start_date, end_date, days, "
        "order_ids, items, points_awarded, quarter, awarded_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, username, run_start, run[-1].isoformat(), count,
         json.dumps(order_ids), json.dumps(detail), EARN_STREAK_POINTS, quarter, now, now),
    )
    awarded = award_points(
        user_id, EARN_STREAK_POINTS, "Shopping streak", order_id=-abs(hash(quarter)) % 10**9,
        notify={
            "title": "300 points for your 7-day streak 🎉",
            "message": (f"You shopped on BizHub {EARN_STREAK_DAYS} days in a row and "
                        f"{EARN_STREAK_POINTS} loyalty points have been credited. "
                        "Keep going to earn even more."),
            "link": "/features#tab-loyalty",
            "channels": ("inapp", "push", "email", "sms"),
        },
    )
    if notify:
        _broadcast_streak_winner(member, count)
    return {"days": count, "target": EARN_STREAK_DAYS, "awarded": bool(awarded),
            "points": EARN_STREAK_POINTS}


def _broadcast_streak_winner(member, count):
    """Tell everyone a member won — in-app and push only, to keep SMS costs sane."""
    q = core().query_db
    try:
        recipients = q(
            "SELECT id FROM users WHERE id != ? AND COALESCE(role, '') != 'Admin' LIMIT 500",
            (member["id"],),
        ) or []
    except Exception:
        return
    title = "Someone just won 300 loyalty points 🏆"
    message = (f"@{member.get('username')} won {EARN_STREAK_POINTS} points for going on a "
               f"{count}-day shopping streak. Shop every day for {EARN_STREAK_DAYS} days and "
               "you can win too.")
    for row in recipients:
        try:
            core().create_notification(
                row["id"], "announcement", title, message,
                "/features#tab-loyalty", channels=("inapp", "push"),
            )
        except Exception:
            continue


def pending_streak_events(user_id):
    ensure_schema()
    rows = core().query_db(
        "SELECT id, day_count, message, created_at FROM loyalty_streak_events "
        "WHERE user_id = ? AND seen = 0 ORDER BY id ASC LIMIT 3",
        (user_id,),
    ) or []
    return [dict(row) for row in rows]


def mark_streak_seen(user_id, event_id=None):
    ensure_schema()
    if event_id:
        core().query_db(
            "UPDATE loyalty_streak_events SET seen = 1 WHERE id = ? AND user_id = ?",
            (event_id, user_id),
        )
    else:
        core().query_db(
            "UPDATE loyalty_streak_events SET seen = 1 WHERE user_id = ?", (user_id,)
        )
    return True


# ---------------------------------------------------------------------------
# Activity points
# ---------------------------------------------------------------------------
def record_activity(user_id, kind="wishlist"):
    """A small daily reward for showing up and saving something."""
    ensure_schema()
    q = core().query_db
    today = _now().date().isoformat()
    month_prefix = today[:7]
    used = q(
        "SELECT COALESCE(SUM(points), 0) AS total FROM loyalty_activity "
        "WHERE user_id = ? AND activity_date LIKE ?",
        (user_id, month_prefix + "%"), one=True,
    )
    if int((used or {}).get("total") or 0) >= EARN_ACTIVITY_MONTHLY_CAP:
        return 0
    existing = q(
        "SELECT id FROM loyalty_activity WHERE user_id = ? AND activity_date = ? AND kind = ?",
        (user_id, today, kind), one=True,
    )
    if existing:
        return 0
    q("INSERT INTO loyalty_activity (user_id, activity_date, kind, points, created_at) "
      "VALUES (?, ?, ?, ?, ?)",
      (user_id, today, kind, EARN_ACTIVITY_DAILY, _iso()))
    return award_points(user_id, EARN_ACTIVITY_DAILY, "App activity",
                        order_id=-abs(hash(today + kind)) % 10**9)


# ---------------------------------------------------------------------------
# Rating points
# ---------------------------------------------------------------------------
def record_rating_points(user_id, source, ref_id, stars):
    """Weighted points for a rating received. Verified purchases only."""
    ensure_schema()
    q = core().query_db
    stars = int(stars or 0)
    points = EARN_RATING_POINTS.get(stars, 0)
    if points <= 0:
        return 0
    month_prefix = _now().date().isoformat()[:7]
    used = q(
        "SELECT COALESCE(SUM(points), 0) AS total FROM loyalty_rating_points "
        "WHERE user_id = ? AND created_at LIKE ?",
        (user_id, month_prefix + "%"), one=True,
    )
    if int((used or {}).get("total") or 0) >= EARN_RATING_MONTHLY_CAP:
        return 0
    existing = q("SELECT id FROM loyalty_rating_points WHERE source = ? AND ref_id = ?",
                 (source, ref_id), one=True)
    if existing:
        return 0
    q("INSERT INTO loyalty_rating_points (user_id, source, ref_id, stars, points, created_at) "
      "VALUES (?, ?, ?, ?, ?, ?)", (user_id, source, ref_id, stars, points, _iso()))
    return award_points(user_id, points, "Rating received",
                        order_id=-abs(hash(f"{source}:{ref_id}")) % 10**9)


# ---------------------------------------------------------------------------
# Referral milestones
# ---------------------------------------------------------------------------
def referral_bonus(user_id):
    """Pay the next referral milestone the member has just reached."""
    ensure_schema()
    q = core().query_db
    member = _member(user_id)
    if not member:
        return 0
    count = q(
        "SELECT COUNT(*) AS total FROM referral_sources "
        "WHERE lower(referrer) = lower(?) AND COALESCE(rewarded, 0) = 1",
        (member.get("username") or "",), one=True,
    )
    total = int((count or {}).get("total") or 0)
    for threshold, bonus in REFERRAL_MILESTONES:
        if total < threshold:
            continue
        reference = -abs(hash(f"referral:{threshold}")) % 10**9
        existing = q(
            "SELECT id FROM loyalty_transactions WHERE user_id = ? AND order_id = ? "
            "AND transaction_type = 'Referral milestone'",
            (user_id, reference), one=True,
        )
        if existing:
            continue
        return award_points(
            user_id, bonus, "Referral milestone", order_id=reference,
            notify={
                "title": f"{bonus} points for {threshold} referrals 💜",
                "message": (f"You have brought {total} people to BizHub. "
                            f"{bonus} loyalty points have been added — keep sharing to earn more."),
                "link": "/features#tab-loyalty",
                "channels": ("inapp", "push", "email"),
            },
        )
    return 0


# ---------------------------------------------------------------------------
# Leaderboards
# ---------------------------------------------------------------------------
def vendor_ratings_leaderboard(limit=20):
    try:
        return core().query_db(
            "SELECT u.id, u.username, COALESCE(u.company_name, u.username) AS store, "
            "COUNT(r.id) AS ratings, COALESCE(SUM(r.rating), 0) AS stars, "
            "ROUND(COALESCE(AVG(r.rating), 0), 2) AS average "
            "FROM users u JOIN reviews r ON r.vendor_id = u.id "
            "GROUP BY u.id ORDER BY stars DESC, ratings DESC LIMIT ?",
            (limit,),
        ) or []
    except Exception:
        core().logger.warning("Vendor ratings leaderboard failed", exc_info=True)
        return []


def delivery_ratings_leaderboard(limit=20):
    try:
        return core().query_db(
            "SELECT u.id, u.username, COALESCE(u.company_name, u.username) AS store, "
            "COUNT(dr.id) AS ratings, COALESCE(SUM(dr.rating), 0) AS stars, "
            "ROUND(COALESCE(AVG(dr.rating), 0), 2) AS average "
            "FROM delivery_ratings dr "
            "JOIN delivery_services ds ON ds.id = dr.service_id "
            "JOIN users u ON u.id = ds.user_id "
            "GROUP BY u.id ORDER BY stars DESC, ratings DESC LIMIT ?",
            (limit,),
        ) or []
    except Exception:
        core().logger.warning("Delivery ratings leaderboard failed", exc_info=True)
        return []


def quarterly_standings(quarter=None, limit=20):
    quarter = quarter or _quarter_of(_now().date())
    year, qn = quarter.split("-Q")
    start_month = (int(qn) - 1) * 3 + 1
    start = date(int(year), start_month, 1)
    end = date(int(year) + (1 if start_month == 10 else 0),
               1 if start_month == 10 else start_month + 3, 1)
    try:
        rows = core().query_db(
            "SELECT oi.seller AS username, COALESCE(u.company_name, oi.seller) AS store, "
            "SUM(oi.price * oi.quantity) AS sales, COUNT(DISTINCT oi.order_id) AS orders "
            "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
            "LEFT JOIN users u ON lower(u.username) = lower(oi.seller) "
            "WHERE o.payment_status = 'Paid' AND o.created_at >= ? AND o.created_at < ? "
            "GROUP BY oi.seller, u.company_name ORDER BY sales DESC LIMIT ?",
            (start.isoformat(), end.isoformat(), limit),
        ) or []
    except Exception:
        core().logger.warning("Quarterly standings failed", exc_info=True)
        return []
    return [dict(row) for row in rows]


def close_quarter(quarter=None):
    """Freeze a quarter's top three and pay their points."""
    ensure_schema()
    quarter = quarter or _quarter_of(_now().date())
    standings = quarterly_standings(quarter)
    awarded = []
    for index, row in enumerate(standings[:3], start=1):
        points = QUARTERLY_AWARDS.get(index, 0)
        if not points:
            continue
        member = core().query_db(
            "SELECT id FROM users WHERE lower(username) = lower(?)",
            (row["username"],), one=True,
        )
        if not member:
            continue
        existing = core().query_db(
            "SELECT id FROM loyalty_quarterly WHERE quarter = ? AND user_id = ?",
            (quarter, member["id"]), one=True,
        )
        if existing:
            continue
        core().query_db(
            "INSERT INTO loyalty_quarterly (quarter, rank, user_id, username, sales, "
            "points_awarded, awarded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (quarter, index, member["id"], row["username"], float(row["sales"] or 0),
             points, _iso()),
        )
        award_points(
            member["id"], points, "Quarterly leaderboard",
            order_id=-abs(hash(f"{quarter}:{index}")) % 10**9,
            notify={
                "title": f"You finished #{index} this quarter 🏆",
                "message": (f"You placed #{index} on the BizHub vendor leaderboard for {quarter} "
                            f"and earned {points} loyalty points."),
                "link": "/features#tab-loyalty",
                "channels": ("inapp", "push", "email"),
            },
        )
        awarded.append({"rank": index, "username": row["username"], "points": points})
    return awarded


# ---------------------------------------------------------------------------
# Earning methods shown to the member
# ---------------------------------------------------------------------------
def earning_methods(bucket):
    methods = [
        {
            "key": "referrals",
            "icon": "💜",
            "title": "By referrals",
            "body": (f"Invite people to BizHub and earn points for every person who joins "
                     f"through you — up to {EARN_REFERRAL_CAP} points depending on how many "
                     "people you refer."),
        },
        {
            "key": "streak",
            "icon": "🔥",
            "title": "By purchase streak",
            "body": (f"Buy anything from any vendor on BizHub every day for {EARN_STREAK_DAYS} "
                     f"days in a row and you earn {EARN_STREAK_POINTS} points. The streak pays "
                     "once per quarter."),
        },
        {
            "key": "activity",
            "icon": "✨",
            "title": "By being active",
            "body": (f"Add items to your wishlist and stay present on the app day in, day out. "
                     f"You earn {EARN_ACTIVITY_DAILY} points a day for saving something, up to "
                     f"{EARN_ACTIVITY_MONTHLY_CAP} points a month."),
        },
    ]
    if bucket in ("vendor", "delivery"):
        methods.append({
            "key": "ratings",
            "icon": "⭐",
            "title": "By ratings",
            "body": ("The more customers rate you, the more points you earn. "
                     "5 stars earns 5 points, 4 stars earns 3 and 3 stars earns 1, "
                     f"up to {EARN_RATING_MONTHLY_CAP} points a month."
                     if bucket == "vendor" else
                     "The more vendors rate your delivery service, the more points you earn. "
                     "5 stars earns 5 points, 4 stars earns 3 and 3 stars earns 1, "
                     f"up to {EARN_RATING_MONTHLY_CAP} points a month."),
        })
    if bucket == "vendor":
        methods.append({
            "key": "quarterly",
            "icon": "🏆",
            "title": "By quarterly leaderboard",
            "body": ("Finish in the top three of the top 20 vendors in any quarter and you earn "
                     "points: 300 for first, 200 for second and 100 for third."),
        })
    return methods


# ---------------------------------------------------------------------------
# Routes — member
# ---------------------------------------------------------------------------
def _current_user():
    username = session.get("username")
    if not username:
        return None
    return core().query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)


@loyalty_bp.route("/loyalty/overview")
def loyalty_overview():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in first."}), 401
    refresh_streak(user["id"], notify=False)
    _reconcile_claims(user["id"])
    state = tier_state(user["id"], user.get("role"))
    state["success"] = True
    state["methods"] = earning_methods(state["role"])
    state["benefits"] = benefits_of(user["id"])
    state["window"] = active_window(user["id"])
    return jsonify(state)


@loyalty_bp.route("/loyalty/claim", methods=["POST"])
def loyalty_claim():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in first."}), 401
    payload = request.get_json(silent=True) or request.form
    try:
        tier = int(payload.get("tier") or 0)
    except (TypeError, ValueError):
        tier = 0
    result = claim_tier(user["id"], tier, (payload.get("benefit") or "").strip() or None)
    return jsonify(result), (200 if result.get("success") else 400)


@loyalty_bp.route("/loyalty/use", methods=["POST"])
def loyalty_use():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in first."}), 401
    payload = request.get_json(silent=True) or request.form
    token = (payload.get("token") or "").strip()
    row = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE token = ? AND user_id = ?",
        (token, user["id"]), one=True,
    )
    if not row or row.get("status") != "issued":
        return jsonify({"success": False, "error": "That reward is no longer available."}), 400
    session["loyalty_token"] = token
    return jsonify({"success": True, "label": row["label"]})


@loyalty_bp.route("/loyalty/clear", methods=["POST"])
def loyalty_clear():
    session.pop("loyalty_token", None)
    return jsonify({"success": True})


@loyalty_bp.route("/loyalty/streak/pending")
def loyalty_streak_pending():
    user = _current_user()
    if not user:
        return jsonify({"success": False, "events": []}), 401
    refresh_streak(user["id"], notify=False)
    return jsonify({"success": True, "events": pending_streak_events(user["id"])})


@loyalty_bp.route("/loyalty/streak/seen", methods=["POST"])
def loyalty_streak_seen():
    user = _current_user()
    if not user:
        return jsonify({"success": False}), 401
    payload = request.get_json(silent=True) or request.form
    mark_streak_seen(user["id"], payload.get("id"))
    return jsonify({"success": True})


@loyalty_bp.route("/loyalty/activity", methods=["POST"])
def loyalty_activity():
    user = _current_user()
    if not user:
        return jsonify({"success": False}), 401
    payload = request.get_json(silent=True) or request.form
    points = record_activity(user["id"], (payload.get("kind") or "wishlist").strip())
    return jsonify({"success": True, "points": points})


# ---------------------------------------------------------------------------
# Routes — admin
# ---------------------------------------------------------------------------
def _is_admin():
    return session.get("role") == "Admin" or session.get("is_admin") is True


@loyalty_bp.route("/loyalty/admin/overview")
def loyalty_admin_overview():
    if not _is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    ensure_schema()
    q = core().query_db
    claims = q(
        "SELECT b.*, u.username, COALESCE(u.company_name, u.username) AS store, u.role "
        "FROM loyalty_benefits b JOIN users u ON u.id = b.user_id "
        "ORDER BY b.id DESC LIMIT 80",
    ) or []
    streaks = q(
        "SELECT s.*, COALESCE(u.company_name, u.username) AS store "
        "FROM loyalty_streaks s LEFT JOIN users u ON u.id = s.user_id "
        "ORDER BY s.id DESC LIMIT 40",
    ) or []
    live = []
    try:
        live = q(
            "SELECT u.id, u.username, COALESCE(u.company_name, u.username) AS store "
            "FROM users u WHERE COALESCE(u.role, '') != 'Admin' LIMIT 400",
        ) or []
    except Exception:
        live = []
    streak_rows = []
    for row in streaks:
        item = dict(row)
        try:
            item["items"] = json.loads(item.get("items") or "[]")
        except Exception:
            item["items"] = []
        streak_rows.append(item)
    return jsonify({
        "success": True,
        "claims": [dict(row) for row in claims],
        "streaks": streak_rows,
        "vendors": [dict(row) for row in vendor_ratings_leaderboard()],
        "delivery": [dict(row) for row in delivery_ratings_leaderboard()],
        "quarterly": quarterly_standings(),
        "quarter": _quarter_of(_now().date()),
        "members": len(live),
    })


@loyalty_bp.route("/loyalty/admin/quarterly/close", methods=["POST"])
def loyalty_admin_close_quarter():
    if not _is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    payload = request.get_json(silent=True) or request.form
    awarded = close_quarter((payload.get("quarter") or "").strip() or None)
    return jsonify({"success": True, "awarded": awarded})


@loyalty_bp.route("/loyalty/admin/streak/sweep", methods=["POST"])
def loyalty_admin_streak_sweep():
    """Re-check every member so a streak is paid even if nobody opened the app."""
    if not _is_admin():
        return jsonify({"success": False, "error": "Admin only"}), 403
    ensure_schema()
    rows = core().query_db(
        "SELECT id FROM users WHERE COALESCE(role, '') != 'Admin' LIMIT 500"
    ) or []
    paid = 0
    for row in rows:
        try:
            result = refresh_streak(row["id"], notify=True)
            if result.get("awarded"):
                paid += 1
        except Exception:
            core().logger.warning("Streak sweep failed for user %s", row["id"], exc_info=True)
    return jsonify({"success": True, "checked": len(rows), "awarded": paid})


# ---------------------------------------------------------------------------
# Badge rendering helper used by templates
# ---------------------------------------------------------------------------
BADGE_LABELS = {
    "ultra_verified": "Ultra verified",
    "recommended": "Recommended",
}


def badge_for(username):
    """The badge a username should carry, or None. Cheap enough for a template."""
    if not username:
        return None
    try:
        ensure_schema()
        row = core().query_db(
            "SELECT b.badge, b.expires_at FROM loyalty_badges b "
            "JOIN users u ON u.id = b.user_id WHERE lower(u.username) = lower(?) "
            "ORDER BY b.id DESC LIMIT 1",
            (username,), one=True,
        )
    except Exception:
        return None
    if not row:
        return None
    expires = row.get("expires_at")
    if expires:
        try:
            if datetime.fromisoformat(str(expires).replace("Z", "+00:00")) < _now():
                return None
        except Exception:
            pass
    return {"badge": row["badge"], "label": BADGE_LABELS.get(row["badge"], row["badge"])}


# ---------------------------------------------------------------------------
# Spending a sponsorship or a free subscription
# ---------------------------------------------------------------------------
@loyalty_bp.route("/loyalty/sponsor", methods=["POST"])
def loyalty_sponsor():
    """Turn a claimed sponsorship into a real one-week featured listing."""
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in first."}), 401
    payload = request.get_json(silent=True) or request.form
    token = (payload.get("token") or "").strip()
    try:
        product_id = int(payload.get("product_id") or 0)
    except (TypeError, ValueError):
        product_id = 0
    row = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE token = ? AND user_id = ?",
        (token, user["id"]), one=True,
    )
    if not row or row.get("status") != "issued":
        return jsonify({"success": False, "error": "That reward is no longer available."}), 400
    if row.get("benefit_type") not in ("sponsor", "bundle"):
        return jsonify({"success": False, "error": "That reward is not a sponsorship."}), 400
    product = core().query_db(
        "SELECT id, title FROM products WHERE id = ? AND seller = ?",
        (product_id, user.get("username")), one=True,
    )
    if not product:
        return jsonify({"success": False, "error": "Choose one of your own products."}), 400
    now = _now()
    weeks = int(row.get("weeks") or 1)
    ends = now + timedelta(weeks=weeks)
    core().query_db(
        "INSERT INTO sponsored_listings (vendor_id, product_id, amount, reference, status, "
        "starts_at, ends_at, created_at, paid_at) VALUES (?, ?, 0, ?, 'active', ?, ?, ?, ?)",
        (user["id"], product_id, "LOYALTY-" + token, now.isoformat(), ends.isoformat(),
         now.isoformat(), now.isoformat()),
    )
    core().query_db(
        "UPDATE loyalty_benefits SET status = 'used', used_at = ?, meta = ? WHERE id = ?",
        (now.isoformat(), json.dumps({"product_id": product_id, "ends_at": ends.isoformat()}),
         row["id"]),
    )
    return jsonify({
        "success": True,
        "product": product["title"],
        "ends_at": ends.isoformat(),
        "message": f"{product['title']} is featured for {weeks} week(s).",
    })


@loyalty_bp.route("/loyalty/subscription", methods=["POST"])
def loyalty_subscription():
    """Record a free subscription extension so the admin can apply it."""
    user = _current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in first."}), 401
    payload = request.get_json(silent=True) or request.form
    token = (payload.get("token") or "").strip()
    row = core().query_db(
        "SELECT * FROM loyalty_benefits WHERE token = ? AND user_id = ?",
        (token, user["id"]), one=True,
    )
    if not row or row.get("status") != "issued":
        return jsonify({"success": False, "error": "That reward is no longer available."}), 400
    if row.get("benefit_type") != "subscription":
        return jsonify({"success": False, "error": "That reward is not a subscription."}), 400
    months = int(row.get("months") or 1)
    now = _now()
    core().query_db(
        "INSERT INTO loyalty_subscription_grants (user_id, benefit_id, months, status, "
        "created_at) VALUES (?, ?, ?, 'pending', ?)",
        (user["id"], row["id"], months, now.isoformat()),
    )
    core().query_db(
        "UPDATE loyalty_benefits SET status = 'used', used_at = ? WHERE id = ?",
        (now.isoformat(), row["id"]),
    )
    try:
        core().create_notification(
            user["id"], "subscription", "Free subscription requested",
            f"Your {months}-month free subscription is queued. BizHub will apply it to your "
            "current plan and confirm shortly.",
            "/features#tab-loyalty", channels=("inapp", "push", "email"),
        )
    except Exception:
        core().logger.warning("Subscription grant notification failed", exc_info=True)
    return jsonify({"success": True, "months": months,
                    "message": f"{months} month(s) queued for activation."})


@loyalty_bp.route("/loyalty/my-products")
def loyalty_my_products():
    """The member's own products, for the sponsorship picker."""
    user = _current_user()
    if not user:
        return jsonify({"success": False, "products": []}), 401
    try:
        rows = core().query_db(
            "SELECT id, title FROM products WHERE seller = ? ORDER BY id DESC LIMIT 60",
            (user.get("username"),),
        ) or []
    except Exception:
        rows = []
    return jsonify({"success": True, "products": [dict(r) for r in rows]})


# ---------------------------------------------------------------------------
# Tier milestone emails
# ---------------------------------------------------------------------------
_TIER_TABLE_READY = False


def _ensure_tier_announcements():
    global _TIER_TABLE_READY
    if _TIER_TABLE_READY:
        return
    try:
        core().query_db(
            "CREATE TABLE IF NOT EXISTS loyalty_tier_announcements ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
            "tier_points INTEGER NOT NULL, sent_at TEXT NOT NULL, "
            "UNIQUE(user_id, tier_points))"
        )
    except Exception:
        core().logger.warning("Tier announcement table skipped", exc_info=True)
    _TIER_TABLE_READY = True


def announce_tier_milestones(user_id):
    """Email a member the moment their balance crosses a tier.

    Each tier is announced once per member, so a member who keeps earning is
    congratulated at 500, 1000, 1500, 2500 and 3000 — never twice for the same
    one. The email rides on the existing notification fan-out, which already
    knows how to reach a member by email.
    """
    ensure_schema()
    _ensure_tier_announcements()
    q = core().query_db
    member = _member(user_id)
    if not member:
        return []
    points = balance_of(user_id)
    sent = []
    for tier in TIER_POINTS:
        if points < tier:
            continue
        if q("SELECT id FROM loyalty_tier_announcements WHERE user_id = ? AND tier_points = ?",
             (user_id, tier), one=True):
            continue
        q("INSERT INTO loyalty_tier_announcements (user_id, tier_points, sent_at) VALUES (?, ?, ?)",
          (user_id, tier, _iso()))
        try:
            core().create_notification(
                user_id, "announcement",
                f"You reached {tier} loyalty points 🎉",
                f"You have unlocked the {TIER_TITLES[tier]} reward tier. "
                "Open your loyalty page to claim it before it expires.",
                "/features#tab-loyalty",
                channels=("inapp", "push", "email"),
            )
        except Exception:
            core().logger.warning("Tier milestone email failed for user %s", user_id, exc_info=True)
        sent.append(tier)
    return sent


# ---------------------------------------------------------------------------
# Subsidy settlement — BizHub covers loyalty discounts, so every order that
# used a reward leaves a debt the admin settles by MoMo.
# ---------------------------------------------------------------------------

PLATFORM_COMMISSION_PERCENT = 3.0


def ensure_subsidy_schema():
    """Create the settlement table. Safe to call on every request."""
    c = core()
    # Older databases may predate the payout split, so make sure the columns
    # the earnings page reads actually exist.
    for _col in ("seller_payout", "platform_subsidy"):
        try:
            c.query_db(f"ALTER TABLE orders ADD COLUMN {_col} REAL NOT NULL DEFAULT 0")
        except Exception:
            pass
    try:
        c.query_db(
            "CREATE TABLE IF NOT EXISTS subsidy_settlements ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "order_id INTEGER NOT NULL UNIQUE, "
            "vendor_username TEXT, amount REAL DEFAULT 0, "
            "momo_reference TEXT, settled_by TEXT, settled_at TEXT)"
        )
    except Exception:
        pass


def _settlements():
    ensure_subsidy_schema()
    rows = core().query_db("SELECT * FROM subsidy_settlements") or []
    return {int(r["order_id"]): r for r in rows}


def subsidy_rows(vendor_username=None):
    """Every order carrying a BizHub subsidy, newest first."""
    c = core()
    ensure_subsidy_schema()
    sql = (
        "SELECT o.id, o.vendor_username, o.total, o.seller_payout, o.platform_subsidy, "
        "o.created_at, o.status, o.payment_status, u.email, u.phone "
        "FROM orders o LEFT JOIN users u ON u.username = o.vendor_username "
        "WHERE COALESCE(o.platform_subsidy, 0) > 0"
    )
    args = []
    if vendor_username:
        sql += " AND o.vendor_username = ?"
        args.append(vendor_username)
    sql += " ORDER BY o.id DESC"
    settled = _settlements()
    out = []
    for row in c.query_db(sql, args) or []:
        item = dict(row)
        paid = float(item.get("total") or 0)
        payout = float(item.get("seller_payout") or 0) or paid
        subsidy = float(item.get("platform_subsidy") or 0)
        item["buyer_paid"] = round(paid, 2)
        item["full_payout"] = round(payout, 2)
        item["subsidy"] = round(subsidy, 2)
        item["platform_fee"] = round(paid * PLATFORM_COMMISSION_PERCENT / 100.0, 2)
        item["net_to_vendor"] = round(payout - item["platform_fee"], 2)
        record = settled.get(int(item["id"]))
        item["settled"] = bool(record)
        item["momo_reference"] = (record or {}).get("momo_reference") or ""
        item["settled_at"] = (record or {}).get("settled_at") or ""
        item["settled_by"] = (record or {}).get("settled_by") or ""
        out.append(item)
    return out


@loyalty_bp.route("/vendor/earnings")
def vendor_earnings():
    username = session.get("username")
    if not username:
        return redirect("/")
    rows = subsidy_rows(username)
    totals = {
        "buyer_paid": round(sum(r["buyer_paid"] for r in rows), 2),
        "full_payout": round(sum(r["full_payout"] for r in rows), 2),
        "subsidy": round(sum(r["subsidy"] for r in rows), 2),
        "settled": round(sum(r["subsidy"] for r in rows if r["settled"]), 2),
        "pending": round(sum(r["subsidy"] for r in rows if not r["settled"]), 2),
    }
    return render_template(
        "vendor_earnings.html", rows=rows, totals=totals,
        commission=PLATFORM_COMMISSION_PERCENT,
    )


@loyalty_bp.route("/admin/subsidies")
def admin_subsidies():
    if session.get("role") != "Admin":
        return redirect(url_for("home"))
    rows = subsidy_rows()
    totals = {
        "owed": round(sum(r["subsidy"] for r in rows if not r["settled"]), 2),
        "settled": round(sum(r["subsidy"] for r in rows if r["settled"]), 2),
        "platform": round(sum(r["platform_fee"] for r in rows), 2),
    }
    return render_template(
        "admin_subsidies.html", rows=rows, totals=totals,
        commission=PLATFORM_COMMISSION_PERCENT,
    )


@loyalty_bp.route("/admin/subsidies/<int:order_id>/paid", methods=["POST"])
def admin_subsidy_paid(order_id):
    if session.get("role") != "Admin":
        return redirect(url_for("home"))
    ensure_subsidy_schema()
    reference = (request.form.get("momo_reference") or "").strip()[:80]
    if not reference:
        return redirect(url_for("loyalty.admin_subsidies") + "?error=reference")
    c = core()
    order = c.query_db(
        "SELECT id, vendor_username, platform_subsidy FROM orders WHERE id = ?",
        (order_id,), one=True,
    )
    if not order:
        return redirect(url_for("loyalty.admin_subsidies") + "?error=missing")
    now = _iso()
    c.query_db(
        "INSERT INTO subsidy_settlements (order_id, vendor_username, amount, momo_reference, settled_by, settled_at) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(order_id) DO UPDATE SET momo_reference = excluded.momo_reference, "
        "settled_by = excluded.settled_by, settled_at = excluded.settled_at",
        (order_id, order["vendor_username"], float(order["platform_subsidy"] or 0),
         reference, session.get("username"), now),
    )
    try:
        vendor = c.query_db(
            "SELECT id FROM users WHERE username = ?", (order["vendor_username"],), one=True
        )
        if vendor:
            c.create_notification(
                vendor["id"], "order",
                f"BizHub settled GH₵{float(order['platform_subsidy'] or 0):.2f} on order #{order_id}",
                f"Your subsidy has been paid by MoMo. Reference: {reference}.",
                "/vendor/earnings",
                channels=("inapp", "push", "sms"),
            )
    except Exception:
        pass
    return redirect(url_for("loyalty.admin_subsidies") + "?settled=" + str(order_id))


# ---------------------------------------------------------------------------
# Streak leaderboard and points history.
# ---------------------------------------------------------------------------


def _streak_board(limit=50):
    """Members ranked by their longest current streak."""
    c = core()
    ensure_schema()
    rows = c.query_db(
        "SELECT e.user_id, MAX(e.day_count) AS days, MAX(e.created_at) AS last_at, "
        "u.username, u.company_name, u.bio_photo, u.role "
        "FROM loyalty_streak_events e LEFT JOIN users u ON u.id = e.user_id "
        "GROUP BY e.user_id, u.username, u.company_name, u.bio_photo, u.role "
        "ORDER BY days DESC, last_at DESC LIMIT ?",
        (limit,),
    ) or []
    best = {}
    try:
        for row in c.query_db(
            "SELECT user_id, MAX(days) AS best FROM loyalty_streaks GROUP BY user_id"
        ) or []:
            best[int(row["user_id"])] = int(row["best"] or 0)
    except Exception:
        best = {}
    today = date.today()
    out = []
    for row in rows:
        item = dict(row)
        last = _parse_day(item.get("last_at"))
        item["days"] = int(item.get("days") or 0)
        item["best"] = max(best.get(int(item["user_id"]), 0), item["days"])
        item["active"] = bool(last and (today - last).days <= 1)
        item["name"] = item.get("company_name") or item.get("username") or "Member"
        photo = (item.get("bio_photo") or "").strip()
        item["photo"] = photo if photo.startswith(("http://", "https://", "/")) else ""
        item["initials"] = "".join(w[0] for w in str(item["name"]).split()[:2]).upper() or "B"
        out.append(item)
    return out


@loyalty_bp.route("/loyalty/leaderboard")
def loyalty_leaderboard():
    if not session.get("username"):
        return redirect("/")
    board = _streak_board()
    me = session.get("username")
    my_rank = next((i + 1 for i, r in enumerate(board) if r.get("username") == me), None)
    return render_template(
        "loyalty_leaderboard.html", board=board, my_rank=my_rank, target=7,
    )


@loyalty_bp.route("/loyalty/history")
def loyalty_history():
    username = session.get("username")
    if not username:
        return redirect("/")
    c = core()
    ensure_schema()
    member = c.query_db("SELECT id, username FROM users WHERE username = ?", (username,), one=True)
    if not member:
        return redirect("/")
    _ensure_note_column()
    _reconcile_claims(member["id"])
    try:
        rows = c.query_db(
            "SELECT points, transaction_type, order_id, created_at, note FROM loyalty_transactions "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 300",
            (member["id"],),
        ) or []
    except Exception:
        rows = c.query_db(
            "SELECT points, transaction_type, order_id, created_at FROM loyalty_transactions "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 300",
            (member["id"],),
        ) or []
    balance = balance_of(member["id"])
    entries = []
    running = balance
    for row in rows:
        item = dict(row)
        item["points"] = int(item.get("points") or 0)
        item["balance_after"] = running
        running -= item["points"]
        entries.append(item)
    earned = sum(e["points"] for e in entries if e["points"] > 0)
    spent = sum(-e["points"] for e in entries if e["points"] < 0)
    return render_template(
        "loyalty_history.html", entries=entries, balance=balance,
        earned=earned, spent=spent,
    )


@loyalty_bp.route("/admin/member-points")
def admin_member_points():
    """Every member's balance, what earned it, and their live streak."""
    if session.get("role") != "Admin":
        return redirect("/")
    c = core()
    ensure_schema()
    members = c.query_db(
        "SELECT u.id, u.username, u.company_name, u.role, COALESCE(la.points, 0) AS points "
        "FROM users u LEFT JOIN loyalty_accounts la ON la.user_id = u.id "
        "WHERE COALESCE(u.role, '') != 'Admin' ORDER BY points DESC, u.username LIMIT 400"
    ) or []
    breakdown = {}
    try:
        for row in c.query_db(
            "SELECT user_id, transaction_type, SUM(points) AS total, COUNT(*) AS n "
            "FROM loyalty_transactions GROUP BY user_id, transaction_type"
        ) or []:
            breakdown.setdefault(int(row["user_id"]), []).append({
                "type": row["transaction_type"] or "Points",
                "total": int(row["total"] or 0),
                "count": int(row["n"] or 0),
            })
    except Exception:
        breakdown = {}
    streaks = {}
    try:
        for row in c.query_db(
            "SELECT user_id, MAX(day_count) AS days, MAX(created_at) AS last_at "
            "FROM loyalty_streak_events GROUP BY user_id"
        ) or []:
            streaks[int(row["user_id"])] = {
                "days": int(row["days"] or 0), "last_at": row["last_at"] or "",
            }
    except Exception:
        streaks = {}
    today = date.today()
    rows = []
    for m in members:
        item = dict(m)
        item["points"] = int(item.get("points") or 0)
        item["name"] = item.get("company_name") or item.get("username") or "Member"
        parts = sorted(breakdown.get(int(item["id"]), []), key=lambda x: -x["total"])
        item["breakdown"] = [p for p in parts if p["total"]]
        st = streaks.get(int(item["id"]))
        if st:
            last = _parse_day(st["last_at"])
            item["streak_days"] = min(7, st["days"])
            item["streak_active"] = bool(last and (today - last).days <= 1)
        else:
            item["streak_days"] = 0
            item["streak_active"] = False
        rows.append(item)
    totals = {
        "members": len(rows),
        "points": sum(r["points"] for r in rows),
        "streaking": sum(1 for r in rows if r["streak_active"]),
    }
    return render_template(
        "admin_member_points.html", rows=rows, totals=totals, target=7,
    )


@loyalty_bp.route("/admin/member-points/<int:user_id>/adjust", methods=["POST"])
def admin_member_adjust(user_id):
    """Grant or deduct points with a reason, recorded in the member's history."""
    if session.get("role") != "Admin":
        return redirect("/")
    c = core()
    ensure_schema()
    try:
        amount = abs(int(float(request.form.get("points") or 0)))
    except (TypeError, ValueError):
        amount = 0
    if request.form.get("action") == "deduct":
        amount = -amount
    reason = (request.form.get("reason") or "").strip()[:200]
    if not amount:
        return redirect(url_for("loyalty.admin_member_points") + "?error=amount")
    member = c.query_db("SELECT id, username FROM users WHERE id = ?", (user_id,), one=True)
    if not member:
        return redirect(url_for("loyalty.admin_member_points") + "?error=missing")
    now = _iso()
    try:
        c.query_db("ALTER TABLE loyalty_transactions ADD COLUMN note TEXT")
    except Exception:
        pass
    c.query_db(
        "INSERT OR IGNORE INTO loyalty_accounts (user_id, points, updated_at) VALUES (?, 0, ?)",
        (user_id, now),
    )
    _cur = c.query_db(
        "SELECT COALESCE(points, 0) AS p FROM loyalty_accounts WHERE user_id = ?",
        (user_id,), one=True,
    ) or {}
    _new = max(0, int(_cur.get("p") or 0) + amount)
    c.query_db(
        "UPDATE loyalty_accounts SET points = ?, updated_at = ? WHERE user_id = ?",
        (_new, now, user_id),
    )
    label = "Admin grant" if amount > 0 else "Admin deduction"
    try:
        c.query_db(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, note, created_at) "
            "VALUES (?, NULL, ?, ?, ?, ?)",
            (user_id, amount, label, reason, now),
        )
    except Exception:
        c.query_db(
            "INSERT INTO loyalty_transactions (user_id, order_id, points, transaction_type, created_at) "
            "VALUES (?, NULL, ?, ?, ?)",
            (user_id, amount, label, now),
        )
    try:
        c.create_notification(
            user_id, "announcement",
            f"{'You earned' if amount > 0 else 'Points deducted:'} {abs(amount)} loyalty points",
            (reason or "Adjusted by BizHub support.") + f" Your balance is now updated.",
            "/loyalty/history",
            channels=("inapp", "push"),
        )
    except Exception:
        pass
    return redirect(url_for("loyalty.admin_member_points") + "?ok=" + str(user_id))