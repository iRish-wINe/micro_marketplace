"""BizHub Market - cart, checkout, orders and coupons routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
import hashlib
import json
import os
import re
import secrets

from io import BytesIO

from flask import jsonify, send_file, abort

from core import *  # noqa: F401,F403
import core as _core

# Tolerant binding: a core.py from a different build may not expose every
# helper. A hard "from core import (...)" raised ImportError and stopped the
# whole app from booting, so each name is bound individually instead.
_MISSING_CORE_NAMES = []
for _name in (
    "_ai_review_moderation",
    "_cart_notes",
    "_cart_seller_payload",
    "_cart_units",
    "_charge_gift_wrap_from_wallet",
    "_clean_serving_note",
    "_cloudinary_upload_file",
    "_credit_referral_reward",
    "_drop_cart_note",
    "_ensure_gift_table",
    "_ensure_referral_table",
    "_gift_for_order",
    "_gift_unbox_url",
    "_groq_chat",
    "_mark_gift_wrap_paid",
    "_mask_account",
    "_momo_network_label",
    "_normalise_cart",
    "_notify_gift_receiver",
    "_notify_gift_wrap_paid",
    "_notify_vendor_gift_order",
    "_notify_vendor_order_paid",
    "_order_deep_link",
    "_paystack_api",
    "_platform_fee_minor",
    "_post_gift_wrap_fee_to_ledger",
    "_prune_cart",
    "_record_gift_wrap_payment",
    "_redeem_order_coupon",
    "_save_order_gift",
    "_seller_whatsapp_message",
    "_set_cart_note",
    "_wants_json_response",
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


def _route_if_free(rule, endpoint, **options):
    """Register a rule only when no other module already claimed the endpoint.

    core.py used to register /orders/<id>/pay-wallet and /orders/<id>/refund as
    compatibility shims. When both modules ran, Flask aborted at import time
    with "View function mapping is overwriting an existing endpoint function".
    Keeping the registration conditional makes the import order irrelevant.
    """
    def decorator(view_func):
        if endpoint not in app.view_functions:
            app.add_url_rule(rule, endpoint=endpoint, view_func=view_func, **options)
        return view_func
    return decorator


@app.route("/add-to-cart/<int:product_id>", methods=["POST"])
def add_to_cart(product_id):
    # Re-adds from cart history send the buyer back to the cart so the reason is visible there.
    return_to = (request.form.get("return_to") or "").strip().lower()
    back_endpoint = "cart_page" if return_to == "cart" else "home"

    def wants_json():
        return (request.headers.get("X-Requested-With") == "XMLHttpRequest"
                or "application/json" in (request.headers.get("Accept") or ""))

    def cart_add_failure(message):
        # AJAX callers stay on the page they are on and show the reason inline.
        if wants_json():
            return {"success": False, "error": message}, 200
        if back_endpoint == "cart_page":
            return redirect(url_for("cart_page", cart_error=message))
        return redirect(url_for("home", listing_error=message))

    product = query_db("SELECT id, stock_quantity, status, category, title, seller, price FROM products WHERE id = ?", (product_id,), one=True)
    if not product:
        return cart_add_failure("That item is no longer in the catalogue.")

    # A seller can never buy from their own store. Blocking it here keeps the
    # cart, the checkout and the vendor's own order list honest.
    if session.get("username") and str(product.get("seller") or "") == session["username"]:
        return cart_add_failure("This is your own listing — sellers can't buy their own items.")

    is_food = bool(product.get("category") == "Fast Food")

    if is_food:
        # Meals are made to order, so stock is not tracked — only an explicit Sold status blocks them.
        if product.get("status") == "Sold":
            return cart_add_failure(f"{product['title']} is no longer available.")
    elif int(product.get("stock_quantity") or 0) < 1 or product.get("status") == "Sold":
        return cart_add_failure(f"{product['title']} is sold out.")
    
    try:
        requested_qty = int(request.form.get("quantity", 1) or 1)
    except:
        requested_qty = 1
    if requested_qty < 1:
        requested_qty = 1
    if not is_food: 
        requested_qty = min(requested_qty, 99)
    else:
        requested_qty = min(requested_qty, 999)
        
    cart = _normalise_cart(session.get("cart") or {})

    # Resolve the signed-in buyer once; guests have no profile row.
    user = None
    if session.get("username"):
        user = query_db(
            "SELECT id, delivery_region, delivery_town, business_location FROM users WHERE username = ?",
            (session["username"],), one=True,
        )

    key = str(product_id)
    current = int(cart.get(key, 0) or 0)
    
    if not is_food:
        # Race safe check with latest DB value
        latest = query_db("SELECT stock_quantity FROM products WHERE id = ?", (product_id,), one=True)
        latest_stock = int(latest["stock_quantity"] or 0) if latest else 0
        if (current + requested_qty) > latest_stock:
            if latest_stock < 1:
                return cart_add_failure(f"{product['title']} just sold out.")
            return cart_add_failure(f"Only {latest_stock} left of {product['title']}. You already have {current} in your cart.")
        
    cart[key] = current + requested_qty
    session["cart"] = cart
    session.modified = True
    serving_note = _clean_serving_note(request.form.get("serving_note"))
    if serving_note:
        _set_cart_note(product_id, serving_note)
    # Cart history is written when the order is paid, not when an item is
    # added: an item only becomes "history" once it has been bought. A re-add
    # still records its lock so the button stays closed until payment.
    if user:
        _record_cart_history(
            user["id"], product, requested_qty, cart[key],
            is_readd=(request.form.get("readd") == "1"),
        )
    # AJAX Amazon-like support - return JSON if X-Requested-With
    if wants_json():
        cart_count = _cart_units(cart)
        unit_price = float(product.get("price") or 0)
        try:
            now_iso = promotion_now_iso().replace("T", " ")
            promo = query_db(
                "SELECT promo_price, main_price, discount FROM promotions WHERE product_id = ? AND active=1 "
                "AND replace(starts_at,'T',' ') <= ? AND replace(ends_at,'T',' ') >= ?",
                (product_id, now_iso, now_iso), one=True,
            )
            if promo:
                if promo.get("promo_price") is not None:
                    unit_price = float(promo["promo_price"])
                elif promo.get("main_price") is not None and promo.get("discount") is not None:
                    unit_price = max(0.0, float(promo["main_price"]) * (1 - float(promo["discount"]) / 100))
        except Exception:
            logger.exception("add_to_cart promo lookup failed")
        return {
            "success": True,
            "cart_count": cart_count,
            "product_id": product_id,
            "title": product.get("title"),
            "seller": product.get("seller"),
            "quantity": cart[key],
            "unit_price": round(unit_price, 2),
            "line_total": round(unit_price * cart[key], 2),
            "was_in_cart": current > 0,
        }
    if back_endpoint == "cart_page":
        return redirect(url_for("cart_page", cart_added="1"))
    return redirect(url_for("home", cart_added="1"))


@app.route("/add_to_cart", methods=["POST"])
@app.route("/add_to_cart/<int:product_id>", methods=["POST"])
@app.route("/cart/add", methods=["POST"])
def add_to_cart_alias(product_id=None):
    """AJAX alias for adding a product to the cart."""
    from flask import jsonify
    wants_json = (
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
    )
    if not wants_json:
        # A plain HTML form posted here used to receive raw JSON, so the buyer
        # saw a wall of text instead of their cart. Hand it to the normal
        # add-to-cart flow, which redirects back to a real page.
        if product_id is None:
            try:
                product_id = int(request.form.get("product_id") or request.form.get("id") or 0)
            except (TypeError, ValueError):
                product_id = 0
        if not product_id:
            return redirect(url_for("cart_page"))
        return add_to_cart(product_id)
    try:
        if request.is_json:
            data = request.get_json() or {}
            if product_id is None:
                product_id = data.get("product_id") or data.get("id")
            qty = int(data.get("quantity") or data.get("qty") or 1)
        else:
            if product_id is None:
                product_id = (request.form.get("product_id") or request.form.get("id")
                              or request.args.get("product_id") or request.args.get("id"))
            qty = int(request.form.get("quantity") or request.form.get("qty")
                      or request.args.get("quantity") or 1)
        if not product_id:
            return jsonify({"success": False, "error": "no product_id"}), 400
        try:
            product_id = int(product_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "invalid id"}), 400
        product = query_db(
            "SELECT id, stock_quantity, status, category, title, seller, price FROM products WHERE id = ?",
            (product_id,), one=True,
        )
        if not product:
            return jsonify({"success": False, "error": "product not found"}), 404
        if session.get("username") and str(product.get("seller") or "") == session["username"]:
            return jsonify({"success": False, "error": "This is your own listing — sellers can't buy their own items."}), 400
        is_food = product.get("category") == "Fast Food"
        if not is_food and (int(product.get("stock_quantity") or 0) < 1 or product.get("status") == "Sold"):
            return jsonify({"success": False, "error": "sold out"}), 400
        qty = max(1, min(qty, 999 if is_food else 99))
        cart = _normalise_cart(session.get("cart") or {})
        key = str(product_id)
        current = int(cart.get(key, 0) or 0)
        if not is_food:
            latest = query_db("SELECT stock_quantity FROM products WHERE id = ?", (product_id,), one=True)
            latest_stock = int(latest["stock_quantity"] or 0) if latest else 0
            if current + qty > latest_stock:
                return jsonify({"success": False, "error": f"Only {latest_stock} available"}), 400
        cart[key] = current + qty
        session["cart"] = cart
        session.modified = True
        serving_note = _clean_serving_note(
            (data.get("serving_note") if request.is_json else request.form.get("serving_note"))
        )
        if serving_note:
            _set_cart_note(product_id, serving_note)
        # Cart history is written when the order is paid, not when an item is
        # added: an item only becomes "history" once it has been bought. A
        # re-add still records its lock so the button stays closed until payment.
        if session.get("username"):
            user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
            if user:
                _record_cart_history(
                    user["id"], product, qty, cart[key],
                    is_readd=(request.form.get("readd") == "1" or (request.is_json and (data or {}).get("readd"))),
                )
        cart_count = _cart_units(cart)
        return jsonify({"success": True, "cart_count": cart_count, "product_id": product_id,
                        "title": product.get("title"), "quantity": cart[key], "added": qty})
    except Exception as exc:
        logger.exception("add_to_cart_alias failed")
        return jsonify({"success": False, "error": str(exc)}), 500


@app.route("/heart-product/<int:product_id>", methods=["POST"])
def heart_product(product_id):
    """Etsy/Amazon style heart - general vendors only, not own vendor, notifies owner via in-app + push"""
    if "username" not in session:
        return {"success": False, "error": "Login required"}, 401
    customer = query_db("SELECT id, username FROM users WHERE username = ?", (session["username"],), one=True)
    if not customer:
        return {"success": False, "error": "User not found"}, 401
    product = query_db("SELECT id, seller, title, category FROM products WHERE id = ?", (product_id,), one=True)
    if not product:
        return {"success": False, "error": "Product not found"}, 404
    # Only general vendors - not fast food
    if product.get("category") == "Fast Food":
        return {"success": False, "error": "Hearts only for general vendors"}, 400
    # Not visible to own vendor
    if product.get("seller") == session.get("username"):
        return {"success": False, "error": "Cannot heart own product"}, 400
    vendor = query_db("SELECT id, username FROM users WHERE username = ?", (product["seller"],), one=True)
    if not vendor:
        return {"success": False, "error": "Vendor not found"}, 404
    # Check if already hearted
    existing = query_db("SELECT id FROM product_hearts WHERE product_id = ? AND customer_id = ?", (product_id, customer["id"]), one=True)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if existing:
        # Unheart
        query_db("DELETE FROM product_hearts WHERE id = ?", (existing["id"],))
        heart_count = query_db("SELECT COUNT(*) as c FROM product_hearts WHERE product_id = ?", (product_id,), one=True)
        return {"success": True, "hearted": False, "heart_count": heart_count["c"] if heart_count else 0}
    else:
        # Heart it
        try:
            query_db(
                "INSERT INTO product_hearts (product_id, customer_id, customer_username, vendor_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (product_id, customer["id"], customer["username"], vendor["id"], __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat())
            )
        except Exception as e:
            # Already exists race
            pass
        # Create vendor notification - in-app + phone push
        now_iso = __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()
        try:
            query_db(
                "INSERT INTO vendor_notifications (vendor_id, order_id, product_id, customer_username, item_name, price, location, message, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (vendor["id"], 0, product_id, customer["username"], product["title"], 0.0, "", f"❤️ @{customer['username']} hearted your product '{product['title']}' - general vendor listing (Etsy/Amazon style)", 0, now_iso)
            )
        except Exception as e:
            logger.exception("Vendor notification insert failed")
        try:
            # Correct schema: recipient_id, notification_type, title, message, link, is_read, created_at
            query_db(
                "INSERT INTO notifications (recipient_id, notification_type, title, message, link, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (vendor["id"], "product_heart", "❤️ New Heart on your product", f"@{customer['username']} hearted your product '{product['title']}' ", f"/vendor/{product['seller']}", 0, now_iso)
            )
        except Exception as e:
            logger.exception("Notification insert failed")
        # Web push notification
        try:
            from push_notifications import send_push_to_user
            send_push_to_user(vendor["id"], f"❤️ @{customer['username']} hearted your product", f"'{product['title']}' got a heart!")
        except:
            # Fallback: try vapid push via existing function
            try:
                query_db("SELECT push_subscription FROM users WHERE id = ?", (vendor["id"],))
            except:
                pass
        # Push notification via web push - try to trigger
        try:
            from push_notifications import send_push_to_user
            send_push_to_user(vendor["id"], f"❤️ @{customer['username']} hearted your product", f"'{product['title']}' got a heart!")
        except:
            pass
        heart_count = query_db("SELECT COUNT(*) as c FROM product_hearts WHERE product_id = ?", (product_id,), one=True)
        return {"success": True, "hearted": True, "heart_count": heart_count["c"] if heart_count else 1}


@app.route("/cart/location", methods=["POST"])
def save_cart_location():
    """Buyer delivery area for the cart.

    Members start from their profile location, guests have none, so both can
    set or override the area here before the vendor coverage check runs.

    This route used to be missing: the decorator had been attached to the
    _gift_whatsapp_line helper instead, so posting the delivery-area form
    returned a stray WhatsApp string and the cart never learned the buyer's
    location.
    """
    payload = request.get_json(silent=True) or {}
    region = (request.form.get("cart_region") or payload.get("cart_region") or "").strip()
    town = (request.form.get("cart_town") or payload.get("cart_town") or "").strip()
    if region and region not in GHANA_REGIONS:
        region = ""
    if town and region and town not in towns_for(region):
        town = ""
    if region or town:
        session["cart_region"] = region
        session["cart_town"] = town
    else:
        session.pop("cart_region", None)
        session.pop("cart_town", None)
    session.modified = True
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in (request.headers.get("Accept") or "")
        or bool(payload)
    )
    if wants_json:
        return jsonify({
            "success": True,
            "cart_region": session.get("cart_region") or "",
            "cart_town": session.get("cart_town") or "",
            "label": ", ".join(
                part for part in (session.get("cart_town"), session.get("cart_region")) if part
            ) or "your location",
        })
    return redirect(url_for("cart_page"))


@app.route("/cart/delivery-address", methods=["POST"])
def save_cart_delivery_address():
    """Remember the buyer's exact address once, so every vendor reuses it."""
    payload = request.get_json(silent=True) or request.form
    address = (payload.get("delivery_address") or "").strip()[:500]
    if address:
        session["cart_address"] = address
        try:
            lat = payload.get("delivery_latitude")
            lng = payload.get("delivery_longitude")
            session["cart_lat"] = float(lat) if lat not in (None, "", "None") else None
            session["cart_lng"] = float(lng) if lng not in (None, "", "None") else None
        except (TypeError, ValueError):
            pass
    else:
        session.pop("cart_address", None)
        session.pop("cart_lat", None)
        session.pop("cart_lng", None)
    session.modified = True
    return jsonify({"success": True, "delivery_address": session.get("cart_address") or ""})


def _region_town_from_address(address):
    """Best-effort region/town for a typed delivery address.

    The cart no longer asks the buyer to pick a region and town, so the
    coverage check reads them from the address they entered at the map /
    Places field. A town name found in the text wins; the region is the one
    that town belongs to.
    """
    text = (address or "").strip().lower()
    if not text:
        return "", ""
    for region in GHANA_REGIONS:
        for town in towns_for(region):
            if town and town.lower() in text:
                return region, town
    for region in GHANA_REGIONS:
        if region and region.lower() in text:
            return region, ""
    return "", ""


@app.route("/cart/check-coverage", methods=["POST"])
def cart_check_coverage():
    """Return one coverage verdict per seller for the entered address.

    Called as the buyer types/selects their delivery address so the
    out-of-coverage warning appears right there, and the continue-to-order
    button can be disabled before they submit.
    """
    payload = request.get_json(silent=True) or request.form
    address = (payload.get("delivery_address") or "").strip()
    region, town = _region_town_from_address(address)
    if region or town:
        session["cart_region"] = region
        session["cart_town"] = town
        session.modified = True
    cart = _normalise_cart(session.get("cart") or {})
    ids = [int(k) for k in cart.keys() if str(k).isdigit()]
    sellers = []
    if ids:
        placeholders = ",".join("?" for _ in ids)
        rows = query_db(
            f"SELECT DISTINCT seller FROM products WHERE id IN ({placeholders})", ids
        ) or []
        for row in rows:
            seller_name = row["seller"]
            seller_row = query_db(
                "SELECT * FROM users WHERE username = ?", (seller_name,), one=True
            )
            serves = vendor_serves(seller_row, region, town) if seller_row else True
            sellers.append({
                "seller": seller_name,
                "serves": bool(serves),
                "store": (seller_row or {}).get("company_name") or seller_name,
            })
    blocked = [s for s in sellers if not s["serves"]]
    return jsonify({
        "success": True,
        "region": region,
        "town": town,
        "sellers": sellers,
        "blocked": blocked,
        "can_order": not blocked,
        "message": (
            "This seller does not take orders from your location."
            if blocked else ""
        ),
    })


@app.route("/api/bh/cart", methods=["GET"], endpoint="bh_cart_api")
def bh_cart_api():
    """Return the session cart in the shape used by the shared cart drawer."""
    cart = _normalise_cart(session.get("cart") or {})
    ids = []
    for key in cart:
        try:
            product_id = int(key)
        except (TypeError, ValueError):
            continue
        if product_id > 0:
            ids.append(product_id)
    if not ids:
        if cart:
            session["cart"] = {}
            session.modified = True
        return jsonify({"ok": True, "cart": {"count": 0, "subtotal": 0, "lines": []}})

    placeholders = ",".join("?" for _ in ids)
    products = query_db(
        f"SELECT p.*, u.company_name FROM products p "
        f"LEFT JOIN users u ON u.username = p.seller "
        f"WHERE p.id IN ({placeholders})",
        ids,
    ) or []
    cart = _prune_cart(cart, [product["id"] for product in products])
    if not cart:
        return jsonify({"ok": True, "cart": {"count": 0, "subtotal": 0, "lines": []}})

    product_ids = [int(product["id"]) for product in products]
    promo_map = active_promos_for_products(product_ids) if product_ids else {}
    coupon = get_valid_coupon(session.get("coupon_code"))
    if not coupon:
        session.pop("coupon_code", None)
    lines = []
    subtotal = 0.0
    for product in products:
        product_id = int(product["id"])
        key = str(product_id)
        quantity = int(cart.get(key) or 0)
        if quantity < 1:
            continue
        is_fast_food = product.get("category") == "Fast Food"
        stock = int(product.get("stock_quantity") or 0)
        unavailable = not is_fast_food and (
            (product.get("status") or "").lower() in {"sold", "unavailable", "hidden"} or stock <= 0
        )
        if not is_fast_food and stock > 0:
            quantity = min(quantity, stock)
        promo = promo_map.get(product_id)
        unit_price = (
            promo_effective_price(product, promo)
            if promo else float(product.get("price") or 0)
        )
        gross_total = unit_price * quantity
        discount = 0.0
        if (
            not unavailable and coupon
            and product.get("seller") == coupon.get("username")
            and coupon_applies_to_product(coupon, product_id)
        ):
            discount = gross_total * float(coupon.get("discount") or 0) / 100
        line_total = gross_total - discount
        if not unavailable:
            subtotal += line_total
        image = (
            product_image_url(product.get("image_file"), 300)
            if product.get("image_file") else
            video_poster_url(product.get("video_file"), 300)
            if product.get("video_file") else ""
        )
        lines.append({
            "id": product_id,
            "title": product.get("title") or "",
            "url": url_for("bh_product_details_page", product_id=product_id),
            "image": image,
            "store_name": product.get("company_name") or product.get("seller") or "BizHub vendor",
            "quantity": quantity,
            "unit_price": round(unit_price, 2),
            "line_total": round(line_total, 2),
            "unavailable": unavailable,
        })
    return jsonify({
        "ok": True,
        "cart": {
            "count": _cart_units(cart),
            "subtotal": round(subtotal, 2),
            "lines": lines,
        },
    })


@app.route("/cart")
def cart_page():
    """FIXED: Safe cart - no N+1 queries, handles phone cart 500."""
    user = None
    is_guest = True
    if session.get("username"):
        user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
        if user:
            is_guest = False
        else:
            session.clear()
    if is_guest:
        user = {"username": "Guest", "role": "Guest", "id": 0, "whatsapp_number": None, "company_name": "Guest"}
    cart_items = []
    cart_total = 0.0
    discount_total = 0.0
    seller_orders = {}
    # Buyer delivery location: members inherit their profile, guests pick it in the cart.
    profile_region = (user.get("delivery_region") or "").strip()
    profile_town = (user.get("delivery_town") or "").strip() or (user.get("business_location") or "").strip()
    buyer_region = (session.get("cart_region") or profile_region).strip()
    buyer_town = (session.get("cart_town") or profile_town).strip()
    buyer_location_label = ", ".join([p for p in (buyer_town, buyer_region) if p]) or "your location"
    buyer_location_set = bool(buyer_region or buyer_town)
    vendor_cache = {}
    seller_coverage = {}
    try:
        active_coupon = get_valid_coupon(session.get("coupon_code"))
    except:
        active_coupon = None
    if not active_coupon:
        session.pop("coupon_code", None)
    cart = _normalise_cart(session.get("cart") or {})
    cart_notes = _cart_notes()
    
    # FIXED: Single query to get all promo prices at once (no N+1)
    promo_map = {}
    if cart:
        try:
            ids = [int(k) for k in cart.keys() if str(k).isdigit()]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                now_iso = promotion_now_iso().replace("T", " ")
                promo_rows = query_db(f"SELECT product_id, promo_price, main_price, discount FROM promotions WHERE product_id IN ({placeholders}) AND active=1 AND replace(starts_at,'T',' ') <= ? AND replace(ends_at,'T',' ') >= ?", ids + [now_iso, now_iso]) or []
                for pr in promo_rows:
                    try:
                        pid = int(pr["product_id"])
                        # Calculate effective price safely
                        if pr.get("promo_price") is not None:
                            promo_map[pid] = float(pr["promo_price"])
                        elif pr.get("main_price") is not None and pr.get("discount") is not None:
                            promo_map[pid] = max(0.0, float(pr["main_price"]) * (1 - float(pr["discount"])/100))
                    except: continue
        except Exception as e:
            logger.exception("Cart promo map failed")
            promo_map = {}
        try:
            ids = [int(k) for k in cart.keys() if str(k).isdigit()]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                items_in_db = query_db(f"SELECT * FROM products WHERE id IN ({placeholders})", ids) or []
                # Drop lines whose product was deleted so the badge and the
                # cart page always describe the same basket.
                cart = _prune_cart(cart, [row["id"] for row in items_in_db])
                for item in items_in_db:
                    pid = int(item["id"])
                    is_food = item.get("category") == "Fast Food"
                    try:
                        qty = max(1, int(cart.get(str(pid)) or 1))
                    except (TypeError, ValueError):
                        qty = 1
                    stock = int(item.get("stock_quantity") or 0)
                    sold_out = (not is_food) and (item.get("status") == "Sold" or stock <= 0)
                    if not is_food and stock > 0:
                        qty = min(qty, stock)
                    # Use promo_map instead of per-item DB query
                    unit_price = promo_map.get(pid)
                    if unit_price is None:
                        unit_price = float(item.get("price") or 0)
                    line_total = unit_price * qty
                    item_discount = 0.0
                    if active_coupon and item.get("seller") == active_coupon.get("username") and coupon_applies_to_product(active_coupon, item.get("id")):
                        try:
                            item_discount = line_total * float(active_coupon.get("discount") or 0) / 100
                        except (TypeError, ValueError):
                            item_discount = 0.0
                    item["cart_quantity"] = qty
                    item["cart_unit_price"] = unit_price
                    item["cart_line_total"] = line_total
                    item["discount_amount"] = item_discount
                    item["discounted_line_total"] = line_total - item_discount
                    item["serving_note"] = cart_notes.get(str(pid), "")
                    # A sold-out line stays visible (flagged) instead of being
                    # silently dropped: a buyer who cannot see an item cannot
                    # remove it either.
                    item["unavailable"] = sold_out
                    seller_name = item.get("seller")
                    # Order coverage is a seller-level rule: one verdict per vendor,
                    # so two items from the same shop never ask the buyer twice.
                    try:
                        if seller_name not in vendor_cache:
                            vendor_cache[seller_name] = query_db(
                                "SELECT * FROM users WHERE username = ?", (seller_name,), one=True
                            )
                        seller_row = vendor_cache[seller_name]
                        if seller_name not in seller_coverage:
                            seller_coverage[seller_name] = {
                                "serves": vendor_serves(seller_row, buyer_region, buyer_town) if seller_row else True,
                                "store": (seller_row or {}).get("company_name") or seller_name or "the seller",
                                "whatsapp": (seller_row or {}).get("whatsapp_number") or "",
                            }
                        item["serves_buyer"] = seller_coverage[seller_name]["serves"]
                    except Exception:
                        logger.exception("Coverage check failed for seller %s", seller_name)
                        item["serves_buyer"] = True
                    cart_items.append(item)
                    if sold_out:
                        continue
                    cart_total += item["discounted_line_total"]
                    discount_total += item_discount
                    seller_number = normalize_whatsapp_number(item.get("seller_whatsapp") or "")
                    seller_key = (seller_name or "Unknown", seller_number or "233000000000")
                    seller_order = seller_orders.setdefault(seller_key, {"seller": seller_key[0], "number": seller_number, "items": [], "total": 0.0})
                    seller_order["items"].append(item)
                    seller_order["total"] += item["discounted_line_total"]
        except Exception:
            logger.exception("Cart build failed")
    # One coverage verdict per vendor, listing every item that vendor is selling.
    for seller_order in seller_orders.values():
        info = seller_coverage.get(seller_order["seller"]) or {
            "serves": True, "store": seller_order["seller"], "whatsapp": ""
        }
        seller_order["serves_buyer"] = info["serves"]
        seller_order["vendor_store"] = info["store"]
        seller_order["coverage_note"] = ""
        seller_order["out_of_area_wa_url"] = ""
        if not info["serves"]:
            seller_order["coverage_note"] = (
                "This seller does not take orders from your location."
            )
            message = build_out_of_area_message(
                info["store"],
                [(it.get("title"), it.get("cart_quantity")) for it in seller_order["items"]],
                seller_order["total"],
                buyer_location_label,
            )
            wa_number = normalize_whatsapp_number(info["whatsapp"] or "")
            seller_order["out_of_area_wa_url"] = (
                "https://wa.me/" + wa_number + "?text=" + urllib.parse.quote(message) if wa_number else ""
            )

    # WhatsApp messages - with payment & delivery arrangement line
    for seller_order in seller_orders.values():
        try:
            seller_order["whatsapp_text"] = quote(_seller_whatsapp_message(
                seller_order["seller"],
                seller_order["items"],
                seller_order["total"],
                buyer_location_label,
                active_coupon,
            ))
        except Exception:
            seller_order["whatsapp_text"] = ""
    history = []
    if not is_guest and user.get("id"):
        try:
            rows = query_db("SELECT id, product_id, title, seller, price, quantity_added, cart_quantity_after, added_at FROM cart_history WHERE user_id = ? ORDER BY id DESC LIMIT 200", (user["id"],)) or []
            events = {}
            try:
                for ev in query_db("SELECT product_id, readded_at FROM cart_readd_events WHERE user_id = ? ORDER BY id ASC", (user["id"],)) or []:
                    events.setdefault(ev["product_id"], []).append(ev["readded_at"])
            except Exception:
                events = {}
            seen = set()
            for row in rows:
                pid = row.get("product_id")
                if pid in seen:
                    continue
                seen.add(pid)
                row = dict(row)
                row["readd_times"] = events.get(pid, [])
                row["readd_count"] = len(row["readd_times"])
                row["readd_locked"] = row["readd_count"] > 0
                history.append(row)
        except: history = []
    vendor_notification_count = 0
    customer_notification_count = 0
    if not is_guest and user.get("id"):
        try:
            if user["role"] in ["Vendor", "Fast Food"]:
                row = query_db("SELECT COUNT(*) AS count FROM vendor_notifications WHERE vendor_id = ? AND is_read = 0", (user["id"],), one=True)
                vendor_notification_count = row["count"] if row else 0
            else:
                row = query_db("SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0", (user["id"],), one=True)
                customer_notification_count = row["count"] if row else 0
        except: pass
    wallet_balance = 0.0
    if not is_guest and user and user.get("id"):
        try:
            _wallet_engine = bh_payments()
            if _wallet_engine:
                wallet_balance = _wallet_engine.wallet_balance(int(user["id"])) / 100.0
        except Exception:
            wallet_balance = 0.0
    # Prefill the checkout address from the buyer's last delivery so the map
    # opens on their area instead of the middle of Ghana.
    buyer_address = (session.get("cart_address") or "").strip()
    buyer_lat = session.get("cart_lat")
    buyer_lng = session.get("cart_lng")
    if not is_guest and user.get("username"):
        try:
            last_delivery = query_db(
                "SELECT delivery_address, delivery_latitude, delivery_longitude FROM orders "
                "WHERE customer_username = ? AND COALESCE(delivery_address, '') <> '' "
                "ORDER BY id DESC LIMIT 1",
                (user["username"],), one=True,
            ) or {}
            if not buyer_address:
                buyer_address = (last_delivery.get("delivery_address") or "").strip()
            if buyer_lat is None:
                buyer_lat = last_delivery.get("delivery_latitude")
            if buyer_lng is None:
                buyer_lng = last_delivery.get("delivery_longitude")
        except Exception:
            buyer_address = ""
    # Show the member's loyalty reward on the cart so the saving is visible
    # before they pay, not only after the order is written.
    loyalty_preview = None
    try:
        import loyalty_engine
        if not is_guest and user and user.get("id") and cart_items:
            loyalty_preview = loyalty_engine.preview_cart_discount(user["id"], cart_items)
    except Exception:
        logger.warning("Cart loyalty preview failed", exc_info=True)
        loyalty_preview = None
    try:
        return render_template(
            "cart.html",
            is_guest=is_guest,
            loyalty_preview=loyalty_preview,
            user=user,
            cart_items=cart_items,
            cart_total=cart_total,
            wallet_balance=wallet_balance,
            discount_total=discount_total,
            active_coupon=active_coupon,
            seller_orders=sorted([v for v in seller_orders.values() if v.get("seller")], key=lambda o: (o.get("seller") or "").lower()),
            history=history,
            vendor_notification_count=vendor_notification_count,
            customer_notification_count=customer_notification_count,
            google_places_api_key=GOOGLE_PLACES_API_KEY,
            mapbox_access_token=MAPBOX_ACCESS_TOKEN,
            buyer_town=buyer_town,
            buyer_region=buyer_region,
            buyer_location_label=buyer_location_label,
            buyer_location_set=buyer_location_set,
            buyer_address=buyer_address,
            buyer_lat=buyer_lat,
            buyer_lng=buyer_lng,
            ghana_regions=GHANA_REGIONS,
            region_names=REGION_NAMES,
            towns_for=towns_for,
            towns_map=GHANA_REGIONS,
        )
    except Exception:
        logger.exception("Cart page render failed - serving the minimal cart")
        # Last resort: a self-contained page that still lists the basket.
        # Re-rendering cart.html here failed the same way and returned a 500,
        # which is why an added item could "disappear" from the cart.
        rows = "".join(
            "<li><strong>%s</strong> &times; %d &mdash; GH&#8373;%.2f%s</li>" % (
                html.escape(str(i.get("title") or "Item")),
                int(i.get("cart_quantity") or 0),
                float(i.get("discounted_line_total") or 0),
                " <em>(unavailable)</em>" if i.get("unavailable") else "",
            )
            for i in cart_items
        ) or "<li>Your cart is empty.</li>"
        return render_template_string(
            """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Your cart | BizHub Market</title>
<style>
body{margin:0;padding:24px;font-family:"Segoe UI",system-ui,sans-serif;background:#f6f5fb;color:#1b1630}
.card{max-width:560px;margin:0 auto;background:#fff;border-radius:18px;padding:22px;box-shadow:0 10px 30px rgba(20,10,60,.08)}
h1{margin:0 0 14px;font-size:20px}ul{padding-left:18px;line-height:1.9}
.total{font-weight:700;margin-top:14px}
a{display:inline-block;margin-top:18px;padding:11px 20px;border-radius:999px;background:#1b1630;color:#fff;text-decoration:none;font-weight:600}
</style></head><body><div class="card">
<h1>Your cart</h1>
<ul>{{ rows|safe }}</ul>
<p class="total">Total: GH&#8373;{{ "%.2f"|format(total) }}</p>
<a href="{{ home_url }}">Continue shopping</a>
</div></body></html>""",
            rows=rows,
            total=cart_total,
            home_url=url_for("home"),
        )


