"""BizHub Market - JSON API endpoints routes.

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
    "_admin_desk_admin_online",
    "_admin_desk_cleanup",
    "_admin_desk_ensure_tables",
    "_admin_desk_identity",
    "_admin_desk_identity_payload",
    "_admin_desk_payload",
    "_admin_desk_rate_limited",
    "_admin_desk_visibility",
    "_agora_token",
    "_ai_assistant_chat",
    "_ai_listing_review",
    "_ai_review_moderation",
    "_assistant_rate_limited",
    "_bizhub_ai_live_snapshot",
    "_business_hours_status",
    "_business_hours_summary",
    "_business_hours_to_text",
    "_cloudinary_config",
    "_cloudinary_upload_file",
    "_cloudinary_video_duration",
    "_current_vendor_for_ai",
    "_delete_cloudinary_image_url",
    "_delete_cloudinary_video_url",
    "_delete_local_spark_url",
    "_groq_chat",
    "_is_vendor_cloudinary_live_replay_url",
    "_is_vendor_cloudinary_spark_url",
    "_is_vendor_local_spark_url",
    "_listing_image_payload",
    "_live_session_duration",
    "_normalize_business_hours",
    "_parse_business_hours_text",
    "_paystack_api",
    "_settle_live_gift_from_wallet",
    "_spark_of_week_cache",
    "_vendor_listing_history",
    "_vendor_listing_summary",
    "_youtube_live_status",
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

@app.route("/api/vendor/working-hours", methods=["POST"])
def update_vendor_working_hours():
    if "username" not in session:
        return {"error": "Sign in as a vendor to update working hours."}, 401
    vendor = query_db(
        "SELECT id, role FROM users WHERE username = ?",
        (session["username"],),
        one=True,
    )
    if not vendor or vendor["role"] not in ("Vendor", "Fast Food"):
        return {"error": "Only stores and kitchens can update working hours."}, 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "Working hours are required."}, 400
    try:
        if data.get("text"):
            hours = _normalize_business_hours(_parse_business_hours_text(data["text"]))
        elif "hours" in data:
            hours = _normalize_business_hours(data["hours"])
        else:
            return {"error": "Working hours are required."}, 400
    except ValueError as exc:
        return {"error": str(exc)}, 400
    query_db(
        "UPDATE users SET business_hours = ?, business_hours_updated_at = ? WHERE id = ?",
        (json.dumps(hours), datetime.now(timezone.utc).isoformat(), vendor["id"]),
    )
    status = _business_hours_status(hours)
    return {
        "ok": True,
        "hours": hours,
        "summary": _business_hours_summary(hours),
        "status": status["status"],
        "is_open": status["is_open"],
    }


@app.route("/api/vendor/working-hours/parse", methods=["POST"])
def parse_vendor_working_hours():
    """Turn pasted free text into structured day intervals for the settings form."""
    if "username" not in session:
        return {"error": "Sign in to parse working hours."}, 401
    data = request.get_json(silent=True) or {}
    try:
        hours = _normalize_business_hours(_parse_business_hours_text(data.get("text") or ""))
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return {
        "ok": True,
        "hours": hours,
        "summary": _business_hours_summary(hours),
        "text": _business_hours_to_text(hours),
    }


    # 🔔 ADD THIS ROUTE RIGHT HERE FOR LIVE BACKGROUND CHECKING:
@app.route("/api/unread-notifications-count")
def api_unread_notifications_count():
    if not session.get("username"):
        return {"unread_count": 0}
    
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return {"unread_count": 0}
        
    row = query_db("SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0", (user["id"],), one=True)
    unread_count = row["count"] if row else 0
    return {"unread_count": unread_count}


@app.route("/api/notifications/latest")
def api_latest_notifications():
    """Return unread notifications newer than since_id for the global alert toast."""
    if not session.get("username"):
        return jsonify({"notifications": [], "unread_count": 0})
    user = query_db("SELECT id, role FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"notifications": [], "unread_count": 0})
    since_id = request.args.get("since_id", type=int) or 0
    delivery_filter = " AND COALESCE(notification_type, '') NOT IN ('delivery')" if (user.get("role") or "") == "Customer" else ""
    rows = query_db(
        f"""SELECT id, notification_type, title, message, link, created_at
            FROM notifications
            WHERE recipient_id = ? AND is_read = 0 AND id > ?{delivery_filter}
            ORDER BY id ASC LIMIT 5""",
        (user["id"], since_id),
    ) or []
    unread = query_db(
        "SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0",
        (user["id"],), one=True,
    )
    latest = query_db(
        f"SELECT MAX(id) AS latest_id FROM notifications WHERE recipient_id = ? AND is_read = 0{delivery_filter}",
        (user["id"],), one=True,
    )
    return jsonify({
        "notifications": rows,
        "unread_count": unread["count"] if unread else 0,
        "latest_id": latest["latest_id"] if latest and latest["latest_id"] is not None else 0,
    })


@app.route("/api/category-listings")
def api_category_listings():
    """Return the live listings for one marketplace category.

    Powers the "Shop by category" tiles on the homepage: tapping a tile shows
    that category's items in a media-first card grid above the main feed,
    without leaving the page.
    """
    category = (request.args.get("category") or "").strip()
    if not category:
        return jsonify({"success": False, "error": "A category is required.", "items": []}), 400

    try:
        limit = max(1, min(int(request.args.get("limit") or 24), 60))
    except (TypeError, ValueError):
        limit = 24

    rows = query_db(
        """SELECT p.id, p.title, p.price, p.image_file, p.video_file, p.category,
                  p.stock_quantity, p.seller, p.location,
                  u.company_name AS business_label, u.business_location,
                  u.company_logo AS seller_logo, u.role AS seller_role
           FROM products p
           JOIN users u ON p.seller = u.username
           WHERE COALESCE(p.status, 'Available') = 'Available'
             AND p.category = ?
             AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')
           ORDER BY p.id DESC
           LIMIT ?""",
        (category, limit),
    ) or []

    # Attach the live promo price where one is running, so the card can show
    # the struck-through original next to the deal price.
    promo_map = {}
    if rows:
        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        now_iso = promotion_now_iso()
        promo_rows = query_db(
            f"""SELECT product_id, main_price, promo_price FROM promotions
                WHERE active = 1 AND product_id IN ({placeholders})
                  AND replace(starts_at, 'T', ' ') <= ?
                  AND replace(ends_at, 'T', ' ') >= ?
                ORDER BY id""",
            (*ids, now_iso, now_iso),
        ) or []
        for promo in promo_rows:
            promo_map.setdefault(promo["product_id"], promo)

    items = []
    for row in rows:
        promo = promo_map.get(row["id"])
        items.append({
            "id": row["id"],
            "title": row["title"],
            "price": float(row["price"] or 0),
            "promo_price": float(promo["promo_price"]) if promo and promo.get("promo_price") is not None else None,
            "promo_original_price": float(promo["main_price"]) if promo and promo.get("main_price") is not None else None,
            "image_url": product_image_url(row["image_file"], 500) if row.get("image_file") else "",
            "video_url": product_video_url(row["video_file"]) if row.get("video_file") else "",
            "seller": row["seller"],
            "seller_label": row.get("business_label") or row["seller"],
            "seller_logo": row.get("seller_logo") or "",
            # Resolved, browser-ready URL for the vendor's logo. Empty string when
            # the vendor has no logo, so the card can fall back to an initial.
            "seller_logo_url": product_image_url(row.get("seller_logo"), 80, watermark=False) if row.get("seller_logo") else "",
            "location": row.get("business_location") or row.get("location") or "Ghana",
            "stock_quantity": row.get("stock_quantity") or 0,
            "is_kitchen": row.get("seller_role") == "Fast Food",
        })

    return jsonify({"success": True, "category": category, "count": len(items), "items": items})


@app.route("/api/admin-desk/heartbeat", methods=["POST"])
def admin_desk_heartbeat():
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    _admin_desk_ensure_tables()
    now_iso = datetime.now(timezone.utc).isoformat()
    existing = query_db(
        "SELECT admin_key FROM admin_desk_presence WHERE admin_key = 'admin'",
        one=True,
    )
    if existing:
        query_db(
            "UPDATE admin_desk_presence SET last_seen = ? WHERE admin_key = 'admin'",
            (now_iso,),
        )
    else:
        query_db(
            "INSERT INTO admin_desk_presence (admin_key, last_seen) VALUES ('admin', ?)",
            (now_iso,),
        )
    return jsonify({"success": True, "online": True})


@app.route("/api/admin-desk/status")
def admin_desk_status():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    read_row = query_db(
        "SELECT last_read_id FROM admin_desk_reads WHERE reader_key = ?",
        (identity["key"],),
        one=True,
    )
    last_read = int(read_row["last_read_id"]) if read_row else 0
    if identity["is_admin"]:
        unread_row = query_db(
            "SELECT COUNT(*) AS count FROM admin_desk_messages "
            "WHERE author_key <> 'admin' AND is_deleted = 0 AND id > ? "
            "AND (is_private = 0 OR reply_to_key = 'admin')",
            (last_read,),
            one=True,
        )
    else:
        unread_row = query_db(
            "SELECT COUNT(*) AS count FROM admin_desk_messages WHERE is_deleted = 0 "
            "AND id > ? AND ((author_key = 'admin' AND is_private = 0) OR "
            "(is_private = 1 AND reply_to_key = ? AND author_key <> ?))",
            (last_read, identity["key"], identity["key"]),
            one=True,
        )
    unread = int(unread_row["count"]) if unread_row else 0
    latest = None
    if unread:
        if identity["is_admin"]:
            latest_row = query_db(
                "SELECT * FROM admin_desk_messages WHERE author_key <> 'admin' "
                "AND is_deleted = 0 AND id > ? "
                "AND (is_private = 0 OR reply_to_key = 'admin') "
                "ORDER BY id DESC LIMIT 1",
                (last_read,),
                one=True,
            )
        else:
            latest_row = query_db(
                "SELECT * FROM admin_desk_messages WHERE is_deleted = 0 AND id > ? "
                "AND ((author_key = 'admin' AND is_private = 0) OR "
                "(is_private = 1 AND reply_to_key = ? AND author_key <> ?)) "
                "ORDER BY id DESC LIMIT 1",
                (last_read, identity["key"], identity["key"]),
                one=True,
            )
        if latest_row:
            latest = _admin_desk_payload(latest_row, identity)
    return jsonify(
        {
            "success": True,
            "admin_online": _admin_desk_admin_online(),
            "unread": unread,
            "latest": latest,
            "identity": _admin_desk_identity_payload(identity),
            "csrf_token": get_csrf_token(),
        }
    )


@app.route("/api/admin-desk/people")
def admin_desk_people():
    identity = _admin_desk_identity()
    if identity["is_admin"] or not session.get("username"):
        return jsonify({"success": False, "error": "Sign in to start a private chat."}), 401
    rows = query_db(
        "SELECT username, role FROM users "
        "WHERE lower(username) <> lower(?) "
        "AND lower(COALESCE(role, '')) NOT IN ('admin', 'administrator') "
        "ORDER BY lower(username) LIMIT 500",
        (identity["username"],),
    ) or []
    return jsonify({
        "success": True,
        "people": [
            {"username": row["username"], "role": _core._admin_desk_role_label(row.get("role"))}
            for row in rows
        ],
    })


@app.route("/api/admin-desk/messages")
def admin_desk_messages():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    try:
        after_id = int(request.args.get("after_id", 0))
    except (TypeError, ValueError):
        after_id = 0
    target_username = (request.args.get("with_username") or "").strip()
    if target_username and not identity["is_admin"]:
        if not session.get("username"):
            return jsonify({"success": False, "error": "Sign in to open a private chat."}), 401
        if target_username == "__admin__":
            target_key, target_name = "admin", "BizHub Admin"
        else:
            target = query_db(
                "SELECT username, role FROM users WHERE lower(username) = lower(?) "
                "AND lower(COALESCE(role, '')) NOT IN ('admin', 'administrator')",
                (target_username,),
                one=True,
            )
            if not target or target["username"].lower() == identity["username"].lower():
                return jsonify({"success": False, "error": "That private chat is unavailable."}), 404
            target_key, target_name = "user:" + target["username"], target["username"]
        clause = (
            "(is_private = 1 AND ((author_key = ? AND reply_to_key = ?) "
            "OR (author_key = ? AND reply_to_key = ?)))"
        )
        args = (identity["key"], target_key, target_key, identity["key"])
    else:
        clause, args = _admin_desk_visibility(identity)
        target_key, target_name = "", ""
    rows = query_db(
        f"SELECT * FROM admin_desk_messages WHERE {clause} AND id > ? "
        "ORDER BY id ASC LIMIT 200",
        (*args, after_id),
    ) or []
    return jsonify(
        {
            "success": True,
            "messages": [_admin_desk_payload(row, identity) for row in rows],
            "admin_online": _admin_desk_admin_online(),
            "identity": _admin_desk_identity_payload(identity),
            "with_username": target_name,
        }
    )


@app.route("/api/admin-desk/send", methods=["POST"])
def admin_desk_send():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    limited, reason = _admin_desk_rate_limited(identity["key"])
    if limited:
        return jsonify({"success": False, "error": reason}), 429

    body = (request.form.get("body") or "").strip()
    reply_to_key = (request.form.get("reply_to_key") or "").strip()
    reply_to_username = (request.form.get("reply_to_username") or "").strip()
    is_private = 1 if (
        identity["is_admin"]
        and request.form.get("is_private") in {"1", "true", "on"}
    ) else 0
    target_user_id = None
    if not identity["is_admin"]:
        recipient = (request.form.get("recipient") or "").strip()
        if recipient:
            if not session.get("username"):
                return jsonify({"success": False, "error": "Sign in to start a private chat."}), 401
            is_private = 1
            if recipient == "__admin__":
                reply_to_key = "admin"
                reply_to_username = "BizHub Admin"
            else:
                target = query_db(
                    "SELECT id, username FROM users WHERE lower(username) = lower(?) "
                    "AND lower(COALESCE(role, '')) NOT IN ('admin', 'administrator')",
                    (recipient,),
                    one=True,
                )
                if not target or target["username"].lower() == identity["username"].lower():
                    return jsonify({"success": False, "error": "That private chat is unavailable."}), 404
                target_user_id = target["id"]
                reply_to_key = "user:" + target["username"]
                reply_to_username = target["username"]
        else:
            reply_to_key = ""
            reply_to_username = ""
    if is_private and not reply_to_key:
        return jsonify(
            {"success": False, "error": "Choose who this private reply is for."}
        ), 400
    if len(body) > 2000:
        return jsonify(
            {"success": False, "error": "Messages are limited to 2000 characters."}
        ), 400

    media_url = None
    media_type = None
    media_name = None
    upload = request.files.get("media")
    if upload and upload.filename:
        original = secure_filename(upload.filename) or "attachment"
        ext = os.path.splitext(original)[1].lower()
        if ext not in ADMIN_DESK_ALLOWED_EXTENSIONS:
            return jsonify(
                {"success": False, "error": "That file type is not supported in the Admin Desk."}
            ), 400
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
        if size > ADMIN_DESK_MAX_FILE_BYTES:
            return jsonify(
                {"success": False, "error": "Attachments must be 10MB or smaller."}
            ), 400
        kind = (request.form.get("media_kind") or "").strip().lower()
        if kind == "voice":
            media_type = "audio"
        elif ext in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            media_type = "image"
        elif ext in {".mp4", ".webm", ".mov"}:
            media_type = "video"
        elif ext in {".mp3", ".wav", ".ogg", ".m4a"}:
            media_type = "audio"
        else:
            media_type = "file"
        resource_type = "image" if media_type == "image" else "video" if media_type in {"video", "audio"} else "raw"
        media_url = _cloudinary_upload_file(upload, "bizhub/admin_desk", resource_type, private=True)
        if not media_url:
            folder = os.path.join(app.config["UPLOAD_FOLDER"], ADMIN_DESK_UPLOAD_SUBDIR)
            os.makedirs(folder, exist_ok=True)
            stored = f"{uuid.uuid4().hex}{ext}"
            upload.save(os.path.join(folder, stored))
            media_url = f"/static/uploads/{ADMIN_DESK_UPLOAD_SUBDIR}/{stored}"
        media_name = original

    if not body and not media_url:
        return jsonify(
            {"success": False, "error": "Type a message or attach something first."}
        ), 400

    now_iso = datetime.now(timezone.utc).isoformat()
    query_db(
        "INSERT INTO admin_desk_messages "
        "(author_key, author_username, author_role, body, media_url, media_type, "
        "media_name, reply_to_key, reply_to_username, is_private, is_deleted, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
        (
            identity["key"], identity["username"], identity["role"], body,
            media_url, media_type, media_name,
            reply_to_key or None, reply_to_username or None, is_private, now_iso,
        ),
    )
    row = query_db(
        "SELECT * FROM admin_desk_messages WHERE author_key = ? AND created_at = ? "
        "ORDER BY id DESC LIMIT 1",
        (identity["key"], now_iso),
        one=True,
    )

    # A targeted admin reply also lands in the recipient's notification bell.
    if identity["is_admin"] and reply_to_key.startswith("user:"):
        target_username = reply_to_key.split(":", 1)[1]
        target = query_db(
            "SELECT id FROM users WHERE username = ?", (target_username,), one=True
        )
        if target:
            preview = body[:120] if body else "Sent an attachment"
            create_notification(
                target["id"],
                "announcement",
                "💬 Admin replied to you",
                preview,
                url_for("home") + "#admin-desk",
            )
    elif target_user_id:
        preview = body[:120] if body else "Sent an attachment"
        create_notification(
            target_user_id,
            "announcement",
            f"💬 New private message from @{identity['username']}",
            preview,
            url_for("home") + "#admin-desk",
            channels=("inapp", "push"),
        )

    _admin_desk_cleanup()
    return jsonify(
        {
            "success": True,
            "message": _admin_desk_payload(row, identity) if row else None,
        }
    )


@app.route("/api/admin-desk/typing", methods=["POST"])
def admin_desk_typing_ping():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    now_iso = datetime.now(timezone.utc).isoformat()
    existing = query_db(
        "SELECT author_key FROM admin_desk_typing WHERE author_key = ?",
        (identity["key"],),
        one=True,
    )
    if existing:
        query_db(
            "UPDATE admin_desk_typing SET author_username = ?, author_role = ?, "
            "last_typed = ? WHERE author_key = ?",
            (identity["username"], identity["role"], now_iso, identity["key"]),
        )
    else:
        query_db(
            "INSERT INTO admin_desk_typing "
            "(author_key, author_username, author_role, last_typed) VALUES (?, ?, ?, ?)",
            (identity["key"], identity["username"], identity["role"], now_iso),
        )
    return jsonify({"success": True})


@app.route("/api/admin-desk/typing")
def admin_desk_typing_list():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=ADMIN_DESK_TYPING_WINDOW)
    ).isoformat()
    rows = query_db(
        "SELECT author_username, author_role FROM admin_desk_typing "
        "WHERE last_typed >= ? AND author_key <> ? ORDER BY last_typed DESC LIMIT 6",
        (cutoff, identity["key"]),
    ) or []
    return jsonify(
        {
            "success": True,
            "typing": [
                {"username": row["author_username"], "role": row["author_role"]}
                for row in rows
            ],
        }
    )


@app.route("/api/admin-desk/read", methods=["POST"])
def admin_desk_mark_read():
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    data = request.get_json(silent=True) or {}
    try:
        last_id = int(data.get("last_id") or request.form.get("last_id") or 0)
    except (TypeError, ValueError):
        last_id = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    existing = query_db(
        "SELECT reader_key FROM admin_desk_reads WHERE reader_key = ?",
        (identity["key"],),
        one=True,
    )
    if existing:
        query_db(
            "UPDATE admin_desk_reads SET last_read_id = ?, updated_at = ? "
            "WHERE reader_key = ?",
            (last_id, now_iso, identity["key"]),
        )
    else:
        query_db(
            "INSERT INTO admin_desk_reads (reader_key, last_read_id, updated_at) "
            "VALUES (?, ?, ?)",
            (identity["key"], last_id, now_iso),
        )
    return jsonify({"success": True})


_ADMIN_DESK_QUICK_DEFAULTS = [
    "Thanks for reaching out \u2014 I am checking this now.",
    "Could you share your order reference?",
    "Your payout has been released. Please check your wallet.",
    "We have escalated this to the payments team.",
    "This chat clears automatically after 24 hours.",
]


def _admin_desk_quick_table():
    """Create the quick-reply table on whichever engine is in use."""
    if _core._admin_desk_is_postgres():
        ddl = (
            "CREATE TABLE IF NOT EXISTS admin_desk_quick_replies ("
            "id SERIAL PRIMARY KEY, body TEXT NOT NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, created_by TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
    else:
        ddl = (
            "CREATE TABLE IF NOT EXISTS admin_desk_quick_replies ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, created_by TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
    try:
        query_db(ddl)
    except Exception:
        logger.debug("Quick-reply table unavailable", exc_info=True)


def _admin_desk_quick_seed():
    try:
        row = query_db("SELECT COUNT(*) AS n FROM admin_desk_quick_replies", one=True) or {}
        if int(row.get("n") or 0):
            return
        now = datetime.now(timezone.utc).isoformat()
        for index, body in enumerate(_ADMIN_DESK_QUICK_DEFAULTS):
            query_db(
                "INSERT INTO admin_desk_quick_replies (body, sort_order, created_by, created_at, updated_at) "
                "VALUES (?, ?, 'system', ?, ?)",
                (body, index, now, now),
            )
    except Exception:
        logger.debug("Quick-reply seed skipped", exc_info=True)


def _admin_desk_quick_rows():
    _admin_desk_quick_table()
    _admin_desk_quick_seed()
    rows = query_db(
        "SELECT id, body, sort_order FROM admin_desk_quick_replies ORDER BY sort_order ASC, id ASC"
    ) or []
    return [
        {"id": int(r["id"]), "body": r.get("body") or "", "sort_order": int(r.get("sort_order") or 0)}
        for r in rows
    ]


@app.route("/api/admin-desk/quick-replies")
def admin_desk_quick_list():
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    return jsonify({"success": True, "templates": _admin_desk_quick_rows()})


@app.route("/api/admin-desk/quick-replies", methods=["POST"])
def admin_desk_quick_create():
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    payload = request.get_json(silent=True) or request.form or {}
    body = str(payload.get("body") or "").strip()
    if not body:
        return jsonify({"success": False, "error": "Write the reply first."}), 400
    if len(body) > 500:
        return jsonify({"success": False, "error": "Keep templates under 500 characters."}), 400
    _admin_desk_quick_table()
    now = datetime.now(timezone.utc).isoformat()
    row = query_db("SELECT COALESCE(MAX(sort_order), -1) AS top FROM admin_desk_quick_replies", one=True) or {}
    query_db(
        "INSERT INTO admin_desk_quick_replies (body, sort_order, created_by, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (body, int(row.get("top") or -1) + 1, _admin_desk_identity()["username"], now, now),
    )
    return jsonify({"success": True, "templates": _admin_desk_quick_rows()})


@app.route("/api/admin-desk/quick-replies/<int:template_id>", methods=["POST"])
def admin_desk_quick_update(template_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    payload = request.get_json(silent=True) or request.form or {}
    body = str(payload.get("body") or "").strip()
    if not body:
        return jsonify({"success": False, "error": "Write the reply first."}), 400
    if len(body) > 500:
        return jsonify({"success": False, "error": "Keep templates under 500 characters."}), 400
    _admin_desk_quick_table()
    query_db(
        "UPDATE admin_desk_quick_replies SET body = ?, updated_at = ? WHERE id = ?",
        (body, datetime.now(timezone.utc).isoformat(), template_id),
    )
    return jsonify({"success": True, "templates": _admin_desk_quick_rows()})


@app.route("/api/admin-desk/quick-replies/<int:template_id>/delete", methods=["POST"])
def admin_desk_quick_delete(template_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Admin only."}), 403
    _admin_desk_quick_table()
    query_db("DELETE FROM admin_desk_quick_replies WHERE id = ?", (template_id,))
    return jsonify({"success": True, "templates": _admin_desk_quick_rows()})


@app.route("/api/admin-desk/receipts")
def admin_desk_receipts():
    """Read state for the admin's own messages.

    admin_desk_reads stores one row per reader with the highest message id they
    have seen, so a receipt is simply "last_read_id >= message.id". Private
    chats read the counterpart's row; the public room takes the furthest reader.
    """
    _admin_desk_ensure_tables()
    identity = _admin_desk_identity()
    if not identity["is_admin"]:
        return jsonify({"success": False, "error": "Admin only."}), 403
    target = (request.args.get("with_username") or "").strip()
    if target and target != "__admin__":
        row = query_db(
            "SELECT last_read_id, updated_at FROM admin_desk_reads WHERE reader_key = ?",
            ("user:" + target,), one=True,
        ) or {}
        return jsonify({
            "success": True, "scope": "private", "reader": target,
            "last_read_id": int(row.get("last_read_id") or 0),
            "read_at": row.get("updated_at") or "",
        })
    row = query_db(
        "SELECT MAX(last_read_id) AS last_read_id, COUNT(*) AS readers "
        "FROM admin_desk_reads WHERE reader_key <> 'admin'", one=True,
    ) or {}
    return jsonify({
        "success": True, "scope": "public",
        "last_read_id": int(row.get("last_read_id") or 0),
        "readers": int(row.get("readers") or 0), "read_at": "",
    })


@app.route("/api/admin-desk/messages/<int:message_id>/delete", methods=["POST"])
def admin_desk_delete_message(message_id):
    if not is_admin():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    _admin_desk_ensure_tables()
    row = query_db(
        "SELECT media_url, media_type FROM admin_desk_messages WHERE id = ?",
        (message_id,),
        one=True,
    )
    if row and row.get("media_url") and not str(row["media_url"]).startswith(("http://", "https://", "/")):
        media_type = row.get("media_type") or "file"
        resource_type = "image" if media_type == "image" else "video" if media_type in {"video", "audio"} else "raw"
        try:
            import cloudinary.uploader
            cloudinary.uploader.destroy(
                row["media_url"], type="private", resource_type=resource_type, invalidate=True
            )
        except Exception:
            logger.warning("Could not delete Admin Desk attachment %s", row["media_url"])
    query_db(
        "UPDATE admin_desk_messages SET is_deleted = 1, body = '', media_url = NULL, "
        "media_type = NULL, media_name = NULL WHERE id = ?",
        (message_id,),
    )
    return jsonify({"success": True})


@app.route("/api/youtube/live-status")
def youtube_live_status_api():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor."}, 401
    status = _youtube_live_status(vendor["id"], force=request.args.get("refresh") == "1")
    active = query_db(
        "SELECT id FROM live_sessions WHERE vendor_id=? AND status='live' AND stream_source='youtube' ORDER BY id DESC",
        (vendor["id"],), one=True,
    )
    status["live_url"] = url_for("live_room", live_id=active["id"]) if active else None
    return status


@app.route("/api/youtube/start-room", methods=["POST"])
def youtube_start_room():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor."}, 401
    live_block = active_publishing_block(vendor["id"], "live")
    if live_block:
        return {
            "error": publishing_block_message(live_block, "live"),
            "blocked": True,
            "reason": live_block.get("reason") or "Policy violation",
        }, 403
    if not subscription_status(vendor)["is_super"]:
        return {"error": "Go Live is available to active Super vendors."}, 403
    status = _youtube_live_status(vendor["id"], force=True)
    if not status.get("is_live") or not status.get("video_id"):
        return {"error": "No active YouTube live was found. Start your stream in YouTube Studio, then try again."}, 404
    active = query_db(
        "SELECT id FROM live_sessions WHERE vendor_id=? AND status='live' AND stream_source='youtube' ORDER BY id DESC",
        (vendor["id"],), one=True,
    )
    if active:
        query_db(
            "UPDATE live_sessions SET youtube_video_id=?, youtube_channel_id=?, title=? WHERE id=?",
            (status["video_id"], status.get("channel_id"), status.get("title") or "YouTube live", active["id"]),
        )
        return {"live_url": url_for("live_room", live_id=active["id"])}
    now = datetime.now(timezone.utc)
    channel_name = f"yt-{vendor['id']}-{uuid.uuid4().hex[:12]}"
    title = (status.get("title") or "YouTube live")[:100]
    ends_at = (now + timedelta(days=365)).isoformat()
    query_db(
        """INSERT INTO live_sessions (vendor_id, channel_name, title, status, started_at, ends_at, stream_source, youtube_video_id, youtube_channel_id)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (vendor["id"], channel_name, title, "live", now.isoformat(), ends_at, "youtube",
         status["video_id"], status.get("channel_id")),
    )
    live = query_db("SELECT id FROM live_sessions WHERE channel_name=?", (channel_name,), one=True)
    return {"live_url": url_for("live_room", live_id=live["id"])}


