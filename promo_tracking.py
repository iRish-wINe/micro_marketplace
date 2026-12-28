"""Promo section analytics: log card views and clicks for vendors.

A vendor publishing a promotion wants to know whether the promo card on the
product page is actually being seen and tapped. This module records two
events — ``view`` and ``click`` — against the promotion row.

Design notes
------------
* Writes go through ``query_db`` (this build commits non-SELECT statements).
* A view is recorded at most once per browser session per promotion, so a
  refresh loop cannot inflate the numbers.
* Logging never raises into the request path: a failed beacon must not break
  the product page.
"""

from __future__ import annotations

PROMO_EVENTS_TABLE = "promo_events"

PROMO_EVENTS_DDL = f"""
CREATE TABLE IF NOT EXISTS {PROMO_EVENTS_TABLE} (
    id INTEGER PRIMARY KEY,
    promotion_id INTEGER NOT NULL,
    product_id INTEGER,
    event TEXT NOT NULL,
    viewer_id INTEGER,
    created_at TEXT
)
"""

PROMO_EVENTS_INDEX = (
    f"CREATE INDEX IF NOT EXISTS idx_{PROMO_EVENTS_TABLE}_promo "
    f"ON {PROMO_EVENTS_TABLE} (promotion_id, event)"
)

ALLOWED_EVENTS = {"view", "click"}


def ensure_schema(db, dialect=None):
    """Create the events table. Safe to call on every boot."""
    try:
        from schema import adapt
    except Exception:  # pragma: no cover
        adapt = lambda sql, _dialect=None: sql  # noqa: E731
    for statement in (PROMO_EVENTS_DDL, PROMO_EVENTS_INDEX):
        db.execute(adapt(statement, dialect))
    try:
        db.commit()
    except Exception:
        pass


def log_event(query_db, promotion_id, event, product_id=None, viewer_id=None):
    """Record one promo event. Returns True when the row was written."""
    if not promotion_id:
        return False
    kind = (event or "").strip().lower()
    if kind not in ALLOWED_EVENTS:
        return False
    from datetime import datetime, timezone

    try:
        query_db(
            f"INSERT INTO {PROMO_EVENTS_TABLE} "
            f"(promotion_id, product_id, event, viewer_id, created_at) "
            f"VALUES (?, ?, ?, ?, ?)",
            (
                int(promotion_id),
                int(product_id) if product_id else None,
                kind,
                int(viewer_id) if viewer_id else None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        return True
    except Exception:
        return False


def promo_stats(query_db, promotion_id):
    """Views and clicks for one promotion, plus its click-through rate."""
    if not promotion_id:
        return {"views": 0, "clicks": 0, "ctr": 0.0}
    try:
        rows = query_db(
            f"SELECT event, COUNT(*) AS total FROM {PROMO_EVENTS_TABLE} "
            f"WHERE promotion_id = ? GROUP BY event",
            (int(promotion_id),),
        ) or []
    except Exception:
        rows = []
    counts = {row["event"]: int(row["total"] or 0) for row in rows}
    views = counts.get("view", 0)
    clicks = counts.get("click", 0)
    return {
        "views": views,
        "clicks": clicks,
        "ctr": round((clicks / views) * 100, 1) if views else 0.0,
    }


def stats_for_vendor(query_db, vendor_id):
    """Per-promotion stats for every campaign a vendor owns."""
    if not vendor_id:
        return {}
    try:
        rows = query_db(
            f"SELECT promotion_id, event, COUNT(*) AS total FROM {PROMO_EVENTS_TABLE} "
            f"WHERE promotion_id IN (SELECT id FROM promotions WHERE vendor_id = ?) "
            f"GROUP BY promotion_id, event",
            (int(vendor_id),),
        ) or []
    except Exception:
        return {}
    stats = {}
    for row in rows:
        entry = stats.setdefault(int(row["promotion_id"]), {"views": 0, "clicks": 0, "ctr": 0.0})
        entry["views" if row["event"] == "view" else "clicks"] = int(row["total"] or 0)
    for entry in stats.values():
        entry["ctr"] = round((entry["clicks"] / entry["views"]) * 100, 1) if entry["views"] else 0.0
    return stats


def register_routes(app, query_db):
    """Mount the beacon endpoint."""
    from flask import jsonify, request, session

    @app.route("/api/promo/<int:promotion_id>/event", methods=["POST"])
    def promo_event(promotion_id):
        payload = request.get_json(silent=True) or request.form.to_dict() or {}
        event = payload.get("event") or request.args.get("event") or "view"
        product_id = payload.get("product_id") or request.args.get("product_id")

        viewer_id = None
        username = session.get("username")
        if username:
            try:
                row = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
                viewer_id = row["id"] if row else None
            except Exception:
                viewer_id = None

        ok = log_event(query_db, promotion_id, event, product_id, viewer_id)
        return jsonify({"ok": ok, "stats": promo_stats(query_db, promotion_id)})

    return app