@app.route("/referral/source", methods=["POST"])
def save_referral_source():
    source = (request.form.get("source") or "").strip()[:40]
    referrer = (request.form.get("referrer") or "").strip().lstrip("@")[:60]
    allowed = {"bizhub_ads", "friend", "customer", "vendor", "google", "ai_search", "social", "other"}
    if source not in allowed:
        return jsonify({"success": False, "error": "Unknown source"}), 400
    username = session.get("username") or "guest"
    _ensure_referral_table()
    try:
        query_db(
            "INSERT INTO referral_sources (username, source, referrer, created_at) VALUES (?,?,?,?)",
            (username, source, referrer or None, datetime.utcnow().isoformat()),
        )
    except Exception as exc:
        logger.warning("Referral save failed: %s", exc)
        return jsonify({"success": False, "error": "Could not save"}), 500
    if referrer:
        _credit_referral_reward(referrer, username)
        try:
            admin = query_db("SELECT username FROM users WHERE role = 'Admin' LIMIT 1", one=True)
            if admin:
                query_db(
                    "INSERT INTO notifications (username, message, created_at) VALUES (?,?,?)",
                    (admin["username"],
                     "Referral: @" + username + " joined via " + source + " — referred by @" + referrer,
                     datetime.utcnow().isoformat()),
                )
        except Exception:
            pass
    return jsonify({"success": True})


# Tone presets for the AI gift note. The key travels in the request, the label
# is what the buyer sees, and the style is what the model is told to write in.
GIFT_NOTE_TONES = {
    "warm": ("Warm", "warm, sincere and personal"),
    "funny": ("Funny", "light-hearted and genuinely funny, playful but never silly or rude"),
    "romantic": ("Romantic", "romantic and affectionate, tender without being cheesy"),
    "professional": ("Professional", "polite, polished and professional, warm but restrained"),
}
GIFT_NOTE_DEFAULT_TONE = "warm"


def _gift_note_tone(raw):
    """Normalise the tone the buyer picked, falling back to warm."""
    key = str(raw or "").strip().lower()
    return key if key in GIFT_NOTE_TONES else GIFT_NOTE_DEFAULT_TONE


def _gift_note_prompt(recipient, occasion, relationship, feeling, tone):
    """Build the note prompt for the chosen tone."""
    label, style = GIFT_NOTE_TONES[_gift_note_tone(tone)]
    return (
        "Write a short gift note (max 45 words) for a gift being delivered. "
        "Sound human and specific, never salesy. No emojis. No quotation marks.\n"
        f"Tone: {label} — {style}\n"
        f"Recipient: {recipient}\n"
        f"Occasion: {occasion or 'not stated'}\n"
        f"Relationship: {relationship or 'not stated'}\n"
        f"What the buyer wants to say: {feeling or 'not stated'}\n"
        "Return only the note text."
    )


@app.route("/cart/gift/ai-note", methods=["POST"])
def gift_ai_note():
    """Turn a few short answers into a gift note in the tone the buyer picked."""
    payload = request.get_json(silent=True) or request.form
    occasion = (payload.get("occasion") or "").strip()[:120]
    relationship = (payload.get("relationship") or "").strip()[:120]
    feeling = (payload.get("feeling") or "").strip()[:240]
    recipient = (payload.get("recipient") or "your friend").strip()[:80]
    tone = _gift_note_tone(payload.get("tone"))
    if not (occasion or feeling):
        return jsonify({"success": False, "error": "Answer at least one question first."})
    prompt = _gift_note_prompt(recipient, occasion, relationship, feeling, tone)
    try:
        note = _groq_chat(
            [
                {"role": "system", "content": "You write short gift notes in the tone the buyer asks for."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=160,
            temperature=0.7,
        )
    except Exception as exc:
        logger.warning("Gift note AI failed: %s", exc)
        return jsonify({"success": False, "error": "BizHub AI is unavailable right now. You can still write your own note."})
    note = (note or "").strip().strip('"').strip()
    if not note:
        return jsonify({"success": False, "error": "BizHub AI returned an empty note. Please write your own."})
    return jsonify({"success": True, "note": note, "tone": tone})


@app.route("/cart/gift/media", methods=["POST"])
def cart_gift_media():
    """Greeting image or voice note attached to the gift."""
    upload = request.files.get("media")
    kind = (request.form.get("kind") or "").strip()
    if not upload or not upload.filename:
        return jsonify({"success": False, "error": "No file"}), 400
    gift = session.get("gift") or {}
    if not gift:
        return jsonify({"success": False, "error": "Add the receiver's name first"}), 400
    is_audio = (upload.mimetype or "").startswith("audio/")
    try:
        result = _cloudinary_upload_file(
            upload, "bizhub/gift-media", resource_type="video" if is_audio else "image"
        )
        url = (result.get("secure_url") or result.get("url")) if isinstance(result, dict) else str(result)
        if not url:
            raise ValueError("Cloudinary returned no URL")
        gift["voice_note" if is_audio else "greeting_image"] = url
        session["gift"] = gift
        session.modified = True
        return jsonify({"success": True, "url": url})
    except Exception as exc:
        logger.warning("Gift media upload failed: %s", exc)
        return jsonify({"success": False, "error": "Upload failed"}), 500


@app.route("/gift/<int:order_id>")
def gift_landing(order_id):
    """The recipient's unboxing page."""
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        abort(404)
    gift = _gift_for_order(order_id)
    if not gift:
        abort(404)
    items = query_db("SELECT title, quantity FROM order_items WHERE order_id = ?", (order_id,), []) or []
    return render_template("gift_unbox.html", order=order, gift=gift, items=items)


@app.route("/gift/<order_id>")
def gift_landing_alias(order_id):
    """Tolerant alias for the unbox page.

    Some links were built by gluing the button label onto the URL, which
    produced ``/gift/12Open`` and a 404. The order id is the leading digits,
    so redirect to the canonical page instead of failing the receiver's tap.
    """
    match = re.match(r"^(\d+)", str(order_id or ""))
    if not match:
        abort(404)
    return redirect(url_for("gift_landing", order_id=int(match.group(1))), code=301)


@app.route("/cart/gift", methods=["POST"])
def save_cart_gift():
    name = (request.form.get("recipient_name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "Recipient name is required"}), 400
    session["gift"] = {
        "recipient_name": name[:80],
        "recipient_phone": (request.form.get("recipient_phone") or "").strip()[:40],
        "recipient_address": (request.form.get("recipient_address") or "").strip()[:240],
        "note": (request.form.get("note") or "").strip()[:240],
        "wrap": (request.form.get("wrap") or "").strip()[:20],
        "wrap_fee": GIFT_WRAP_PRICES.get((request.form.get("wrap") or "").strip(), 0.0),
        "recipient_email": (request.form.get("recipient_email") or "").strip()[:120],
    }
    session.modified = True
    return jsonify({"success": True, "gift": session["gift"]})


@app.route("/cart/gift/clear", methods=["POST"])
def clear_cart_gift():
    session.pop("gift", None)
    session.modified = True
    return jsonify({"success": True})


@app.route("/cart/undo-add/<int:product_id>", methods=["POST"])
def undo_add_to_cart(product_id):
    """Undo the last add-to-cart from the toast: drop one unit of that product."""
    cart = _normalise_cart(session.get("cart") or {})
    key = str(product_id)
    if key not in cart:
        return jsonify({"success": False, "error": "That item is no longer in your cart."}), 404
    remaining = int(cart.get(key, 0)) - 1
    if remaining > 0:
        cart[key] = remaining
    else:
        cart.pop(key, None)
    session["cart"] = cart
    session.modified = True
    return jsonify({
        "success": True,
        "product_id": product_id,
        "quantity": max(0, remaining),
        "cart_count": _cart_units(cart),
    })


@app.route("/update-cart/<int:product_id>", methods=["POST"])
def update_cart(product_id):
    """👑 CORE INCREMENT ENGINE: Allows infinite meal ordering while protecting physical vendor stock limits."""
    cart = _normalise_cart(session.get("cart") or {})
    key = str(product_id)

    action_direction = request.form.get("action_direction")
    product = query_db("SELECT id, stock_quantity, status, category FROM products WHERE id = ?", (product_id,), one=True)
    
    if not product:
        cart.pop(key, None)
        session["cart"] = cart
        session.modified = True
        _drop_cart_note(product_id)
        return redirect(url_for("cart_page"))
    is_food = bool(product.get("category") == "Fast Food")
    available_stock = int(product["stock_quantity"] or 0)
    current_qty = int(cart.get(key, 0))
    
    if action_direction == "increase":
        requested_qty = current_qty + 1
    elif action_direction == "decrease":
        requested_qty = current_qty - 1
    else:
        try: requested_qty = int(request.form.get("quantity", "0"))
        except (TypeError, ValueError): requested_qty = 0
    if requested_qty <= 0:
        cart.pop(key, None)
        _drop_cart_note(product_id)
    else:
        if is_food:
            # 🍟 FAST FOOD KITCHEN MENU INFLECTION: Allows infinite meal quantities
            cart[key] = requested_qty
        else:
            # 📦 PHYSICAL VENDORS BLOCK: Clamps tightly to physical stock warehouse bounds
            if product["status"] == "Sold" or available_stock <= 0:
                cart.pop(key, None)
            else:
                cart[key] = min(requested_qty, available_stock)
    session["cart"] = cart
    session.modified = True
    
    # AJAX Amazon-like - return JSON
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept','').find('application/json')!=-1:
        cart_count = _cart_units(session.get("cart") or {})
        cart_total = 0.0
        line_total = 0.0
        line_discount = 0.0
        discount_total = 0.0
        qty = int(session.get("cart", {}).get(str(product_id), 0))
        try:
            ids = [int(k) for k in session.get("cart", {}).keys() if str(k).isdigit()]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                items = query_db(f"SELECT * FROM products WHERE id IN ({placeholders})", ids) or []
                active_coupon = get_valid_coupon(session.get("coupon_code"))
                now_iso = promotion_now_iso()
                promo_map = active_promos_for_products([it["id"] for it in items], now_iso)
                for it in items:
                    q = int(session.get("cart", {}).get(str(it["id"]), 0))
                    promo = promo_map.get(int(it["id"]))
                    price = promo_effective_price(it, promo)
                    item_total = price * q
                    item_discount = 0.0
                    if active_coupon and it.get("seller") == active_coupon.get("username") and coupon_applies_to_product(active_coupon, it.get("id")):
                        item_discount = item_total * float(active_coupon.get("discount") or 0) / 100
                    cart_total += item_total - item_discount
                    discount_total += item_discount
                    if int(it["id"]) == int(product_id):
                        line_total = item_total
                        line_discount = item_discount
        except:
            pass
        buyer_region = (session.get("cart_region") or "").strip()
        buyer_town = (session.get("cart_town") or "").strip()
        buyer_location_label = ", ".join([p for p in (buyer_town, buyer_region) if p]) or "your location"
        try:
            coupon_for_payload = get_valid_coupon(session.get("coupon_code"))
        except Exception:
            coupon_for_payload = None
        seller_payload = _cart_seller_payload(session.get("cart") or {}, coupon_for_payload, buyer_location_label)
        wallet_balance = 0.0
        if session.get("username"):
            try:
                engine = bh_payments()
                account = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
                if engine and account:
                    wallet_balance = engine.wallet_balance(int(account["id"])) / 100.0
            except Exception:
                wallet_balance = 0.0
        return {
            "success": True,
            "cart_count": cart_count,
            "cart_total": cart_total,
            "discount_total": discount_total,
            "quantity": qty,
            "line_total": line_total,
            "line_discount": line_discount,
            "product_id": product_id,
            "seller_orders": seller_payload,
            "wallet_balance": round(wallet_balance, 2),
            "wallet_shortfall": round(max(0.0, cart_total - wallet_balance), 2),
        }
    client_referrer = request.referrer or ""
    if "/cart" in client_referrer:
        return redirect(url_for("cart_page"))
    return redirect(url_for("home", _anchor="basket"))


@app.route("/remove-from-cart/<int:product_id>")
def remove_from_cart(product_id):
    cart = _normalise_cart(session.get("cart") or {})
    cart.pop(str(product_id), None)
    session["cart"] = cart
    session.modified = True
    _drop_cart_note(product_id)
    return redirect(url_for("cart_page"))


@app.route("/clear-cart")
def clear_cart():
    session.pop("cart", None)
    session.pop("cart_notes", None)
    session.pop("coupon_code", None)
    # Emptying the basket keeps the buyer on the cart page and confirms it.
    return redirect(url_for("cart_page", emptied="1"))


@app.route("/clear-cart-history", methods=["POST"])
def clear_cart_history():
    if not session.get("username"):
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("DELETE FROM cart_history WHERE user_id = ?", (user["id"],))
        try:
            query_db("DELETE FROM cart_readd_events WHERE user_id = ?", (user["id"],))
        except Exception:
            pass
    return redirect(url_for("cart_page"))


def _record_cart_history(user_id, product, qty, cart_qty, is_readd=False):
    """Record a re-add so the button stays closed until the item is bought.

    Cart history itself is written when an order is paid (see
    ``_record_paid_order_cart_history`` in core), so this only keeps the
    re-add lock. A plain add writes nothing.
    """
    if not user_id or not product or not is_readd:
        return
    now = datetime.now(timezone.utc).isoformat()
    try:
        query_db(
            "INSERT INTO cart_readd_events (user_id, product_id, readded_at) VALUES (?, ?, ?)",
            (user_id, product["id"], now),
        )
    except Exception:
        logger.debug("cart re-add lock write failed", exc_info=True)


@app.route("/apply-coupon", methods=["POST"])
def apply_coupon():
    if session.get("role") != "Customer":
        return redirect(url_for("login"))
    customer = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    coupon = get_valid_coupon(request.form.get("code", ""))
    if not customer or not coupon:
        return redirect(url_for("home", listing_error="That coupon is invalid, inactive, or expired."))
    used = query_db("SELECT id FROM coupon_redemptions WHERE coupon_id = ? AND customer_id = ?", (coupon["id"], customer["id"]), one=True)
    if used:
        return redirect(url_for("home", listing_error="You have already redeemed this coupon."))
    max_redemptions = int(coupon.get("max_redemptions") or 0)
    if max_redemptions > 0:
        used_total = query_db("SELECT COUNT(*) AS count FROM coupon_redemptions WHERE coupon_id = ?", (coupon["id"],), one=True)
        if used_total and int(used_total["count"] or 0) >= max_redemptions:
            return redirect(url_for("home", listing_error="This coupon has reached its redemption limit."))
    session["coupon_code"] = coupon["code"]
    return redirect(url_for("home", coupon_applied="1"))


@app.route("/remove-coupon", methods=["POST"])
def remove_coupon():
    session.pop("coupon_code", None)
    return redirect(url_for("home"))


# ─────────────────────────── Orders-page coupons ───────────────────────────
# A coupon is vendor-scoped, so it is applied to one order at a time. The
# buyer types a code, the page checks it live, and only a valid code rewrites
# the order total. The redemption row is written when the order is paid, so an
# abandoned order never burns the code.

def _order_vendor_username(order):
    """The seller that owns an order, even on rows created before the column."""
    vendor = str((order or {}).get("vendor_username") or "").strip()
    if vendor:
        return vendor
    row = query_db(
        "SELECT seller FROM order_items WHERE order_id = ? ORDER BY id ASC LIMIT 1",
        ((order or {}).get("id"),),
        one=True,
    )
    return str((row or {}).get("seller") or "").strip()


def _order_subtotal(order_id):
    rows = query_db(
        "SELECT price, quantity FROM order_items WHERE order_id = ?", (order_id,)
    ) or []
    return round(sum(float(r["price"] or 0) * int(r["quantity"] or 0) for r in rows), 2)


def _order_wrap_fee(order):
    try:
        return round(float((order or {}).get("gift_wrap_fee") or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _coupon_for_order(order, code, customer_id):
    """Validate a coupon against one order using the shared coupon engine.

    The engine owns scope (all listings vs selected items), audience (public
    vs favourited customers) and the available-quantity ledger, so the legacy
    endpoints and the newer /api/orders/... endpoints can never disagree.
    """
    viewer = session.get("username")
    if not viewer and customer_id:
        row = query_db("SELECT username FROM users WHERE id = ?", (customer_id,), one=True)
        viewer = (row or {}).get("username")
    return _core._coupon_for_order(order, code, viewer)


def _coupon_preview(order, coupon):
    """What the buyer would pay if this coupon were applied right now."""
    data = _core._coupon_preview_payload(order, coupon)
    data.setdefault("old_total", round(float(order.get("total") or 0), 2))
    data.setdefault("vendor", coupon.get("username"))
    data.setdefault("description", coupon.get("description") or "")
    return data


def _coupon_order_guard(order_id):
    """Shared checks for the three coupon endpoints. Returns ``(order, error)``."""
    if not session.get("username"):
        return None, "Sign in to use a coupon."
    order = query_db(
        "SELECT * FROM orders WHERE id = ? AND customer_username = ?",
        (order_id, session["username"]),
        one=True,
    )
    if not order:
        return None, "That order is not yours."
    if str(order.get("payment_status") or "") == "Paid":
        return None, "This order is already paid."
    if str(order.get("status") or "") == "Cancelled":
        return None, "This order was cancelled."
    if (order.get("approval_status") or "") != "Approved":
        return None, "The seller has not approved this order yet. You can use a coupon once they approve it."
    return order, ""


@app.route("/orders/coupon/check", methods=["POST"])
def check_order_coupon():
    """Live validity check. Never mutates the order — the buyer still applies."""
    payload = request.get_json(silent=True) or request.form
    try:
        order_id = int(payload.get("order_id") or 0)
    except (TypeError, ValueError):
        order_id = 0
    order, error = _coupon_order_guard(order_id)
    if error:
        return jsonify({"success": False, "valid": False, "error": error}), 400
    customer = query_db(
        "SELECT id FROM users WHERE username = ?", (session["username"],), one=True
    )
    coupon, error = _coupon_for_order(order, payload.get("code"), (customer or {}).get("id"))
    if error:
        return jsonify({"success": True, "valid": False, "error": error})
    preview = _coupon_preview(order, coupon)
    preview.update({"success": True, "valid": True})
    return jsonify(preview)


@app.route("/orders/<int:order_id>/coupon", methods=["POST"])
def apply_order_coupon(order_id):
    """Apply a validated coupon to one unpaid order and rewrite its total."""
    wants_json = _wants_json_response()
    order, error = _coupon_order_guard(order_id)
    if error:
        if wants_json:
            return jsonify({"success": False, "valid": False, "error": error}), 400
        return redirect(url_for("order_history", error=error))
    payload = request.get_json(silent=True) or request.form
    customer = query_db(
        "SELECT id FROM users WHERE username = ?", (session["username"],), one=True
    )
    coupon, error = _coupon_for_order(order, payload.get("code"), (customer or {}).get("id"))
    if error:
        if wants_json:
            return jsonify({"success": False, "valid": False, "error": error}), 400
        return redirect(url_for("order_history", error=error))
    preview = _coupon_preview(order, coupon)
    query_db(
        "UPDATE orders SET coupon_code = ?, discount_amount = ?, total = ? "
        "WHERE id = ? AND payment_status != 'Paid'",
        (coupon["code"], preview["discount_amount"], preview["new_total"], order_id),
    )
    # A coupon applied here replaces whatever the cart recorded at checkout.
    query_db("DELETE FROM coupon_redemptions WHERE order_id = ?", (order_id,))
    query_db("DELETE FROM coupon_uses WHERE order_id = ?", (order_id,))
    if wants_json:
        preview.update({"success": True, "valid": True, "applied": True})
        return jsonify(preview)
    return redirect(
        url_for(
            "order_history",
            success="Coupon %s applied — you now pay GH₵%.2f on order #%s."
            % (coupon["code"], preview["new_total"], order_id),
            highlight_order=order_id,
        )
    )


@app.route("/orders/<int:order_id>/coupon/remove", methods=["POST"])
def remove_order_coupon(order_id):
    """Take a coupon back off an unpaid order and restore the full price."""
    wants_json = _wants_json_response()
    order, error = _coupon_order_guard(order_id)
    if error:
        if wants_json:
            return jsonify({"success": False, "error": error}), 400
        return redirect(url_for("order_history", error=error))
    subtotal = _order_subtotal(order_id)
    wrap_fee = _order_wrap_fee(order)
    new_total = round(float(order.get("total") or 0) + float(order.get("discount_amount") or 0), 2)
    query_db(
        "UPDATE orders SET coupon_code = NULL, discount_amount = 0, total = ? "
        "WHERE id = ? AND payment_status != 'Paid'",
        (new_total, order_id),
    )
    query_db("DELETE FROM coupon_redemptions WHERE order_id = ?", (order_id,))
    query_db("DELETE FROM coupon_uses WHERE order_id = ?", (order_id,))
    if wants_json:
        return jsonify({
            "success": True,
            "removed": True,
            "subtotal": subtotal,
            "wrap_fee": wrap_fee,
            "new_total": new_total,
        })
    return redirect(
        url_for(
            "order_history",
            success="Coupon removed — order #%s is back to GH₵%.2f." % (order_id, new_total),
            highlight_order=order_id,
        )
    )


# ─────────────────────── Buy for a friend (Orders page) ───────────────────────
# The wrap is a wallet-only, instant add-on: the buyer pays it from their
# BizHub Wallet the moment they save the gift, it shows in their wallet, and
# the fee lands in the Tozots Wallet under "Wrap cards".

def _order_gift_guard(order_id):
    if not session.get("username"):
        return None, None, "Sign in to send a gift."
    user = query_db(
        "SELECT * FROM users WHERE username = ?", (session["username"],), one=True
    )
    if not user:
        return None, None, "Sign in to send a gift."
    order = query_db(
        "SELECT * FROM orders WHERE id = ? AND customer_username = ?",
        (order_id, session["username"]),
        one=True,
    )
    if not order:
        return None, None, "That order is not yours."
    if str(order.get("status") or "") == "Cancelled":
        return None, None, "This order was cancelled."
    return user, order, ""


@app.route("/orders/gift/ai-note", methods=["POST"])
def order_gift_ai_note():
    """BizHub AI drafts the gift note from a few short answers."""
    if not session.get("username"):
        return jsonify({"success": False, "error": "Sign in first."}), 401
    payload = request.get_json(silent=True) or request.form
    occasion = (payload.get("occasion") or "").strip()[:120]
    relationship = (payload.get("relationship") or "").strip()[:120]
    feeling = (payload.get("feeling") or "").strip()[:240]
    recipient = (payload.get("recipient") or "your friend").strip()[:80]
    tone = _gift_note_tone(payload.get("tone"))
    if not (occasion or feeling):
        return jsonify({"success": False, "error": "Pick an occasion or add a few words first."})
    prompt = _gift_note_prompt(recipient, occasion, relationship, feeling, tone)
    try:
        note = _groq_chat(
            [
                {"role": "system", "content": "You write short gift notes in the tone the buyer asks for."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=160,
            temperature=0.7,
        )
    except Exception as exc:
        logger.warning("Order gift note AI failed: %s", exc)
        return jsonify({
            "success": False,
            "error": "BizHub AI is unavailable right now. You can still write your own note.",
        })
    note = (note or "").strip().strip('"').strip()
    if not note:
        return jsonify({"success": False, "error": "BizHub AI returned an empty note. Please write your own."})
    return jsonify({"success": True, "note": note, "tone": tone})


@app.route("/orders/gift/media", methods=["POST"])
def order_gift_media():
    """Greeting image or voice note for the gift, held in the session draft."""
    if not session.get("username"):
        return jsonify({"success": False, "error": "Sign in first."}), 401
    upload = request.files.get("media")
    kind = (request.form.get("kind") or "").strip()
    if not upload or not upload.filename:
        return jsonify({"success": False, "error": "No file received."}), 400
    is_audio = (upload.mimetype or "").startswith("audio/") or kind.lower().startswith("voice")
    try:
        result = _cloudinary_upload_file(
            upload, "bizhub/gift-media", resource_type="video" if is_audio else "image"
        )
        url = (result.get("secure_url") or result.get("url")) if isinstance(result, dict) else str(result)
        if not url:
            raise ValueError("Cloudinary returned no URL")
        draft = session.get("order_gift_draft") or {}
        draft["voice_note" if is_audio else "greeting_image"] = url
        session["order_gift_draft"] = draft
        session.modified = True
        return jsonify({"success": True, "url": url, "kind": "voice" if is_audio else "image"})
    except Exception as exc:
        logger.warning("Order gift media upload failed: %s", exc)
        return jsonify({"success": False, "error": "Upload failed. Try a smaller file."}), 500


@app.route("/orders/<int:order_id>/gift", methods=["POST"])
def save_order_gift(order_id):
    """Save the gift and charge the wrap from the wallet in the same breath."""
    wants_json = _wants_json_response()
    user, order, error = _order_gift_guard(order_id)
    if error:
        if wants_json:
            return jsonify({"success": False, "error": error}), 400
        return redirect(url_for("order_history", error=error))

    wrap_key = (request.form.get("wrap") or "").strip().lower()
    if wrap_key and wrap_key not in GIFT_WRAP_PRICES:
        message = "Choose a valid gift wrap."
        if wants_json:
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("order_history", error=message))
    fee = float(GIFT_WRAP_PRICES.get(wrap_key, 0.0))
    recipient_name = (request.form.get("recipient_name") or "").strip()[:80]
    if not recipient_name:
        message = "The receiver's name is required."
        if wants_json:
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("order_history", error=message))

    draft = session.get("order_gift_draft") or {}
    gift = {
        "recipient_name": recipient_name,
        "recipient_phone": (request.form.get("recipient_phone") or "").strip()[:40],
        "recipient_email": (request.form.get("recipient_email") or "").strip()[:120],
        "recipient_address": (request.form.get("recipient_address") or "").strip()[:240],
        "note": (request.form.get("note") or "").strip()[:600],
        "wrap": wrap_key,
        "wrap_fee": fee,
        "greeting_image": draft.get("greeting_image") or "",
        "voice_note": draft.get("voice_note") or "",
    }
    existing = _gift_for_order(order_id) or {}
    already_paid = bool(existing.get("wrap_paid"))
    is_new = not str(existing.get("recipient_name") or "").strip()
    if already_paid and fee > 0 and str(existing.get("wrap") or "") != wrap_key:
        message = (
            "The wrap on this gift is already paid. You can edit the note and the "
            "receiver's details, but not the wrap itself."
        )
        if wants_json:
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("order_history", error=message))

    # Save the details first: a wallet failure must never lose the note.
    def write_gift():
        conn = open_db()
        try:
            conn.execute("BEGIN")
            written = _save_order_gift(conn, order_id, gift)
            conn.commit()
            return written
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    written = write_gift()
    if not written:
        # A database migrated by an older build can be missing a column this
        # process has not added yet. Re-check the schema and try once more
        # before telling the buyer anything went wrong.
        ensure_gift_table = getattr(_core, "_ensure_gift_table", None)
        if callable(ensure_gift_table):
            ensure_gift_table(force=True)
        written = write_gift()

    # Confirm the row actually landed before taking any money from the wallet.
    saved = _gift_for_order(order_id) or {}
    if not written or str(saved.get("recipient_name") or "").strip() != recipient_name:
        message = "We could not save the gift details. Nothing was charged — please try again."
        if wants_json:
            return jsonify({"success": False, "error": message}), 500
        return redirect(url_for("order_history", error=message))

    charged = False
    reference = str(existing.get("wrap_reference") or "")
    balance_after = None
    if fee > 0 and not already_paid:
        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            if wants_json:
                return jsonify({"success": False, "error": pin_error, "saved": True}), 400
            return redirect(url_for("order_history", error=pin_error))
        ok, reference, balance_after, charge_error = _charge_gift_wrap_from_wallet(
            user, order, wrap_key, fee
        )
        if not ok:
            if wants_json:
                return jsonify({"success": False, "error": charge_error, "saved": True}), 400
            return redirect(url_for("order_history", error=charge_error))
        charged = True
        _mark_gift_wrap_paid(order_id, wrap_key, fee, reference)
        _record_gift_wrap_payment(order_id, user["username"], wrap_key, fee, reference)
        gift["wrap_paid"] = 1
        gift["wrap_reference"] = reference
        # The wrap may already sit inside the order total from checkout. Now
        # that the wallet has paid it, take it out so the buyer is never
        # charged twice for the same wrap.
        carried_fee = _order_wrap_fee(order)
        if carried_fee > 0:
            new_total = round(max(0.0, float(order.get("total") or 0) - carried_fee), 2)
            query_db(
                "UPDATE orders SET total = ?, gift_wrap_fee = 0 "
                "WHERE id = ? AND payment_status != 'Paid'",
                (new_total, order_id),
            )
        _notify_gift_wrap_paid(order, gift, fee, reference, balance_after)

    if charged or is_new:
        _notify_vendor_gift_order(order, gift)
        _notify_gift_receiver(order, gift)

    session.pop("order_gift_draft", None)
    session.modified = True
    payload = {
        "success": True,
        "charged": charged,
        "wrap_paid": bool(already_paid or charged),
        "wrap": wrap_key,
        "wrap_label": GIFT_WRAP_LABELS.get(wrap_key, "No wrap"),
        "wrap_fee": fee,
        "reference": reference,
        "balance_after": balance_after,
        "recipient_name": recipient_name,
        "unbox_url": _gift_unbox_url(order_id),
        "message": (
            "Gift saved. GH₵%.2f was paid from your wallet for the %s."
            % (fee, GIFT_WRAP_LABELS.get(wrap_key, "wrap"))
            if charged
            else "Gift saved. The receiver and the vendor have been notified."
        ),
    }
    if wants_json:
        return jsonify(payload)
    return redirect(
        url_for("order_history", success=payload["message"], highlight_order=order_id)
    )


@app.route("/orders/<int:order_id>/gift/clear", methods=["POST"])
def clear_order_gift(order_id):
    """Remove gift details from an order that has not paid for a wrap yet."""
    wants_json = _wants_json_response()
    user, order, error = _order_gift_guard(order_id)
    if error:
        if wants_json:
            return jsonify({"success": False, "error": error}), 400
        return redirect(url_for("order_history", error=error))
    existing = _gift_for_order(order_id) or {}
    if existing.get("wrap_paid"):
        message = "This gift's wrap is already paid, so the gift cannot be removed."
        if wants_json:
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("order_history", error=message))
    try:
        query_db("DELETE FROM order_gifts WHERE order_id = ?", (order_id,))
    except Exception:
        logger.warning("Could not clear the gift on order %s", order_id, exc_info=True)
    session.pop("order_gift_draft", None)
    if wants_json:
        return jsonify({"success": True, "cleared": True})
    return redirect(url_for("order_history", success="Gift removed from this order."))


@app.route("/orders/<int:order_id>/pay")
def pay_marketplace_order(order_id):
    if "username" not in session:
        return redirect(url_for("login"))
    order = query_db("SELECT * FROM orders WHERE id = ? AND customer_username = ?", (order_id, session["username"]), one=True)
    if not order:
        return redirect(url_for("order_history", error="Order not found."))
    if order.get("payment_status") == "Paid":
        return redirect(url_for("order_history", success="This order is already paid."))
    if (order.get("approval_status") or "") != "Approved":
        return redirect(url_for("order_history", error="The vendor has not approved this order yet. You can pay as soon as they approve it."))
    if float(order.get("total") or 0) <= 0:
        return redirect(url_for("order_history", error="This order total cannot be paid through Paystack."))

    # The checkout modal lets the buyer pick mobile money or card. Mobile money
    # needs the network, the paying number and the registered account name so
    # Paystack can push the approval prompt to the right phone.
    method = (request.args.get("method") or "card").strip().lower()
    if method not in ("card", "momo"):
        method = "card"
    network = (request.args.get("network") or "").strip().lower()
    momo_number = re.sub(r"\D", "", request.args.get("momo_number") or "")
    account_name = (request.args.get("account_name") or "").strip()
    if method == "momo":
        if network not in ("mtn", "vod", "atl", "tigo"):
            return redirect(url_for("order_history", error="Choose your mobile money network: MTN, Telecel (Vodafone) or AirtelTigo."))
        if len(momo_number) < 9:
            return redirect(url_for("order_history", error="Enter the mobile money number that will pay for this order."))

    vendor_rows = query_db("SELECT DISTINCT seller FROM order_items WHERE order_id = ?", (order_id,)) or []
    if len(vendor_rows) != 1:
        return redirect(url_for("order_history", error="Paystack checkout supports one vendor per order."))
    vendor = query_db(
        "SELECT id, username, email, bank_account_number, paystack_bank_code, paystack_subaccount_code, payment_hold FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
        (vendor_rows[0]["seller"],), one=True,
    )
    customer = query_db("SELECT email FROM users WHERE username = ?", (session["username"],), one=True)
    engine = bh_payments()
    if engine and vendor:
        status = "suspended" if vendor.get("payment_hold") else engine.vendor_status(vendor["id"])
        if status == "suspended":
            return redirect(
                url_for(
                    "order_history",
                    error="This seller is not accepting orders right now. Please choose another seller.",
                )
            )
        if status == "recovery":
            return redirect(
                url_for(
                    "order_history",
                    error="This seller currently accepts BizHub Wallet payments only. "
                          "Top up your wallet to complete the purchase.",
                )
            )
    if not vendor or not vendor.get("paystack_subaccount_code"):
        return redirect(url_for("order_history", error="This vendor has not connected a Paystack payout account yet."))
    if not customer or not customer.get("email"):
        return redirect(url_for("order_history", error="Add a valid email address to your account before paying."))
    if not PAYSTACK_SECRET:
        return redirect(url_for("order_history", error="Online payment is temporarily unavailable."))
    reference = "BH-ORD-{}-{}".format(order_id, secrets.token_hex(8))
    callback = (os.environ.get("PAYSTACK_ORDER_CALLBACK_URL") or
                request.url_root.rstrip("/") + "/paystack/order-callback")
    # Record the rail before the buyer leaves for Paystack. The callback then
    # knows whether the money came from a card or a MoMo wallet, which is what
    # the vendor alert and the receipt have to state.
    channel = "momo" if method == "momo" else "card"
    source_label = (
        "%s · %s" % (_momo_network_label(network), _mask_account(momo_number))
        if channel == "momo"
        else "Debit/Credit Card (Paystack)"
    )
    destination_label = payment_destination_label({"payment_method": "paystack"}, vendor)
    try:
        payload = {
            "email": customer["email"],
            "amount": int(round(float(order["total"]) * 100)),
            "currency": "GHS",
            "reference": reference,
            "callback_url": callback,
            "subaccount": vendor["paystack_subaccount_code"],
            "transaction_charge": _platform_fee_minor(int(round(float(order["total"]) * 100))),
            "metadata": {
                "order_id": order_id,
                "vendor_id": vendor["id"],
                "purpose": "marketplace_order",
                "payment_method": method,
                "momo_network": network,
                "momo_number": momo_number,
                "momo_account_name": account_name,
            },
        }
        if method == "momo":
            payload["channels"] = ["mobile_money"]
            payload["mobile_money"] = {"phone": momo_number, "provider": network}
        else:
            payload["channels"] = ["card"]
        payment = _paystack_api("POST", "/transaction/initialize", payload)
        authorization_url = payment.get("authorization_url")
        if not authorization_url or not authorization_url.startswith("https://checkout.paystack.com/"):
            raise RuntimeError("Paystack did not return a valid checkout URL.")
        query_db(
            "UPDATE orders SET paystack_reference = ?, paystack_authorization_url = ?, paystack_vendor_id = ?, "
            "payment_method = 'paystack', payment_channel = ?, payment_source = ?, payment_destination = ? "
            "WHERE id = ? AND payment_status != 'Paid'",
            (
                reference,
                authorization_url,
                vendor["id"],
                channel,
                source_label,
                destination_label,
                order_id,
            ),
        )
        return redirect(authorization_url)
    except Exception as exc:
        logger.exception("Could not initialize Paystack for order %s", order_id)
        return redirect(url_for("order_history", error=f"Could not start payment: {exc}"))


@_route_if_free(
    "/orders/<int:order_id>/pay-wallet",
    "pay_marketplace_order_from_wallet",
    methods=["POST"],
)
def pay_marketplace_order_from_wallet(order_id):
    """Pay for an order straight from the BizHub Wallet.

    No provider round-trip: the balance is already inside BizHub, so the ledger
    moves it from the customer's wallet to the vendor's payable and books the
    3% commission as Tozots Wallet revenue in the same breath.
    """
    if not session.get("username"):
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))

    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return redirect(url_for("order_history", error="Order not found."))
    if order.get("customer_username") != user["username"]:
        return redirect(url_for("order_history", error="That order is not yours."))
    if order.get("payment_status") == "Paid":
        return redirect(url_for("order_history", success="This order is already paid."))
    if order.get("status") == "Cancelled":
        return redirect(url_for("order_history", error="This order was cancelled."))
    if (order.get("approval_status") or "") != "Approved":
        return redirect(url_for("order_history", error="The vendor has not approved this order yet."))

    total = float(order.get("total") or 0)
    if total <= 0:
        return redirect(url_for("order_history", error="This order total cannot be paid."))

    engine = bh_payments()
    if not engine:
        return redirect(url_for("order_history", error="Wallet payments are unavailable right now."))

    pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
    if not pin_ok:
        return redirect(url_for("order_history", error=pin_error))

    vendor = query_db(
        "SELECT id FROM users WHERE username = ?",
        (order.get("vendor_username") or "",),
        one=True,
    )
    amount_minor = int(round(total * 100))
    commission_minor = _platform_fee_minor(amount_minor)

    try:
        intent = engine.pay_from_wallet(
            int(user["id"]),
            "marketplace",
            amount_minor,
            purpose=f"Marketplace order #{order_id}",
            metadata={
                "payee_id": int((vendor or {}).get("id") or 0),
                "commission_minor": commission_minor,
            },
        )
    except Exception as exc:
        logger.warning("Wallet payment failed for order %s: %s", order_id, exc)
        if "insufficient" in str(exc).lower():
            return redirect(url_for("bizhub_wallet.wallet_home", topup=1, error=f"Your wallet balance is too low for this order. Top up GH₵{total:.2f} and try again."))
        return redirect(url_for("order_history", error=str(exc)))

    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "UPDATE orders SET payment_status = 'Paid', paystack_paid_at = ?, paystack_transaction_id = ?, "
        "payment_method = 'wallet', payment_channel = 'wallet', payment_source = ?, payment_destination = ? "
        "WHERE id = ? AND payment_status != 'Paid'",
        (
            now,
            intent["reference"],
            "BizHub Wallet",
            "Seller's BizHub Wallet (instant credit)",
            order_id,
        ),
    )
    paid_order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    _notify_vendor_order_paid(paid_order)
    notify_buyer_payment_settled(paid_order, method="BizHub Wallet")
    _redeem_order_coupon(paid_order)
    try:
        unlock_readd_for_order(paid_order)
    except Exception:
        pass

    recovered = int(intent.get("debt_recovered_minor") or 0)
    if recovered and vendor:
        remaining = engine.vendor_debt(vendor["id"])
        message = (
            "GH₵%.2f from %s's payment was deducted to settle the refund you owe BizHub."
            % (recovered / 100.0, user["username"])
        )
        if remaining:
            message += (
                " GH₵%.2f is still outstanding — future sales will keep deducting until it clears."
                % (remaining / 100.0)
            )
        else:
            message += " Your balance with BizHub is now clear."
        try:
            query_db(
                "INSERT INTO notifications (recipient_id, notification_type, title, message, link, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (vendor["id"], "debt_recovery", "Refund balance recovered", message,
                 "/orders", datetime.now(timezone.utc).isoformat()),
            )
            vendor_user = query_db("SELECT * FROM users WHERE id = ?", (vendor["id"],), one=True)
            if vendor_user:
                dispatch_external_notifications(
                    vendor_user, "Refund balance recovered", message, "/orders"
                )
        except Exception:
            logger.warning("Debt recovery notification failed for vendor %s", vendor["id"])

    success_message = "Paid GH₵%.2f from your BizHub Wallet. The seller has been notified." % total
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        # The buyer stays on the order they just paid — no reload, no jump to
        # the top of the page. The card is repainted in place.
        return jsonify({
            "success": True,
            "message": success_message,
            "order_id": order_id,
            "stage": "paid",
        })
    return redirect(
        url_for(
            "order_history",
            success=success_message,
            highlight_order=order_id,
            tab="customer",
        )
    )