@app.route("/api/live/featured/upload", methods=["POST"])
def upload_live_featured_image():
    """Upload a picture for a featured live item."""
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor to upload a featured item picture."}, 401
    if not subscription_status(vendor)["is_super"]:
        return {"error": "Go Live is available to active Super vendors."}, 403
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return {"error": "Choose a picture for the featured item."}, 400
    extension = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return {"error": "Featured item pictures must be JPG, PNG, WEBP, or GIF."}, 400
    folder = os.path.join(app.config["UPLOAD_FOLDER"], "live_featured", str(vendor["id"]))
    os.makedirs(folder, exist_ok=True)
    filename = f"live-item-{uuid.uuid4().hex}{extension}"
    destination = os.path.join(folder, filename)
    upload.save(destination)
    if os.path.getsize(destination) > 5 * 1024 * 1024:
        os.remove(destination)
        return {"error": "Featured item pictures must be 5 MB or smaller."}, 400
    return {
        "ok": True,
        "image_url": f"/static/uploads/live_featured/{vendor['id']}/{filename}",
    }, 201


@app.route("/api/live/start", methods=["POST"])
def start_live_session():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor to start a live session."}, 401
    live_block = active_publishing_block(vendor["id"], "live")
    if live_block:
        return {
            "error": publishing_block_message(live_block, "live"),
            "blocked": True,
            "reason": live_block.get("reason") or "Policy violation",
        }, 403
    if not subscription_status(vendor)["is_super"]:
        return {"error": "Go Live is available to active Super vendors."}, 403
    if not AGORA_APP_ID or not AGORA_APP_CERTIFICATE:
        return {"error": "Agora is not configured. Add AGORA_APP_ID and AGORA_APP_CERTIFICATE to the server environment."}, 503
    if not _cloudinary_config():
        return {"error": "Live replay storage is not configured. Add CLOUDINARY_URL or CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET before starting a live."}, 503
    now = datetime.now(timezone.utc)
    end_expired_live_sessions(query_db, now)
    active = query_db(
        "SELECT id FROM live_sessions WHERE vendor_id=? AND status='live' AND ends_at>?",
        (vendor["id"], now.isoformat()), one=True,
    )
    logger.info(
    "LIVE SESSION CHECK: vendor_id=%s, now=%s, active_session=%s",
    vendor["id"],
    now.isoformat(),
    active,
   )
    if active:
        return {"error": "You already have an active live session.", "live_url": url_for("live_room", live_id=active["id"])}, 409
    payload = request.get_json(silent=True) or {}
    title = payload.get("title", "")
    title = title.strip()[:100] if isinstance(title, str) else ""
    raw_items = payload.get("featured_items") or []
    if not isinstance(raw_items, list):
        raw_items = []
    featured_items = []
    for raw in raw_items[:8]:
        if not isinstance(raw, dict):
            continue
        item_title = str(raw.get("title") or "").strip()[:80]
        try:
            item_price = round(float(raw.get("price") or 0), 2)
        except (TypeError, ValueError):
            item_price = 0
        try:
            discount = round(float(raw.get("discount_percent") or 0), 2)
        except (TypeError, ValueError):
            discount = 0
        discount = max(0.0, min(90.0, discount))
        image_url = str(raw.get("image_url") or "").strip()
        if not item_title or item_price <= 0 or not image_url:
            return {"error": "Every featured item needs a name, a picture, and a price greater than zero."}, 400
        if image_url and not image_url.startswith("/static/uploads/live_featured/"):
            return {"error": "Featured item pictures must be uploaded through BizHub."}, 400
        final_price = round(item_price * (1 - discount / 100), 2)
        featured_items.append({
            "title": item_title,
            "price": item_price,
            "discount_percent": discount,
            "final_price": final_price,
            "image_url": image_url,
        })
    channel_name = f"bizhub-{vendor['id']}-{uuid.uuid4().hex}"
    ends_at = now + _live_session_duration()
    try:
        token = _agora_token(channel_name, vendor["id"], True, ends_at)
    except Exception as exc:
        logger.exception("Could not build the Agora token for vendor %s", vendor["id"])
        return {"error": str(exc) or "Live video is temporarily unavailable."}, 503
    query_db(
        """INSERT INTO live_sessions(vendor_id, channel_name, title, status, started_at, ends_at)
        VALUES (?,?,?,'live',?,?)""",
        (vendor["id"], channel_name, title or "Live now", now.isoformat(), ends_at.isoformat()),
    )
    live = query_db("SELECT id FROM live_sessions WHERE channel_name=?", (channel_name,), one=True)
    for item in featured_items:
        image_file = item["image_url"].replace("/static/uploads/", "", 1) if item["image_url"] else ""
        query_db(
            """INSERT INTO products (
                title, price, description, image_file, stock_quantity, status,
                seller, seller_email, seller_whatsapp, location, business_label, category
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["title"], item["final_price"],
                f"Featured live item from {vendor.get('company_name') or vendor['username']}.",
                image_file, 99, "Available",
                vendor["username"], vendor.get("email") or "",
                vendor.get("whatsapp_number") or "",
                vendor.get("business_location") or "Ghana",
                vendor.get("company_name") or vendor["username"],
                "Live featured",
            ),
        )
        product = query_db("SELECT id FROM products WHERE seller=? ORDER BY id DESC LIMIT 1", (vendor["username"],), one=True)
        query_db(
            """INSERT INTO live_featured_items (
                live_session_id, product_id, title, image_url, price, discount_percent, final_price, created_at
            ) VALUES (?,?,?,?,?,?,?,?)""",
            (
                live["id"], product["id"] if product else None, item["title"],
                item["image_url"], item["price"], item["discount_percent"],
                item["final_price"], now.isoformat(),
            ),
        )
        # A featured live item is a real listing, so it joins the same review
        # queue and lands in the vendor's single card on the desk.
        if product:
            try:
                _core.register_listing_for_review(product["id"], vendor, source="live")
            except Exception:
                logger.warning(
                    "Live featured listing #%s not queued for review", product["id"], exc_info=True
                )
    live_url = url_for("live_room", live_id=live["id"])
    notify_favorite_customers(
        vendor["id"], "live", f"{vendor.get('company_name') or vendor['username']} is going live",
        title or "Watch their live product showcase on BizHub.", live_url,
    )
    return {"live_url": live_url, "live_id": live["id"]}


@app.route("/api/live/<int:live_id>/token")
def live_session_token(live_id):
    logger.info("LIVE TOKEN ROUTE REACHED: live_id=%s", live_id)

    end_expired_live_sessions(query_db)
    live = query_db("SELECT * FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"error": "Live session not found."}, 404
    ends_at = parse_subscription_expiry(live.get("ends_at"))
    now = datetime.now(timezone.utc)
    if live["status"] != "live" or not ends_at or ends_at <= now:
        if live["status"] == "live":
            query_db("UPDATE live_sessions SET status='ended', ended_at=? WHERE id=? AND status='live'", (now.isoformat(), live_id))
        notice = live_moderation_notice(live)
        payload = {"error": "This live session has ended."}
        if notice:
            payload.update({
                "ended_by_admin": True,
                "reason": notice["reason"],
                "note": notice["note"],
                "message": notice["message"],
            })
        return payload, 410
    account = query_db("SELECT id, username FROM users WHERE username=?", (session.get("username"),), one=True) if session.get("username") else None
    is_host = bool(account and account["id"] == live["vendor_id"])
    uid = int(live["vendor_id"]) if is_host else secrets.randbelow(2**31 - 1) + 1

    try:
        token = _agora_token(live["channel_name"], uid, is_host, ends_at)
    except Exception as exc:
        logger.exception("Could not build the Agora token for live %s", live_id)
        return {"error": str(exc) or "Live video is temporarily unavailable."}, 503

    logger.info(
        "AGORA TOKEN CHECK: live_id=%s, now=%s, ends_at=%s, seconds_remaining=%s",
        live_id,
        now.isoformat(),
        ends_at.isoformat(),
        int((ends_at - now).total_seconds()),
    )

    return {
        "app_id": AGORA_APP_ID,
        "channel": live["channel_name"],
        "token": token,
        "uid": uid,
        "host_uid": int(live["vendor_id"]),
        "is_host": is_host,
        "ends_at": ends_at.isoformat(),
    }


@app.route("/api/live/<int:live_id>/viewer-heartbeat", methods=["POST"])
def live_viewer_heartbeat(live_id):
    live = query_db("SELECT id, status FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live or live["status"] != "live":
        return {"ok": False, "error": "This live has ended."}, 410
    data = request.get_json(silent=True) or {}
    uid = str(data.get("uid") or "").strip()
    if not uid:
        return {"ok": False, "error": "Viewer id is required."}, 400
    _core._ensure_moderation_schema()
    viewer = None
    if session.get("username"):
        viewer = query_db("SELECT id FROM users WHERE username=?", (session["username"],), one=True)
    query_db(
        "INSERT INTO live_viewers(live_session_id, uid, last_seen, user_id) VALUES (?,?,?,?) "
        "ON CONFLICT(live_session_id, uid) DO UPDATE SET last_seen=excluded.last_seen, "
        "user_id=COALESCE(excluded.user_id, live_viewers.user_id)",
        (live_id, uid, datetime.now(timezone.utc).isoformat(), viewer["id"] if viewer else None),
    )
    return {"ok": True}


@app.route("/api/live/<int:live_id>/viewers")
def live_viewers_count(live_id):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=35)).isoformat()
    row = query_db(
        "SELECT COUNT(*) AS count FROM live_viewers WHERE live_session_id=? AND last_seen>=?",
        (live_id, cutoff), one=True,
    )
    return {"count": int(row["count"] if row else 0)}


@app.route("/api/live/<int:live_id>/status")
def live_session_status(live_id):
    """Tiny poll target for the live page and the admin control room.

    Returns the moderation notice the moment an admin ends a live, so the
    vendor's screen can say "Live ended by BizHub team" instead of freezing.
    """
    live = query_db("SELECT * FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"ok": False, "error": "Live session not found."}, 404
    notice = live_moderation_notice(live)
    is_host = False
    if session.get("username"):
        account = query_db("SELECT id FROM users WHERE username=?", (session["username"],), one=True)
        is_host = bool(account and int(account["id"]) == int(live["vendor_id"]))
    payload = {
        "ok": True,
        "id": live_id,
        "status": live.get("status"),
        "ended_by_admin": bool(notice),
        "is_host": is_host,
        "title": live.get("title") or "",
    }
    if notice:
        payload.update({
            "reason": notice["reason"],
            "note": notice["note"],
            "ended_at": notice["ended_at"],
            "message": notice["message"],
        })
    return payload


@app.route("/api/live/<int:live_id>/end", methods=["POST"])
def end_live_session(live_id):
    vendor = _current_vendor_for_ai()
    live = query_db("SELECT * FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not vendor or not live or live["vendor_id"] != vendor["id"]:
        return {"error": "You cannot end this live session."}, 403
    query_db("UPDATE live_sessions SET status='ended', ended_at=? WHERE id=? AND status='live'", (datetime.now(timezone.utc).isoformat(), live_id))
    return {"ended": True}


@app.route("/api/live/<int:live_id>/replay", methods=["POST"])
def save_live_replay(live_id):
    """Attach a completed, signed Cloudinary recording to its ended live session."""
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as the vendor who hosted this live."}, 401
    live = query_db(
        "SELECT id, vendor_id, status FROM live_sessions WHERE id=?",
        (live_id,), one=True,
    )
    if not live or int(live["vendor_id"]) != int(vendor["id"]):
        return {"error": "You can only save a replay for your own live session."}, 403
    if live["status"] == "live":
        return {"error": "End the live session before attaching its replay."}, 409

    data = request.get_json(silent=True) or {}
    replay_url = str(data.get("secure_url") or "").strip()
    public_id = str(data.get("public_id") or "").strip()
    expected_public_id = f"bizhub/live_replays/{vendor['id']}/live-{live_id}"
    if public_id != expected_public_id or not _is_vendor_cloudinary_live_replay_url(replay_url, vendor["id"]):
        return {"error": "The uploaded replay does not match this live session."}, 400

    uploaded_at = datetime.now(timezone.utc).isoformat()
    query_db(
        """UPDATE live_sessions
        SET replay_url=?, replay_public_id=?, replay_status='ready', replay_uploaded_at=?
        WHERE id=? AND vendor_id=?""",
        (replay_url, public_id, uploaded_at, live_id, vendor["id"]),
    )
    return {"saved": True, "replay_status": "ready"}


@app.route("/api/live/<int:live_id>/voice", methods=["POST"])
def upload_live_voice_note(live_id):
    if not session.get("username"):
        return {"error": "Sign in to send a voice note."}, 401
    live = query_db("SELECT id, status, ends_at FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"error": "Live session not found."}, 404
    if live["status"] != "live" or (parse_subscription_expiry(live.get("ends_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        return {"error": "This live session has ended."}, 410
    audio = request.files.get("audio")
    if not audio or not audio.filename:
        return {"error": "Record a voice note before sending."}, 400
    ext = audio.filename.rsplit(".", 1)[-1].lower() if "." in audio.filename else ""
    if ext not in LIVE_VOICE_ALLOWED_EXTENSIONS:
        return {"error": "That audio format is not supported."}, 400
    audio.stream.seek(0, os.SEEK_END)
    size = audio.stream.tell()
    audio.stream.seek(0)
    if size <= 0:
        return {"error": "The voice note is empty."}, 400
    if size > LIVE_VOICE_MAX_BYTES:
        return {"error": "Voice notes must be 8 MB or smaller."}, 400
    folder = os.path.join(app.config["UPLOAD_FOLDER"], "live_voice", str(live_id))
    os.makedirs(folder, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.{ext}"
    audio.save(os.path.join(folder, filename))
    return {"ok": True, "audio_url": f"/static/uploads/live_voice/{live_id}/{filename}"}, 201


@app.route("/api/live/<int:live_id>/comments", methods=["GET", "POST"])
def live_session_comments(live_id):
    live = query_db("SELECT id, status, ends_at, vendor_id FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"error": "Live session not found."}, 404
    if request.method == "POST":
        if not session.get("username"):
            return {"error": "Sign in to comment."}, 401
        if live["status"] != "live" or (parse_subscription_expiry(live.get("ends_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
            return {"error": "This live session has ended."}, 410
        account = query_db("SELECT id, username FROM users WHERE username=?", (session["username"],), one=True)
        if not account:
            return {"error": "Your account could not be found. Sign in again."}, 401
        payload = request.get_json(silent=True) or {}
        body = payload.get("body", "")
        body = body.strip() if isinstance(body, str) else ""
        audio_url = str(payload.get("audio_url") or "").strip()
        try:
            audio_duration = round(float(payload.get("audio_duration") or 0), 2)
        except (TypeError, ValueError):
            audio_duration = 0
        if audio_url and not audio_url.startswith("/static/uploads/live_voice/"):
            return {"error": "Voice notes must be uploaded through BizHub."}, 400
        if not audio_url:
            audio_duration = 0
        try:
            parent_id = int(payload.get("parent_id") or 0) or None
        except (TypeError, ValueError):
            parent_id = None
        reply_to_username = (payload.get("reply_to_username") or "").strip()[:60] or None
        if parent_id:
            parent = query_db(
                "SELECT id, username FROM live_comments WHERE id=? AND live_session_id=?",
                (parent_id, live_id), one=True,
            )
            if not parent:
                parent_id = None
            else:
                reply_to_username = parent["username"]
        if not body and not audio_url:
            return {"error": "Write a comment or record a voice note before sending."}, 400
        if len(body) > 500:
            return {"error": "Comments must be 500 characters or fewer."}, 400
        recent = query_db(
            "SELECT COUNT(*) AS count FROM live_comments WHERE user_id=? AND created_at>=?",
            (account["id"], (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()), one=True,
        )
        if recent and int(recent["count"]) >= 8:
            return {"error": "Please wait before sending another comment."}, 429
        if body:
            try:
                moderation = _ai_review_moderation(body)
            except RuntimeError as exc:
                return {"error": str(exc)}, 503
            if not moderation["approved"]:
                return {"error": moderation.get("reason") or "This comment is not allowed."}, 400
        created_at = datetime.now(timezone.utc).isoformat()
        query_db(
            "INSERT INTO live_comments(live_session_id,user_id,username,body,parent_id,reply_to_username,audio_url,audio_duration,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (live_id, account["id"], account["username"], body, parent_id, reply_to_username, audio_url or None, audio_duration, created_at),
        )
        return {"posted": True, "parent_id": parent_id}
    after_id = request.args.get("after", 0, type=int)
    comments = query_db(
        """SELECT id, user_id, username, body, created_at, parent_id, reply_to_username,
                  audio_url, audio_duration
        FROM live_comments
        WHERE live_session_id=? AND id>? ORDER BY id ASC LIMIT 100""",
        (live_id, max(0, after_id)),
    ) or []
    for comment in comments:
        comment["is_host"] = int(comment.get("user_id") or 0) == int(live["vendor_id"])
    # Host replies, each paired with the comment it answered. The viewer pins
    # these above the scrolling list (YouTube-style) with a blinking green dot.
    vendor_replies = query_db(
        """SELECT c.id, c.username, c.body, c.created_at, c.parent_id, c.audio_url,
                  p.body AS parent_body, p.username AS parent_username
        FROM live_comments c
        LEFT JOIN live_comments p ON p.id = c.parent_id
        WHERE c.live_session_id=? AND c.parent_id IS NOT NULL AND c.user_id=?
        ORDER BY c.id DESC LIMIT 20""",
        (live_id, live["vendor_id"]),
    ) or []
    pinned = query_db(
        """SELECT c.id,c.username,c.body FROM live_pinned_comments p
        JOIN live_comments c ON c.id=p.comment_id WHERE p.live_session_id=?""",
        (live_id,), one=True,
    )
    return {"comments": comments, "pinned_comment": pinned,
            "vendor_replies": vendor_replies, "status": live["status"]}


@app.route("/api/live/<int:live_id>/gifts", methods=["GET", "POST"])
def live_gifts_api(live_id):
    live = query_db("SELECT * FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"error": "Live session not found."}, 404
    if request.method == "POST":
        if not session.get("username"):
            return {"error": "Sign in to send a gift."}, 401
        if live["status"] != "live" or (parse_subscription_expiry(live.get("ends_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
            return {"error": "This live session has ended."}, 410
        sender = query_db("SELECT id,username,email FROM users WHERE username=?", (session["username"],), one=True)
        if not sender:
            return {"error": "Sign in again to continue."}, 401
        if int(sender["id"]) == int(live["vendor_id"]):
            return {"error": "You cannot send a gift to your own live session."}, 400
        data = request.get_json(silent=True) or {}
        try:
            amount = round(float(data.get("amount")), 2)
        except (TypeError, ValueError):
            return {"error": "Enter a valid gift amount in Ghana cedis."}, 400
        if not math.isfinite(amount) or amount < LIVE_GIFT_MIN_GHS or amount > LIVE_GIFT_MAX_GHS:
            return {"error": f"Gift amounts must be between GH₵{LIVE_GIFT_MIN_GHS:.2f} and GH₵{LIVE_GIFT_MAX_GHS:,.2f}."}, 400
        gift_type = str(data.get("gift_type") or "heart").lower()
        # "custom" is the free-amount option in the live room; it is not a
        # catalogue gift, so it used to be rejected with a 400.
        if gift_type != "custom" and gift_type not in LIVE_GIFT_TYPES:
            return {"error": "Choose one of the available gifts."}, 400
        amount_pesewas = int(round(amount * 100))
        reference = f"BIZLIVE-{live_id}-{uuid.uuid4().hex[:20].upper()}"
        created = datetime.now(timezone.utc).isoformat()
        query_db(
            """INSERT INTO live_gifts(reference,live_session_id,vendor_id,sender_id,sender_username,gift_type,amount_pesewas,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (reference, live_id, live["vendor_id"], sender["id"], sender["username"], gift_type, amount_pesewas, created),
        )
        # Wallet first: an internal transfer settles instantly and costs no gateway fee.
        wallet = _settle_live_gift_from_wallet(reference, live, sender, amount_pesewas, gift_type)
        if wallet.get("ok"):
            return wallet, 201

        # Not enough balance: recommend a top-up, keep card/MoMo as the fallback.
        shortfall = int(wallet.get("shortfall_pesewas") or 0)
        topup = {
            "needs_topup": True,
            "shortfall_ghs": round(shortfall / 100, 2),
            "topup_url": "/wallet",
            "message": "Top up your BizHub Wallet to send this gift instantly, or pay by card or MoMo.",
        }
        if not PAYSTACK_SECRET:
            query_db("UPDATE live_gifts SET status='failed' WHERE reference=? AND status='pending'", (reference,))
            return {**topup, "error": "Your wallet balance is too low and card payments are not configured yet."}, 402
        if not sender.get("email"):
            query_db("UPDATE live_gifts SET status='failed' WHERE reference=? AND status='pending'", (reference,))
            return {**topup, "error": "Add an email address to your BizHub account before paying by card."}, 400
        try:
            checkout = _paystack_api("POST", "/transaction/initialize", {
                "email": sender["email"], "amount": amount_pesewas, "currency": "GHS",
                "reference": reference,
                "callback_url": url_for("live_gift_callback", _external=True),
                "metadata": {"source": "bizhub_live_gift", "live_session_id": live_id,
                             "vendor_id": live["vendor_id"], "gift_type": gift_type,
                             "sender_id": sender["id"]},
            })
            authorization_url = checkout.get("authorization_url")
            if not authorization_url:
                raise RuntimeError("Paystack did not return a checkout link.")
            return {**topup, "checkout_url": authorization_url, "reference": reference}, 201
        except Exception as exc:
            query_db("UPDATE live_gifts SET status='failed' WHERE reference=? AND status='pending'", (reference,))
            logger.warning("Live gift checkout initialization failed: %s", exc)
            return {**topup, "error": "We could not start the gift payment. Please try again."}, 502
    after_id = max(0, request.args.get("after", 0, type=int))
    gifts = query_db(
        """SELECT id,sender_username,gift_type,amount_pesewas,created_at FROM live_gifts
        WHERE live_session_id=? AND status='completed' AND id>? ORDER BY id ASC LIMIT 50""",
        (live_id, after_id),
    ) or []
    total = query_db(
        "SELECT COALESCE(SUM(amount_pesewas),0) AS gross, COALESCE(SUM(vendor_share_pesewas),0) AS host_net, COUNT(*) AS count FROM live_gifts WHERE live_session_id=? AND status='completed'",
        (live_id,), one=True,
    ) or {"gross": 0, "host_net": 0, "count": 0}
    return {"gifts": gifts, "totals": {"gross_ghs": round(total["gross"] / 100, 2), "host_net_ghs": round(total["host_net"] / 100, 2), "count": total["count"]}}


@app.route("/api/live/<int:live_id>/reactions", methods=["GET", "POST"])
def live_reactions_api(live_id):
    live = query_db("SELECT id,status,ends_at,vendor_id FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not live:
        return {"error": "Live session not found."}, 404
    if request.method == "POST":
        if not session.get("username"):
            return {"error": "Sign in to react."}, 401
        if live["status"] != "live":
            return {"error": "This live session has ended."}, 410
        user = query_db("SELECT id FROM users WHERE username=?", (session["username"],), one=True)
        reaction = str((request.get_json(silent=True) or {}).get("reaction", "heart")).lower()
        if reaction not in {"heart", "clap", "wow", "fire"}:
            return {"error": "Unsupported reaction."}, 400
        now = datetime.now(timezone.utc)
        recent = query_db("SELECT id FROM live_reactions WHERE live_session_id=? AND user_id=? AND created_at>=? ORDER BY id DESC LIMIT 1", (live_id, user["id"], (now-timedelta(seconds=2)).isoformat()), one=True)
        if not recent:
            query_db("INSERT INTO live_reactions(live_session_id,user_id,reaction,created_at) VALUES (?,?,?,?)", (live_id,user["id"],reaction,now.isoformat()))
        return {"sent": True}
    after_id = max(0, request.args.get("after", 0, type=int))
    reactions = query_db("SELECT id,reaction FROM live_reactions WHERE live_session_id=? AND id>? ORDER BY id ASC LIMIT 100", (live_id,after_id)) or []
    return {"reactions": reactions}


@app.route("/api/live/<int:live_id>/comments/<int:comment_id>/pin", methods=["POST", "DELETE"])
def pin_live_comment(live_id, comment_id):
    vendor = _current_vendor_for_ai()
    live = query_db("SELECT * FROM live_sessions WHERE id=?", (live_id,), one=True)
    if not vendor or not live or int(live["vendor_id"]) != int(vendor["id"]):
        return {"error": "Only the live host can pin a question."}, 403
    if request.method == "DELETE":
        query_db("DELETE FROM live_pinned_comments WHERE live_session_id=?", (live_id,))
        return {"pinned": False}
    comment = query_db("SELECT id FROM live_comments WHERE id=? AND live_session_id=?", (comment_id,live_id), one=True)
    if not comment:
        return {"error": "Comment not found."}, 404
    query_db("""INSERT INTO live_pinned_comments(live_session_id,comment_id,pinned_by,pinned_at) VALUES (?,?,?,?)
        ON CONFLICT(live_session_id) DO UPDATE SET comment_id=excluded.comment_id,pinned_by=excluded.pinned_by,pinned_at=excluded.pinned_at""",
        (live_id,comment_id,vendor["id"],datetime.now(timezone.utc).isoformat()))
    return {"pinned": True}


@app.route("/api/sparks/<int:spark_id>", methods=["DELETE"])
def delete_spark(spark_id):
    """Allow only the vendor who published a Spark to remove it."""
    if not session.get("username"):
        return {"error": "Sign in to delete your Spark."}, 401
    owner = query_db("SELECT id FROM users WHERE username=?", (session["username"],), one=True)
    if not owner:
        return {"error": "Your account could not be verified."}, 401
    spark = query_db("SELECT id,vendor_id,media_url,media_type FROM sparks WHERE id=?", (spark_id,), one=True)
    if not spark:
        return {"error": "Spark not found. It may already have expired or been deleted."}, 404
    if int(spark["vendor_id"]) != int(owner["id"]):
        return {"error": "Only the vendor who published this Spark can delete it."}, 403
    query_db("DELETE FROM spark_of_week WHERE spark_id=?", (spark_id,))
    query_db("DELETE FROM sparks WHERE id=? AND vendor_id=?", (spark_id, owner["id"]))
    _delete_local_spark_url(spark.get("media_url"))
    if spark.get("media_type") == "video":
        _delete_cloudinary_video_url(spark.get("media_url"))
    elif spark.get("media_type") == "image":
        _delete_cloudinary_image_url(spark.get("media_url"))
    _spark_of_week_cache["expires"] = 0.0
    _spark_of_week_cache["winner"] = None
    return {"deleted": True, "id": spark_id}


@app.route("/api/sparks/<int:spark_id>/interactions", methods=["GET"])
def spark_interactions(spark_id):
    spark = query_db("SELECT s.id,s.vendor_id,s.expires_at FROM sparks s WHERE s.id=?", (spark_id,), one=True)
    if not spark:
        return {"error": "Spark not found."}, 404
    viewer = query_db("SELECT id FROM users WHERE username=?", (session.get("username"),), one=True) if session.get("username") else None
    stats = query_db("SELECT COUNT(*) AS count, MAX(CASE WHEN user_id=? THEN 1 ELSE 0 END) AS liked FROM spark_likes WHERE spark_id=?", (viewer["id"] if viewer else -1,spark_id), one=True) or {}
    comments = query_db("""SELECT c.id,c.username,c.body,c.parent_id,c.created_at,
        CASE WHEN c.user_id=? THEN 1 ELSE 0 END AS is_me
        FROM spark_comments c WHERE c.spark_id=? ORDER BY c.id ASC LIMIT 60""",
        (viewer["id"] if viewer else -1,spark_id)) or []
    like_total = int(stats.get("count") or 0)
    is_owner = bool(viewer and int(viewer["id"]) == int(spark["vendor_id"]))
    # Only the Spark's owner may see how many likes it has. Everyone else can
    # react, but the number stays private to the vendor.
    visible = like_total if is_owner else None

    # Hearts that landed in the last three seconds, so the owner's open Spark
    # can pop them on screen. Non-owners never receive this list.
    recent_hearts = []
    if is_owner:
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=3)).isoformat()
        try:
            recent_hearts = query_db(
                "SELECT l.created_at, u.username FROM spark_likes l "
                "LEFT JOIN users u ON u.id = l.user_id "
                "WHERE l.spark_id = ? AND l.created_at >= ? "
                "ORDER BY l.id DESC LIMIT 20",
                (spark_id, cutoff),
            ) or []
        except Exception:
            recent_hearts = []

    return {"like_count": visible, "likes": visible, "count": visible,
            "total": visible, "liked": bool(stats.get("liked")),
            "comments": comments, "is_owner": is_owner,
            "can_see_count": is_owner,
            "recent_hearts": [dict(r) for r in recent_hearts]}


