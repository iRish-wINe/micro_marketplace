"""Showcase media + universal listing edit for BizHub Market.

A listing keeps its original core media (the image or video the vendor
published). Vendors may attach a small number of extra showcase images that
appear as a swipeable gallery behind that core media.

Quota rule
----------
* listing already has an image or a video  -> 3 extra images
* listing has no media at all (common for fast-food vendors, where the image
  attachment is optional)                  -> 4 extra images

The quota is enforced here, server-side, so the UI hint can never be bypassed.

Integration
-----------
    from showcase_media import ensure_schema, register_routes

    ensure_schema(db, dialect)                      # inside schema.ensure_schema
    register_routes(app, query_db, execute_db,      # once, after app setup
                    login_required=login_required,
                    vendor_id_for=vendor_id_for,
                    save_upload=save_upload)

`save_upload(file_storage, product_id)` must persist the file and return a
public URL (Cloudinary or /static/uploads). Everything else is handled here.
"""

from __future__ import annotations

import re

SHOWCASE_TABLE = "product_media"

# Portable DDL: no SERIAL, no AUTOINCREMENT, no dialect-specific types.
SHOWCASE_DDL = f"""
CREATE TABLE IF NOT EXISTS {SHOWCASE_TABLE} (
    id INTEGER PRIMARY KEY,  -- SQLite auto-assigns; Postgres path below repairs it
    product_id INTEGER NOT NULL,
    media_url TEXT NOT NULL,
    media_kind TEXT NOT NULL DEFAULT 'image',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
)
"""

SHOWCASE_INDEX = (
    f"CREATE INDEX IF NOT EXISTS idx_{SHOWCASE_TABLE}_product "
    f"ON {SHOWCASE_TABLE} (product_id, position)"
)

QUOTA_WITH_MEDIA = 3
QUOTA_WITHOUT_MEDIA = 4

ALLOWED_KINDS = {"image", "video"}
_SAFE_URL = re.compile(r"^(https?://|/static/|/uploads/)")


def ensure_schema(db, dialect=None):
    """Create the showcase table. Safe to call on every boot."""
    try:
        from schema import adapt  # local import keeps this module standalone
    except Exception:  # pragma: no cover - schema module always present in app
        adapt = lambda sql, _dialect=None: sql  # noqa: E731
    for statement in (SHOWCASE_DDL, SHOWCASE_INDEX):
        db.execute(adapt(statement, dialect))
    try:
        db.commit()
    except Exception:
        pass


def quota_for(has_core_media):
    """Extra showcase images a listing may hold."""
    return QUOTA_WITH_MEDIA if has_core_media else QUOTA_WITHOUT_MEDIA


def has_core_media(product):
    """True when the listing already carries an image or a video."""
    if not product:
        return False
    image = (product.get("image_file") or "").strip()
    video = (product.get("video_file") or "").strip()
    placeholder = image == "fast-food-placeholder.svg"
    return bool(video) or bool(image and not placeholder)


def list_media(query_db, product_id):
    """Showcase media for a listing, in display order."""
    if not product_id:
        return []
    rows = query_db(
        f"SELECT id, product_id, media_url, media_kind, position, created_at "
        f"FROM {SHOWCASE_TABLE} WHERE product_id = ? ORDER BY position ASC, id ASC",
        (int(product_id),),
    ) or []
    return [dict(row) for row in rows]


def count_media(query_db, product_id):
    if not product_id:
        return 0
    row = query_db(
        f"SELECT COUNT(*) AS total FROM {SHOWCASE_TABLE} WHERE product_id = ?",
        (int(product_id),),
        one=True,
    )
    return int((row or {}).get("total") or 0)


def media_summary(query_db, product):
    """Everything a card needs to render the media indicator.

    ``total`` counts the core media plus the showcase images, which is the
    number of dashes shown on the card. ``remaining`` is what the vendor may
    still add.
    """
    product_id = (product or {}).get("id")
    core = has_core_media(product)
    extra = count_media(query_db, product_id)
    total = extra + (1 if core else 0)
    return {
        "core": core,
        "extra": extra,
        "total": total,
        "quota": quota_for(core),
        "remaining": max(0, quota_for(core) - extra),
        "scrollable": total > 1,
    }


def add_media(execute_db, query_db, product, media_url, media_kind="image"):
    """Attach one showcase image, enforcing the quota. Returns (ok, message)."""
    if not product:
        return False, "Listing not found."
    url = (media_url or "").strip()
    if not url or not _SAFE_URL.match(url):
        return False, "That media URL is not allowed."
    kind = (media_kind or "image").strip().lower()
    if kind not in ALLOWED_KINDS:
        return False, "Unsupported media type."

    core = has_core_media(product)
    quota = quota_for(core)
    used = count_media(query_db, product.get("id"))
    if used >= quota:
        return False, (
            f"This listing already has {used} showcase image"
            f"{'s' if used != 1 else ''}. The limit is {quota}."
        )

    from datetime import datetime, timezone

    # Postgres does not auto-generate an INTEGER PRIMARY KEY the way SQLite
    # does, so the id is assigned explicitly. Without this the insert fails
    # with: null value in column "id" violates not-null constraint.
    try:
        _row = query_db(
            f"SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM {SHOWCASE_TABLE}", one=True
        )
        next_id = int(_row["next_id"]) if _row else 1
    except Exception:
        next_id = 1
    execute_db(
        f"INSERT INTO {SHOWCASE_TABLE} "
        f"(id, product_id, media_url, media_kind, position, created_at) "
        f"VALUES (?, ?, ?, ?, ?, ?)",
        (next_id, int(product["id"]), url, kind, used, datetime.now(timezone.utc).isoformat()),
    )
    return True, f"Added. {quota - used - 1} slot(s) left."