@_route_if_free(
    "/orders/<int:order_id>/refund",
    "refund_marketplace_order",
    methods=["POST"],
)
def refund_marketplace_order(order_id):
    """Admin-only: send a paid order back to the customer's wallet."""
    if not session.get("username") or not is_admin():
        return redirect(url_for("order_history", error="Only an admin can issue refunds."))

    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return redirect(url_for("order_history", error="Order not found."))
    if order.get("payment_status") != "Paid":
        return redirect(url_for("order_history", error="Only paid orders can be refunded."))

    engine = bh_payments()
    if not engine:
        return redirect(url_for("order_history", error="Refunds are unavailable right now."))

    vendor = query_db(
        "SELECT id FROM users WHERE username = ?",
        (order.get("vendor_username") or ""),
        one=True,
    )
    reference = order.get("paystack_transaction_id") or ""
    if not reference.startswith("BH-"):
        return redirect(
            url_for(
                "order_history",
                error="This order was paid by card or MoMo — refund it from the Paystack dashboard.",
            )
        )

    if vendor:
        total_minor = int(round(float(order.get("total") or 0) * 100))
        vendor_share = total_minor - _platform_fee_minor(total_minor)
        held = engine.ledger.payable_balance(vendor["id"])
        if held < vendor_share:
            return redirect(
                url_for(
                    "order_history",
                    error="This vendor has already withdrawn the money for this order, "
                          "so it cannot be refunded automatically. Settle it manually.",
                )
            )

    try:
        result = engine.refund_to_wallet(reference, reason=f"Refund for order #{order_id}")
    except Exception as exc:
        logger.warning("Refund failed for order %s: %s", order_id, exc)
        return redirect(url_for("order_history", error=str(exc)))

    query_db("UPDATE orders SET payment_status = 'Refunded' WHERE id = ?", (order_id,))
    return redirect(
        url_for(
            "order_history",
            success="Refunded GH₵%.2f to the customer's BizHub Wallet."
            % (result.get("amount_minor", 0) / 100.0),
        )
    )


# ── Refund requests and disputes ───────────────────────────────────────────
# The buyer asks, the seller answers, an admin rules. Every step writes a row
# and notifies the other side, so nothing here is a dead button.


def _order_for_viewer(order_id):
    """Load an order plus the viewer's relationship to it."""
    username = (session.get("username") or "").strip()
    if not username:
        return None, None, {}
    user = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)
    if not user:
        return None, None, {}
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return user, None, {}
    is_buyer = str(order.get("customer_username") or "") == username
    is_seller = str(order.get("vendor_username") or "") == username
    if not is_seller:
        # Orders created before vendor_username existed still belong to whoever
        # owns the line items.
        is_seller = bool(query_db(
            "SELECT id FROM order_items WHERE order_id = ? AND seller = ? LIMIT 1",
            (order_id, username), one=True,
        ))
    return user, order, {"is_buyer": is_buyer, "is_seller": is_seller, "is_admin": is_admin()}


def _action_response(ok, message, tab="customer", **extra):
    """Answer JSON for the in-place card, redirect for a plain form post."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        payload = {"success": ok, "message": message}
        payload.update(extra)
        return jsonify(payload), (200 if ok else 400)
    if ok:
        return redirect(url_for("order_history", success=message, tab=tab))
    return redirect(url_for("order_history", error=message, tab=tab))


def _try_refund_order(order, reason):
    """Move the money back to the buyer's wallet. Returns (ok, message)."""
    order_id = order.get("id")
    engine = bh_payments()
    if not engine:
        return False, "Refunds are unavailable right now."
    reference = str(order.get("paystack_transaction_id") or "")
    if not reference.startswith("BH-"):
        return False, (
            "This order was paid by card or mobile money, so the refund has to be "
            "issued from the Paystack dashboard. The request is approved and waiting."
        )
    vendor = query_db(
        "SELECT id FROM users WHERE username = ?",
        (order.get("vendor_username") or ""), one=True,
    )
    if vendor:
        total_minor = int(round(float(order.get("total") or 0) * 100))
        vendor_share = total_minor - _platform_fee_minor(total_minor)
        try:
            held = engine.ledger.payable_balance(vendor["id"])
        except Exception:
            held = 0
        if held < vendor_share:
            return False, (
                "The seller has already withdrawn the money for this order, so it "
                "cannot be refunded automatically. Settle it manually."
            )
    try:
        result = engine.refund_to_wallet(
            reference, reason=reason or ("Refund for order #%s" % order_id)
        )
    except Exception as exc:
        logger.warning("Refund failed for order %s: %s", order_id, exc)
        return False, str(exc)
    query_db("UPDATE orders SET payment_status = 'Refunded' WHERE id = ?", (order_id,))
    return True, "GH₵%.2f refunded to the buyer's BizHub Wallet." % (
        float(result.get("amount_minor", 0)) / 100.0
    )


@_route_if_free("/orders/<int:order_id>/refund-request", "request_order_refund", methods=["POST"])
def request_order_refund(order_id):
    """Buyer asks for their money back on a paid order."""
    user, order, rel = _order_for_viewer(order_id)
    if not user:
        return _action_response(False, "Please sign in again.")
    if not order:
        return _action_response(False, "That order no longer exists.")
    if not rel.get("is_buyer"):
        return _action_response(False, "Only the buyer can request a refund on this order.")
    if not order_can_request_refund(order):
        return _action_response(False, "A refund can only be requested once the order has been paid.")
    if refund_request_open(order_id, user["username"]):
        return _action_response(False, "You already have a refund request open on this order.")

    reason = (request.form.get("reason") or "").strip()
    notes = (request.form.get("notes") or "").strip()[:1000]
    if reason not in REFUND_REASONS:
        return _action_response(False, "Choose a reason for the refund.")
    if reason == "Other" and not notes:
        return _action_response(False, "Tell us what happened when you choose Other.")

    now = datetime.now(timezone.utc).isoformat()
    amount = float(order.get("total") or 0)
    query_db(
        "INSERT INTO refund_requests (order_id, buyer_username, vendor_username, amount, "
        "reason, notes, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?, ?)",
        (order_id, user["username"], order.get("vendor_username") or "",
         amount, reason, notes, now, now),
    )
    row = query_db(
        "SELECT * FROM refund_requests WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (order_id,), one=True,
    )
    request_id = (row or {}).get("id")

    detail = (
        "Refund request #%s · Order #%s\n"
        "Amount: GH₵%.2f\nReason: %s\n%s"
        "Requested %s · %s.\n"
        "Open the order to approve or decline. Approving sends the money straight "
        "back to the buyer's BizHub Wallet."
        % (
            request_id, order_id, amount, reason,
            ("Notes: %s\n" % notes) if notes else "",
            format_bh_time(now), format_bh_date(now),
        )
    )
    notify_username(
        order.get("vendor_username"),
        "💸 Refund requested · Order #%s" % order_id,
        detail, _order_deep_link(order_id),
    )
    notify_admins(
        "💸 Refund requested · Order #%s" % order_id,
        detail, _order_deep_link(order_id),
        channels=("inapp", "whatsapp"),
    )
    wa = notify_admin_whatsapp("Refund Request · Order #%s" % order_id, detail)
    return _action_response(
        True,
        "Refund request sent. Administrators are notified and will get back to you shortly.",
        admin_whatsapp_link=wa.get("link") or "",
    )


@_route_if_free("/orders/<int:order_id>/refund-request/withdraw", "withdraw_order_refund", methods=["POST"])
def withdraw_order_refund(order_id):
    """Buyer changes their mind and pulls the request back."""
    user, order, rel = _order_for_viewer(order_id)
    if not user or not order:
        return _action_response(False, "That order no longer exists.")
    if not rel.get("is_buyer"):
        return _action_response(False, "Only the buyer can withdraw this request.")
    row = refund_request_open(order_id, user["username"])
    if not row:
        return _action_response(False, "There is no open refund request on this order.")
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "UPDATE refund_requests SET status = 'Withdrawn', decided_by = ?, decided_at = ?, "
        "updated_at = ? WHERE id = ?",
        (user["username"], now, now, row["id"]),
    )
    notify_username(
        order.get("vendor_username"),
        "↩ Refund request withdrawn · Order #%s" % order_id,
        "@%s withdrew their refund request for order #%s on %s · %s. No action needed."
        % (user["username"], order_id, format_bh_time(now), format_bh_date(now)),
        _order_deep_link(order_id),
    )
    return _action_response(True, "Refund request withdrawn.")


@_route_if_free("/refunds/<int:request_id>/approve", "approve_order_refund", methods=["POST"])
def approve_order_refund(request_id):
    """Seller or admin approves a refund request and the money moves."""
    user, _, _ = _order_for_viewer(0)
    if not user:
        return _action_response(False, "Please sign in again.")
    row = query_db("SELECT * FROM refund_requests WHERE id = ?", (request_id,), one=True)
    if not row:
        return _action_response(False, "That refund request no longer exists.")
    order = query_db("SELECT * FROM orders WHERE id = ?", (row["order_id"],), one=True)
    if not order:
        return _action_response(False, "That order no longer exists.")
    is_seller = str(order.get("vendor_username") or "") == user["username"]
    if not (is_seller or is_admin()):
        return _action_response(False, "Only the seller or an admin can decide this request.")
    if row.get("status") not in ("Pending", "Approved"):
        return _action_response(False, "This request has already been decided.")

    now = datetime.now(timezone.utc).isoformat()
    note = (request.form.get("note") or "").strip()[:500]
    ok, message = _try_refund_order(order, "Refund for order #%s: %s" % (row["order_id"], row.get("reason")))
    status = "Refunded" if ok else "Approved"
    query_db(
        "UPDATE refund_requests SET status = ?, vendor_note = ?, decided_by = ?, "
        "decided_at = ?, refunded_at = ?, updated_at = ? WHERE id = ?",
        (status, note, user["username"], now, now if ok else None, now, request_id),
    )
    if ok:
        query_db(
            "INSERT INTO order_events (order_id, actor_username, status, reason, created_at) "
            "VALUES (?, ?, 'Refunded', ?, ?)",
            (row["order_id"], user["username"], "Refund approved: %s" % row.get("reason"), now),
        )
    notify_username(
        row.get("buyer_username"),
        ("✅ Refund sent · Order #%s" if ok else "✅ Refund approved · Order #%s") % row["order_id"],
        (
            "Your refund for order #%s was approved.\n%s\n%s"
            "Decided %s · %s."
            % (
                row["order_id"], message,
                ("Seller note: %s\n" % note) if note else "",
                format_bh_time(now), format_bh_date(now),
            )
        ),
        _order_deep_link(row["order_id"]),
        channels=("inapp", "push", "email", "whatsapp"),
    )
    if not ok:
        notify_admins(
            "⚠ Refund needs manual settlement · Order #%s" % row["order_id"],
            "Refund request #%s was approved but could not be settled automatically.\n%s"
            % (request_id, message),
            _order_deep_link(row["order_id"]),
        )
    return _action_response(True, message, tab="vendor" if is_seller else "customer")


@_route_if_free("/refunds/<int:request_id>/reject", "reject_order_refund", methods=["POST"])
def reject_order_refund(request_id):
    """Seller or admin declines a refund request, with a reason the buyer sees."""
    user, _, _ = _order_for_viewer(0)
    if not user:
        return _action_response(False, "Please sign in again.")
    row = query_db("SELECT * FROM refund_requests WHERE id = ?", (request_id,), one=True)
    if not row:
        return _action_response(False, "That refund request no longer exists.")
    order = query_db("SELECT * FROM orders WHERE id = ?", (row["order_id"],), one=True)
    if not order:
        return _action_response(False, "That order no longer exists.")
    is_seller = str(order.get("vendor_username") or "") == user["username"]
    if not (is_seller or is_admin()):
        return _action_response(False, "Only the seller or an admin can decide this request.")
    if row.get("status") not in ("Pending", "Approved"):
        return _action_response(False, "This request has already been decided.")

    note = (request.form.get("note") or "").strip()[:500]
    if not note:
        return _action_response(False, "Add a short reason so the buyer understands the decision.")
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "UPDATE refund_requests SET status = 'Rejected', vendor_note = ?, decided_by = ?, "
        "decided_at = ?, updated_at = ? WHERE id = ?",
        (note, user["username"], now, now, request_id),
    )
    notify_username(
        row.get("buyer_username"),
        "❌ Refund declined · Order #%s" % row["order_id"],
        "Your refund request for order #%s was declined.\nReason: %s\n"
        "Decided %s · %s.\n"
        "If you disagree, open a dispute on the order and an admin will review it."
        % (row["order_id"], note, format_bh_time(now), format_bh_date(now)),
        _order_deep_link(row["order_id"]),
        channels=("inapp", "push", "email"),
    )
    return _action_response(True, "Refund request declined. The buyer has been told why.",
                            tab="vendor" if is_seller else "customer")