@app.route("/api/sparks/<int:spark_id>/like", methods=["POST"])
def toggle_spark_like(spark_id):
    if not session.get("username"):
        return {"error": "Sign in to react to a Spark."}, 401
    spark = query_db("SELECT id,vendor_id,expires_at FROM sparks WHERE id=?", (spark_id,), one=True)
    viewer = query_db("SELECT id,username FROM users WHERE username=?", (session["username"],), one=True)
    if not spark or not viewer:
        return {"error": "Spark not found."}, 404
    if int(viewer["id"]) == int(spark["vendor_id"]):
        return {"error": "You can't like your own Spark.", "is_owner": True}, 403
    if (parse_subscription_expiry(spark.get("expires_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        return {"error": "This Spark has expired."}, 410
    existing = query_db("SELECT id FROM spark_likes WHERE spark_id=? AND user_id=?", (spark_id,viewer["id"]), one=True)
    if existing:
        query_db("DELETE FROM spark_likes WHERE spark_id=? AND user_id=?", (spark_id,viewer["id"]))
        liked = False
    else:
        query_db("INSERT INTO spark_likes(spark_id,user_id,created_at) VALUES (?,?,?)", (spark_id,viewer["id"],datetime.now(timezone.utc).isoformat()))
        liked = True
        if int(viewer["id"]) != int(spark["vendor_id"]):
            create_notification(spark["vendor_id"], "live", "Someone liked your Spark", f"@{viewer['username']} liked your Spark.", url_for("home", _anchor="bizhubSparksSection"))
    # The liker is never the owner (owners are blocked above), so the total
    # stays hidden here too. Only the owner's own view reveals it.
    return {"success": True, "liked": liked, "like_count": None,
            "likes": None, "count": None, "total": None,
            "can_see_count": False}


@app.route("/api/sparks/<int:spark_id>/comments", methods=["POST"])
def create_spark_comment(spark_id):
    if not session.get("username"):
        return {"error": "Sign in to comment on a Spark."}, 401
    spark = query_db("SELECT id,vendor_id,expires_at FROM sparks WHERE id=?", (spark_id,), one=True)
    user = query_db("SELECT id,username FROM users WHERE username=?", (session["username"],), one=True)
    if not spark or not user:
        return {"error": "Spark not found."}, 404
    if (parse_subscription_expiry(spark.get("expires_at")) or datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        return {"error": "This Spark has expired."}, 410
    data = request.get_json(silent=True) or {}
    body = data.get("body", "")
    body = body.strip() if isinstance(body, str) else ""
    if not body or len(body) > 500:
        return {"error": "Comments must be between 1 and 500 characters."}, 400
    try:
        moderation = _ai_review_moderation(body)
    except RuntimeError as exc:
        return {"error": str(exc)}, 503
    if not moderation["approved"]:
        return {"error": moderation.get("reason") or "This comment is not allowed."}, 400
    parent_id = data.get("parent_id")
    parent = None
    if parent_id is not None:
        try: parent_id = int(parent_id)
        except (TypeError, ValueError): return {"error": "Invalid reply target."}, 400
        if int(user["id"]) != int(spark["vendor_id"]):
            return {"error": "Only the Spark owner can reply to comments."}, 403
        parent = query_db("SELECT id,user_id FROM spark_comments WHERE id=? AND spark_id=? AND parent_id IS NULL", (parent_id,spark_id), one=True)
        if not parent:
            return {"error": "Comment to reply to was not found."}, 404
    now = datetime.now(timezone.utc).isoformat()
    query_db("INSERT INTO spark_comments(spark_id,user_id,username,body,parent_id,created_at) VALUES (?,?,?,?,?,?)", (spark_id,user["id"],user["username"],body,parent_id,now))
    comment = query_db("SELECT id FROM spark_comments WHERE spark_id=? AND user_id=? ORDER BY id DESC LIMIT 1", (spark_id,user["id"]), one=True)
    if parent:
        if int(parent["user_id"]) != int(user["id"]):
            create_notification(parent["user_id"], "live", "The business replied to your Spark comment", f"@{user['username']} replied: {body[:180]}", url_for("home", _anchor="bizhubSparksSection"))
    elif int(user["id"]) != int(spark["vendor_id"]):
        create_notification(spark["vendor_id"], "live", "New comment on your Spark", f"@{user['username']}: {body[:180]}", url_for("home", _anchor="bizhubSparksSection"))
    return {"posted": True, "comment_id": comment["id"]}, 201


@app.route("/api/sparks/<int:spark_id>/report", methods=["POST"])
def report_spark(spark_id):
    if not session.get("username"):
        return {"error": "Sign in to report a Spark."}, 401
    spark = query_db("SELECT s.id,u.id AS vendor_id,u.username,u.role FROM sparks s JOIN users u ON u.id=s.vendor_id WHERE s.id=?", (spark_id,), one=True)
    reporter = query_db("SELECT id FROM users WHERE username=?", (session["username"],), one=True)
    if not spark or not reporter or int(reporter["id"]) == int(spark["vendor_id"]):
        return {"error": "This Spark cannot be reported from your account."}, 400
    body = (request.get_json(silent=True) or {}).get("reason", "")
    body = body.strip() if isinstance(body, str) else ""
    if len(body) < 5 or len(body) > 500:
        return {"error": "Please provide a short reason (5–500 characters)."}, 400
    query_db("INSERT INTO reports(reporter_id,target_user_id,target_username,target_role,category,description,created_at) VALUES (?,?,?,?,?,?,?)", (reporter["id"],spark["vendor_id"],spark["username"],spark["role"],"Spark content",f"Spark #{spark_id}: {body}",datetime.now(timezone.utc).isoformat()))
    return {"reported": True}


@app.route("/api/listings/<int:product_id>/report", methods=["POST"])
def report_listing(product_id):
    """A buyer flags one listing. It lands in the admin review desk."""
    if not session.get("username"):
        return {"error": "Sign in to report a listing."}, 401
    product = query_db(
        "SELECT p.id, p.title, p.seller, u.id AS vendor_id, u.username, u.role "
        "FROM products p LEFT JOIN users u ON u.username = p.seller WHERE p.id = ?",
        (product_id,), one=True,
    )
    reporter = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not product or not reporter:
        return {"error": "This listing cannot be reported."}, 400
    if product.get("vendor_id") and int(reporter["id"]) == int(product["vendor_id"]):
        return {"error": "You cannot report your own listing."}, 400
    body = (request.get_json(silent=True) or {}).get("reason", "")
    body = body.strip() if isinstance(body, str) else ""
    if len(body) < 5 or len(body) > 500:
        return {"error": "Please provide a short reason (5–500 characters)."}, 400
    try:
        _core._ensure_listing_review_schema()
    except Exception:
        pass
    query_db(
        "INSERT INTO reports(reporter_id,target_user_id,target_username,target_role,category,"
        "description,created_at,product_id) VALUES (?,?,?,?,?,?,?,?)",
        (reporter["id"], product.get("vendor_id"),
         product.get("username") or product.get("seller") or "vendor",
         product.get("role") or "Vendor", "Listing",
         "Listing #%s (%s): %s" % (product_id, product.get("title") or "item", body),
         datetime.now(timezone.utc).isoformat(), product_id),
    )
    return {"reported": True}


@app.route("/api/sparks/upload", methods=["POST"])
def upload_spark_media():
    """Store Spark media on BizHub when Cloudinary is not configured."""
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor to upload Spark media."}, 401
    if not subscription_status(vendor)["is_super"]:
        return {"error": "Sparks are available to active Super vendors."}, 403
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return {"error": "Choose a photo or video to upload."}, 400
    extension = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if extension in SPARK_IMAGE_EXTENSIONS:
        resource_type, max_bytes = "image", SPARK_IMAGE_MAX_BYTES
    elif extension in SPARK_VIDEO_EXTENSIONS:
        resource_type, max_bytes = "video", SPARK_VIDEO_MAX_BYTES
    else:
        return {"error": "Sparks accept JPG, PNG, WEBP, GIF, MP4, WEBM, or MOV files."}, 400
    try:
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
    except (AttributeError, OSError):
        size = None
    if size is not None and size <= 0:
        return {"error": "That file is empty. Choose another one."}, 400
    if size is not None and size > max_bytes:
        return {"error": f"Spark {resource_type}s must be {max_bytes // (1024 * 1024)} MB or smaller."}, 400
    cloudinary_url = _cloudinary_upload_file(upload, f"bizhub/sparks/{vendor['id']}", resource_type)
    if cloudinary_url:
        return {
            "media_url": cloudinary_url,
            "media_type": resource_type,
            "storage": "cloudinary",
        }, 201
    folder = os.path.join(app.config["UPLOAD_FOLDER"], SPARK_UPLOAD_SUBDIR, str(vendor["id"]))
    os.makedirs(folder, exist_ok=True)
    filename = f"spark-{uuid.uuid4().hex}{extension}"
    destination = os.path.join(folder, filename)
    upload.save(destination)
    if os.path.getsize(destination) > max_bytes:
        os.remove(destination)
        return {"error": f"Spark {resource_type}s must be {max_bytes // (1024 * 1024)} MB or smaller."}, 400
    return {
        "media_url": f"/static/uploads/{SPARK_UPLOAD_SUBDIR}/{vendor['id']}/{filename}",
        "media_type": resource_type,
        "storage": "local",
    }, 201


@app.route("/api/sparks", methods=["GET", "POST"])
def sparks_api():
    if request.method == "GET":
        now_iso = datetime.now(timezone.utc).isoformat()
        sparks = query_db(
            """SELECT s.id, s.media_url, s.media_type, s.caption, s.text_background,
            s.text_color, s.created_at, s.expires_at,
            s.trim_start, s.trim_end,
            u.username, u.company_name, u.company_logo, u.role AS vendor_role,
            CASE WHEN u.username = ? THEN
                (SELECT COUNT(*) FROM spark_likes l WHERE l.spark_id = s.id)
            ELSE NULL END AS like_count
            FROM sparks s JOIN users u ON u.id=s.vendor_id
            WHERE s.expires_at>? AND COALESCE(u.account_status,'Active') NOT IN ('Suspended','Terminated')
            ORDER BY s.created_at DESC LIMIT 100""",
            (session.get("username") or "", now_iso),
        ) or []
        return {"sparks": sparks}
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor to publish a Spark."}, 401
    spark_block = active_publishing_block(vendor["id"], "spark")
    if spark_block:
        return {
            "error": publishing_block_message(spark_block, "spark"),
            "blocked": True,
            "reason": spark_block.get("reason") or "Policy violation",
        }, 403
    vendor_subscription = subscription_status(vendor)
    if not vendor_subscription["is_super"]:
        return {"error": "Sparks are available to active Super vendors."}, 403
    data = request.get_json(silent=True) or {}
    media_type = data.get("media_type")
    media_url = (data.get("media_url") or "").strip()
    caption = (data.get("caption") or "").strip()[:180]
    is_cloudinary_media = _is_vendor_cloudinary_spark_url(media_url, vendor["id"], media_type)
    is_local_media = _is_vendor_local_spark_url(media_url, vendor["id"], media_type)
    if media_type not in {"image", "video"} or not (is_cloudinary_media or is_local_media):
        return {"error": "Upload a valid Spark image or video through BizHub."}, 400
    try:
        trim_start = max(0.0, float(data.get("trim_start") or 0))
    except (TypeError, ValueError):
        trim_start = 0.0
    try:
        trim_end = float(data.get("trim_end")) if data.get("trim_end") is not None else None
    except (TypeError, ValueError):
        trim_end = None
    if trim_end is not None and trim_end <= trim_start:
        trim_end = None
    if media_type == "video" and is_cloudinary_media:
        # The browser already measured the clip, so trust that first. Asking
        # Cloudinary costs a blocking round-trip and frequently returns nothing
        # while the upload is still being processed, which stalled publishing.
        duration_seconds = None
        try:
            reported = data.get("duration")
            duration_seconds = float(reported) if reported is not None else None
        except (TypeError, ValueError):
            duration_seconds = None
        if duration_seconds is None:
            try:
                duration_seconds = _cloudinary_video_duration(media_url)
            except Exception:
                logger.warning("Could not verify uploaded Spark video duration for vendor %s", vendor["id"])
        if (duration_seconds is not None and
                (trim_start >= duration_seconds + 0.5 or
                 (trim_end is not None and trim_end > duration_seconds + 0.5))):
            return {"error": "The selected Spark trim range is outside the uploaded video."}, 400
        selected_end = trim_end if trim_end is not None else duration_seconds
        effective_duration = (
            min(selected_end, duration_seconds) - trim_start
            if selected_end is not None and duration_seconds is not None
            else (selected_end - trim_start if selected_end is not None else None)
        )
        if effective_duration is not None and effective_duration > 40:
            return {"error": "Spark videos must be 40 seconds or shorter."}, 400
    elif media_type == "video":
        try:
            duration_seconds = float(data.get("duration"))
        except (TypeError, ValueError):
            duration_seconds = None
        if (duration_seconds is not None and
                (trim_start >= duration_seconds + 0.5 or
                 (trim_end is not None and trim_end > duration_seconds + 0.5))):
            return {"error": "The selected Spark trim range is outside the uploaded video."}, 400
        selected_end = trim_end if trim_end is not None else duration_seconds
        effective_duration = (
            min(selected_end, duration_seconds) - trim_start
            if selected_end is not None and duration_seconds is not None
            else (selected_end - trim_start if selected_end is not None else None)
        )
        if effective_duration is not None and effective_duration > 40:
            return {"error": "Spark videos must be 40 seconds or shorter."}, 400
    if caption:
        try:
            moderation = _ai_review_moderation(caption)
        except Exception:
            # A moderation outage must never stop a seller publishing. The
            # caption still lands in the normal report/review queue.
            logger.warning("Spark caption moderation unavailable; publishing unreviewed", exc_info=True)
            moderation = {"approved": True}
        if not moderation.get("approved"):
            return {"error": moderation.get("reason") or "This Spark needs changes before publishing."}, 400
    created_at = datetime.now(timezone.utc)
    expires_at = created_at + timedelta(hours=SPARK_LIFETIME_HOURS)
    query_db(
        "INSERT INTO sparks(vendor_id,media_url,media_type,caption,created_at,expires_at,trim_start,trim_end) VALUES (?,?,?,?,?,?,?,?)",
        (vendor["id"], media_url, media_type, caption, created_at.isoformat(), expires_at.isoformat(), trim_start, trim_end),
    )
    spark = query_db(
        "SELECT id, expires_at FROM sparks WHERE vendor_id=? AND media_url=? AND created_at=? ORDER BY id DESC LIMIT 1",
        (vendor["id"], media_url, created_at.isoformat()), one=True,
    )
    return {"created": True, "id": spark["id"], "expires_at": spark["expires_at"]}, 201


@app.route("/api/sparks/text", methods=["POST"])
def publish_text_spark():
    username = session.get("username")
    if not username:
        return {"error": "Sign in to publish a text Spark."}, 401
    publisher = query_db("SELECT * FROM users WHERE username=?", (username,), one=True)
    if not publisher:
        return {"error": "Your account could not be verified."}, 401
    is_admin_publisher = bool(is_admin() and publisher.get("role") == "Admin")
    if not is_admin_publisher and publisher.get("role") not in {"Vendor", "Fast Food"}:
        return {"error": "Only vendors and BizHub admins can publish text Sparks."}, 403
    if not is_admin_publisher:
        spark_block = active_publishing_block(publisher["id"], "spark")
        if spark_block:
            return {
                "error": publishing_block_message(spark_block, "spark"),
                "blocked": True,
                "reason": spark_block.get("reason") or "Policy violation",
            }, 403
    if not is_admin_publisher and not subscription_status(publisher)["is_super"]:
        return {"error": "Sparks are available to active Super vendors."}, 403

    data = request.get_json(silent=True) or {}
    text = data.get("text")
    text = text.strip()[:180] if isinstance(text, str) else ""
    backgrounds = {"#111827", "#1D4ED8", "#7C3AED", "#DB2777", "#059669"}
    text_colors = {"#FFFFFF", "#38BDF8"}
    background = data.get("text_background")
    color = data.get("text_color")
    if not text:
        return {"error": "Write a message before publishing your text Spark."}, 400
    if background not in backgrounds or color not in text_colors:
        return {"error": "Choose one of the available background and text colours."}, 400
    try:
        moderation = _ai_review_moderation(text)
    except RuntimeError as exc:
        return {"error": str(exc)}, 503
    if not moderation["approved"]:
        return {"error": moderation.get("reason") or "This Spark needs changes before publishing."}, 400

    created_at = datetime.now(timezone.utc)
    expires_at = created_at + timedelta(hours=SPARK_LIFETIME_HOURS)
    query_db(
        """INSERT INTO sparks(vendor_id,media_url,media_type,caption,created_at,expires_at,
        text_background,text_color,is_official) VALUES (?,?,'text',?,?,?,?,?,?)""",
        (
            publisher["id"], "", text, created_at.isoformat(), expires_at.isoformat(),
            background, color, int(is_admin_publisher),
        ),
    )
    spark = query_db(
        "SELECT id, expires_at FROM sparks WHERE vendor_id=? AND media_type='text' "
        "AND created_at=? ORDER BY id DESC LIMIT 1",
        (publisher["id"], created_at.isoformat()),
        one=True,
    )
    _spark_of_week_cache["expires"] = 0.0
    _spark_of_week_cache["winner"] = None
    return {"created": True, "id": spark["id"], "expires_at": spark["expires_at"]}, 201


@app.route("/api/cloudinary/signature", methods=["POST"])
def cloudinary_product_upload_signature():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return {"error": "Sign in as a vendor to upload product images."}, 401
    config = _cloudinary_config()
    if not config:
        return {"error": "Cloudinary uploads are not configured."}, 503
    data = request.get_json(silent=True) or {}
    resource_type = data.get("resource_type", "image")
    purpose = data.get("purpose", "product")
    if resource_type not in {"image", "video"}:
        return {"error": "Unsupported Cloudinary media type."}, 400
    subscription = subscription_status(vendor)
    # Older clients send aliases ("replay", "live", "live-replay"). Normalise
    # them instead of rejecting the upload with "Unsupported upload purpose".
    purpose = str(purpose or "product").strip().lower().replace("-", "_")
    purpose = {
        "replay": "live_replay",
        "live": "live_replay",
        "live_replay": "live_replay",
        "spark": "spark",
        "sparks": "spark",
        "product": "product",
        "listing": "product",
    }.get(purpose, "product")
    if purpose == "spark" and not subscription["is_super"]:
        return {"error": "Sparks are available to active Super vendors."}, 403
    if purpose == "live_replay":
        if resource_type != "video":
            return {"error": "Live replays must be uploaded as video."}, 400
        live_id = data.get("live_id")
        try:
            live_id = int(live_id)
        except (TypeError, ValueError):
            return {"error": "The live session is invalid."}, 400
        live_row = query_db(
            "SELECT id, vendor_id FROM live_sessions WHERE id=?",
            (live_id,), one=True,
        )
        if not live_row or int(live_row["vendor_id"]) != int(vendor["id"]):
            return {"error": "You can only record your own live session."}, 403
    if purpose == "product" and resource_type == "video" and not subscription["is_premium"]:
        return {"error": "Upgrade to Premium Store to upload showcase videos."}, 403
    # Cloudinary rejects signed uploads when this timestamp is more than one hour old.
    # Generate it for every signature request and prevent proxies/browsers caching it.
    timestamp = int(datetime.now(timezone.utc).timestamp())
    logger.info("Cloudinary %s signature issued at %s (epoch=%s)", purpose,
                datetime.fromtimestamp(timestamp, timezone.utc).isoformat(), timestamp)
    folder_name = {"spark": "sparks", "live_replay": "live_replays"}.get(purpose, "products")
    folder = f"bizhub/{folder_name}/{vendor['id']}"
    params = {"folder": folder, "timestamp": timestamp}
    if purpose == "live_replay":
        params["public_id"] = f"live-{live_id}"
    try:
        from cloudinary.utils import api_sign_request
        signature = api_sign_request(params, config.api_secret)
    except ImportError:
        logger.exception("Cloudinary signing utilities are unavailable")
        return {"error": "Cloudinary uploads are temporarily unavailable."}, 503
    response = jsonify({
        "cloud_name": config.cloud_name,
        "api_key": config.api_key,
        "timestamp": timestamp,
        "folder": folder,
        "public_id": params.get("public_id", ""),
        "signature": signature,
        "resource_type": resource_type,
        "purpose": purpose,
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/api/listing-assist", methods=["POST"])
def ai_listing_assist():
    if not _current_vendor_for_ai():
        return {"error": "Sign in as a vendor to use listing assistance."}, 401
    if not GROQ_API_KEY:
        return {"error": "The BizHub AI engine is not configured. Add GROQ_API_KEY to the server environment."}, 503
    title = (request.form.get("title") or "").strip()[:160]
    category = (request.form.get("category") or "Other").strip()[:80]
    description = (request.form.get("description") or "").strip()[:2000]
    if not title:
        return {"error": "Enter a product title or meal name first."}, 400
    image = request.files.get("product_image")
    image_bytes = None
    mime_type = None
    if image and image.filename:
        image_bytes = image.stream.read(MAX_AI_IMAGE_BYTES + 1)
        mime_type = image.mimetype
        try:
            _listing_image_payload(image_bytes, mime_type)
        except ValueError as exc:
            return {"error": str(exc)}, 400
    try:
        result = _ai_listing_review(title, description, category, image_bytes, mime_type)
    except RuntimeError as exc:
        return {"error": str(exc)}, 503
    if not result["approved"]:
        return {
            "approved": False,
            "error": result["reason"] or "This listing needs changes before it can be published.",
        }, 422
    return {
        "approved": True,
        "description": result["description"],
        "category": result["category"],
        "tags": result["tags"],
    }


@app.route("/api/assistant/chat", methods=["POST"])
def bizhub_assistant_chat():
    """Live BizHub AI chat: answers immediately inside the widget."""
    if not GROQ_API_KEY:
        return {"error": "The BizHub AI engine is not configured. Add GROQ_API_KEY to the server environment."}, 503
    user = None
    if session.get("is_admin"):
        user = {
            "id": 0,
            "username": session.get("admin_username") or "Admin",
            "role": "Admin",
            "is_admin": True,
        }
    elif session.get("username"):
        user = query_db("SELECT id, username, role FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        # Guests can browse the marketplace and chat with BizHub AI.
        user = {"id": 0, "username": "guest", "role": "Customer"}
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message or len(message) > 1200:
        return {"error": "Enter a message of 1,200 characters or fewer."}, 400
    rate_key = user["username"] if user["id"] else "guest:" + (request.remote_addr or "unknown")
    if _assistant_rate_limited(rate_key):
        return {"error": "You have sent a lot of messages. Please wait a few minutes and try again."}, 429
    history = data.get("history")
    if not isinstance(history, list):
        history = []
    try:
        answer = _ai_assistant_chat(
            message,
            history,
            {"role": user["role"], "username": user["username"], "is_admin": bool(user.get("is_admin"))},
        )
    except RuntimeError as exc:
        return {"error": str(exc)}, 503
    return {"answer": _coerce_ai_text(answer), "suggestions": assistant_suggestions_for(user["role"])}


@app.route("/api/vendor-guide/chat", methods=["POST"])
def vendor_guide_chat():
    """BizHub AI inside the vendor guide — knows the guide, greets by name."""
    if "username" not in session:
        return {"error": "Sign in to chat with BizHub AI."}, 401
    user = query_db(
        "SELECT id, username, role, company_name FROM users WHERE username = ?",
        (session["username"],), one=True,
    )
    if not user:
        return {"error": "Signed-in user was not found."}, 401
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message or len(message) > 1200:
        return {"error": "Enter a message of 1,200 characters or fewer."}, 400
    if _assistant_rate_limited(user["username"]):
        return {"error": "You have sent a lot of messages. Please wait a few minutes and try again."}, 429
    display_name = (user.get("company_name") or user["username"]).strip()
    system_prompt = (
        "You are BizHub AI, the assistant built into the BizHub Market vendor guide. "
        f"You are talking to {display_name} (@{user['username']}), a {user['role']} on BizHub Market in Ghana. "
        "Always greet them by name in your first reply and say briefly how you can help with their store. "
        "Answer only from the guide below, in short practical steps a busy vendor can follow. "
        "If the question is outside the guide, or needs an account change, payment dispute, refund, suspension "
        "appeal or verification decision, say plainly that they should contact BizHub support and point them to "
        "Settings → Support or the Admin Desk. Never invent policies, fees, timelines or promises.\n\n"
        "VENDOR GUIDE:\n" + VENDOR_GUIDE_KNOWLEDGE
    )
    messages = [{"role": "system", "content": system_prompt}]
    history = data.get("history")
    if isinstance(history, list):
        for item in history[-8:]:
            if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
                messages.append({"role": item["role"], "content": str(item.get("content") or "")[:1200]})
    messages.append({"role": "user", "content": message})
    if not GROQ_API_KEY:
        return {
            "answer": f"Hi {display_name} 👋 BizHub AI is not switched on for this store yet. "
                      "Please contact BizHub support and the team will help you directly.",
            "vendor_name": display_name,
            "offline": True,
        }
    try:
        answer = _groq_chat(messages, max_tokens=520, temperature=0.3)
    except RuntimeError as exc:
        return {"error": str(exc)}, 503
    return {"answer": _coerce_ai_text(answer), "vendor_name": display_name}

def _groq_chat_stream(messages, model=None, json_mode=False, max_tokens=700, temperature=0.2, timeout=None):
    """Stream content chunks from the Groq chat-completions API."""
    import json
    import os
    import time

    import requests

    api_key = GROQ_API_KEY
    if not api_key:
        raise RuntimeError("The Groq API key is not configured.")

    model = model or os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # A 10-second connect budget was too tight for a mobile network: the TLS
    # handshake to api.groq.com timed out and the whole answer died with a raw
    # ReadTimeout. Give the handshake room, keep the read budget generous, and
    # retry the connection (never the stream, which would duplicate text).
    request_timeout = timeout if timeout is not None else (25, 120)
    response = None
    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                stream=True,
                timeout=request_timeout,
            )
            response.raise_for_status()
            break
        except requests.exceptions.HTTPError as exc:
            status = getattr(exc.response, "status_code", 0)
            if response is not None:
                response.close()
                response = None
            if status == 429:
                raise RuntimeError(
                    "BizHub AI is handling a lot of requests right now. "
                    "Please try again in a moment."
                ) from exc
            if status and status < 500:
                raise RuntimeError(
                    "BizHub AI could not answer that request. Please rephrase and try again."
                ) from exc
            last_error = exc
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            last_error = exc
            if response is not None:
                response.close()
                response = None
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    if response is None:
        raise RuntimeError(
            "BizHub AI could not reach the language service. "
            "Check the server's internet connection and try again."
        ) from last_error
    try:
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if content:
                yield content
    finally:
        response.close()

@app.route("/api/assistant/chat/stream", methods=["POST"])
def bizhub_assistant_chat_stream():
    """Server-Sent Events version of /api/assistant/chat.

    FIX (issue 4): streams the answer token by token so the BizHub AI panel
    renders live text instead of appearing all at once.
    """
    if not GROQ_API_KEY:
        return {"error": "The BizHub AI engine is not configured. Add GROQ_API_KEY to the server environment."}, 503
    user = None
    if session.get("is_admin"):
        user = {
            "id": 0,
            "username": session.get("admin_username") or "Admin",
            "role": "Admin",
            "is_admin": True,
        }
    elif session.get("username"):
        user = query_db("SELECT id, username, role FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        user = {"id": 0, "username": "guest", "role": "Customer"}
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message or len(message) > 1200:
        return {"error": "Enter a message of 1,200 characters or fewer."}, 400
    rate_key = user["username"] if user["id"] else "guest:" + (request.remote_addr or "unknown")
    if _assistant_rate_limited(rate_key):
        return {"error": "You have sent a lot of messages. Please wait a few minutes and try again."}, 429
    history = data.get("history")
    if not isinstance(history, list):
        history = []

    messages = [{"role": "system", "content": ASSISTANT_SYSTEM_PROMPT}]
    messages.append({
        "role": "system",
        "content": "Signed-in account: " + json.dumps({"role": user["role"], "username": user["username"], "is_admin": bool(user.get("is_admin"))})[:400],
    })
    if user.get("is_admin"):
        messages.append({
            "role": "system",
            "content": (
                "The current user is the BizHub administrator (@"
                + str(user.get("username") or "Admin")
                + "), the platform owner and operator. Treat them as staff, not a customer. "
                "You may discuss moderation, vendor verification, payouts, disputes, fraud checks, "
                "platform metrics and internal operations. Never tell them to contact support or "
                "Contact Us - they are the escalation point. Be direct, operational and specific."
            ),
        })
    try:
        snapshot = _bizhub_ai_live_snapshot(
            message,
            {"role": user["role"], "username": user["username"], "is_admin": bool(user.get("is_admin"))},
        )
        messages.append({
            "role": "system",
            "content": (
                "Live BizHub data, read-only and current. Use it to answer questions about users, "
                "vendors, orders, order items, payments, wallets, Hive balances, disputes, reports, "
                "verifications, sponsorships, Sparks and platform totals. Quote real figures, "
                "usernames and dates; never invent a record. "
                + json.dumps(snapshot, default=str)[:14000 if user.get("is_admin") else 9000]
            ),
        })
    except Exception:
        logger.exception("Could not build the BizHub AI live snapshot for the stream")
    for turn in history[-8:]:
        if not isinstance(turn, dict):
            continue
        role = "assistant" if str(turn.get("role")) == "assistant" else "user"
        text = str(turn.get("content") or "").strip()[:1200]
        if text:
            messages.append({"role": role, "content": text})
    messages.append({"role": "user", "content": message[:1200]})

    def generate():
        try:
            for piece in _groq_chat_stream(messages, model=None, json_mode=False, max_tokens=700, temperature=0.2, timeout=None):
                clean_piece = _coerce_ai_text(piece)
                if clean_piece:
                    yield "data: " + json.dumps({"delta": clean_piece}) + "\n\n"
        except RuntimeError as exc:
            yield "data: " + json.dumps({"error": str(exc)}) + "\n\n"
        except Exception:
            logger.exception("BizHub AI stream failed")
            yield "data: " + json.dumps({"error": "The answer was interrupted. Please try again."}) + "\n\n"
        yield "data: " + json.dumps({"done": True, "suggestions": assistant_suggestions_for(user["role"])}) + "\n\n"

    response = Response(generate(), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


@app.route("/api/assistant/triage", methods=["POST"])
def ai_marketplace_assistant():
    """Queue a support message for background AI triage.

    Used by the admin AI panel: messages are queued as background jobs and the
    drafted reply is surfaced to agents, so no request blocks on a model call.
    """
    if not GROQ_API_KEY:
        return {"error": "The BizHub AI engine is not configured. Add GROQ_API_KEY to the server environment."}, 503
    if "username" not in session:
        return {"error": "Sign in to send a support request."}, 401
    user = query_db("SELECT id, username, role FROM users WHERE username=?", (session["username"],), one=True)
    if not user:
        return {"error": "Signed-in user was not found."}, 401
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message or len(message) > 1200:
        return {"error": "Enter a message of 1,200 characters or fewer."}, 400
    recent = query_db(
        "SELECT COUNT(*) AS count FROM ai_jobs WHERE task_type = 'support_triage' AND created_at >= ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),),
        one=True,
    )
    if recent and int(recent["count"]) >= 20:
        return {"error": "Too many support requests right now. Please try again shortly."}, 429
    job_id = enqueue_ai_job(
        "support_triage",
        {"message": message, "context": {"role": user["role"], "username": user["username"]}},
        entity_type="user",
        entity_id=user["id"],
    )
    if not job_id:
        return {"error": "Could not queue the support request. Please try again."}, 503
    return {
        "queued": True,
        "job_id": job_id,
        "message": "Your request was queued for review. An agent will follow up.",
    }


@app.route("/api/vendor/listing-history")
def api_vendor_listing_history():
    """Listing history for the vendor profile History Log."""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return {"success": False, "error": "Vendor only"}, 403
    username = session.get("username")
    listings = _vendor_listing_history(username)
    return {
        "success": True,
        "summary": _vendor_listing_summary(listings),
        "listings": listings,
    }


@app.route("/api/vendors/<username>/profile-card")
def vendor_profile_card_data(username):
    vendor = query_db(
        """SELECT id, username, company_name, role, company_logo, business_location,
                  whatsapp_number, business_hours, is_verified_brand, plan,
                  trial_started_at, subscription_expires_at
           FROM users
           WHERE username = ? AND role IN ('Vendor', 'Fast Food')
             AND COALESCE(account_status, 'Active') NOT IN ('Suspended', 'Terminated')""",
        (username,),
        one=True,
    )
    if not vendor:
        return {"error": "This store or kitchen is not available."}, 404
    details = _business_hours_status(vendor.get("business_hours"))
    product_count = query_db(
        "SELECT COUNT(*) AS total FROM products WHERE seller = ?",
        (username,),
        one=True,
    ) or {"total": 0}
    current_user = query_db(
        "SELECT id, username FROM users WHERE username = ?",
        (session["username"],),
        one=True,
    ) if session.get("username") else None
    favorite = bool(
        current_user
        and current_user["id"] != vendor["id"]
        and query_db(
            "SELECT id FROM favorites WHERE customer_id = ? AND vendor_id = ?",
            (current_user["id"], vendor["id"]),
            one=True,
        )
    )
    return {
        "id": vendor["id"],
        "username": vendor["username"],
        "name": vendor.get("company_name") or vendor["username"],
        "role": vendor["role"],
        "location": vendor.get("business_location") or "Location not provided",
        "logo": media_url(vendor.get("company_logo")),
        "whatsapp": normalize_whatsapp_number(vendor.get("whatsapp_number")),
        "verified": bool(vendor.get("is_verified_brand")),
        "is_super": subscription_status(vendor)["is_super"],
        "is_open": details["is_open"],
        "has_hours": details["has_hours"],
        "status": details["status"],
        "delivery_note": details["delivery_note"],
        "next_open": details["next_open"],
        "working_hours": details["rows"],
        "today": details["day"],
        "item_count": product_count.get("total") or 0,
        "visit_url": url_for("vendor_profile", username=vendor["username"]),
        "favorite_url": url_for("toggle_favorite", username=vendor["username"]),
        "csrf_token": get_csrf_token(),
        "is_favorite": favorite,
        "is_owner": bool(current_user and current_user["id"] == vendor["id"]),
    }


@app.route("/api/delivery/board")
def api_delivery_board():
    """Live dispatch board feed — the page re-renders columns without a reload."""
    if session.get("role") != "Delivery Service":
        return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
    user = query_db("SELECT id FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    if not user:
        return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
    service = get_delivery_service(user["id"])
    snapshot = delivery_board_snapshot(service)
    return jsonify({
        "ok": True,
        "columns": snapshot["columns"],
        "next_stop": snapshot["next_stop"],
        "available": snapshot.get("available", False),
        "earnings": snapshot["earnings"],
        "stats": snapshot["stats"],
        "server_time": datetime.now(timezone.utc).strftime("%H:%M:%S"),
    })


@app.route("/api/delivery/requests/latest")
def api_latest_delivery_requests():
    if session.get("role") != "Delivery Service":
        return jsonify({"requests": [], "latest_id": 0})
    user = query_db("SELECT id FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    if not user:
        return jsonify({"requests": [], "latest_id": 0})
    service = get_delivery_service(user["id"])
    if not service:
        return jsonify({"requests": [], "latest_id": 0})
    since_id = request.args.get("since_id", type=int) or 0
    rows = query_db(
        """SELECT dr.*, u.username AS vendor_username, u.company_name AS vendor_company_name
        FROM delivery_requests dr JOIN users u ON u.id = dr.vendor_id
        WHERE dr.service_id = ? AND dr.id > ? ORDER BY dr.id ASC LIMIT 20""",
        (service["id"], since_id),
    ) or []
    latest = query_db("SELECT MAX(id) AS latest_id FROM delivery_requests WHERE service_id = ?", (service["id"],), one=True)
    urgency_labels = {"urgent": "Urgent (right now)", "hour": "In an hour time", "later": "Later in the day"}
    payload = []
    for row in rows:
        item = dict(row)
        try:
            item["created_label"] = datetime.fromisoformat(item.get("created_at")).strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError):
            item["created_label"] = item.get("created_at") or ""
        label = urgency_labels.get((item.get("urgency") or "urgent").lower(), "Urgent (right now)")
        if item.get("scheduled_for"):
            label += f" · {item['scheduled_for']}"
        item["urgency_label"] = label
        payload.append(item)
    return jsonify({
        "requests": payload,
        "latest_id": latest["latest_id"] if latest and latest["latest_id"] is not None else 0,
    })


@app.route("/api/check-username")
def api_check_username():
    """Streams asynchronous validation statuses back to the login view."""
    username = request.args.get("username", "").strip()
    if not username:
        return {"status": "empty", "message": ""}
    if len(username) < 3:
        return {"status": "short", "message": "⚠️ Handle must be at least 3 characters"}
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        return {"status": "invalid", "message": "⚠️ Use only alphanumeric characters, dots, or underscores"}
    # Database reference check
    user_exists = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
    if user_exists:
        return {"status": "taken", "message": f"❌ @{username} is already taken"}
    else:
        return {"status": "available", "message": f"✨ @{username} is available!"}


@app.route("/api/search-suggestions")
def api_search_suggestions():
    """🚀 SMART PREDICTIVE SEARCH AUTOCOMPLETE API: Streams real-time matching products, categories and stores."""
    query = request.args.get("q", "").strip().lower()
    if not query or len(query) < 2:
        return {"suggestions": []}
        
    pattern = f"%{query}%"
    suggestions_list = []

    # 1. Matching Marketplace Products & Items
    product_results = query_db("""
        SELECT id, title, price, seller, category, image_file, video_file
        FROM products
        WHERE COALESCE(status, 'Available') = 'Available'
          AND (lower(title) LIKE ? OR lower(category) LIKE ?)
        LIMIT 5
    """, (pattern, pattern)) or []

    for p in product_results:
        suggestions_list.append({
            "type": "product",
            "id": p["id"],
            "label": p["title"],
            "price": f"GHS {p['price']:.2f}" if p["price"] is not None else "",
            "seller": p["seller"],
            "category": p["category"] or "General",
            "image": p["image_file"] or ""
        })

    # 2. Matching Vendors, Fast Food Stores & Neighborhood Locations
    store_results = query_db("""
        SELECT DISTINCT 
            COALESCE(company_name, username) AS label,
            username,
            business_location AS location,
            role
        FROM users 
        WHERE COALESCE(account_status, 'Active') NOT IN ('Suspended', 'Terminated')
          AND role IN ('Vendor', 'Fast Food')
          AND (lower(company_name) LIKE ? OR lower(username) = ? OR lower(business_location) LIKE ?)
        LIMIT 4
    """, (pattern, query, pattern)) or []
    
    for r in store_results:
        suggestions_list.append({
            "type": "store",
            "label": r["label"],
            "username": r["username"],
            "location": r["location"] or "Ghana",
            "is_kitchen": r["role"] == "Fast Food"
        })
        
    return {"suggestions": suggestions_list}


@app.route("/api/bizrides/estimate", methods=["POST"])
def bizride_estimate():
    data = request.get_json()
    try:
        price, dist = calculate_bizride_price(float(data['pickup_lat']), float(data['pickup_lng']), float(data['drop_lat']), float(data['drop_lng']), data.get('vehicle_type','Moto'))
        return {"price": price, "distance_km": dist}
    except Exception as e:
        return {"error": str(e)}, 400


@app.route("/api/payment/alternatives")
def payment_alternatives():
    # Free alternative to Paystack (register button unresponsive)
    return {
        "paystack_issue": "Paystack register button unresponsive",
        "free_alternatives": [
            {
                "name": "Flutterwave",
                "type": "Free integration, no monthly fee",
                "ghana_support": "Yes - MoMo, Cards, Bank",
                "fees": "1.4% + GH₵0.50 per transaction, free setup",
                "url": "https://flutterwave.com/gh/",
                "recommended": True,
                "integration": "Flutterwave Inline JS - supports MoMo, Visa, Mastercard, Bank wallets"
            },
            {
                "name": "Hubtel (formerly SMSGH)",
                "type": "Ghanaian, free integration",
                "ghana_support": "Yes - All networks MoMo",
                "fees": "1% MoMo, 1.9% cards, free setup",
                "url": "https://hubtel.com/",
                "recommended": True,
                "integration": "Hubtel API - MoMo, Cards, Bank"
            },
            {
                "name": "MTN MoMo API Direct + Vodafone Cash + AirtelTigo",
                "type": "Completely free, direct telco",
                "ghana_support": "Yes - Direct MoMo",
                "fees": "Telco fees only (1% max), no gateway fee",
                "url": "https://momodeveloper.mtn.com/",
                "recommended": True,
                "integration": "MTN MoMo Collections API + card via Flutterwave"
            },
            {
                "name": "ExpressPay",
                "type": "Ghanaian, free integration",
                "ghana_support": "Yes",
                "fees": "1.5% per transaction",
                "url": "https://expresspaygh.com/",
                "recommended": False
            }
        ],
        "tozots_hive_recommendation": "Use Flutterwave + MTN MoMo Direct - Both free to integrate, no monthly fee, works like Paystack, supports MoMo, cards, bank wallets. This is what TOZOTS Hive uses for auto-deduct subscriptions (Meta AI style).",
        "fix_paystack": "Paystack register button unresponsive fix: Clear cache, try incognito, or use https://dashboard.paystack.com/#/signup directly, or use Paystack API keys without dashboard register"
    }

# ── Showcase media + universal listing edit ───────────────────────────────
from showcase_media import ensure_schema as _ensure_showcase_schema
from showcase_media import register_routes as _register_showcase_routes


def _showcase_vendor_id():
    username = session.get("username")
    if not username:
        return None
    row = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
    return row["id"] if row else None


def _showcase_save_upload(storage, product_id):
    import os
    import uuid
    from werkzeug.utils import secure_filename

    ext = os.path.splitext(secure_filename(storage.filename or ""))[1].lower() or ".jpg"
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        raise ValueError("Unsupported image type")
    name = f"showcase_{int(product_id)}_{uuid.uuid4().hex[:12]}{ext}"
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    storage.save(os.path.join(app.config["UPLOAD_FOLDER"], name))
    return f"/static/uploads/{name}"


def _showcase_login_required(view):
    """This build has no login_required helper — check the session directly."""
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        from flask import jsonify

        if not session.get("username"):
            return jsonify({"ok": False, "error": "Please sign in."}), 401
        return view(*args, **kwargs)

    return wrapped


try:
    _ensure_showcase_schema(open_db())
except Exception as _showcase_exc:  # pragma: no cover
    app.logger.warning("showcase schema not created: %s", _showcase_exc)

try:
    # query_db() commits non-SELECT statements in this build, so it serves as
    # both the reader and the writer.
    _register_showcase_routes(
        app,
        query_db,
        query_db,
        login_required=_showcase_login_required,
        vendor_id_for=_showcase_vendor_id,
        save_upload=_showcase_save_upload,
    )
except Exception:  # pragma: no cover
    # A silent warning here means every showcase upload 404s with no clue why.
    app.logger.exception("showcase routes FAILED to register — uploads will 404")

# ── Promo section analytics (views + clicks) ──────────────────────────────
from promo_tracking import ensure_schema as _ensure_promo_schema
from promo_tracking import register_routes as _register_promo_routes

try:
    _ensure_promo_schema(open_db())
except Exception as _promo_exc:  # pragma: no cover
    app.logger.warning("promo_events schema not created: %s", _promo_exc)

try:
    _register_promo_routes(app, query_db)
except Exception as _promo_exc:  # pragma: no cover
    app.logger.warning("promo tracking routes not registered: %s", _promo_exc)


# ── Live vendors (homepage LIVE pill) ─────────────────────────────────────
@app.route("/api/live/vendors")
def api_live_vendors():
    """Vendors currently broadcasting, for the homepage LIVE pill drawer."""
    from datetime import datetime, timedelta, timezone
    # A viewer counts as present if it checked in within the last two minutes.
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    try:
        rows = query_db(
            "SELECT l.id AS live_id, l.title, l.channel_name, l.started_at, "
            "u.username, u.company_name, u.company_logo, "
            "(SELECT COUNT(*) FROM live_viewers v "
            " WHERE v.live_session_id = l.id AND v.last_seen >= ?) AS viewers "
            "FROM live_sessions l LEFT JOIN users u ON u.id = l.vendor_id "
            "WHERE l.status = 'live' ORDER BY l.id DESC LIMIT 20",
            (cutoff,),
        ) or []
    except Exception:
        app.logger.exception("live vendor lookup failed")
        rows = []

    vendors = []
    for row in rows:
        row = dict(row)
        logo = str(row.get("company_logo") or "").strip()
        if logo and not logo.startswith(("http://", "https://", "/")):
            logo = "/static/uploads/" + logo
        live_id = row.get("live_id")
        try:
            url = url_for("live_room", live_id=live_id)
        except Exception:
            url = "/live/" + str(live_id or "")
        vendors.append({
            "id": live_id,
            "username": row.get("username") or "",
            "name": row.get("company_name") or row.get("username") or "Vendor",
            "logo": logo,
            "title": row.get("title") or "",
            "viewers": int(row.get("viewers") or 0),
            "url": url,
        })
    return jsonify({"count": len(vendors), "vendors": vendors})

@app.route("/api/notifications/details")
def notification_details_api():
    """The listing or Spark behind each recent notification, for the card view."""
    if not session.get("username"):
        return {"error": "Sign in to see your notifications."}, 401
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return {"error": "Sign in to see your notifications."}, 401
    try:
        rows = _core.notification_details(user["id"], limit=30)
    except Exception:
        return {"error": "Your notifications could not be loaded."}, 500
    return {"notifications": rows}