def delete_media(execute_db, query_db, product_id, media_id):
    """Remove one showcase image and close the gap in the ordering."""
    execute_db(
        f"DELETE FROM {SHOWCASE_TABLE} WHERE id = ? AND product_id = ?",
        (int(media_id), int(product_id)),
    )
    rows = list_media(query_db, product_id)
    for index, row in enumerate(rows):
        if row["position"] != index:
            execute_db(
                f"UPDATE {SHOWCASE_TABLE} SET position = ? WHERE id = ?",
                (index, row["id"]),
            )
    return True


EDITABLE_FIELDS = (
    "title",
    "description",
    "price",
    "category",
    "stock_quantity",
    "location",
    "menu_type",
    "served_with",
)


def apply_listing_edit(execute_db, product_id, payload):
    """Update the shared listing row every surface reads from.

    Because vendor profile, homepage strip, Today's Deals, product details and
    the featured page all read the same ``products`` row, one write here is
    reflected everywhere — no per-surface syncing required.
    """
    updates, values = [], []
    for field in EDITABLE_FIELDS:
        if field not in payload:
            continue
        value = payload.get(field)
        if field in ("price", "stock_quantity"):
            try:
                value = float(value) if field == "price" else int(value)
            except (TypeError, ValueError):
                continue
            if value < 0:
                continue
        else:
            value = (value or "").strip()
            if field == "title" and not value:
                continue
        updates.append(f"{field} = ?")
        values.append(value)

    if not updates:
        return False, "Nothing to update."

    values.append(int(product_id))
    execute_db(
        f"UPDATE products SET {', '.join(updates)} WHERE id = ?",
        tuple(values),
    )
    return True, "Listing updated everywhere."


def register_routes(app, query_db, execute_db, login_required, vendor_id_for, save_upload):
    """Wire the showcase + edit endpoints onto the Flask app."""
    from flask import jsonify, request

    def _owned(product_id):
        row = query_db(
            "SELECT * FROM products WHERE id = ?", (int(product_id),), one=True
        )
        if not row:
            return None
        product = dict(row)
        viewer_id = int(vendor_id_for() or 0)
        if not viewer_id:
            return None
        # `products` identifies its owner by `seller` (a username); some builds
        # also carry vendor_id. Reading only vendor_id made every upload 404
        # with "Listing not found" because that column does not exist here.
        owner_id = int(product.get("vendor_id") or 0)
        if not owner_id:
            seller = str(product.get("seller") or "").strip()
            if seller:
                owner = query_db(
                    "SELECT id FROM users WHERE username = ?", (seller,), one=True
                )
                owner_id = int(owner["id"]) if owner else 0
        if owner_id != viewer_id:
            return None
        return product

    @app.route("/vendor/listings/<int:product_id>/showcase", methods=["POST"])
    @login_required
    def add_showcase_media(product_id):
        product = _owned(product_id)
        if not product:
            return jsonify({"ok": False, "error": "Listing not found."}), 404

        files = request.files.getlist("media") or []
        if not files:
            return jsonify({"ok": False, "error": "No file received."}), 400

        added, errors = 0, []
        for storage in files:
            if not storage or not storage.filename:
                continue
            url = save_upload(storage, product_id)
            ok, message = add_media(execute_db, query_db, product, url, "image")
            if ok:
                added += 1
            else:
                errors.append(message)
                break

        summary = media_summary(query_db, product)
        return jsonify({
            "ok": added > 0,
            "added": added,
            "errors": errors,
            "summary": summary,
            "media": list_media(query_db, product_id),
        })

    @app.route(
        "/vendor/listings/<int:product_id>/showcase/<int:media_id>/delete",
        methods=["POST"],
    )
    @login_required
    def remove_showcase_media(product_id, media_id):
        product = _owned(product_id)
        if not product:
            return jsonify({"ok": False, "error": "Listing not found."}), 404
        delete_media(execute_db, query_db, product_id, media_id)
        return jsonify({
            "ok": True,
            "summary": media_summary(query_db, product),
            "media": list_media(query_db, product_id),
        })

    @app.route("/vendor/listings/<int:product_id>/edit", methods=["POST"])
    @login_required
    def edit_listing(product_id):
        product = _owned(product_id)
        if not product:
            return jsonify({"ok": False, "error": "Listing not found."}), 404
        payload = request.get_json(silent=True) or request.form.to_dict()
        ok, message = apply_listing_edit(execute_db, product_id, payload)
        return jsonify({"ok": ok, "message": message}), (200 if ok else 400)

    return app