@_route_if_free("/orders/<int:order_id>/dispute", "raise_order_dispute", methods=["POST"])
def raise_order_dispute(order_id):
    """Buyer opens a dispute on a paid order."""
    user, order, rel = _order_for_viewer(order_id)
    if not user:
        return _action_response(False, "Please sign in again.")
    if not order:
        return _action_response(False, "That order no longer exists.")
    if not rel.get("is_buyer"):
        return _action_response(False, "Only the buyer can open a dispute on this order.")
    if not order_can_dispute(order):
        return _action_response(False, "A dispute can only be opened on a paid order.")
    if dispute_open(order_id):
        return _action_response(False, "There is already an open dispute on this order.")

    category = (request.form.get("category") or "").strip()
    details = (request.form.get("details") or "").strip()[:2000]
    if category not in DISPUTE_CATEGORIES:
        return _action_response(False, "Choose what the dispute is about.")
    if len(details) < 10:
        return _action_response(False, "Describe what happened in at least a sentence.")

    now = datetime.now(timezone.utc).isoformat()
    subject = "%s · Order #%s" % (category, order_id)
    query_db(
        "INSERT INTO disputes (reporter_id, order_id, subject, details, status, category, "
        "vendor_username, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'Pending', ?, ?, ?, ?)",
        (user["id"], order_id, subject, details, category,
         order.get("vendor_username") or "", now, now),
    )
    row = query_db(
        "SELECT * FROM disputes WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (order_id,), one=True,
    )
    dispute_id = (row or {}).get("id")
    if dispute_id:
        query_db(
            "INSERT INTO dispute_messages (dispute_id, author_username, author_role, body, created_at) "
            "VALUES (?, ?, 'buyer', ?, ?)",
            (dispute_id, user["username"], details, now),
        )
    body = (
        "Dispute #%s · Order #%s\nCategory: %s\n%s\n"
        "Opened %s · %s.\n"
        "Reply on the order to give your side. An admin can rule on it if you "
        "cannot agree."
        % (dispute_id, order_id, category, details, format_bh_time(now), format_bh_date(now))
    )
    notify_username(
        order.get("vendor_username"),
        "⚠ Dispute opened · Order #%s" % order_id,
        body, _order_deep_link(order_id),
    )
    notify_admins(
        "⚠ Dispute opened · Order #%s" % order_id,
        body, _order_deep_link(order_id),
        channels=("inapp", "whatsapp"),
    )
    wa = notify_admin_whatsapp("Dispute · Order #%s" % order_id, body)
    return _action_response(
        True, "Dispute opened. Administrators are notified and will get back to you shortly.",
        admin_whatsapp_link=wa.get("link") or "",
    )


@_route_if_free("/disputes/<int:dispute_id>/reply", "reply_to_dispute", methods=["POST"])
def reply_to_dispute(dispute_id):
    """Any party on the order can add to the dispute thread."""
    user, _, _ = _order_for_viewer(0)
    if not user:
        return _action_response(False, "Please sign in again.")
    dispute = query_db("SELECT * FROM disputes WHERE id = ?", (dispute_id,), one=True)
    if not dispute:
        return _action_response(False, "That dispute no longer exists.")
    order = query_db("SELECT * FROM orders WHERE id = ?", (dispute.get("order_id"),), one=True)
    if not order:
        return _action_response(False, "That order no longer exists.")
    is_buyer = str(order.get("customer_username") or "") == user["username"]
    is_seller = str(order.get("vendor_username") or "") == user["username"]
    if not (is_buyer or is_seller or is_admin()):
        return _action_response(False, "You are not part of this dispute.")
    if dispute.get("status") in ("Resolved", "Rejected"):
        return _action_response(False, "This dispute is already closed.")

    body = (request.form.get("body") or "").strip()[:2000]
    if len(body) < 2:
        return _action_response(False, "Write a message first.")
    now = datetime.now(timezone.utc).isoformat()
    role = "admin" if is_admin() else ("seller" if is_seller else "buyer")
    query_db(
        "INSERT INTO dispute_messages (dispute_id, author_username, author_role, body, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (dispute_id, user["username"], role, body, now),
    )
    if dispute.get("status") == "Pending":
        query_db(
            "UPDATE disputes SET status = 'Under review', updated_at = ? WHERE id = ?",
            (now, dispute_id),
        )
    link = _order_deep_link(order["id"])
    title = "💬 New reply on dispute #%s" % dispute_id
    message = "@%s (%s) replied on the dispute for order #%s:\n%s\n%s · %s" % (
        user["username"], role, order["id"], body, format_bh_time(now), format_bh_date(now),
    )
    for target in (order.get("customer_username"), order.get("vendor_username")):
        if target and target != user["username"]:
            notify_username(target, title, message, link)
    if not is_admin():
        notify_admins(title, message, link, channels=("inapp", "whatsapp"))
        notify_admin_whatsapp("Dispute · Order #%s" % order["id"], message)
    return _action_response(True, "Reply sent.")


@_route_if_free("/disputes/<int:dispute_id>/resolve", "resolve_order_dispute", methods=["POST"])
def resolve_order_dispute(dispute_id):
    """Seller or admin closes a dispute with a ruling."""
    user, _, _ = _order_for_viewer(0)
    if not user:
        return _action_response(False, "Please sign in again.")
    dispute = query_db("SELECT * FROM disputes WHERE id = ?", (dispute_id,), one=True)
    if not dispute:
        return _action_response(False, "That dispute no longer exists.")
    order = query_db("SELECT * FROM orders WHERE id = ?", (dispute.get("order_id"),), one=True)
    if not order:
        return _action_response(False, "That order no longer exists.")
    is_seller = str(order.get("vendor_username") or "") == user["username"]
    if not (is_seller or is_admin()):
        return _action_response(False, "Only the seller or an admin can close this dispute.")
    if dispute.get("status") in ("Resolved", "Rejected"):
        return _action_response(False, "This dispute is already closed.")

    outcome = (request.form.get("outcome") or "Resolved").strip()
    if outcome not in ("Resolved", "Rejected"):
        outcome = "Resolved"
    resolution = (request.form.get("resolution") or "").strip()[:1000]
    if not resolution:
        return _action_response(False, "Write the ruling so both sides know where they stand.")

    now = datetime.now(timezone.utc).isoformat()
    query_db(
        "UPDATE disputes SET status = ?, resolution = ?, resolved_by = ?, resolved_at = ?, "
        "updated_at = ? WHERE id = ?",
        (outcome, resolution, user["username"], now, now, dispute_id),
    )
    query_db(
        "INSERT INTO dispute_messages (dispute_id, author_username, author_role, body, created_at) "
        "VALUES (?, ?, 'admin', ?, ?)",
        (dispute_id, user["username"], "Ruling: %s" % resolution, now),
    )
    query_db(
        "INSERT INTO order_events (order_id, actor_username, status, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (order["id"], user["username"], "Dispute " + outcome.lower(),
         resolution, now),
    )
    title = ("✅ Dispute resolved · Order #%s" if outcome == "Resolved" else "❌ Dispute closed · Order #%s") % order["id"]
    message = (
        "Dispute #%s on order #%s has been %s by @%s.\nRuling: %s\n%s · %s"
        % (dispute_id, order["id"], outcome.lower(), user["username"], resolution,
           format_bh_time(now), format_bh_date(now))
    )
    for target in (order.get("customer_username"), order.get("vendor_username")):
        if target and target != user["username"]:
            notify_username(target, title, message, _order_deep_link(order["id"]),
                            channels=("inapp", "push", "email"))
    return _action_response(True, "Dispute closed. Both sides have been notified.",
                            tab="vendor" if is_seller else "customer")


@app.route("/place-order", methods=["POST"])
def place_order():
    # Guests check out too: a lightweight user row keyed by phone keeps orders,
    # coupons and vendor notifications working unchanged.
    guest_phone = request.form.get("guest_whatsapp", "").strip()
    guest_name = request.form.get("guest_name", "Guest Buyer").strip() or "Guest Buyer"
    guest_email = request.form.get("guest_email", "").strip()
    is_guest_order = False
    if session.get("username"):
        customer_username = session["username"]
    else:
        guest_digits = normalize_whatsapp_number(guest_phone)
        if not guest_digits:
            return redirect(url_for("cart_page", guest_error="Enter your WhatsApp number to check out as a guest."))
        if "@" not in guest_email:
            return redirect(url_for("cart_page", guest_error="Enter an email address so Paystack can send your receipt."))
        # The guest's handle comes from the name they typed, never their phone
        # number: "@guest_teamily" for "teamily". Sellers see this handle in
        # the order notification, so it must not leak a contact number.
        guest_slug = re.sub(r"[^a-z0-9]+", "_", guest_name.lower()).strip("_") or "buyer"
        customer_username = f"guest_{guest_slug}"
        is_guest_order = True
        guest_region = (session.get("cart_region") or "").strip()
        guest_town = (session.get("cart_town") or "").strip()
        existing_guest = query_db("SELECT id, email FROM users WHERE username = ?", (customer_username,), one=True)
        if existing_guest and (existing_guest.get("email") or "").strip().lower() != guest_email.lower():
            # Another guest already uses this name: keep both accounts apart
            # instead of overwriting the first one's details.
            _suffix = 2
            while query_db("SELECT id FROM users WHERE username = ?", (f"{customer_username}_{_suffix}",), one=True):
                _suffix += 1
            customer_username = f"{customer_username}_{_suffix}"
            existing_guest = None
        if existing_guest:
            query_db(
                "UPDATE users SET email = ?, whatsapp_number = ?, company_name = ?, delivery_region = ?, delivery_town = ? WHERE id = ?",
                (guest_email, guest_phone, guest_name, guest_region, guest_town, existing_guest["id"]),
            )
        else:
            query_db(
                "INSERT INTO users (username, email, password_hash, role, seller_type, plan, whatsapp_number, company_name, delivery_region, delivery_town, registered_at) VALUES (?, ?, ?, 'Customer', 'Individual', 'basic', ?, ?, ?, ?, ?)",
                (customer_username, guest_email, generate_password_hash(secrets.token_urlsafe(32)), guest_phone, guest_name, guest_region, guest_town, datetime.now(timezone.utc).isoformat()),
            )
        session["username"] = customer_username
        session["role"] = "Customer"
        session["guest_checkout"] = True
        # Remember the name the guest typed so the login page can prefill the
        # "Desired Username" field if they later register as a customer/vendor.
        session["guest_prefill_username"] = guest_slug
    delivery_address = (request.form.get("delivery_address") or "").strip()[:500]
    if not delivery_address:
        return redirect(url_for("cart_page", guest_error="Enter a delivery address before continuing to Paystack."))
    try:
        delivery_latitude = float(request.form.get("delivery_latitude")) if request.form.get("delivery_latitude") else None
        delivery_longitude = float(request.form.get("delivery_longitude")) if request.form.get("delivery_longitude") else None
    except (TypeError, ValueError):
        return redirect(url_for("cart_page", guest_error="Choose a valid map location or enter the delivery address again."))
    if delivery_latitude is not None and not -90 <= delivery_latitude <= 90:
        return redirect(url_for("cart_page", guest_error="The selected map latitude is invalid."))
    if delivery_longitude is not None and not -180 <= delivery_longitude <= 180:
        return redirect(url_for("cart_page", guest_error="The selected map longitude is invalid."))
    customer_record = query_db("SELECT email FROM users WHERE username = ?", (customer_username,), one=True)
    if not customer_record or not customer_record.get("email"):
        return redirect(url_for("cart_page", guest_error="Add an email address to your account before checkout."))
    cart = session.get("cart") or {}
    if isinstance(cart, list):
        cart = {str(pid): 1 for pid in cart}
    cart_notes = _cart_notes()
    try:
        cart = {str(k): int(v) for k, v in cart.items() if int(v) > 0}
    except (TypeError, ValueError):
        return redirect(url_for("home", listing_error="Your cart contains an invalid quantity."))
    if not cart:
        return redirect(url_for("home"))
    ids = [int(k) for k in cart]
    placeholders = ",".join("?" for _ in ids)
    items = query_db(f"SELECT * FROM products WHERE id IN ({placeholders}) AND status = 'Available'", ids) or []
    # A stale cart may still hold the seller's own listings. Drop them rather
    # than letting a vendor buy from themselves.
    if session.get("username"):
        own_ids = {int(item["id"]) for item in items if str(item["seller"]) == session["username"]}
        if own_ids:
            items = [item for item in items if int(item["id"]) not in own_ids]
            cart = {k: v for k, v in cart.items() if int(k) not in own_ids}
            session["cart"] = cart
            session.modified = True
            if not items:
                return redirect(url_for("cart_page", guest_error="Sellers can't buy their own listings. Remove them from your cart to continue."))
            ids = [int(k) for k in cart]
            placeholders = ",".join("?" for _ in ids)
    by_id = {int(item["id"]): item for item in items}
    if len(by_id) != len(ids):
        return redirect(url_for("home", listing_error="One or more cart items are no longer available."))
    for item in items:
        qty = cart[str(item["id"])]
        # Kitchen meals are made to order, so they are never capped by stock.
        if item.get("category") != "Fast Food" and qty > int(item["stock_quantity"]):
            return redirect(url_for("home", listing_error=f"Only {item['stock_quantity']} available for {item['title']}."))
    # One checkout covers the whole basket. The buyer types the delivery
    # address once; the server splits the basket into one order per vendor so
    # every seller still sees and approves only their own items, while the
    # buyer is never bounced back to the cart to repeat the address.
    requested_seller = (request.form.get("seller") or "").strip()
    if requested_seller:
        items = [item for item in items if str(item["seller"]) == requested_seller]
        if not items:
            return redirect(url_for("cart_page", guest_error="Those items are no longer in your basket. Refresh and try again."))
    vendor_groups = {}
    for item in items:
        vendor_groups.setdefault(str(item["seller"]), []).append(item)
    if not vendor_groups:
        return redirect(url_for("cart_page", guest_error="Your basket has no items to order."))
    checkout_vendors = set(vendor_groups)
    # "order_request" is the cart's default: the order is created and sent to
    # the vendor for approval, and payment happens later on the Orders page.
    # Coercing it to "paystack" used to abort the insert whenever Paystack was
    # unconfigured or the vendor had no subaccount, which is why a buyer landed
    # on "No orders yet" right after checking out.
    payment_method = (request.form.get("payment_method") or "order_request").strip().lower()
    if payment_method not in ("paystack", "wallet", "order_request"):
        payment_method = "order_request"
    if payment_method == "paystack" and len(checkout_vendors) > 1:
        # Paystack settles one seller per transaction, so a mixed basket is
        # sent as order requests and each order is paid once it is approved.
        payment_method = "order_request"
    if payment_method == "paystack" and not PAYSTACK_SECRET:
        return redirect(url_for("cart_page", guest_error="Online payment is not configured yet. Please try again later."))
    checkout_vendor = query_db(
        "SELECT id, paystack_subaccount_code FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
        (next(iter(checkout_vendors)),), one=True,
    )
    if payment_method == "paystack" and (not checkout_vendor or not checkout_vendor.get("paystack_subaccount_code")):
        return redirect(url_for("cart_page", guest_error="This vendor has not connected a Paystack payout account yet."))
    now_iso = datetime.now(timezone.utc).isoformat()
    # The vendor needs the buyer's (or the gift receiver's) delivery location,
    # not the listing's own location.
    buyer_location_label = ", ".join(
        part for part in ((session.get("cart_town") or "").strip(), (session.get("cart_region") or "").strip()) if part
    ) or delivery_address or "Not provided"
    order_unit_prices = {}
    checkout_promo_map = active_promos_for_products([item["id"] for item in items], now_iso)
    for item in items:
        promo = checkout_promo_map.get(int(item["id"]))
        order_unit_prices[int(item["id"])] = promo_effective_price(item, promo)
    created_at = now_iso
    # Prepare the gift table before the checkout transaction opens: its DDL
    # must never run while this connection holds a write lock.
    if session.get("gift") and _ensure_gift_table:
        _ensure_gift_table()
    # Loyalty reward: one item, capped, applied to the vendor order that holds it.
    loyalty_preview = None
    loyalty_target_id = None
    try:
        import loyalty_engine
        _loyalty_lines = [
            {
                "id": item["id"],
                "title": item["title"],
                "discounted_line_total": order_unit_prices[int(item["id"])] * cart[str(item["id"])],
            }
            for item in items
        ]
        _buyer = query_db("SELECT id FROM users WHERE username = ?", (customer_username,), one=True)
        if _buyer:
            loyalty_preview = loyalty_engine.preview_cart_discount(_buyer["id"], _loyalty_lines)
            if loyalty_preview:
                loyalty_target_id = loyalty_preview.get("item_id")
    except Exception:
        logger.warning("Loyalty preview failed", exc_info=True)
        loyalty_preview = None
        loyalty_target_id = None
    for _col in ("seller_payout", "platform_subsidy"):
        for _sql in (
            f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {_col} REAL NOT NULL DEFAULT 0",
            f"ALTER TABLE orders ADD COLUMN {_col} REAL NOT NULL DEFAULT 0",
        ):
            try:
                query_db(_sql)
                break
            except Exception:
                continue
    conn = open_db()
    try:
        conn.execute("BEGIN")
        active_coupon = None
        coupon_code = session.get("coupon_code")
        if coupon_code:
            active_coupon = conn.execute(
                "SELECT c.*, u.username FROM coupons c JOIN users u ON u.id = c.vendor_id WHERE c.code = ? AND c.active = 1 AND (c.expires_at IS NULL OR c.expires_at = '' OR c.expires_at >= ?)",
                (str(coupon_code).strip().upper(), datetime.now(timezone.utc).date().isoformat())
            ).fetchone()
            if active_coupon:
                existing_redemption = conn.execute(
                    "SELECT id FROM coupon_redemptions WHERE coupon_id = ? AND customer_id = (SELECT id FROM users WHERE username = ?)",
                    (active_coupon["id"], customer_username)
                ).fetchone()
                if existing_redemption:
                    conn.rollback()
                    session.pop("coupon_code", None)
                    return redirect(url_for("home", listing_error="You have already redeemed this coupon."))
                max_redemptions = int(active_coupon["max_redemptions"] or 0)
                if max_redemptions > 0:
                    used_total = conn.execute("SELECT COUNT(*) AS count FROM coupon_redemptions WHERE coupon_id = ?", (active_coupon["id"],)).fetchone()
                    if int(used_total["count"] or 0) >= max_redemptions:
                        conn.rollback()
                        session.pop("coupon_code", None)
                        return redirect(url_for("home", listing_error="This coupon has reached its redemption limit."))
        discount_amount = 0.0
        if active_coupon:
            discount_amount = sum(
                order_unit_prices[int(item["id"])] * cart[str(item["id"])] * float(active_coupon["discount"]) / 100
                for item in items if item["seller"] == active_coupon["username"]
            )
            if discount_amount <= 0:
                active_coupon = None
        gift_details = session.get("gift") or {}
        # The wrap is a one-off add-on: charge it on the first vendor order only,
        # even when the buyer pays several vendors from the same basket.
        gift_wrap_fee = 0.0 if gift_details.get("wrap_fee_charged") else float(gift_details.get("wrap_fee") or 0)
        order_region = (session.get("cart_region") or "").strip()
        order_town = (session.get("cart_town") or "").strip()
        # Every order from this checkout shares one token, so the buyer sees a
        # single batch and the seller sees a single buyer.
        checkout_group = "CHK-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3).upper()
        external_vendor_notifications = []
        vendor_live_publishes = []
        created_order_ids = []
        coupon_order_id = None
        gift_order_id = None
        loyalty_order_id = None
        for seller_username, seller_items in vendor_groups.items():
            seller_subtotal = sum(
                order_unit_prices[int(item["id"])] * cart[str(item["id"])] for item in seller_items
            )
            seller_discount = 0.0
            if active_coupon and seller_username == active_coupon["username"]:
                seller_discount = sum(
                    order_unit_prices[int(item["id"])] * cart[str(item["id"])] * float(active_coupon["discount"]) / 100
                    for item in seller_items
                )
            is_first_order = gift_order_id is None
            seller_gift_fee = gift_wrap_fee if is_first_order else 0.0
            # A loyalty reward covers exactly one item, so it lands on the
            # vendor order that actually contains that item.
            seller_loyalty = 0.0
            if loyalty_preview and loyalty_target_id is not None and any(
                str(item["id"]) == str(loyalty_target_id) for item in seller_items
            ):
                seller_loyalty = float(loyalty_preview.get("amount") or 0)
            seller_total = max(0.0, seller_subtotal - seller_discount - seller_loyalty) + seller_gift_fee
            # The buyer pays the discounted total; the vendor is paid in full
            # and BizHub settles the loyalty difference by MoMo.
            seller_payout = max(0.0, seller_subtotal - seller_discount) + seller_gift_fee
            cur = conn.execute(
                "INSERT INTO orders (customer_username, total, status, payment_status, coupon_code, discount_amount, created_at, delivery_address, delivery_latitude, delivery_longitude, delivery_region, delivery_town, vendor_username, approval_status, gift_wrap_fee, checkout_group) VALUES (?, ?, 'Pending', 'Unpaid', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Awaiting vendor approval', ?, ?)",
                (customer_username, round(seller_total, 2), active_coupon["code"] if active_coupon and seller_discount > 0 else None, round(seller_discount, 2), created_at, delivery_address, delivery_latitude, delivery_longitude, order_region, order_town, seller_username, round(seller_gift_fee, 2), checkout_group)
            )
            order_id = cur.lastrowid
            created_order_ids.append(order_id)
            if seller_loyalty > 0:
                conn.execute(
                    "UPDATE orders SET loyalty_discount = ?, loyalty_token = ?, seller_payout = ?, platform_subsidy = ? WHERE id = ?",
                    (round(seller_loyalty, 2), loyalty_preview.get("token"), round(seller_payout, 2), round(seller_loyalty, 2), order_id),
                )
                loyalty_order_id = order_id
            if is_first_order:
                # The gift note and wrap belong to the checkout, not to one
                # seller, so they ride on the first order it creates.
                gift_order_id = order_id
                _save_order_gift(conn, order_id)
            if active_coupon and seller_discount > 0 and coupon_order_id is None:
                coupon_order_id = order_id
            order_lines = []
            for item in seller_items:
                qty = cart[str(item["id"])]
                unit_price = order_unit_prices[int(item["id"])]
                serving_note = cart_notes.get(str(item["id"])) or None
                conn.execute(
                    "INSERT INTO order_items (order_id, product_id, seller, title, price, quantity, serving_note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (order_id, item["id"], item["seller"], item["title"], unit_price, qty, serving_note)
                )
                conn.execute(
                    "INSERT INTO vendor_sales_ledger (vendor_username, order_id, product_id, title, quantity, unit_price, total, customer_username, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (item["seller"], order_id, item["id"], item["title"], qty, unit_price,
                     round(unit_price * qty, 2), customer_username, created_at)
                )
                line = "%s x%s — GH₵%.2f" % (item["title"], qty, unit_price * qty)
                if serving_note:
                    line += "  (serving: %s)" % serving_note
                order_lines.append(line)
            # One alert per buyer per seller, however many items they bought.
            # A six-item basket used to fire six separate notifications.
            vendor = conn.execute(
                "SELECT id FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')",
                (seller_username,),
            ).fetchone()
            if vendor:
                # Contact details stay hidden until the buyer has paid: a
                # seller who can phone the buyer could settle off-platform
                # and BizHub would lose its 3% fee.
                buyer_label = customer_username
                message = (
                    "New order from @%s — %d item%s, GH₵%.2f total.\n%s\n"
                    "Buyer location: %s.\nOrder #%s placed %s · %s.\n"
                    "Please respond quickly — approving fast keeps customers happy and builds "
                    "a strong customer-vendor relationship. Once you approve, keep the buyer "
                    "updated on payment confirmation and delivery details."
                    % (
                        buyer_label,
                        len(seller_items),
                        "" if len(seller_items) == 1 else "s",
                        seller_total,
                        "\n".join(order_lines),
                        buyer_location_label,
                        order_id,
                        format_bh_time(created_at),
                        format_bh_date(created_at),
                    )
                )
                conn.execute(
                    "INSERT INTO vendor_notifications (vendor_id, order_id, product_id, customer_username, item_name, price, location, message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        vendor["id"], order_id, None, customer_username,
                        "%d item%s" % (len(seller_items), "" if len(seller_items) == 1 else "s"),
                        seller_total, buyer_location_label, message, created_at,
                    )
                )
                external_vendor_notifications.append((vendor["id"], "New order", message, order_id))
                if seller_loyalty > 0:
                    external_vendor_notifications.append((
                        vendor["id"], "BizHub covers a loyalty discount",
                        "Order #%s includes a GH\u20b5%.2f loyalty reward claimed by the buyer. "
                        "You will still be paid the full GH\u20b5%.2f for this order \u2014 BizHub covers the "
                        "GH\u20b5%.2f difference and settles it to your MoMo manually."
                        % (order_id, seller_loyalty, seller_payout, seller_loyalty),
                        order_id, ("inapp", "email"),
                    ))
                vendor_live_publishes.append((vendor["id"], created_at))
        if active_coupon and coupon_order_id:
            customer = conn.execute("SELECT id FROM users WHERE username = ?", (customer_username,)).fetchone()
            if not customer:
                conn.rollback()
                return redirect(url_for("login"))
            try:
                conn.execute(
                    "INSERT INTO coupon_redemptions (coupon_id, customer_id, order_id, redeemed_at) VALUES (?, ?, ?, ?)",
                    (active_coupon["id"], customer["id"], coupon_order_id, created_at)
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                session.pop("coupon_code", None)
                return redirect(url_for("home", listing_error="This coupon can only be redeemed once per customer."))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    # The reward is marked spent only after the order is safely committed, so a
    # failed checkout never burns a member's benefit.
    if loyalty_order_id and loyalty_preview:
        try:
            import loyalty_engine
            _buyer = query_db("SELECT id FROM users WHERE username = ?", (customer_username,), one=True)
            if _buyer:
                loyalty_engine.redeem_on_order(
                    _buyer["id"], loyalty_order_id,
                    float(loyalty_preview.get("amount") or 0),
                    loyalty_preview.get("token"),
                )
        except Exception:
            logger.warning("Loyalty redemption failed for order %s", loyalty_order_id, exc_info=True)
    if gift_wrap_fee > 0 and gift_order_id:
        _post_gift_wrap_fee_to_ledger(gift_order_id, gift_details.get("wrap") or "gift", gift_wrap_fee)
        gift_details["wrap_fee_charged"] = True
        session["gift"] = gift_details
        session.modified = True
    for vendor_id, stamp in vendor_live_publishes:
        # Flash the seller's open tabs the moment the order is committed.
        try:
            _core._live_publish_vendor_row(vendor_id, stamp)
        except Exception:
            logger.debug("Vendor live banner publish skipped", exc_info=True)
    for entry in external_vendor_notifications:
        # Deep-link straight to the order so tapping the push or the in-app
        # alert lands the vendor on the exact order, not a generic list.
        recipient_id, title, message, order_id = entry[0], entry[1], entry[2], entry[3]
        channels = entry[4] if len(entry) > 4 else None
        vendor_link = url_for("order_history") + "?highlight_order=" + str(order_id)
        vendor_user = query_db("SELECT * FROM users WHERE id = ?", (recipient_id,), one=True)
        dispatch_external_notifications(vendor_user, title, message, vendor_link, channels)
        if channels and "inapp" in channels:
            try:
                _core.create_notification(
                    recipient_id, "order", title, message, vendor_link,
                    channels=("inapp",),
                )
            except Exception:
                logger.warning("Vendor in-app notice failed", exc_info=True)
    ordered_ids = {str(item["id"]) for item in items}
    remaining_cart = {
        str(k): v for k, v in (session.get("cart") or {}).items()
        if str(k) not in ordered_ids
    }
    if remaining_cart:
        session["cart"] = remaining_cart
    else:
        session.pop("cart", None)
        session.pop("cart_notes", None)
        session.pop("coupon_code", None)
    if payment_method in ("wallet", "order_request"):
        if len(created_order_ids) == 1:
            success_message = "Order request sent to the seller. You'll be notified the moment it is approved, then you can pay."
        else:
            refs = ", ".join(f"#{oid}" for oid in created_order_ids)
            success_message = (
                f"Order requests sent to {len(created_order_ids)} sellers ({refs}). "
                "Each seller approves their own items — you'll be notified as they do, then you can pay."
            )
        # Land the buyer on the order that was just created, not the top of the
        # list: the first order of the checkout is opened and the "Order sent"
        # note renders inside that order's own box.
        return redirect(url_for(
            "order_history",
            success=success_message,
            group=checkout_group,
            highlight_order=created_order_ids[0] if created_order_ids else "",
            tab="customer",
        ))
    return redirect(url_for("pay_marketplace_order", order_id=order_id))


@app.route("/orders/<int:order_id>/payment-sent", methods=["POST"])
def mark_payment_sent(order_id):
    if "username" not in session:
        return redirect(url_for("login"))
    query_db("UPDATE orders SET payment_status = 'Marked paid' WHERE id = ? AND customer_username = ? AND status = 'Pending' AND (paystack_reference IS NULL OR paystack_reference = '')", (order_id, session["username"]))
    customer = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if customer:
        create_notification(customer["id"], "order", "Payment marked", f"Order #{order_id} was marked as paid and is awaiting vendor confirmation.", url_for("order_history"))
    return redirect(url_for("order_history"))


# ── Vendor approval: one decision per buyer, one alert per buyer ───────────
def _vendor_awaiting_orders(vendor_username, buyer_username=None):
    """Every order this vendor still has to approve, optionally for one buyer."""
    sql = (
        "SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
        "WHERE oi.seller = ? AND o.status != 'Cancelled' "
        "AND COALESCE(o.approval_status, 'Awaiting vendor approval') = 'Awaiting vendor approval'"
    )
    args = [vendor_username]
    if buyer_username:
        sql += " AND o.customer_username = ?"
        args.append(buyer_username)
    sql += " ORDER BY o.id ASC"
    return query_db(sql, tuple(args)) or []


def _approval_response(ok, message):
    """Answer JSON for the in-place card, redirect for a plain form post."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"success": ok, "message": message}), (200 if ok else 400)
    if ok:
        return redirect(url_for("order_history", success=message, tab="vendor"))
    return redirect(url_for("order_history", error=message, tab="vendor"))


def _mark_orders_approved(orders, vendor_username):
    """Flip approval in one statement and leave an audit trail per order."""
    ids = [int(order["id"]) for order in orders]
    if not ids:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" for _ in ids)
    query_db(
        "UPDATE orders SET approval_status = 'Approved', approved_at = ? "
        "WHERE id IN (%s) AND COALESCE(approval_status, 'Awaiting vendor approval') = 'Awaiting vendor approval'"
        % placeholders,
        tuple([now] + ids),
    )
    for order_id in ids:
        query_db(
            "INSERT INTO order_events (order_id, actor_username, status, reason, created_at) "
            "VALUES (?, ?, 'Approved', ?, ?)",
            (order_id, vendor_username, "Vendor approved the order", now),
        )
    return len(ids)


@app.route("/vendor/orders/approve/<username>", methods=["POST"])
def approve_vendor_buyer(username):
    """Approve every order one buyer placed with this vendor.

    The button used to read "Approve all 3 orders" and approve them one by one,
    firing three separate alerts. Approval is one decision, so it is one
    statement and one notification listing every order and item.
    """
    if session.get("role") not in ("Vendor", "Fast Food"):
        return redirect(url_for("login"))
    vendor_username = session["username"]
    orders = _vendor_awaiting_orders(vendor_username, username)
    if not orders:
        return _approval_response(False, "There is nothing left to approve for that buyer.")
    _mark_orders_approved(orders, vendor_username)
    vendor = query_db("SELECT * FROM users WHERE username = ?", (vendor_username,), one=True)
    notify_buyer_orders_approved(orders, vendor)
    return _approval_response(
        True,
        "Approved %d order%s for @%s. The buyer has been told to pay."
        % (len(orders), "" if len(orders) == 1 else "s", username),
    )


@app.route("/vendor/orders/decline/<username>", methods=["POST"])
def decline_vendor_buyer(username):
    """Decline every order one buyer placed with this vendor, with one reason."""
    if session.get("role") not in ("Vendor", "Fast Food"):
        return redirect(url_for("login"))
    vendor_username = session["username"]
    reason = (request.form.get("reason") or "").strip()[:300] or "The seller could not fulfil this order."
    orders = _vendor_awaiting_orders(vendor_username, username)
    if not orders:
        return _approval_response(False, "There is nothing left to decline for that buyer.")
    now = datetime.now(timezone.utc).isoformat()
    ids = [int(order["id"]) for order in orders]
    placeholders = ",".join("?" for _ in ids)
    query_db(
        "UPDATE orders SET approval_status = 'Declined', approval_note = ? WHERE id IN (%s)" % placeholders,
        tuple([reason] + ids),
    )
    for order_id in ids:
        query_db(
            "INSERT INTO order_events (order_id, actor_username, status, reason, created_at) "
            "VALUES (?, ?, 'Declined', ?, ?)",
            (order_id, vendor_username, reason, now),
        )
    buyer = query_db("SELECT * FROM users WHERE username = ?", (username,), one=True)
    vendor = query_db("SELECT * FROM users WHERE username = ?", (vendor_username,), one=True)
    if buyer:
        vendor_label = (vendor or {}).get("company_name") or vendor_username
        create_notification(
            buyer["id"],
            "order",
            "⚠️ Order declined",
            "%s declined %s.\nReason: %s\nDeclined %s · %s\nYou were not charged."
            % (
                vendor_label,
                "order #%s" % ids[0] if len(ids) == 1 else "orders %s" % ", ".join("#%s" % i for i in ids),
                reason,
                format_bh_time(now),
                format_bh_date(now),
            ),
            url_for("order_history") + "?highlight_order=" + str(ids[0]),
            channels=("inapp", "push", "email"),
        )
    return _approval_response(
        True,
        "Declined %d order%s for @%s." % (len(orders), "" if len(orders) == 1 else "s", username),
    )


@app.route("/vendor/orders/approve-all", methods=["POST"])
def approve_all_vendor_orders():
    """Approve every waiting order across every buyer in one tap.

    Each buyer gets exactly one notification — never one per order — carrying
    their order numbers, items, total, delivery location, the approval time and
    a link that opens the order they need to pay.
    """
    if session.get("role") not in ("Vendor", "Fast Food"):
        return redirect(url_for("login"))
    vendor_username = session["username"]
    orders = _vendor_awaiting_orders(vendor_username)
    if not orders:
        return _approval_response(False, "No orders are waiting for approval.")
    _mark_orders_approved(orders, vendor_username)
    vendor = query_db("SELECT * FROM users WHERE username = ?", (vendor_username,), one=True)
    by_buyer = {}
    for order in orders:
        by_buyer.setdefault(order.get("customer_username") or "", []).append(order)
    for buyer_orders in by_buyer.values():
        notify_buyer_orders_approved(buyer_orders, vendor)
    return _approval_response(
        True,
        "Approved %d order%s for %d buyer%s. Every buyer has been notified."
        % (
            len(orders), "" if len(orders) == 1 else "s",
            len(by_buyer), "" if len(by_buyer) == 1 else "s",
        ),
    )


# ── Live order state: lets the page update itself without a reload ─────────
@app.route("/orders/live")
def orders_live_state():
    """Tiny JSON snapshot the orders page polls.

    Payment lands on the server, not in the browser, so the seller's page has
    to ask. This returns only the fields that can change, which keeps the poll
    cheap enough to run every few seconds on a phone.
    """
    if not session.get("username"):
        return jsonify({"ok": False, "error": "signed_out"}), 401
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"ok": False, "error": "signed_out"}), 401
    is_vendor = user["role"] in ("Vendor", "Fast Food")
    vendor_rows = []
    if is_vendor:
        vendor_rows = query_db(
            "SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE oi.seller = ? ORDER BY o.id DESC",
            (user["username"],),
        ) or []
    buyer_rows = query_db(
        "SELECT * FROM orders WHERE customer_username = ? ORDER BY id DESC",
        (user["username"],),
    ) or []
    payload = {}
    vendor_counts = {"all": 0, "pending": 0, "marked_paid": 0, "confirmed": 0}
    buyer_counts = {"all": 0, "pending": 0, "marked_paid": 0, "confirmed": 0}
    progress = {"placed": 0, "approved": 0, "paid": 0, "moving": 0, "delivered": 0, "cancelled": 0, "total": 0}

    def _count(bucket, stage):
        bucket["all"] += 1
        if stage in ("pending", "awaiting_payment"):
            bucket["pending"] += 1
        elif stage in ("marked_paid", "paid"):
            bucket["marked_paid"] += 1
        elif stage in ("delivered", "confirmed"):
            bucket["confirmed"] += 1

    for row in vendor_rows:
        _count(vendor_counts, order_stage_key(row))
    vendor_progress = {"placed": 0, "approved": 0, "paid": 0, "moving": 0, "delivered": 0, "cancelled": 0, "total": len(vendor_rows)}
    for row in vendor_rows:
        stage = order_stage_key(row)
        if stage in ("cancelled", "declined"):
            vendor_progress["cancelled"] += 1
        elif stage == "confirmed":
            vendor_progress["delivered"] += 1
        elif stage == "delivered":
            vendor_progress["moving"] += 1
        elif stage in ("paid", "marked_paid"):
            vendor_progress["paid"] += 1
        elif stage == "awaiting_payment":
            vendor_progress["approved"] += 1
        else:
            vendor_progress["placed"] += 1
    for row in buyer_rows:
        stage = order_stage_key(row)
        _count(buyer_counts, stage)
        progress["total"] += 1
        if stage in ("cancelled", "declined"):
            progress["cancelled"] += 1
        elif stage == "confirmed":
            progress["delivered"] += 1
        elif stage == "delivered":
            progress["moving"] += 1
        elif stage in ("paid", "marked_paid"):
            progress["paid"] += 1
        elif stage == "awaiting_payment":
            progress["approved"] += 1
        else:
            progress["placed"] += 1

    for row in vendor_rows + buyer_rows:
        order_id = int(row["id"])
        if str(order_id) in payload:
            continue
        stage = order_stage_key(row)
        pay_badge = order_payment_badge(row)
        appr_badge = order_approval_badge(row)
        payload[str(order_id)] = {
            "stage": stage,
            "stage_label": ORDER_STAGE_UI_LABELS.get(stage, stage),
            "status": row.get("status") or "Pending",
            "payment": row.get("payment_status") or "Unpaid",
            "approval": row.get("approval_status") or "Awaiting vendor approval",
            "badge": pay_badge["label"],
            "badge_css": pay_badge["css"],
            "badge_live": pay_badge["live"],
            "approval_badge": appr_badge["label"],
            "approval_css": appr_badge["css"],
            "paid_at": row.get("paystack_paid_at") or "",
            "seller_delivered_at": row.get("seller_delivered_at") or "",
            "buyer_confirmed_at": row.get("buyer_confirmed_at") or "",
        }
    fingerprint = "|".join(
        "%s:%s:%s:%s:%s:%s" % (
            key, value["stage"], value["payment"], value["approval"],
            value["seller_delivered_at"], value["buyer_confirmed_at"],
        )
        for key, value in sorted(payload.items())
    )
    version = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
    unread = {"vendor": 0, "buyer": 0}
    try:
        row = query_db(
            "SELECT COUNT(*) AS count FROM vendor_notifications "
            "WHERE vendor_id = ? AND is_read = 0 AND order_id IS NOT NULL",
            (user["id"],), one=True,
        )
        unread["vendor"] = int((row or {}).get("count") or 0)
        row = query_db(
            "SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0 "
            "AND notification_type IN ('order', 'delivery')",
            (user["id"],), one=True,
        )
        unread["buyer"] = int((row or {}).get("count") or 0)
    except Exception:
        pass
    return jsonify({
        "ok": True,
        "version": version,
        "orders": payload,
        "counts": vendor_counts,
        "vendor_counts": vendor_counts,
        "buyer_counts": buyer_counts,
        "progress": progress,
        "vendor_progress": vendor_progress,
        "unread": unread,
    })


@app.route("/vendor/orders/latest")
def vendor_orders_latest():
    """Cheap "did a new order arrive?" probe used by the sound alert."""
    if session.get("role") not in ("Vendor", "Fast Food"):
        return jsonify({"ok": False}), 403
    after = request.args.get("after", type=int) or 0
    row = query_db(
        "SELECT MAX(o.id) AS latest FROM orders o JOIN order_items oi ON oi.order_id = o.id "
        "WHERE oi.seller = ?",
        (session["username"],), one=True,
    )
    latest = int((row or {}).get("latest") or 0)
    new_count = 0
    if latest > after:
        counted = query_db(
            "SELECT COUNT(DISTINCT o.id) AS c FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE oi.seller = ? AND o.id > ?",
            (session["username"], after), one=True,
        )
        new_count = int((counted or {}).get("c") or 0)
    return jsonify({"ok": True, "latest_order_id": latest, "new_count": new_count})


def _paystack_order_callback_view():
    """Paystack returns the buyer here; verify, settle, then land on the order."""
    # routes_payments.py owns the canonical `paystack_order_callback` endpoint.
    # Claiming that same endpoint name here made Flask abort at import time with
    # "View function mapping is overwriting an existing endpoint function"
    # whenever both modules were loaded, because this module is imported first
    # and _route_if_free saw the name still free. Registering under a private
    # name keeps the import order irrelevant, and the request is handed to the
    # canonical handler as soon as it exists.
    canonical = app.view_functions.get("paystack_order_callback")
    if canonical is not None and canonical is not _paystack_order_callback_view:
        return canonical()
    reference = (request.args.get("reference") or request.args.get("trxref") or "").strip()
    if not reference:
        return redirect(url_for("order_history", error="Payment reference missing."))
    try:
        verified = _core._paystack_verify_transaction(reference)
    except Exception:
        logger.warning("Paystack verification failed for %s", reference, exc_info=True)
        return redirect(
            url_for("order_history", error="We could not verify that payment yet. Refresh in a moment.")
        )
    ok, order = _core._complete_marketplace_order_payment(reference, verified)
    if not ok or not order:
        return redirect(
            url_for(
                "order_history",
                error="Payment could not be confirmed. If you were debited, contact support@bizhubmarket.shop.",
            )
        )
    return redirect(
        url_for(
            "order_history",
            success="Payment received for order #%s. The seller has been notified." % order["id"],
            highlight_order=order["id"],
            tab="customer",
            paid=1,
        )
    )


# Only register when the canonical endpoint is still unclaimed. When
# routes_payments.py is loaded first it already serves this URL, so adding a
# second rule would only shadow it.
if "paystack_order_callback" not in app.view_functions:
    app.add_url_rule(
        "/paystack/order-callback",
        endpoint="paystack_order_callback_orders",
        view_func=_paystack_order_callback_view,
        methods=["GET"],
    )


def _ensure_order_user_state_table():
    """Per-user order state: 'deleted' (gone) or 'archived' (order history).

    One row per (order, username) so a buyer deleting an order never hides it
    from the seller, and vice versa.
    """
    try:
        query_db(
            "CREATE TABLE IF NOT EXISTS order_user_state ("
            "order_id INTEGER NOT NULL, username TEXT NOT NULL, state TEXT NOT NULL, "
            "updated_at TEXT, PRIMARY KEY (order_id, username))"
        )
    except Exception:
        logger.debug("order_user_state table check skipped", exc_info=True)


def _order_user_state_map(username):
    """{order_id: 'deleted'|'archived'} for one user."""
    _ensure_order_user_state_table()
    out = {}
    try:
        for row in query_db(
            "SELECT order_id, state FROM order_user_state WHERE username = ?",
            (username,),
        ) or []:
            out[int(row["order_id"])] = row["state"]
    except Exception:
        logger.debug("Could not read order_user_state", exc_info=True)
    return out


def _contact_unlocked(order):
    """True only once the order is approved AND paid.

    Before that, neither side may see the other's phone, WhatsApp or email:
    a buyer and seller who can talk directly could settle off-platform and
    BizHub would lose its 3% platform fee.
    """
    if not order:
        return False
    approval = (order.get("approval_status") or "").strip()
    payment = (order.get("payment_status") or "").strip().lower()
    status = (order.get("status") or "").strip().lower()
    paid = payment in ("paid", "confirmed") or status in ("confirmed", "completed")
    return approval == "Approved" and paid


@app.route("/orders")
def order_history():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    is_vendor = user["role"] in ["Vendor", "Fast Food"]
    raw_vendor_orders = (
        query_db(
            "SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE oi.seller = ? ORDER BY o.id DESC",
            (user["username"],),
        ) or []
    ) if is_vendor else []
    raw_customer_orders = query_db(
        "SELECT * FROM orders WHERE customer_username = ? ORDER BY id DESC",
        (user["username"],),
    ) or []

    # Two bulk queries instead of two per order. A buyer with forty orders used
    # to cost eighty round-trips on every page load, which is what made this
    # page feel hot and slow on a phone.
    all_ids = sorted({int(o["id"]) for o in (raw_vendor_orders + raw_customer_orders)})
    items_by_order = {}
    if all_ids:
        placeholders = ",".join("?" for _ in all_ids)
        for item in query_db(
            "SELECT oi.*, p.image_file AS image, p.location, "
            "COALESCE(u.company_name, u.username) AS vendor_name, u.id AS vendor_id, "
            "u.whatsapp_number AS vendor_whatsapp, u.business_location AS vendor_location, "
            "u.role AS vendor_role "
            "FROM order_items oi "
            "LEFT JOIN products p ON p.id = oi.product_id "
            "LEFT JOIN users u ON u.username = oi.seller "
            "WHERE oi.order_id IN (%s) ORDER BY oi.id ASC" % placeholders,
            tuple(all_ids),
        ) or []:
            items_by_order.setdefault(int(item["order_id"]), []).append(item)

    buyer_usernames = sorted({o.get("customer_username") for o in raw_vendor_orders if o.get("customer_username")})
    buyers = {}
    if buyer_usernames:
        placeholders = ",".join("?" for _ in buyer_usernames)
        for row in query_db(
            "SELECT username, whatsapp_number, alternate_phone, email, company_name, role "
            "FROM users WHERE username IN (%s)" % placeholders,
            tuple(buyer_usernames),
        ) or []:
            buyers[row["username"]] = row

    # Refund requests, disputes and their threads for every order on the page.
    # Three queries total, not three per order.
    refunds_by_order = {}
    disputes_by_order = {}
    dispute_messages_by_dispute = {}
    if all_ids:
        placeholders = ",".join("?" for _ in all_ids)
        for row in query_db(
            "SELECT * FROM refund_requests WHERE order_id IN (%s) ORDER BY id DESC" % placeholders,
            tuple(all_ids),
        ) or []:
            refunds_by_order.setdefault(int(row["order_id"]), row)
        for row in query_db(
            "SELECT * FROM disputes WHERE order_id IN (%s) ORDER BY id DESC" % placeholders,
            tuple(all_ids),
        ) or []:
            disputes_by_order.setdefault(int(row["order_id"]), row)
        dispute_ids = [int(d["id"]) for d in disputes_by_order.values() if d.get("id")]
        if dispute_ids:
            dph = ",".join("?" for _ in dispute_ids)
            for msg in query_db(
                "SELECT * FROM dispute_messages WHERE dispute_id IN (%s) ORDER BY id ASC" % dph,
                tuple(dispute_ids),
            ) or []:
                dispute_messages_by_dispute.setdefault(int(msg["dispute_id"]), []).append(msg)

    def _case_view(order_id):
        """Refund request, dispute and thread attached to one order."""
        oid = int(order_id)
        dispute = disputes_by_order.get(oid)
        return {
            "refund_request": refunds_by_order.get(oid),
            "dispute": dispute,
            "dispute_messages": dispute_messages_by_dispute.get(int(dispute["id"]), []) if dispute else [],
        }

    def _item_view(item, with_vendor=True, unlocked=False):
        view = {
            "name": item["title"],
            "price": item["price"],
            "quantity": item["quantity"],
            "serving_note": item.get("serving_note"),
            "image": item.get("image"),
        }
        if with_vendor:
            view["vendor_name"] = item.get("vendor_name") or item["seller"]
            view["vendor_id"] = item.get("vendor_id") or item["seller"]
            view["vendor_location"] = item.get("vendor_location") or ""
            view["vendor_role"] = item.get("vendor_role") or ""
            view["vendor_username"] = item.get("seller") or ""
            # The seller's WhatsApp is a contact channel: hidden until the
            # buyer has paid, so the two cannot settle off-platform.
            view["vendor_whatsapp"] = (
                normalize_whatsapp_number(item.get("vendor_whatsapp") or "") if unlocked else ""
            )
        return view

    vendor_orders = []
    for order in raw_vendor_orders:
        items = [i for i in items_by_order.get(int(order["id"]), []) if i.get("seller") == user["username"]]
        customer = buyers.get(order.get("customer_username")) or {}
        order_view = dict(order)
        unlocked = _contact_unlocked(order)
        order_view.update({
            "items": [_item_view(i, with_vendor=False) for i in items],
            "total": sum(float(i["price"]) * int(i["quantity"]) for i in items),
            "location": next((i.get("location") for i in items if i.get("location")), None),
            "contact_unlocked": unlocked,
            "customer_whatsapp": customer.get("whatsapp_number") if unlocked else None,
            "customer_phone": (customer.get("whatsapp_number") or customer.get("alternate_phone")) if unlocked else None,
            "customer_email": customer.get("email") if unlocked else None,
            "customer_name": customer.get("company_name") or order["customer_username"],
            "customer_role": customer.get("role") or "",
            "customer_is_vendor": (customer.get("role") or "") in ("Vendor", "Fast Food"),
        })
        order_view["stage"] = order_stage_key(order_view)
        order_view.update(_case_view(order["id"]))
        vendor_orders.append(order_view)

    customer_orders = []
    # Gift details and coupon percentages for the whole page in two queries,
    # not two per order. The Orders page renders a coupon checker and a gift
    # card on every unpaid order, so this has to stay flat.
    gifts_by_order = {}
    coupon_pct_by_code = {}
    if all_ids:
        try:
            _core._ensure_gift_table()
            placeholders = ",".join("?" for _ in all_ids)
            for row in query_db(
                "SELECT * FROM order_gifts WHERE order_id IN (%s)" % placeholders,
                tuple(all_ids),
            ) or []:
                gifts_by_order[int(row["order_id"])] = dict(row)
        except Exception:
            logger.warning("Could not load gift details for the orders page", exc_info=True)
        coupon_codes = sorted({
            str(o.get("coupon_code") or "").strip().upper()
            for o in raw_customer_orders if o.get("coupon_code")
        })
        if coupon_codes:
            placeholders = ",".join("?" for _ in coupon_codes)
            for row in query_db(
                "SELECT code, discount FROM coupons WHERE code IN (%s)" % placeholders,
                tuple(coupon_codes),
            ) or []:
                coupon_pct_by_code[str(row["code"]).upper()] = float(row["discount"] or 0)
    for order in raw_customer_orders:
        items = items_by_order.get(int(order["id"]), [])
        order_view = dict(order)
        order_view.update({
            "items": [_item_view(i, unlocked=_contact_unlocked(order)) for i in items],
            "location": next((i.get("location") for i in items if i.get("location")), None),
            "contact_unlocked": _contact_unlocked(order),
        })
        order_view["stage"] = order_stage_key(order_view)
        order_view.update(_case_view(order["id"]))
        order_view["gift"] = gifts_by_order.get(int(order["id"]))
        order_view["subtotal"] = round(
            sum(float(i["price"] or 0) * int(i["quantity"] or 0) for i in items), 2
        )
        order_view["coupon_pct"] = coupon_pct_by_code.get(
            str(order.get("coupon_code") or "").strip().upper(), 0.0
        )
        # A coupon code is only revealed once the seller has approved the
        # order for payment. Before that the buyer sees the discounted total
        # but never the code itself. has_coupon keeps the (hidden) coupon box
        # in the DOM so the live poll can reveal it the moment approval lands.
        order_view["has_coupon"] = bool(order.get("coupon_code"))
        if (order.get("approval_status") or "") != "Approved":
            order_view["coupon_code"] = None
            order_view["coupon_pct"] = 0.0
        customer_orders.append(order_view)
    orders = vendor_orders if is_vendor else customer_orders

    # ── Per-user delete / archive ─────────────────────────────────────────
    # A deleted order disappears from every list. An archived order leaves the
    # live lists and lives in Order history, alongside cancelled and completed
    # orders. State is per user, so one side's action never hides the other's.
    _state_map = _order_user_state_map(user["username"])
    _deleted_ids = {oid for oid, st in _state_map.items() if st == "deleted"}
    _archived_ids = {oid for oid, st in _state_map.items() if st == "archived"}

    def _is_history(order):
        oid = int(order.get("id") or 0)
        if oid in _archived_ids:
            return True
        return (order.get("stage") or "") == "cancelled"

    # A vendor's history covers both sides of the counter: orders they
    # received (as the seller) and orders they placed (as a buyer). Each row
    # carries a direction so the two are never confused.
    if is_vendor:
        history_orders = []
        for o in vendor_orders:
            if int(o.get("id") or 0) in _deleted_ids or not _is_history(o):
                continue
            row = dict(o)
            row["direction"] = "received"
            history_orders.append(row)
        for o in customer_orders:
            if int(o.get("id") or 0) in _deleted_ids or not _is_history(o):
                continue
            row = dict(o)
            row["direction"] = "placed"
            history_orders.append(row)
        history_orders.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
    else:
        history_orders = [
            o for o in customer_orders
            if int(o.get("id") or 0) not in _deleted_ids and _is_history(o)
        ]
    # ── History detail: cancellation facts and gift recipient ──────────────
    # A cancelled order must say which item was cancelled and why, and a gift
    # order must say who it was bought for. The gift note is buyer-only: a
    # seller never sees it, here or in any notification.
    if history_orders:
        _hist_ids = sorted({int(o.get("id") or 0) for o in history_orders if o.get("id")})
        _cancel_by_order = {}
        if _hist_ids:
            _ph = ",".join("?" for _ in _hist_ids)
            try:
                for ev in query_db(
                    "SELECT order_id, actor_username, status, reason, created_at FROM order_events "
                    "WHERE order_id IN (%s) AND status = 'Cancelled' ORDER BY id DESC" % _ph,
                    tuple(_hist_ids),
                ) or []:
                    _cancel_by_order.setdefault(int(ev["order_id"]), dict(ev))
            except Exception:
                logger.debug("Could not load cancellation events for history", exc_info=True)
        for row in history_orders:
            oid = int(row.get("id") or 0)
            ev = _cancel_by_order.get(oid)
            if ev:
                actor = (ev.get("actor_username") or "").strip()
                row["cancelled_by"] = actor
                row["cancelled_by_role"] = (
                    "buyer" if actor and actor == (row.get("customer_username") or "") else "seller"
                )
                row["cancel_reason"] = ev.get("reason") or ""
                row["cancelled_at"] = ev.get("created_at") or ""
                # Which items the canceller pulled: a seller cancels only
                # their own lines, a buyer cancels the whole order.
                if row.get("cancelled_by_role") == "seller" and actor:
                    row["cancelled_items"] = [
                        i.get("name") for i in (row.get("items") or [])
                        if (i.get("vendor_username") or i.get("vendor_name") or "") in (actor,)
                    ] or [i.get("name") for i in (row.get("items") or [])]
                else:
                    row["cancelled_items"] = [i.get("name") for i in (row.get("items") or [])]
            gift = gifts_by_order.get(oid)
            if gift is None:
                try:
                    gift = _core._gift_for_order(oid)
                except Exception:
                    gift = None
            if gift:
                row["gift"] = {
                    "recipient_name": gift.get("recipient_name") or "",
                    "recipient_phone": gift.get("recipient_phone") or "",
                    "recipient_address": gift.get("recipient_address") or "",
                    "wrap": gift.get("wrap") or "",
                    "wrap_fee": gift.get("wrap_fee") or 0,
                    # The note is the buyer's private message to the receiver.
                    "note": (gift.get("note") or "") if row.get("direction") != "received" else "",
                }
    vendor_orders = [o for o in vendor_orders if int(o.get("id") or 0) not in _deleted_ids and not _is_history(o)]
    customer_orders = [o for o in customer_orders if int(o.get("id") or 0) not in _deleted_ids and not _is_history(o)]
    orders = vendor_orders if is_vendor else customer_orders

    # ── Buyer view: one row per order, batched by the checkout that created it.
    customer_order_groups = []
    group_index = {}
    for order in customer_orders:
        key = order.get("checkout_group") or f"solo-{order['id']}"
        bucket = group_index.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "orders": [],
                "total": 0.0,
                "created_at": order.get("created_at") or "",
                "vendors": [],
            }
            group_index[key] = bucket
            customer_order_groups.append(bucket)
        bucket["orders"].append(order)
        bucket["total"] += float(order.get("total") or 0)
        for item in order.get("items") or []:
            vendor_name = item.get("vendor_name") or ""
            if vendor_name and vendor_name not in bucket["vendors"]:
                bucket["vendors"].append(vendor_name)
    for bucket in customer_order_groups:
        bucket["order_count"] = len(bucket["orders"])
        bucket["item_count"] = sum(len(o.get("items") or []) for o in bucket["orders"])
        bucket["is_batch"] = bucket["order_count"] > 1

    # ── Seller view: every order from one buyer collapses into one card, so a
    # buyer who ordered twice is approved once instead of twice.
    vendor_buyer_groups = []
    buyer_index = {}
    for order in vendor_orders:
        key = order.get("customer_username") or "unknown"
        bucket = buyer_index.get(key)
        if bucket is None:
            bucket = {
                "buyer_username": key,
                "buyer_name": order.get("customer_name") or key,
                "buyer_is_vendor": bool(order.get("customer_is_vendor")),
                "buyer_phone": order.get("customer_phone") or "",
                "buyer_whatsapp": order.get("customer_whatsapp") or "",
                "buyer_email": order.get("customer_email") or "",
                "orders": [],
                "items": [],
                "total": 0.0,
                "awaiting": 0,
                "approved": 0,
                "declined": 0,
                "paid": 0,
                "latest_id": 0,
                "delivery_address": "",
                "delivery_latitude": None,
                "delivery_longitude": None,
                "created_at": order.get("created_at") or "",
            }
            buyer_index[key] = bucket
            vendor_buyer_groups.append(bucket)
        bucket["orders"].append(order)
        bucket["items"].extend(order.get("items") or [])
        bucket["total"] += float(order.get("total") or 0)
        approval = order.get("approval_status") or "Awaiting vendor approval"
        if approval == "Awaiting vendor approval":
            bucket["awaiting"] += 1
        elif approval == "Approved":
            bucket["approved"] += 1
        elif approval == "Declined":
            bucket["declined"] += 1
        if order.get("stage") in ("paid", "marked_paid", "delivered", "confirmed"):
            bucket["paid"] += 1
        bucket["latest_id"] = max(bucket["latest_id"], int(order.get("id") or 0))
        if not bucket["delivery_address"] and order.get("delivery_address"):
            bucket["delivery_address"] = order["delivery_address"]
            bucket["delivery_latitude"] = order.get("delivery_latitude")
            bucket["delivery_longitude"] = order.get("delivery_longitude")
    for bucket in vendor_buyer_groups:
        # Contact details on the seller's card unlock only once the buyer has
        # paid. Until then the card shows the order but no phone/WhatsApp/email.
        bucket["contact_unlocked"] = any(o.get("contact_unlocked") for o in bucket["orders"])
        if not bucket["contact_unlocked"]:
            bucket["buyer_phone"] = ""
            bucket["buyer_whatsapp"] = ""
            bucket["buyer_email"] = ""
        bucket["order_count"] = len(bucket["orders"])
        bucket["item_count"] = len(bucket["items"])
        bucket["can_approve"] = bucket["awaiting"] > 0
        bucket["all_approved"] = bucket["awaiting"] == 0 and bucket["declined"] == 0
        # The badge beside the buyer's name: Awaiting approval -> Approved -> Paid.
        if bucket["paid"] and bucket["paid"] == bucket["order_count"]:
            bucket["approval_state"] = "paid"
        elif bucket["awaiting"]:
            bucket["approval_state"] = "awaiting"
        elif bucket["declined"] and bucket["declined"] == bucket["order_count"]:
            bucket["approval_state"] = "declined"
        else:
            bucket["approval_state"] = "approved"
        stages = {order.get("stage") for order in bucket["orders"]}
        if stages & {"pending", "awaiting_payment"}:
            bucket["stage"] = "pending"
        elif stages <= {"confirmed", "delivered"}:
            # A seller-confirmed delivery is a confirmed order. The buyer's
            # final tap only closes it; it must not move the card out of the
            # Confirmed filter while it waits for that tap.
            bucket["stage"] = "confirmed"
        elif stages & {"marked_paid", "paid"}:
            bucket["stage"] = "marked_paid"
        elif stages == {"cancelled"}:
            bucket["stage"] = "cancelled"
        else:
            bucket["stage"] = "pending"
    vendor_buyer_groups.sort(key=lambda b: b["latest_id"], reverse=True)

    # ── Notification deep links ───────────────────────────────────────────
    # "Open" on an alert must land on the exact order, in the tab that owns
    # it: a seller alert opens Vendor Orders, a buyer alert opens My Orders.
    # The old link carried tab/open_order but the route ignored both, so every
    # tap dumped the reader on the default tab.
    def _notification_target(order_id):
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return {"tab": "", "order_id": ""}
        try:
            row = query_db(
                "SELECT id, customer_username, vendor_username FROM orders WHERE id = ?",
                (oid,),
                one=True,
            )
        except Exception:
            row = None
        if not row:
            return {"tab": "", "order_id": ""}
        username = (user.get("username") or "").strip().lower()
        if (row.get("customer_username") or "").strip().lower() == username:
            return {"tab": "customer", "order_id": oid}
        if (row.get("vendor_username") or "").strip().lower() == username:
            return {"tab": "vendor", "order_id": oid}
        return {"tab": "vendor" if is_vendor else "customer", "order_id": oid}

    _order_id_from_text = getattr(_core, "_order_id_from_notification", None)

    vendor_notification_count = 0
    vendor_notifications = []
    if is_vendor:
        # The Orders feed is for orders only. Favourites, hearts and follower
        # alerts live in Biz Alerts, not here.
        vendor_notification_count_row = query_db("SELECT COUNT(*) AS count FROM vendor_notifications WHERE vendor_id = ? AND is_read = 0 AND order_id IS NOT NULL", (user["id"],), one=True)
        vendor_notification_count = vendor_notification_count_row["count"] if vendor_notification_count_row else 0
        for row in query_db("SELECT * FROM vendor_notifications WHERE vendor_id = ? AND order_id IS NOT NULL ORDER BY id DESC LIMIT 30", (user["id"],)) or []:
            item = dict(row)
            target = _notification_target(item.get("order_id"))
            item["target_tab"] = target["tab"] or "vendor"
            item["target_order"] = target["order_id"] or item.get("order_id") or ""
            vendor_notifications.append(item)
    customer_notification_count = 0
    row = query_db(
        "SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0 "
        "AND notification_type IN ('order', 'delivery')",
        (user["id"],),
        one=True,
    )
    customer_notification_count = row["count"] if row else 0

    # The buyer's own alerts (including orders a vendor placed as a buyer).
    # Only order and delivery messages belong in this feed — announcements,
    # coupons and wallet notices stay in Biz Alerts.
    customer_notifications = []
    for row in query_db(
        "SELECT id, notification_type, title, message, link, is_read, created_at "
        "FROM notifications WHERE recipient_id = ? AND notification_type IN ('order', 'delivery') "
        "ORDER BY id DESC LIMIT 20",
        (user["id"],),
    ) or []:
        item = dict(row)
        order_id = _order_id_from_text(item.get("message"), item.get("link")) if _order_id_from_text else None
        target = _notification_target(order_id)
        item["target_tab"] = target["tab"]
        item["target_order"] = target["order_id"]
        customer_notifications.append(item)

    coupon_notifications = []
    for row in query_db(
        "SELECT id, title, message, link, is_read, created_at FROM notifications "
        "WHERE recipient_id = ? AND notification_type = 'coupon' ORDER BY id DESC LIMIT 20",
        (user["id"],),
    ) or []:
        item = dict(row)
        item["target_order"] = ""
        item["target_tab"] = "customer"
        coupon_notifications.append(item)
    coupon_unread_count = sum(1 for n in coupon_notifications if not n["is_read"])

    active_tab = (request.args.get("tab") or "").strip().lower()
    if active_tab not in ("vendor", "customer"):
        active_tab = ""
    if active_tab == "vendor" and not is_vendor:
        active_tab = "customer"
    open_order = (request.args.get("open_order") or "").strip()
    if not open_order:
        open_order = (request.args.get("highlight_order") or "").strip()
    # Landing on an order from an alert means the alert has been read. Clear
    # the NEW flag on any order notification that points at this order, so a
    # buyer or seller who opened it never sees it still marked new.
    if open_order:
        try:
            _open_id = int(open_order)
        except (TypeError, ValueError):
            _open_id = 0
        if _open_id:
            try:
                for _n in query_db(
                    "SELECT id, message, link FROM notifications WHERE recipient_id = ? "
                    "AND is_read = 0 AND notification_type IN ('order', 'delivery')",
                    (user["id"],),
                ) or []:
                    _nid = _order_id_from_text(_n.get("message"), _n.get("link")) if _order_id_from_text else None
                    if _nid and int(_nid) == _open_id:
                        query_db("UPDATE notifications SET is_read = 1 WHERE id = ?", (_n["id"],))
                for _vn in query_db(
                    "SELECT id FROM vendor_notifications WHERE vendor_id = ? AND is_read = 0 "
                    "AND order_id = ?",
                    (user["id"], _open_id),
                ) or []:
                    query_db("UPDATE vendor_notifications SET is_read = 1 WHERE id = ?", (_vn["id"],))
            except Exception:
                logger.debug("Could not mark order notifications read on open", exc_info=True)
            # Reflect the change in the lists already built for this render,
            # so the page does not show NEW on the alert it just opened.
            for _item in customer_notifications:
                if str(_item.get("target_order") or "") == str(_open_id):
                    _item["is_read"] = 1
            for _item in vendor_notifications:
                if str(_item.get("target_order") or "") == str(_open_id):
                    _item["is_read"] = 1
            customer_notification_count = sum(1 for n in customer_notifications if not n["is_read"])
            vendor_notification_count = sum(1 for n in vendor_notifications if not n["is_read"])
    _wallet_balance = 0.0
    try:
        _engine = bh_payments()
        if _engine and user.get("id"):
            _wallet_balance = _engine.wallet_balance(int(user["id"])) / 100.0
    except Exception:
        _wallet_balance = 0.0

    # Counts for the filter chips, computed once so the template never has to.
    # Confirmed = the seller has confirmed delivery (stage "delivered") or the
    # buyer has closed it (stage "confirmed"). Both belong in the Confirmed
    # filter, otherwise a delivered order disappears from every chip.
    stage_counts = {"all": len(vendor_orders), "pending": 0, "marked_paid": 0, "confirmed": 0}
    for order in vendor_orders:
        stage = order.get("stage")
        if stage in ("pending", "awaiting_payment"):
            stage_counts["pending"] += 1
        elif stage in ("marked_paid", "paid"):
            stage_counts["marked_paid"] += 1
        elif stage in ("confirmed", "delivered"):
            stage_counts["confirmed"] += 1
    buyer_stage_counts = {"all": len(customer_orders), "pending": 0, "marked_paid": 0, "confirmed": 0}
    for order in customer_orders:
        stage = order.get("stage")
        if stage in ("pending", "awaiting_payment"):
            buyer_stage_counts["pending"] += 1
        elif stage in ("marked_paid", "paid"):
            buyer_stage_counts["marked_paid"] += 1
        elif stage in ("confirmed", "delivered"):
            buyer_stage_counts["confirmed"] += 1

    return render_template(
        "orders.html",
        user=user,
        is_vendor=is_vendor,
        orders=orders,
        notifications=vendor_notifications,
        unread_notifications_count=vendor_notification_count,
        customer_notification_count=customer_notification_count,
        customer_unread_count=customer_notification_count,
        customer_notifications=customer_notifications,
        coupon_notifications=coupon_notifications,
        coupon_unread_count=coupon_unread_count,
        active_tab=active_tab,
        open_order=open_order,
        customer_orders=customer_orders,
        vendor_orders=vendor_orders,
        customer_order_groups=customer_order_groups,
        vendor_buyer_groups=vendor_buyer_groups,
        history_orders=history_orders,
        stage_counts=stage_counts,
        buyer_stage_counts=buyer_stage_counts,
        highlight_group=(request.args.get("group") or "").strip(),
        highlight_order=(request.args.get("highlight_order") or "").strip(),
        order_items={o["id"]: [] for o in orders},
        order_sellers={},
        wallet_balance=_wallet_balance,
        wallet_pin_set=bool(user.get("wallet_pin_hash")),
        gift_wraps=GIFT_WRAP_PRICES,
        gift_wrap_labels=GIFT_WRAP_LABELS,
        vendor_holds=vendor_payment_holds(),
    )


@app.route("/orders/delivery-history")
def order_delivery_history():
    """JSON feed behind the Delivery history modal.

    Every order the signed-in account placed, plus — for a vendor — every
    order they received. Each row carries the date, the amount, the rail the
    money came through, the seller, the receiver and whether it was a gift.
    """
    if "username" not in session:
        return jsonify({"ok": False, "error": "signed_out"}), 401
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"ok": False, "error": "signed_out"}), 401
    is_vendor = user["role"] in ("Vendor", "Fast Food")

    def _gift_for(order_id):
        try:
            return query_db("SELECT * FROM order_gifts WHERE order_id = ?", (order_id,), one=True)
        except Exception:
            return None

    def _row(order, direction):
        gift = _gift_for(order["id"]) or {}
        items = query_db(
            "SELECT title, quantity, price, seller FROM order_items WHERE order_id = ? ORDER BY id ASC",
            (order["id"],),
        ) or []
        if direction == "received":
            mine = [i for i in items if str(i.get("seller")) == user["username"]]
            amount = sum(float(i.get("price") or 0) * int(i.get("quantity") or 1) for i in mine)
            seller = user.get("company_name") or user["username"]
        else:
            amount = float(order.get("total") or 0)
            seller = order.get("vendor_username") or (items[0].get("seller") if items else "")
        receiver = (gift.get("recipient_name") or "").strip() or order.get("customer_username") or ""
        stamp = order.get("paystack_paid_at") or order.get("created_at") or ""
        return {
            "id": order["id"],
            "direction": direction,
            "date": format_bh_date(stamp),
            "time": format_bh_time(stamp),
            "amount": round(amount, 2),
            "paid_via": payment_source_label(order),
            "seller": seller,
            "buyer": order.get("customer_username") or "",
            "receiver": receiver,
            "gift": bool(gift),
            "gift_wrap": (gift.get("wrap") or "") if gift else "",
            # The gift note is buyer-only: a seller never sees it.
            "gift_note": (gift.get("note") or "") if (gift and direction != "received") else "",
            "stage": order_stage_key(order),
            "status": order.get("status") or "Pending",
            "payment_status": order.get("payment_status") or "Unpaid",
            "delivered_at": order.get("seller_delivered_at") or "",
            "confirmed_at": order.get("buyer_confirmed_at") or "",
        }

    placed = []
    for order in query_db(
        "SELECT * FROM orders WHERE customer_username = ? ORDER BY id DESC LIMIT 200",
        (user["username"],),
    ) or []:
        placed.append(_row(order, "placed"))
    received = []
    if is_vendor:
        for order in query_db(
            "SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "WHERE oi.seller = ? ORDER BY o.id DESC LIMIT 200",
            (user["username"],),
        ) or []:
            received.append(_row(order, "received"))
    return jsonify({"ok": True, "placed": placed, "received": received, "is_vendor": is_vendor})


@app.route("/orders/<int:order_id>/reorder", methods=["POST"])
def reorder_order(order_id):
    """One-click reorder: put every still-available item back in the cart."""
    if not session.get("username"):
        return redirect(url_for("login"))
    user = query_db("SELECT id, username FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order or order.get("customer_username") != user["username"]:
        return redirect(url_for("order_history", error="That order is not yours."))
    # Re-ordering is allowed for cancelled, declined, confirmed and delivered
    # orders as well as paid ones. Only an order still awaiting approval or
    # payment has nothing to re-order yet.
    stage = order_stage_key(order)
    if stage in ("pending", "awaiting_payment"):
        return redirect(url_for("order_history", error="You can reorder once this order has been paid or closed."))
    # An order with an open refund dispute cannot be re-ordered: the money and
    # the items are still being argued over.
    try:
        open_dispute = query_db(
            "SELECT id FROM disputes WHERE order_id = ? AND status IN ('Pending', 'Under review') "
            "ORDER BY id DESC LIMIT 1",
            (order_id,), one=True,
        )
    except Exception:
        open_dispute = None
    if open_dispute:
        return redirect(url_for(
            "order_history",
            error="This order has a refund dispute open. You can re-order once it is resolved.",
        ))
    items = query_db(
        "SELECT product_id, quantity, title FROM order_items WHERE order_id = ?",
        (order_id,),
    ) or []
    cart = session.get("cart") or {}
    if isinstance(cart, list):
        cart = {str(pid): 1 for pid in cart}
    added = 0
    skipped = 0
    skipped_names = []
    for item in items:
        product = query_db(
            "SELECT id, title, stock_quantity, status, category FROM products WHERE id = ?",
            (item["product_id"],), one=True,
        )
        # A general (non-fast-food) item must still be on the market: the
        # listing has to exist, be Available, and have stock left. Fast food
        # is made to order, so it only needs the listing to be live.
        if not product or (product.get("status") or "") != "Available":
            skipped += 1
            skipped_names.append(item.get("title") or "Item")
            continue
        qty = max(1, int(item.get("quantity") or 1))
        if product.get("category") != "Fast Food":
            stock = int(product.get("stock_quantity") or 0)
            if stock <= 0:
                skipped += 1
                skipped_names.append(item.get("title") or "Item")
                continue
            qty = min(qty, stock)
        key = str(product["id"])
        cart[key] = int(cart.get(key, 0)) + qty
        added += 1
    session["cart"] = cart
    session.modified = True
    if not added:
        return redirect(url_for(
            "cart_page",
            error="None of those items are available right now.",
            reorder_skipped=", ".join(skipped_names),
            reorder_skipped_count=str(len(skipped_names)),
        ))
    message = f"{added} item{'s' if added != 1 else ''} added back to your cart"
    if skipped:
        message += f" · {skipped} unavailable"
    return redirect(url_for(
        "cart_page",
        reordered=message,
        reorder_skipped=", ".join(skipped_names) if skipped_names else None,
        reorder_skipped_count=str(len(skipped_names)) if skipped_names else None,
    ))


@app.route("/orders/<int:order_id>/kitchen-ticket")
def kitchen_ticket(order_id):
    """Print-friendly store/kitchen ticket with the seller's branding."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return redirect(url_for("order_history", error="Order not found."))
    is_vendor = user["role"] in ("Vendor", "Fast Food")
    # A receipt is proof of purchase, so it exists from the moment money moves —
    # and it stays available after the order is confirmed, which is exactly when
    # a buyer needs it for a warranty claim or an expense report.
    receipt_stage = order_stage_key(order)
    receipt_ready = (
        (order.get("payment_status") or "") in ("Paid", "Marked paid", "Refunded")
        or receipt_stage in ("paid", "marked_paid", "delivered", "confirmed")
    )
    if not is_vendor and not receipt_ready:
        return redirect(url_for("order_history", error="The receipt is available once this order has been paid."))
    if is_vendor:
        items = query_db(
            "SELECT * FROM order_items WHERE order_id = ? AND seller = ? ORDER BY id ASC",
            (order_id, user["username"]),
        ) or []
    else:
        if order.get("customer_username") != user["username"]:
            return redirect(url_for("order_history", error="That order is not yours."))
        items = query_db(
            "SELECT oi.*, COALESCE(u.company_name, u.username) AS vendor_name "
            "FROM order_items oi LEFT JOIN users u ON u.username = oi.seller "
            "WHERE oi.order_id = ? ORDER BY oi.id ASC",
            (order_id,),
        ) or []
    if not items:
        return redirect(url_for("order_history", error="No items found for this order."))
    seller_username = items[0].get("seller") or ""
    seller = query_db(
        "SELECT username, company_name, company_logo, store_motto, business_location, role, whatsapp_number "
        "FROM users WHERE username = ?",
        (seller_username,), one=True,
    ) or {"username": seller_username, "company_name": seller_username, "role": ""}
    if is_vendor:
        ticket_kind = "Kitchen Ticket" if seller.get("role") == "Fast Food" else "Store Ticket"
        brand = seller
    else:
        ticket_kind = "Order Receipt"
        brand = None
    return render_template(
        "kitchen_ticket.html",
        order=order,
        items=items,
        brand=brand,
        seller=seller,
        ticket_kind=ticket_kind,
        is_vendor=is_vendor,
        printed_at=datetime.now(timezone.utc),
        support_email=SUPPORT_EMAIL,
        receipt_stage=receipt_stage,
        is_confirmed=receipt_stage == "confirmed",
    )


def _pdf_text(value):
    """Standard PDF fonts are Latin-1 only, so fold the cedi sign and dashes."""
    text = str(value if value is not None else "")
    for source, target in (
        ("₵", "GHS "), ("—", "-"), ("–", "-"), ("’", "'"), ("‘", "'"),
        ("“", '"'), ("”", '"'), ("•", "-"), ("…", "..."),
    ):
        text = text.replace(source, target)
    return text.encode("latin-1", "replace").decode("latin-1")


def _pdf_escape(text):
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _build_order_pdf(blocks):
    """Render (text, size, bold) blocks into a dependency-free PDF.

    The receipt used to open a print page and rely on the browser's "Save as
    PDF", which never produced a download. This writes the file directly so
    the button always hands back a real .pdf.
    """
    page_width, page_height = 595, 842
    margin = 48
    max_chars = 92
    pages = []
    current = []
    y = page_height - margin
    for text, size, bold in blocks:
        for raw_line in str(text).split("\n"):
            line = _pdf_text(raw_line)
            chunks = [line[i:i + max_chars] for i in range(0, len(line), max_chars)] or [""]
            for chunk in chunks:
                if y < margin + 24:
                    pages.append(current)
                    current = []
                    y = page_height - margin
                current.append((chunk, size, bold, y))
                y -= size + 6
    pages.append(current)

    objects = []

    def add(obj):
        objects.append(obj)
        return len(objects)

    font_regular = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    font_bold = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    pages_id = add(None)
    page_ids = []
    for page in pages:
        stream_parts = ["BT"]
        for text, size, bold, line_y in page:
            stream_parts.append(f"/{'F2' if bold else 'F1'} {size} Tf")
            stream_parts.append(f"1 0 0 1 {margin} {line_y} Tm")
            stream_parts.append(f"({_pdf_escape(text)}) Tj")
        stream_parts.append("ET")
        stream = "\n".join(stream_parts)
        content_id = add(f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}\nendstream")
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ))
    objects[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{pid} 0 R' for pid in page_ids)}] /Count {len(page_ids)} >>"
    )
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("latin-1")
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("latin-1")
    return bytes(out)


@app.route("/orders/<int:order_id>/receipt.pdf")
def order_receipt_pdf(order_id):
    """Download a real PDF receipt for one order."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return redirect(url_for("order_history", error="Order not found."))
    is_seller = query_db(
        "SELECT id FROM order_items WHERE order_id = ? AND seller = ? LIMIT 1",
        (order_id, user["username"]), one=True,
    )
    is_buyer = (order.get("customer_username") or "") == user["username"]
    if not is_buyer and not is_seller:
        return redirect(url_for("order_history", error="That order is not yours."))
    if is_seller and not is_buyer:
        items = query_db(
            "SELECT * FROM order_items WHERE order_id = ? AND seller = ? ORDER BY id ASC",
            (order_id, user["username"]),
        ) or []
    else:
        items = query_db(
            "SELECT oi.*, COALESCE(u.company_name, u.username) AS vendor_name "
            "FROM order_items oi LEFT JOIN users u ON u.username = oi.seller "
            "WHERE oi.order_id = ? ORDER BY oi.id ASC",
            (order_id,),
        ) or []
    buyer = query_db(
        "SELECT * FROM users WHERE username = ?", (order.get("customer_username"),), one=True
    ) or {}
    seller_names = sorted({str(item.get("seller") or "") for item in items if item.get("seller")})
    created = (order.get("created_at") or "")[:16].replace("T", " ")
    total = sum(float(item.get("price") or 0) * int(item.get("quantity") or 1) for item in items)
    paid = (order.get("payment_status") or "") in ("Paid", "Marked paid")
    blocks = [
        ("BizHub Market", 22, True),
        ("Shop - Sell - Deliver  |  Ghana's marketplace", 9, False),
        ("_" * 92, 8, False),
        ("ORDER RECEIPT" if is_buyer else "SALES RECEIPT", 12, True),
        ("", 4, False),
        (f"Order #{order_id}", 14, True),
        (f"Placed: {created or 'just now'}", 10, False),
        (f"Status: {order.get('status') or 'Pending'}   |   Payment: {order.get('payment_status') or 'Unpaid'}", 10, False),
        (f"Vendor approval: {order.get('approval_status') or 'Awaiting vendor approval'}", 10, False),
        ("", 8, False),
        ("ITEMS", 12, True),
    ]
    for item in items:
        line_total = float(item.get("price") or 0) * int(item.get("quantity") or 1)
        vendor = item.get("vendor_name") or item.get("seller") or ""
        blocks.append((f"{item.get('title')}  x{item.get('quantity')}  @ GHS {float(item.get('price') or 0):.2f}", 10, True))
        blocks.append((f"   Seller: {vendor}   Line total: GHS {line_total:.2f}", 9, False))
        if item.get("serving_note"):
            blocks.append((f"   SERVING NOTE: {item.get('serving_note')}", 9, True))
    blocks.extend([
        ("", 6, False),
        (f"ORDER TOTAL: GHS {total:.2f}", 14, True),
        ("Delivery is not included in the order total. The vendor and the delivery service agree that fee with you.", 9, False),
        ("", 8, False),
        ("PAYMENT", 12, True),
    ])
    if paid:
        blocks.extend([
            (f"Paid from: {payment_source_label(order)}", 10, False),
            (f"Received into: {payment_destination_label(order)}", 10, False),
            (f"Paid on: {format_bh_date(order.get('paystack_paid_at') or order.get('created_at'))} at {format_bh_time(order.get('paystack_paid_at') or order.get('created_at'))}", 10, False),
        ])
        if order.get("paystack_transaction_id"):
            blocks.append((f"Transaction: {order.get('paystack_transaction_id')}", 10, False))
    else:
        blocks.append((f"Not paid yet - status {order.get('payment_status') or 'Unpaid'}.", 10, False))
        blocks.append(("This document is not proof of payment. The receipt is issued once the seller confirms the money has landed.", 9, False))
    blocks.extend([
        ("", 8, False),
        ("DELIVERY", 12, True),
        (f"Address: {order.get('delivery_address') or 'Not provided'}", 10, False),
        (f"Area: {', '.join(p for p in ((order.get('delivery_town') or ''), (order.get('delivery_region') or '')) if p) or 'Not provided'}", 10, False),
    ])
    if order.get("seller_delivered_at"):
        blocks.append((f"Marked delivered: {format_bh_date(order.get('seller_delivered_at'))} at {format_bh_time(order.get('seller_delivered_at'))}", 10, False))
    if order.get("buyer_confirmed_at"):
        blocks.append((f"Buyer confirmed: {format_bh_date(order.get('buyer_confirmed_at'))} at {format_bh_time(order.get('buyer_confirmed_at'))}", 10, False))
    blocks.extend([
        ("", 8, False),
        ("BUYER", 12, True),
        (f"Name: {buyer.get('company_name') or order.get('customer_username') or 'Guest'}", 10, False),
        (f"Username: @{order.get('customer_username') or 'guest'}", 10, False),
        (f"Phone: {buyer.get('whatsapp_number') or 'Not provided'}", 10, False),
        (f"Email: {buyer.get('email') or 'Not provided'}", 10, False),
        ("", 8, False),
        (f"Seller(s): {', '.join(seller_names) or 'Not provided'}", 10, False),
        ("", 10, False),
        ("_" * 92, 8, False),
        ("NEED HELP? TALK TO BIZHUB MARKET SUPPORT", 10, True),
        (f"Email: {SUPPORT_EMAIL}", 9, False),
        ("Web: bizhubmarket.shop", 9, False),
        ("Tozots Enterprise - Akim Oda, Ghana", 9, False),
        ("", 6, False),
        ("Thank you for shopping on BizHub Market.", 10, True),
    ])
    pdf_bytes = _build_order_pdf(blocks)
    return send_file(
        BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"BizHub-Order-{order_id}.pdf",
        max_age=0,
    )


@app.context_processor
def _inject_wallet_subscription_context():
    """Expose the wallet ID and subscription state to every template.

    The wallet page is rendered by the optional wallet blueprint, so the
    collection account and the auto-renew flag are injected here instead of
    being threaded through that module.
    """
    try:
        from subscriptions import subscription_status, tozots_collection_account, wallet_identity
    except Exception:
        return {}
    user = None
    if session.get("username"):
        try:
            user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
        except Exception:
            user = None
    if not user:
        return {"tozots_collection": tozots_collection_account()}
    try:
        status = subscription_status(user)
    except Exception:
        status = {"auto_renew": False}
    try:
        billing = query_db(
            "SELECT payment_method FROM tozots_hive_subscriptions "
            "WHERE subscriber_id = ? ORDER BY id DESC LIMIT 1",
            (user["id"],),
            one=True,
        ) or {}
    except Exception:
        logger.debug("Wallet billing method unavailable for user %s", user["id"], exc_info=True)
        billing = {}
    return {
        "tozots_collection": tozots_collection_account(),
        "subscription": status,
        "wallet_identity": wallet_identity(user),
        "wallet_pin_set": bool(user.get("wallet_pin_hash")),
        "wallet_subscription_method": billing.get("payment_method") or "",
    }


@app.route("/wallet/subscription/pay", methods=["POST"])
def wallet_pay_subscription():
    """Renew a vendor or delivery subscription straight from the wallet."""
    if "username" not in session:
        return redirect(url_for("login"))
    try:
        from subscriptions import pay_subscription_from_wallet
    except Exception:
        return redirect(url_for("wallet_page", error="Wallet billing is not available yet."))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
    if not pin_ok:
        return redirect(url_for("wallet_page", error=pin_error))
    plan = (request.form.get("plan") or "premium").strip().lower()
    cycle = (request.form.get("cycle") or "monthly").strip().lower()
    reference = (request.form.get("reference") or "").strip()
    outcome = pay_subscription_from_wallet(user, plan, cycle, reference)
    if outcome.get("ok"):
        return redirect(url_for("wallet_page", success=outcome.get("message")))
    if outcome.get("reason") == "insufficient":
        return redirect(url_for("wallet_page", topup=str(outcome.get("shortfall") or ""), error=outcome.get("message")))
    return redirect(url_for("wallet_page", error=outcome.get("message") or "Subscription payment failed."))


@app.route("/wallet/subscription/auto-renew", methods=["POST"])
def wallet_subscription_autorenew():
    """Toggle wallet auto-renew for the signed-in subscriber."""
    if "username" not in session:
        return redirect(url_for("login"))
    try:
        from subscriptions import set_auto_renew
    except Exception:
        return redirect(url_for("wallet_page", error="Wallet billing is not available yet."))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    enabled = str(request.form.get("enabled") or "0").strip() in ("1", "true", "on", "yes")
    if enabled:
        pin_ok, pin_error = verify_wallet_pin(user["id"], request.form.get("wallet_pin"))
        if not pin_ok:
            return redirect(url_for("wallet_page", error=pin_error))
    set_auto_renew(user["id"], enabled)
    message = "Wallet auto-renew is on. We will charge your wallet when the renewal is due." if enabled else "Wallet auto-renew is off."
    return redirect(url_for("wallet_page", success=message))


# Register only when core.py has not already provided this endpoint,
# otherwise Flask raises "View function mapping is overwriting an existing
# endpoint function: notifications_feed".
if "notifications_feed" not in app.view_functions:
    # core.py owns the canonical `notifications_feed` endpoint. This fallback
    # keeps its own endpoint name so importing both modules can never raise
    # "View function mapping is overwriting an existing endpoint function".
    @app.route("/notifications/feed", endpoint="notifications_feed_fallback")
    def notifications_feed():
        """Recent in-app alerts for the bell dropdown.

        Returns the newest twelve notifications plus the unread count so the
        header can refresh without a full page load.
        """
        if "username" not in session:
            return jsonify({"items": [], "unread": 0})
        user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
        if not user:
            return jsonify({"items": [], "unread": 0})
        rows = query_db(
            "SELECT id, notification_type, title, message, link, is_read, created_at "
            "FROM notifications WHERE recipient_id = ? ORDER BY id DESC LIMIT 12",
            (user["id"],),
        ) or []
        items = []
        unread = 0
        for row in rows:
            is_read = bool(row.get("is_read"))
            if not is_read:
                unread += 1
            items.append({
                "id": row.get("id"),
                "type": row.get("notification_type") or "system",
                "title": row.get("title") or "Update",
                "message": row.get("message") or "",
                "link": row.get("link") or url_for("order_history"),
                "read": is_read,
                "created_at": row.get("created_at") or "",
            })
        return jsonify({"items": items, "unread": unread})

@app.route("/notifications/read-all", methods=["POST"])
def notifications_mark_all_read():
    if "username" not in session:
        return jsonify({"ok": False}), 401
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("UPDATE notifications SET is_read = 1 WHERE recipient_id = ?", (user["id"],))
    return jsonify({"ok": True})


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
def notifications_mark_read(notification_id):
    if "username" not in session:
        return jsonify({"ok": False}), 401
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db(
            "UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?",
            (notification_id, user["id"]),
        )
    return jsonify({"ok": True})


def _order_notification_source():
    """Which feed a notification action belongs to: vendor or buyer."""
    source = (request.form.get("source") or request.args.get("source") or "").strip().lower()
    if source in ("vendor", "buyer", "coupon"):
        return source
    return "vendor" if session.get("role") in ("Vendor", "Fast Food") else "buyer"


def _order_notification_tab(source):
    return "vendor" if source == "vendor" else "customer"


def _order_notification_wants_json():
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _set_order_notification_state(notification_id, source, is_read):
    user = query_db("SELECT id FROM users WHERE username = ?", (session.get("username"),), one=True)
    if not user:
        return False
    if source == "vendor":
        query_db(
            "UPDATE vendor_notifications SET is_read = ? WHERE id = ? AND vendor_id = ?",
            (1 if is_read else 0, notification_id, user["id"]),
        )
    elif source == "coupon":
        query_db(
            "UPDATE notifications SET is_read = ? WHERE id = ? AND recipient_id = ? "
            "AND notification_type = 'coupon'",
            (1 if is_read else 0, notification_id, user["id"]),
        )
    else:
        query_db(
            "UPDATE notifications SET is_read = ? WHERE id = ? AND recipient_id = ?",
            (1 if is_read else 0, notification_id, user["id"]),
        )
    return True


@app.route("/orders/notifications/read-all", methods=["POST"])
def mark_all_order_notifications_read():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    source = _order_notification_source()
    if source == "vendor":
        query_db(
            "UPDATE vendor_notifications SET is_read = 1 "
            "WHERE vendor_id = ? AND order_id IS NOT NULL",
            (user["id"],),
        )
    elif source == "coupon":
        query_db(
            "UPDATE notifications SET is_read = 1 "
            "WHERE recipient_id = ? AND notification_type = 'coupon'",
            (user["id"],),
        )
    else:
        query_db(
            "UPDATE notifications SET is_read = 1 "
            "WHERE recipient_id = ? AND notification_type IN ('order', 'delivery')",
            (user["id"],),
        )
    if _order_notification_wants_json():
        return jsonify({"success": True, "message": "All order notifications marked read."})
    return redirect(url_for("order_history", tab=_order_notification_tab(source)))


@app.route("/orders/notifications/<int:notification_id>/read", methods=["POST"])
def mark_order_notification_read(notification_id):
    if "username" not in session:
        return redirect(url_for("login"))
    source = _order_notification_source()
    _set_order_notification_state(notification_id, source, True)
    if _order_notification_wants_json():
        return jsonify({"success": True, "is_read": True, "message": "Marked as read."})
    return redirect(url_for("order_history", tab=_order_notification_tab(source)))


@app.route("/orders/notifications/<int:notification_id>/unread", methods=["POST"])
def mark_order_notification_unread(notification_id):
    if "username" not in session:
        return redirect(url_for("login"))
    source = _order_notification_source()
    _set_order_notification_state(notification_id, source, False)
    if _order_notification_wants_json():
        return jsonify({"success": True, "is_read": False, "message": "Marked as unread."})
    return redirect(url_for("order_history", tab=_order_notification_tab(source)))


@app.route("/orders/notifications/delete", methods=["POST"])
def delete_order_notifications():
    """Delete the selected notifications for the signed-in user.

    Accepts a comma-separated `ids` list and a `source` (vendor / buyer /
    coupon). Only rows owned by the current user are touched.
    """
    if "username" not in session:
        return jsonify({"success": False, "error": "Please sign in again."}), 401
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"success": False, "error": "Please sign in again."}), 401
    source = _order_notification_source()
    raw_ids = (request.form.get("ids") or request.args.get("ids") or "").split(",")
    ids = []
    for chunk in raw_ids:
        chunk = chunk.strip()
        if chunk.isdigit():
            ids.append(int(chunk))
    if not ids:
        return jsonify({"success": False, "error": "No notifications selected."}), 400
    placeholders = ",".join("?" for _ in ids)
    try:
        if source == "vendor":
            query_db(
                "DELETE FROM vendor_notifications WHERE vendor_id = ? AND id IN (%s)" % placeholders,
                tuple([user["id"]] + ids),
            )
        elif source == "coupon":
            query_db(
                "DELETE FROM notifications WHERE recipient_id = ? AND notification_type = 'coupon' "
                "AND id IN (%s)" % placeholders,
                tuple([user["id"]] + ids),
            )
        else:
            query_db(
                "DELETE FROM notifications WHERE recipient_id = ? AND id IN (%s)" % placeholders,
                tuple([user["id"]] + ids),
            )
    except Exception:
        logger.exception("Could not delete notifications")
        return jsonify({"success": False, "error": "Could not delete those notifications."}), 500
    return jsonify({"success": True, "deleted": len(ids)})


def _order_state_action(order_id, state):
    """Shared handler for deleting or archiving one order for the current user."""
    if "username" not in session:
        return jsonify({"success": False, "error": "Please sign in again."}), 401
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return jsonify({"success": False, "error": "Please sign in again."}), 401
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    if not order:
        return jsonify({"success": False, "error": "That order no longer exists."}), 404
    is_vendor = user["role"] in ("Vendor", "Fast Food")
    owns = (
        (order.get("customer_username") or "") == user["username"]
        or (order.get("vendor_username") or "") == user["username"]
        or bool(query_db(
            "SELECT id FROM order_items WHERE order_id = ? AND seller = ? LIMIT 1",
            (order_id, user["username"]), one=True,
        ))
    )
    if not owns:
        return jsonify({"success": False, "error": "You cannot change that order."}), 403
    # Pending / new orders are exclusive: they cannot be deleted or archived.
    stage = order_stage_key(dict(order))
    if stage in ("pending", "awaiting_payment"):
        return jsonify({
            "success": False,
            "error": "Pending orders cannot be deleted or archived. Cancel the order instead.",
        }), 400
    _ensure_order_user_state_table()
    now = datetime.now(timezone.utc).isoformat()
    try:
        query_db(
            "INSERT INTO order_user_state (order_id, username, state, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(order_id, username) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
            (order_id, user["username"], state, now),
        )
    except Exception:
        logger.exception("Could not set order state")
        return jsonify({"success": False, "error": "Could not update that order."}), 500
    return jsonify({
        "success": True,
        "order_id": order_id,
        "state": state,
        "message": "Order #%s archived to Order history." % order_id if state == "archived"
                   else "Order #%s deleted." % order_id,
    })


@app.route("/orders/<int:order_id>/delete", methods=["POST"])
def delete_order(order_id):
    return _order_state_action(order_id, "deleted")


@app.route("/orders/<order_id>/archive", methods=["POST"])
def archive_order_bad_id(order_id):
    """Catch non-numeric ids (e.g. the literal string 'undefined').

    Without this the int converter rejects the URL and Flask logs a 404,
    which hides the real problem: the caller never had an order id.
    """
    return jsonify({"ok": False, "error": "Invalid order id: %r" % order_id}), 400


@app.route("/orders/<int:order_id>/archive", methods=["POST"])
def archive_order(order_id):
    return _order_state_action(order_id, "archived")


@app.route("/orders/<int:order_id>/status", methods=["POST"])
def update_order_status(order_id):
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    allowed = {"Confirmed", "Processing", "Completed", "Cancelled"}
    status = request.form.get("status", "").strip()
    if status not in allowed:
        return redirect(url_for("order_history"))
    order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    owns = query_db("SELECT id FROM order_items WHERE order_id = ? AND seller = ? LIMIT 1", (order_id, session["username"]), one=True)
    if order and owns:
        query_db("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        if status == "Cancelled":
            # A cancelled order must not eat the member's loyalty reward.
            try:
                import loyalty_engine
                loyalty_engine.release_order_benefit(order_id)
            except Exception:
                logger.warning("Loyalty release failed for order %s", order_id, exc_info=True)
        query_db("INSERT INTO order_events (order_id, actor_username, status, reason, created_at) VALUES (?, ?, ?, ?, ?)", (order_id, session["username"], status, "Vendor status update", datetime.now(timezone.utc).isoformat()))
        customer = query_db("SELECT id FROM users WHERE username = ?", (order["customer_username"],), one=True)
        if customer:
            notify_buyer_order_stage(
                order, status,
                detail=f"@{session['username']} moved order #{order_id} to {status}.",
            )
            if status == "Completed":
                points = award_loyalty_points(customer["id"], order_id, order["total"])
                if points:
                    create_notification(customer["id"], "announcement", "Loyalty points earned", f"You earned {points} BizHub loyalty points for order #{order_id}.", url_for("features"))
    return redirect(url_for("order_history"))


@app.route("/orders/<int:order_id>/confirm", methods=["POST"])
def confirm_order(order_id):
    """👑 AUTOMATED VERIFICATION INTAKE ENGINE: Triggers buyer rating alerts upon confirmation."""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    conn = open_db()
    customer_username = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        order_items = conn.execute("SELECT * FROM order_items WHERE order_id = ? AND seller = ?", (order_id, session["username"])).fetchall()
        if not order or order["payment_status"] != "Marked paid" or order["status"] != "Pending" or not order_items:
            conn.rollback()
            return redirect(url_for("order_history"))
        for item in order_items:
            qty = int(item["quantity"] or 1)
            product_row = conn.execute("SELECT category, stock_quantity, status FROM products WHERE id = ?", (item["product_id"],)).fetchone()
            if not product_row or product_row["status"] != "Available":
                conn.rollback()
                return redirect(url_for("order_history", inventory_error=f"Sorry, {item['title']} is no longer available."))
            if product_row["category"] == "Fast Food":
                conn.execute("UPDATE products SET sold_quantity = COALESCE(sold_quantity, 0) + ? WHERE id = ? AND category = 'Fast Food'", (qty, item["product_id"]))
            else:
                conn.execute("UPDATE products SET stock_quantity = stock_quantity - ?, sold_quantity = COALESCE(sold_quantity, 0) + ?, status = CASE WHEN stock_quantity - ? <= 0 THEN 'Sold' ELSE 'Available' END WHERE id = ? AND stock_quantity >= ?", (qty, qty, qty, item["product_id"], qty))
        conn.execute("UPDATE orders SET status = 'Confirmed', payment_status = 'Confirmed' WHERE id = ?", (order_id,))
        _confirmed_order_id = order_id
        conn.execute("INSERT INTO order_events (order_id, actor_username, status, reason, created_at) VALUES (?, ?, 'Confirmed', 'Payment and stock confirmed', ?)", (order_id, session["username"], datetime.now(timezone.utc).isoformat()))
        customer_username = order["customer_username"]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        
    customer = query_db("SELECT id, username, whatsapp_number FROM users WHERE username = ?", (customer_username,), one=True) if customer_username else None
    vendor = query_db("SELECT company_name, username FROM users WHERE username = ?", (session["username"],), one=True)
    v_label = vendor.get("company_name") or vendor.get("username") if vendor else "Verified Merchant"
    
    if customer:
        confirmed_order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
        notify_buyer_payment_settled(confirmed_order, method="BizHub order confirmation")
        notify_buyer_order_stage(
            confirmed_order, "Confirmed",
            detail=f"{v_label} confirmed order #{order_id}. Your items are being prepared.",
        )
        # 1. Immediate In-App Alert Delivery
        create_notification(
            customer["id"], "order", 
            "❤️ Rate Your Experience", 
            f"Your order #{order_id} from {v_label} has been confirmed! Click here to leave a storefront review feedback statement.", 
            url_for("vendor_profile", username=session["username"])
        )
        # 2. Native Dynamic WhatsApp Click-to-Chat Interceptor
        cust_phone = normalize_whatsapp_number(customer.get("whatsapp_number"))
        if cust_phone:
            wa_text = f"🔔 *BizHub Order Update!*\n\nHello @{customer['username']}, your order #{order_id} from *{v_label}* has been verified and confirmed! 🎉\n\n*How was your experience?* Please click below to rate our service:\n👉 {request.host_url.rstrip('/')}{url_for('vendor_profile', username=session['username'])}"
            session["payment_confirm_wa_redirect"] = f"https://wa.me{cust_phone}?text={quote(wa_text)}"
            
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "success": True,
            "message": "Payment confirmed for order #%s." % order_id,
            "order_id": order_id,
            "stage": "paid",
        })
    return redirect(url_for("order_history"))


@app.route("/orders/<int:order_id>/cancel", methods=["POST"])
def cancel_order(order_id):
    """Cancel an order from either side of the counter.

    The side is decided by ownership, not by role. A vendor who buys from
    another vendor is a buyer on that order, and the old role check answered
    "That order has no items from your store" instead of cancelling it.
    """
    if not session.get("username"):
        return redirect(url_for("login"))
    username = session["username"]
    # The order card cancels in place, so answer JSON when the browser asks for
    # it and keep the redirect for a plain form post.
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    reason = (request.form.get("reason") or "").strip()[:300]

    def _fail(message):
        if wants_json:
            return jsonify({"success": False, "error": message}), 400
        return redirect(url_for("order_history", error=message))

    def _ok(message):
        if wants_json:
            return jsonify({"success": True, "order_id": order_id, "status": "Cancelled"})
        return redirect(url_for("order_history", success=message))

    conn = open_db()
    customer_username = None
    cancelled = False
    cancelled_by_buyer = False
    cancelled_items = []
    order_row = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            conn.rollback()
            return _fail("Order not found.")
        order_row = dict(order)
        is_buyer = (order["customer_username"] or "") == username
        seller_items = conn.execute(
            "SELECT * FROM order_items WHERE order_id = ? AND seller = ?",
            (order_id, username),
        ).fetchall()
        if is_buyer:
            if order["status"] == "Cancelled":
                conn.rollback()
                return _ok("This order is already cancelled.")
            if order["status"] in ("Delivered", "Completed"):
                conn.rollback()
                return _fail("Delivered orders cannot be cancelled. Please open a refund request instead.")
            if (order["payment_status"] or "") in ("Paid", "Confirmed"):
                conn.rollback()
                return _fail("This order is already paid. Please request a refund from the order card instead of cancelling.")
            items = conn.execute(
                "SELECT * FROM order_items WHERE order_id = ?", (order_id,)
            ).fetchall()
            reason = reason or "Customer cancelled order"
            cancelled_by_buyer = True
        elif seller_items:
            items = seller_items
            reason = reason or "Vendor cancelled order"
        else:
            conn.rollback()
            return _fail("That order is not yours.")
        if order["status"] in ("Pending", "Confirmed", "Processing"):
            for item in items:
                qty = int(item["quantity"] or 1)
                conn.execute(
                    "UPDATE products SET stock_quantity = stock_quantity + ?, status = 'Available' "
                    "WHERE id = ? AND category != 'Fast Food'",
                    (qty, item["product_id"]),
                )
        conn.execute("UPDATE orders SET status = 'Cancelled' WHERE id = ?", (order_id,))
        conn.execute(
            "INSERT INTO order_events (order_id, actor_username, status, reason, created_at) "
            "VALUES (?, ?, 'Cancelled', ?, ?)",
            (order_id, username, reason, datetime.now(timezone.utc).isoformat()),
        )
        customer_username = order["customer_username"]
        cancelled_items = [dict(item) for item in items]
        cancelled = True
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if cancelled and customer_username:
        customer = query_db("SELECT * FROM users WHERE username = ?", (customer_username,), one=True)
        if cancelled_by_buyer:
            # The seller may already have approved this order, so the alert
            # carries who cancelled, where the buyer is and why.
            notify_vendor_order_cancelled(order_row, customer, reason, cancelled_items)
        if customer:
            notify_buyer_order_stage(
                order_row, "Cancelled",
                detail=(
                    f"Order #{order_id} was cancelled. Any payment is refunded to your wallet."
                    if not cancelled_by_buyer
                    else f"You cancelled order #{order_id}. The seller has been notified."
                ),
            )
    return _ok("Order cancelled.")


@app.route("/report/<int:user_id>", methods=["GET", "POST"])
def report_user(user_id):
    if "username" not in session:
        return redirect(url_for("login"))
    reporter = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    target = query_db("SELECT id, username, company_name, role FROM users WHERE id = ? AND role IN ('Vendor', 'Fast Food', 'Delivery Service')", (user_id,), one=True)
    if not reporter or not target or reporter["id"] == target["id"]:
        return redirect(url_for("home"))
    if request.method == "POST":
        category = request.form.get("category", "Other").strip()
        description = request.form.get("description", "").strip()
        allowed_categories = {"Fraud or payment", "Unsafe or abusive conduct", "Misleading listing", "Spam", "Other"}
        if category not in allowed_categories:
            category = "Other"
        if description:
            query_db("INSERT INTO reports (reporter_id, target_user_id, target_username, target_role, category, description, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (reporter["id"], target["id"], target["username"], target["role"], category, description, datetime.now(timezone.utc).isoformat()))
            new_report_row = query_db("SELECT id FROM reports WHERE reporter_id = ? ORDER BY id DESC LIMIT 1", (reporter["id"],), one=True)
            if new_report_row:
                enqueue_ai_job("report_triage", {"report_id": new_report_row["id"]}, entity_type="report", entity_id=new_report_row["id"])
            create_notification(reporter["id"], "announcement", "Report received", f"BizHub received your report about @{target['username']}. Our team will review it before taking action.", url_for("notifications"))
            return redirect(url_for("notifications"))
        return render_template("report.html", target=target, report_error="Please describe what happened.")
    return render_template("report.html", target=target)


@app.route("/toggle-favorite/<username>", methods=["POST"])
def toggle_favorite(username):
    wants_json = _wants_json_response()
    if "username" not in session:
        if wants_json:
            return jsonify({"success": False, "error": "Sign in to save favorites."}), 401
        return redirect(url_for("login"))
    actor = query_db("SELECT id, username, role, whatsapp_number FROM users WHERE username = ?", (session["username"],), one=True)
    if not actor or actor.get("role") not in FAVORITE_ACTOR_ROLES:
        # A redirect here is what produced the 302 in the log: the browser
        # followed it, got HTML, and JSON.parse failed with "The string did not
        # match the expected pattern". Script callers now get a real message.
        if wants_json:
            return jsonify({"success": False, "error": "This account cannot save favorites."}), 403
        return redirect(safe_internal_referrer(url_for("vendor_profile", username=username)))
    vendor = query_db("SELECT id, username, company_name, whatsapp_number, business_location, role FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')", (username,), one=True)
    if not vendor or actor["id"] == vendor["id"]:
        if wants_json:
            return jsonify({"success": False, "error": "That store cannot be saved to favorites."}), 404
        return redirect(safe_internal_referrer(url_for("vendor_profile", username=username)))
    existing = query_db("SELECT id FROM favorites WHERE customer_id = ? AND vendor_id = ?", (actor["id"], vendor["id"]), one=True)
    if existing:
        query_db("DELETE FROM favorites WHERE id = ?", (existing["id"],))
        session["favorite_added_message"] = f"Removed {vendor.get('company_name') or vendor.get('username')} from favorites"
    else:
        query_db("INSERT INTO favorites (customer_id, vendor_id, created_at) VALUES (?, ?, ?)", (actor["id"], vendor["id"], datetime.now(timezone.utc).isoformat()))
        company_name = vendor.get("company_name") or vendor.get("username")
        # TOAST for user
        session["favorite_added_message"] = f"Added {company_name} to your favorites. You can remove them when you want"
        # 1. IN-APP NOTIFICATION TO VENDOR (existing)
        create_notification(vendor["id"], "favorite", "New Favorite ❤️", f"@{actor['username']} added your store {company_name} to their favorites.", url_for("vendor_profile", username=username))
        
        # 2. FEEDBACK IN-APP TO USER WHO DID IT (existing)
        create_notification(
            actor["id"], "favorite", "Thank You for Adding a Favorite ❤️🙏",
            f"Thank you for adding @{username} ({company_name}) to your BizHub favorites! ❤️🙏",
            url_for("notifications")
        )
        # 3. NEW: WHATSAPP NOTIFICATIONS - SAFE, NON-BLOCKING
        try:
            vendor_wa = normalize_whatsapp_number(vendor.get("whatsapp_number"))
            if vendor_wa:
                wa_text_vendor = f"❤️ BizHub Favorite Alert!\n\nHello {company_name}, @{actor['username']} just favorited your {'kitchen' if vendor['role']=='Fast Food' else 'store'} on BizHub! 🎉 They will see your new products first."
                # Save to vendor_notifications so vendor sees WA text in dashboard + in-app
                query_db(
                    "INSERT INTO vendor_notifications (vendor_id, customer_username, item_name, message, created_at, is_read) VALUES (?, ?, ?, ?, ?, 0)",
                    (vendor["id"], actor["username"], f"Favorite: {company_name}", wa_text_vendor, datetime.now(timezone.utc).isoformat())
                )
                # WhatsApp link for customer to optionally message vendor (impulse chat)
                vendor_wa_link = f"https://wa.me/{vendor_wa}?text={quote(f'Hi {company_name}! I just added your store to my BizHub favorites ❤️')}"
                session["favorite_vendor_wa_link"] = vendor_wa_link
        except Exception as e:
            print(f"Favorite WhatsApp hook failed: {e}")
    if wants_json:
        return jsonify({
            "success": True,
            "favorited": not existing,
            "message": session.pop("favorite_added_message", "Favorites updated."),
        })
    return redirect(safe_internal_referrer(url_for("vendor_profile", username=username)))


@app.route("/coupons", methods=["POST"])
def create_coupon():
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    
    vendor = query_db("SELECT id, username FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return redirect(url_for("login"))

    code = request.form.get("code", "").strip().upper()
    description = request.form.get("description", "").strip()
    expires_at = request.form.get("expires_at", "").strip() or None
    broadcast_notify = request.form.get("broadcast_notify")  # Checkbox from form

    try:
        discount = float(request.form.get("discount", 0))
        max_redemptions = int(request.form.get("max_redemptions", 0) or 0)
    except (TypeError, ValueError):
        discount, max_redemptions = 0, -1

    expiry_ok = True
    if expires_at:
        try:
            expiry_date = datetime.strptime(expires_at, "%Y-%m-%d").date()
            expiry_ok = expiry_date >= datetime.now(timezone.utc).date()
        except ValueError:
            expiry_ok = False

    code_ok = bool(re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,31}", code))

    if vendor and code_ok and description and 0 < discount <= 100 and max_redemptions >= 0 and expiry_ok:
        try:
            # 1. Insert into database using your original columns
            query_db(
                "INSERT INTO coupons (vendor_id, code, description, discount, max_redemptions, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (vendor["id"], code, description[:200], discount, max_redemptions, expires_at, datetime.now(timezone.utc).isoformat())
            )
            
            # 2. Handle Customer Notification Broadcast (If checked)
        except sqlite3.IntegrityError:
            pass  # Handles duplicate code errors silently as before

        if broadcast_notify:
            try:
                past_customers = query_db("""
                    SELECT DISTINCT customer_id 
                    FROM orders 
                    WHERE vendor_id = ? AND customer_id IS NOT NULL
                """, (vendor["id"],)) or []
                
                notification_title = f"🔥 New Deal from {vendor['username']}!"
                notification_body = f"Use code {code} to get {discount}% OFF your next order!"
                
                for cust in past_customers:
                    try:
                        send_push_to_user(
                            user_id=cust['customer_id'],
                            title=notification_title,
                            body=notification_body,
                            target_url=f"/store/{vendor['id']}"
                        )
                    except Exception as e:
                        print(f"Failed to send push notification: {e}")
            except Exception as e:
                print(f"Broadcast error: {e}")

    return redirect(url_for("features"))


@app.route("/coupons/request", methods=["POST"])
def request_coupon():
    """A customer asks a vendor for a coupon; the vendor is notified at once."""
    if "username" not in session:
        return redirect(url_for("login"))
    customer = query_db("SELECT id, username FROM users WHERE username = ?", (session["username"],), one=True)
    if not customer:
        return redirect(url_for("login"))
    try:
        vendor_id = int(request.form.get("vendor_id") or 0)
    except (TypeError, ValueError):
        vendor_id = 0
    vendor = query_db(
        "SELECT id, username, company_name FROM users WHERE id = ? AND role IN ('Vendor', 'Fast Food')",
        (vendor_id,), one=True,
    )
    if not vendor:
        return redirect(url_for("features", coupon_error="That store could not be found."))
    pending = query_db(
        "SELECT id FROM coupon_requests WHERE vendor_id = ? AND customer_id = ? AND status = 'Pending'",
        (vendor["id"], customer["id"]), one=True,
    )
    if pending:
        return redirect(url_for("features", coupon_error="You already have a pending request with this store."))
    message = (request.form.get("message") or "").strip()[:300]
    query_db(
        "INSERT INTO coupon_requests (vendor_id, customer_id, status, message, created_at) VALUES (?, ?, 'Pending', ?, ?)",
        (vendor["id"], customer["id"], message or None, datetime.now(timezone.utc).isoformat()),
    )
    create_notification(
        vendor["id"], "coupon", "New coupon request 🎟️",
        f"{customer['username']} asked you for a coupon. Accept to choose any item or one specific item.",
        url_for("features") + "#coupon-requests",
        channels=("inapp", "push"),
    )
    return redirect(url_for("features", coupon_sent="1") + "#coupon-requests")


@app.route("/reviews/<int:vendor_id>", methods=["POST"])
def submit_review(vendor_id):
    """🏆 BIZHUB QUARTERLY MARKETPLACE LEADERBOARD ENGINE"""
    if session.get("role") != "Customer":
        return redirect(url_for("login"))
    reviewer = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    vendor = query_db("SELECT id, username, company_name FROM users WHERE id = ?", (vendor_id,), one=True)
    if not reviewer or not vendor:
        return redirect(url_for("home"))
        
    # Verified-delivery gate: only a customer with a completed/delivered order for this vendor may rate.
    delivered_order = query_db("""
        SELECT o.id
        FROM orders o
        JOIN order_items oi ON oi.order_id = o.id
        WHERE o.customer_username = ? AND oi.seller = ?
          AND o.status IN ('Completed', 'Delivered')
        LIMIT 1
    """, (session["username"], vendor["username"]), one=True)
    if not delivered_order:
        return redirect(url_for("vendor_profile", username=vendor["username"], review_error="You can rate this vendor only after a completed or delivered order."))

    try: rating = int(request.form.get("rating", 5))
    except (TypeError, ValueError): rating = 5
    rating = max(1, min(5, rating))
    comment = request.form.get("comment", "").strip()[:1500]

    if comment:
        try:
            moderation = _ai_review_moderation(comment)
        except RuntimeError:
            return redirect(url_for("vendor_profile", username=vendor["username"], review_error="Review moderation is temporarily unavailable. Please retry."))
        if not moderation["approved"]:
            message = moderation.get("reason") or "Please revise the review to follow BizHub community guidelines."
            return redirect(url_for("vendor_profile", username=vendor["username"], review_error=message[:200]))

    # Save the rating even when the customer leaves the comment empty.
    query_db("INSERT INTO reviews (reviewer_id, vendor_id, rating, comment, created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(reviewer_id, vendor_id) DO UPDATE SET rating = excluded.rating, comment = excluded.comment, created_at = excluded.created_at", (reviewer["id"], vendor["id"], rating, comment, datetime.now(timezone.utc).isoformat()))

    # A vendor earns loyalty points for the ratings customers leave them.
    try:
        import loyalty_engine
        loyalty_engine.record_rating_points(vendor["id"], "vendor_review", reviewer["id"], rating)
    except Exception:
        logger.warning("Vendor rating points failed", exc_info=True)

    # 🗓️ QUARTERLY AUTOMATED BRAND TRACKING SYSTEM FOR MERCHANT STORES
    current_month = datetime.now(timezone.utc).month
    if current_month in [3, 6, 9, 12] and rating == 5:
        top_stores = query_db("""
            SELECT u.id, COALESCE(u.company_name, u.username) as name, AVG(r.rating) as score FROM users u 
            JOIN reviews r ON u.id = r.vendor_id GROUP BY u.id ORDER BY score DESC LIMIT 20
        """) or []
        if any(s["id"] == vendor["id"] for s in top_stores):
            award_title = "🏆 Elite Storefront Award: Quarterly Top 20 Stores Published!"
            award_msg = f"🎉 Congratulations to *{vendor['company_name'] or vendor['username']}* for securing an elite position in BizHub's Top 20 Highly Rated Marketplace Stores this quarter!"
            for u in query_db("SELECT id FROM users"):
                query_db("INSERT INTO notifications (recipient_id, notification_type, title, message, link, created_at) VALUES (?, 'announcement', ?, ?, ?, ?)""", (u["id"], award_title, award_msg, url_for("all_stores"), datetime.now(timezone.utc).isoformat()))

    return redirect(url_for("vendor_profile", username=vendor["username"]))


@app.route("/saved-searches", methods=["POST"])
def save_search():
    if session.get("role") != "Customer":
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    query = request.form.get("query", "").strip()
    if user and query:
        query_db("INSERT OR IGNORE INTO saved_searches (user_id, query, created_at) VALUES (?, ?, ?)", (user["id"], query, datetime.now(timezone.utc).isoformat()))
    return redirect(url_for("features"))


@app.route("/product/<int:product_id>", methods=["GET"], endpoint="bh_product_details_page")
def bh_product_details_page(product_id):
    """Product page. Renders product_details.html; the page hydrates itself.

    The endpoint name is unique, so this rule can never collide with another
    module's product route. If an earlier module already owns this path, its
    rule matches first and this one is simply never reached.
    """
    product = query_db(
        "SELECT p.*, u.company_name, u.company_logo, u.business_location AS vendor_location "
        "FROM products p LEFT JOIN users u ON u.username = p.seller WHERE p.id = ?",
        (product_id,), one=True,
    )
    if not product:
        return redirect(url_for("index"))
    try:
        query_db("UPDATE products SET views = COALESCE(views, 0) + 1 WHERE id = ?", (product_id,))
    except Exception:
        logger.exception("Could not bump product views")
    return render_template(
        "product_details.html",
        product=product,
        bootstrap=_product_api_payload(product),
        **_product_page_context(product),
    )


def _product_page_context(product):
    """Everything product_details.html needs, resolved once.

    The page used to hydrate itself from /api/bh/product/<id>. That endpoint
    was never registered in this build, so every product page fetched a 404
    and replaced its own content with "item unavailable". The route now hands
    the template the full context and the API below serves the same payload.
    """
    product = dict(product or {})
    product_id = int(product.get("id") or 0)
    # Promo publishing details, so a sponsored promo item can tell its full
    # campaign story on this page (title, prices, schedule, ad video).
    try:
        _promo = query_db(
            "SELECT id, title, promo_price, main_price, discount, starts_at, ends_at, "
            "video_file, promo_stock_quantity, description FROM promotions "
            "WHERE product_id = ? AND active = 1 ORDER BY id DESC",
            (product_id,), one=True,
        )
    except Exception:
        _promo = None
    if _promo:
        _promo = dict(_promo)
        product["is_promo"] = True
        product["promo_id"] = _promo.get("id")
        product["promo_title"] = _promo.get("title") or ""
        product["promo_price"] = _promo.get("promo_price")
        product["promo_starts_at"] = _promo.get("starts_at") or ""
        product["promo_ends_at"] = _promo.get("ends_at") or ""
        _promo_video = _promo.get("video_file") or ""
        product["promo_video"] = product_video_url(_promo_video) if _promo_video else ""

    # Showcase images added after publishing must show up here too, so the
    # full-screen viewer on this page can swipe through them.
    try:
        _showcase = query_db(
            "SELECT media_url, media_kind FROM product_media "
            "WHERE product_id = ? ORDER BY position, id",
            (product_id,),
        ) or []
    except Exception:
        _showcase = []
    if _showcase:
        _media = product.get("media")
        if not isinstance(_media, list):
            _media = []
        for _row in _showcase:
            _row = dict(_row)
            _url = _row.get("media_url") or ""
            if not _url:
                continue
            _kind = (_row.get("media_kind") or "image").lower()
            _media.append({
                "type": "video" if _kind == "video" else "image",
                "url": _url,
                "thumb": _url,
            })
        product["media"] = _media
    # Promo fields belong to the promo block above: a product with no active
    # promo has _promo = None, and reading it here raised AttributeError and
    # turned every non-promo product page into a 500.
    if _promo:
        product["promo_stock_quantity"] = _promo.get("promo_stock_quantity")
        product["promo_description"] = _promo.get("description") or ""
        if _promo.get("main_price"):
            product["original_price"] = _promo.get("main_price")
        if _promo.get("discount"):
            product["discount_percent"] = _promo.get("discount")
    seller = product.get("seller") or ""
    vendor = query_db(
        "SELECT id, username, company_name, company_logo, business_location, whatsapp_number, "
        "role, plan, subscription_expires_at, store_motto, account_status "
        "FROM users WHERE username = ?",
        (seller,), one=True,
    )
    vendor = dict(vendor) if vendor else {}
    if vendor:
        vendor["store_name"] = vendor.get("company_name") or vendor.get("username") or ""
        vendor["location"] = vendor.get("business_location") or product.get("location") or "Ghana"
        vendor["motto"] = vendor.get("store_motto") or ""
        vendor["url"] = url_for("vendor_profile", username=vendor["username"])
        logo = str(vendor.get("company_logo") or "").strip()
        if logo and not logo.startswith(("http://", "https://", "/")):
            logo = url_for("static", filename="uploads/" + logo)
        vendor["logo"] = logo
        subscription = subscription_status(vendor)
        vendor["tick"] = (
            "super" if subscription.get("is_super")
            else "premium" if subscription.get("is_premium")
            else ""
        )
    else:
        vendor = {
            "store_name": product.get("business_label") or seller or "BizHub vendor",
            "location": product.get("location") or "Ghana",
            "url": "/",
            "logo": "",
            "motto": "",
            "tick": "",
        }
    # Live coupon the viewer can actually use on this listing.
    try:
        _badges = vendor_coupon_badges(vendor.get("id") or 0, session.get("username"))
        _badge = coupon_badge_for_product(_badges, product_id)
    except Exception:
        _badge = None
    if _badge:
        product["coupon_code"] = _badge.get("code") or ""
        product["coupon_pct"] = _badge.get("discount") or 0

    reviews = query_db(
        "SELECT r.rating, r.comment, r.created_at, u.username, u.company_name "
        "FROM reviews r JOIN users u ON u.id = r.reviewer_id "
        "WHERE r.vendor_id = ? ORDER BY r.id DESC LIMIT 12",
        (vendor.get("id") or 0,),
    ) or []
    reviews = [dict(row) for row in reviews]
    rating_count = len(reviews)
    rating_avg = round(sum(float(r.get("rating") or 0) for r in reviews) / rating_count, 2) if rating_count else 0
    product_reviews = _product_review_summary(product_id)
    # Related rail: every live listing is eligible, but featured vendors lead,
    # then same-category items, then the newest of the rest.
    related = query_db(
        "SELECT p.*, u.company_name FROM products p "
        "LEFT JOIN users u ON u.username = p.seller "
        "WHERE p.id <> ? AND p.status = 'Available' "
        "ORDER BY "
        "CASE WHEN lower(COALESCE(u.plan, '')) IN ('super', 'premium') "
        "AND COALESCE(u.subscription_expires_at, '') > ? "
        "AND u.role IN ('Vendor', 'Fast Food') "
        "AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated') "
        "THEN 0 ELSE 1 END, "
        "CASE WHEN p.category = ? THEN 0 ELSE 1 END, "
        "p.id DESC LIMIT 8",
        (product_id, datetime.now(timezone.utc).isoformat(), product.get("category") or ""),
    ) or []
    related = [dict(row) for row in related]
    promo = None
    try:
        promo = (active_promos_for_products([product_id]) or {}).get(product_id)
    except Exception:
        logger.debug("Promo lookup failed for product %s", product_id, exc_info=True)
    heart_count = product_heart_count(product_id)
    is_hearted = False
    is_saved = False
    viewer = session.get("username")
    if viewer:
        try:
            is_saved = bool(query_db(
                "SELECT 1 FROM product_wishlists pw JOIN users u ON u.id = pw.customer_id "
                "WHERE pw.product_id = ? AND u.username = ?",
                (product_id, viewer), one=True,
            ))
            is_hearted = bool(query_db(
                "SELECT 1 FROM product_hearts ph JOIN users u ON u.id = ph.customer_id "
                "WHERE ph.product_id = ? AND u.username = ?",
                (product_id, viewer), one=True,
            ))
        except Exception:
            is_hearted = False
    stock = int(product.get("stock_quantity") or 0)
    is_fast_food = (product.get("category") or "").strip().lower() == "fast food"
    status = (product.get("status") or "Available").strip()
    available = status.lower() not in ("sold", "unavailable", "hidden") and (is_fast_food or stock > 0)
    cart = session.get("cart") or {}
    entry = cart.get(str(product_id))
    in_cart = int((entry or {}).get("quantity") or 0) if isinstance(entry, dict) else int(entry or 0)
    return {
        "vendor": vendor,
        "reviews": product_reviews,
        "vendor_reviews": reviews,
        "rating_count": rating_count,
        "rating_average": rating_avg,
        "related_products": related,
        "active_promo": promo,
        "heart_count": heart_count,
        "is_hearted": is_hearted,
        "is_saved": is_saved,
        "in_cart": in_cart,
        "available": available,
        "is_fast_food": is_fast_food,
    }


def _product_review_summary(product_id):
    totals = query_db(
        "SELECT COUNT(*) AS count, COALESCE(AVG(rating), 0) AS average, "
        "SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END) AS one_star, "
        "SUM(CASE WHEN rating = 2 THEN 1 ELSE 0 END) AS two_star, "
        "SUM(CASE WHEN rating = 3 THEN 1 ELSE 0 END) AS three_star, "
        "SUM(CASE WHEN rating = 4 THEN 1 ELSE 0 END) AS four_star, "
        "SUM(CASE WHEN rating = 5 THEN 1 ELSE 0 END) AS five_star "
        "FROM product_reviews WHERE product_id = ?",
        (product_id,), one=True,
    ) or {}
    rows = query_db(
        "SELECT pr.rating, pr.comment, pr.title, pr.photos, pr.created_at, "
        "pr.reviewer_username, pr.is_verified_buyer "
        "FROM product_reviews pr "
        "WHERE pr.product_id = ? ORDER BY pr.id DESC LIMIT 50",
        (product_id,),
    ) or []
    buckets = {
        str(rating): int(totals.get(f"{label}_star") or 0)
        for rating, label in enumerate(("one", "two", "three", "four", "five"), 1)
    }
    items = []
    for row in rows:
        rating = int(row.get("rating") or 0)
        photo_value = row.get("photos") or []
        if isinstance(photo_value, str):
            try:
                photo_names = json.loads(photo_value)
            except (TypeError, ValueError):
                photo_names = []
        else:
            photo_names = photo_value if isinstance(photo_value, list) else []
        items.append({
            "reviewer": row.get("reviewer_username") or "Customer",
            "rating": rating,
            "title": row.get("title") or "",
            "comment": row.get("comment") or "",
            "created_at": (row.get("created_at") or "")[:10],
            "verified": bool(row.get("is_verified_buyer")),
            "photos": [
                product_image_url(name, 300, watermark=False)
                for name in photo_names[:4]
                if isinstance(name, str) and name
            ],
        })
    count = int(totals.get("count") or 0)
    average = round(float(totals.get("average") or 0), 2)
    return {"count": count, "average": average, "buckets": buckets, "items": items}


def _product_api_payload(product):
    """Build the product JSON once so the page and the API never disagree."""
    product = dict(product)
    context = _product_page_context(product)
    promo = context.get("active_promo")
    display_price = promo_effective_price(product, promo) if promo else float(product.get("price") or 0)
    image_url = product_image_url(product.get("image_file"), 800) if product.get("image_file") else ""
    video_url = product_video_url(product.get("video_file")) if product.get("video_file") else ""
    poster_url = video_poster_url(product.get("video_file"), 600) if product.get("video_file") else ""
    payload = {
        "id": product.get("id"),
        "title": product.get("title"),
        "price": float(product.get("price") or 0),
        "display_price": display_price,
        "description": product.get("description") or "",
        "category": product.get("category") or "",
        "menu_type": product.get("menu_type") or "",
        "status": product.get("status") or "Available",
        "stock_quantity": int(product.get("stock_quantity") or 0),
        "seller": product.get("seller"),
        "seller_email": product.get("seller_email"),
        "seller_whatsapp": product.get("seller_whatsapp"),
        "location": product.get("location") or "",
        "business_label": product.get("business_label") or "",
        "views": int(product.get("views") or 0),
        "image_url": image_url,
        "video_url": video_url,
        "poster_url": poster_url,
        "image": image_url,
        "video": video_url,
        "video_poster": poster_url,
        "is_promo": bool(promo),
        "promo_price": display_price if promo else None,
        "original_price": float(product.get("price") or 0),
        "available": context["available"],
        "in_stock": context["available"],
        "is_fast_food": context["is_fast_food"],
        "is_food": context["is_fast_food"],
        "heart_count": context["heart_count"],
        "is_hearted": context["is_hearted"],
        "is_saved": context["is_saved"],
        "in_cart": context["in_cart"],
        "rating": {"average": context["rating_average"], "count": context["rating_count"]},
        "rating_count": context["rating_count"],
        "avg_rating": context["rating_average"],
        "vendor": context["vendor"],
        "reviews": context["reviews"],
        "related": [
            {
                "id": item.get("id"),
                "title": item.get("title"),
                "price": float(item.get("price") or 0),
                "image_url": (
                    product_image_url(item.get("image_file"), 300)
                    if item.get("image_file") else ""
                ),
                "image": (
                    product_image_url(item.get("image_file"), 300)
                    if item.get("image_file") else
                    video_poster_url(item.get("video_file"), 300)
                    if item.get("video_file") else ""
                ),
                "video_url": (
                    product_video_url(item.get("video_file"))
                    if item.get("video_file") else ""
                ),
                "video": (
                    product_video_url(item.get("video_file"))
                    if item.get("video_file") else ""
                ),
                "poster_url": (
                    video_poster_url(item.get("video_file"), 300)
                    if item.get("video_file") else ""
                ),
                "media_type": (
                    "video" if item.get("video_file")
                    else "image" if item.get("image_file") else ""
                ),
                "seller": item.get("seller"),
                "company_name": item.get("company_name") or item.get("seller"),
                "store_name": item.get("company_name") or item.get("seller"),
            }
            for item in context["related_products"]
        ],
    }
    payload["product"] = dict(payload)
    return {"ok": True, "success": True, **payload}


@app.route("/api/bh/product/<int:product_id>", methods=["GET"], endpoint="bh_product_api")
def bh_product_api(product_id):
    """JSON feed the product page hydrates from.

    Returns the product, its vendor, reviews, related items and the viewer's
    own state (heart, cart quantity). A missing product answers 404 with
    ``ok: false`` so the page can say "unavailable" for the right reason.
    """
    product = query_db(
        "SELECT p.*, u.company_name, u.company_logo, u.business_location AS vendor_location "
        "FROM products p LEFT JOIN users u ON u.username = p.seller WHERE p.id = ?",
        (product_id,), one=True,
    )
    if not product:
        return jsonify({
            "ok": False,
            "success": False,
            "error": "That item is no longer available.",
            "product_id": product_id,
        }), 404
    return jsonify(_product_api_payload(product))


@app.route("/api/bh/product/<int:product_id>/reviews", methods=["POST"], endpoint="bh_product_reviews")
def bh_product_reviews(product_id):
    """Create or update an authenticated user's review for one product."""
    if "username" not in session:
        return jsonify({"ok": False, "error": "Sign in as a customer to post a review."}), 401
    reviewer = query_db(
        "SELECT id, username FROM users WHERE username = ?",
        (session["username"],), one=True,
    )
    if not reviewer:
        return jsonify({"ok": False, "error": "Your account could not be verified."}), 401
    product = query_db(
        "SELECT p.id, p.seller, u.id AS vendor_id FROM products p "
        "JOIN users u ON u.username = p.seller WHERE p.id = ?",
        (product_id,), one=True,
    )
    if not product:
        return jsonify({"ok": False, "error": "This item is no longer available."}), 404
    if int(reviewer["id"]) == int(product["vendor_id"]):
        return jsonify({"ok": False, "error": "You cannot review your own item."}), 403
    delivered_order = query_db(
        "SELECT o.id FROM orders o JOIN order_items oi ON oi.order_id = o.id "
        "WHERE o.customer_username = ? AND oi.seller = ? AND oi.product_id = ? "
        "AND o.status IN ('Completed', 'Delivered') LIMIT 1",
        (session["username"], product["seller"], product_id), one=True,
    )
    try:
        rating = int(request.form.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    comment = (request.form.get("comment") or "").strip()
    if rating not in range(1, 6):
        return jsonify({"ok": False, "error": "Choose a rating from 1 to 5 stars."}), 400
    if len(comment) < 3 or len(comment) > 2000:
        return jsonify({"ok": False, "error": "Your review must be between 3 and 2,000 characters."}), 400
    title = (request.form.get("title") or "").strip()[:120]
    if not callable(_ai_review_moderation):
        logger.error("Product review moderation helper is unavailable")
        return jsonify({"ok": False, "error": "Review moderation is temporarily unavailable. Please retry."}), 503
    try:
        moderation = _ai_review_moderation(comment)
    except Exception:
        logger.exception("Product review moderation failed")
        return jsonify({"ok": False, "error": "Review moderation is temporarily unavailable. Please retry."}), 503
    if not moderation.get("approved"):
        reason = moderation.get("reason") or "Please revise your review to follow BizHub community guidelines."
        return jsonify({"ok": False, "error": str(reason)[:200]}), 400

    uploads = [upload for upload in request.files.getlist("photos") if upload and upload.filename]
    if len(uploads) > 4:
        return jsonify({"ok": False, "error": "You can attach up to four photos."}), 400
    saved_files = []
    photo_names = []
    extensions = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    validated_uploads = []
    for upload in uploads:
        extension = os.path.splitext(upload.filename)[1].lower()
        if extension not in extensions or not (upload.mimetype or "").lower().startswith("image/"):
            return jsonify({"ok": False, "error": "Review photos must be PNG, JPG, WEBP, or GIF images."}), 400
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
        if size > 5 * 1024 * 1024:
            return jsonify({"ok": False, "error": "Each review photo must be 5 MB or smaller."}), 400
        validated_uploads.append((upload, extension))
    for upload, extension in validated_uploads:
        filename = f"product-review-{secrets.token_hex(16)}{extension}"
        path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
        try:
            os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
            upload.save(path)
        except OSError:
            logger.exception("Could not save product review photo")
            for saved_path in saved_files:
                try:
                    os.remove(saved_path)
                except OSError:
                    logger.warning("Could not remove review photo after upload failure: %s", saved_path)
            return jsonify({"ok": False, "error": "Could not save a review photo. Please retry."}), 500
        saved_files.append(path)
        photo_names.append(filename)

    try:
        now = datetime.now(timezone.utc).isoformat()
        updated = query_db(
            "UPDATE product_reviews SET vendor_id = ?, reviewer_username = ?, rating = ?, title = ?, "
            "comment = ?, photos = ?, is_verified_buyer = ?, created_at = ? "
            "WHERE product_id = ? AND reviewer_id = ?",
            (
                product["vendor_id"], session["username"], rating, title or None, comment,
                json.dumps(photo_names), int(bool(delivered_order)), now, product_id, reviewer["id"],
            ),
        )
        if not updated:
            query_db(
                "INSERT INTO product_reviews "
                "(product_id, vendor_id, reviewer_id, reviewer_username, rating, title, comment, "
                "photos, is_verified_buyer, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (
                    product_id, product["vendor_id"], reviewer["id"], session["username"],
                    rating, title or None, comment, json.dumps(photo_names),
                    int(bool(delivered_order)), now,
                ),
            )
    except Exception:
        logger.exception("Could not save product review")
        for saved_path in saved_files:
            try:
                os.remove(saved_path)
            except OSError:
                logger.warning("Could not remove review photo after database failure: %s", saved_path)
        return jsonify({"ok": False, "error": "Could not save your review. Please retry."}), 500
    return jsonify({"ok": True, "summary": _product_review_summary(product_id)})


@app.route("/api/bh/wishlist", methods=["GET"], endpoint="bh_wishlist_list")
def bh_wishlist_list():
    if "username" not in session:
        return jsonify({"ok": False, "error": "Sign in to view your wishlist."}), 401
    customer = query_db(
        "SELECT id FROM users WHERE username = ?",
        (session["username"],), one=True,
    )
    if not customer:
        return jsonify({"ok": False, "error": "Your account could not be verified."}), 401
    products = query_db(
        "SELECT p.id, p.title, p.price, p.image_file FROM product_wishlists w "
        "JOIN products p ON p.id = w.product_id WHERE w.customer_id = ? "
        "ORDER BY w.id DESC",
        (customer["id"],),
    ) or []
    promos = active_promos_for_products([int(product["id"]) for product in products]) if products else {}
    items = []
    for product in products:
        promo = promos.get(int(product["id"]))
        items.append({
            "id": product["id"],
            "title": product["title"],
            "price": promo_effective_price(product, promo) if promo else float(product.get("price") or 0),
            "image": product_image_url(product.get("image_file"), 300) if product.get("image_file") else "",
        })
    return jsonify({"ok": True, "items": items})


@app.route("/api/bh/wishlist/<int:product_id>", methods=["POST"], endpoint="bh_wishlist_toggle")
def bh_wishlist_toggle(product_id):
    if "username" not in session:
        return jsonify({"ok": False, "error": "Sign in to save items to your wishlist."}), 401
    customer = query_db(
        "SELECT id FROM users WHERE username = ?",
        (session["username"],), one=True,
    )
    if not customer:
        return jsonify({"ok": False, "error": "Your account could not be verified."}), 401
    product = query_db(
        "SELECT id FROM products WHERE id = ?",
        (product_id,), one=True,
    )
    if not product:
        return jsonify({"ok": False, "error": "This item is no longer available."}), 404
    existing = query_db(
        "SELECT id FROM product_wishlists WHERE product_id = ? AND customer_id = ?",
        (product_id, customer["id"]), one=True,
    )
    if existing:
        query_db("DELETE FROM product_wishlists WHERE id = ?", (existing["id"],))
        saved = False
    else:
        query_db(
            "INSERT INTO product_wishlists (product_id, customer_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT(product_id, customer_id) DO NOTHING",
            (product_id, customer["id"], datetime.now(timezone.utc).isoformat()),
        )
        saved = True
        # Saving something to the wishlist is the "being active" earning method.
        try:
            import loyalty_engine
            loyalty_engine.record_activity(customer["id"], "wishlist")
        except Exception:
            logger.warning("Wishlist activity points failed", exc_info=True)
    return jsonify({"ok": True, "saved": saved})


# Every route module has now registered its handlers, so the fallbacks in core
# can safely fill in whatever is still missing. This must stay at the bottom of
# the last-imported route module: it is import time, which is the only moment
# Flask still accepts new rules.


# ==========================================================================
# Visual order status tracker
# ==========================================================================
ORDER_TRACKER_STEPS = (
    ("placed", "Order placed", "We received your order."),
    ("confirmed", "Confirmed", "The vendor accepted your order."),
    ("preparing", "Preparing", "Your items are being packed or cooked."),
    ("ready", "Ready", "Waiting for a rider or pickup."),
    ("delivering", "On the way", "A rider is bringing your order."),
    ("delivered", "Delivered", "Enjoy! Please leave a review."),
)

_ORDER_STATUS_ALIASES = {
    "pending": "placed",
    "new": "placed",
    "awaiting payment": "placed",
    "paid": "confirmed",
    "accepted": "confirmed",
    "processing": "preparing",
    "in progress": "preparing",
    "packed": "ready",
    "out for delivery": "delivering",
    "shipped": "delivering",
    "completed": "delivered",
    "complete": "delivered",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "refunded": "cancelled",
}


def order_status_tracker(status):
    """Return the visual tracker state for an order status.

    ``steps`` is a list of dicts with ``key``, ``label``, ``hint``, ``state``
    (done / current / todo) and ``icon``. ``cancelled`` short-circuits the
    progress bar so a cancelled order never looks half-delivered.
    """
    raw = str(status or "Pending").strip().lower()
    key = _ORDER_STATUS_ALIASES.get(raw, raw)
    if key == "cancelled":
        return {
            "status": status,
            "cancelled": True,
            "percent": 0,
            "current": "cancelled",
            "steps": [
                {
                    "key": "cancelled",
                    "label": "Cancelled",
                    "hint": "This order was cancelled. Any payment is refunded to your wallet.",
                    "state": "current",
                    "icon": "✕",
                }
            ],
        }
    keys = [step[0] for step in ORDER_TRACKER_STEPS]
    index = keys.index(key) if key in keys else 0
    steps = []
    for position, (step_key, label, hint) in enumerate(ORDER_TRACKER_STEPS):
        if position < index:
            state = "done"
        elif position == index:
            state = "current"
        else:
            state = "todo"
        steps.append({
            "key": step_key,
            "label": label,
            "hint": hint,
            "state": state,
            "icon": "✓" if state == "done" else ("●" if state == "current" else "○"),
        })
    percent = round((index / (len(ORDER_TRACKER_STEPS) - 1)) * 100) if len(ORDER_TRACKER_STEPS) > 1 else 0
    return {
        "status": status,
        "cancelled": False,
        "percent": percent,
        "current": keys[index],
        "steps": steps,
    }


ORDER_TRACKER_TEMPLATE = """
<div class="order-tracker" data-status="{{ tracker.current }}" style="margin:14px 0;padding:14px;border-radius:16px;background:#F8FAFC;border:1px solid #E2E8F0">
  <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px">
    <b style="font-size:12px;font-weight:900;color:#0F172A">Order progress</b>
    <span style="font-size:11px;font-weight:900;color:{{ '#DC2626' if tracker.cancelled else '#15803D' }}">{{ tracker.percent }}%</span>
  </div>
  <div style="height:6px;border-radius:999px;background:#E2E8F0;overflow:hidden;margin-bottom:12px">
    <div style="height:100%;width:{{ tracker.percent }}%;border-radius:999px;background:{{ '#DC2626' if tracker.cancelled else 'linear-gradient(90deg,#7C3AED,#DB2777)' }};transition:width .4s ease"></div>
  </div>
  <ol style="list-style:none;margin:0;padding:0;display:grid;gap:8px">
    {% for step in tracker.steps %}
    <li style="display:flex;gap:9px;align-items:flex-start;opacity:{{ '1' if step.state != 'todo' else '.55' }}">
      <span style="flex:0 0 22px;width:22px;height:22px;border-radius:50%;display:grid;place-items:center;font-size:11px;font-weight:900;color:#fff;background:{{ '#15803D' if step.state == 'done' else ('#7C3AED' if step.state == 'current' else '#CBD5E1') }}">{{ step.icon }}</span>
      <span style="min-width:0">
        <b style="display:block;font-size:12px;font-weight:900;color:#0F172A">{{ step.label }}</b>
        <small style="display:block;font-size:10.5px;color:#64748B;line-height:1.4">{{ step.hint }}</small>
      </span>
    </li>
    {% endfor %}
  </ol>
</div>
"""