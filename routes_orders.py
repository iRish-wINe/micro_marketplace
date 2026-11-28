"""BizHub Market - cart, checkout, orders and coupons routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from flask import jsonify

from core import *  # noqa: F401,F403
from core import (  # noqa: F401
    _ai_review_moderation,
    _cart_notes,
    _cart_seller_payload,
    _cart_units,
    _clean_serving_note,
    _cloudinary_upload_file,
    _credit_referral_reward,
    _drop_cart_note,
    _ensure_late_routes,
    _ensure_referral_table,
    _gift_for_order,
    _groq_chat,
    _normalise_cart,
    _notify_vendor_order_paid,
    _paystack_api,
    _post_gift_wrap_fee_to_ledger,
    _prune_cart,
    _save_order_gift,
    _seller_whatsapp_message,
    _set_cart_note,
    _wants_json_response,
)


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
    if user:
        query_db(
            "INSERT INTO cart_history (user_id, product_id, title, seller, price, quantity_added, cart_quantity_after, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user["id"], product["id"], product["title"], product["seller"], float(product["price"]), requested_qty, cart[key], datetime.now(timezone.utc).isoformat())
        )
        # Bloat control: keep only latest 200 per user
        query_db("DELETE FROM cart_history WHERE id NOT IN (SELECT id FROM cart_history WHERE user_id = ? ORDER BY id DESC LIMIT 200) AND user_id = ?", (user["id"], user["id"]))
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
        if session.get("username"):
            user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
            if user:
                query_db(
                    "INSERT INTO cart_history (user_id, product_id, title, seller, price, quantity_added, cart_quantity_after, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user["id"], product["id"], product["title"], product["seller"], float(product["price"]), qty, cart[key], datetime.now(timezone.utc).isoformat()),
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
                "This seller does not take orders from your location. "
                "Chat the vendor first to be sure of this."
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
            history = query_db("SELECT id, product_id, title, seller, price, quantity_added, cart_quantity_after, added_at FROM cart_history WHERE user_id = ? ORDER BY id DESC LIMIT 200", (user["id"],)) or []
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
    try:
        return render_template(
            "cart.html",
            is_guest=is_guest,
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


@app.route("/cart/gift/ai-note", methods=["POST"])
def gift_ai_note():
    """Turn a few short answers into a warm gift note (Groq)."""
    payload = request.get_json(silent=True) or request.form
    occasion = (payload.get("occasion") or "").strip()[:120]
    relationship = (payload.get("relationship") or "").strip()[:120]
    feeling = (payload.get("feeling") or "").strip()[:240]
    recipient = (payload.get("recipient") or "your friend").strip()[:80]
    if not (occasion or feeling):
        return jsonify({"success": False, "error": "Answer at least one question first."})
    prompt = (
        "Write a short, warm gift note (max 45 words) for a gift being delivered. "
        "Sound human and specific, never salesy. No emojis. No quotation marks.\n"
        f"Recipient: {recipient}\n"
        f"Occasion: {occasion or 'not stated'}\n"
        f"Relationship: {relationship or 'not stated'}\n"
        f"What the buyer wants to say: {feeling or 'not stated'}\n"
        "Return only the note text."
    )
    try:
        note = _groq_chat(
            [
                {"role": "system", "content": "You write short, sincere gift notes."},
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
    return jsonify({"success": True, "note": note})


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
    return redirect(url_for("home"))


@app.route("/clear-cart-history", methods=["POST"])
def clear_cart_history():
    if not session.get("username"):
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("DELETE FROM cart_history WHERE user_id = ?", (user["id"],))
    return redirect(url_for("cart_page"))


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
    try:
        payment = _paystack_api("POST", "/transaction/initialize", {
            "email": customer["email"],
            "amount": int(round(float(order["total"]) * 100)),
            "currency": "GHS",
            "reference": reference,
            "callback_url": callback,
            "subaccount": vendor["paystack_subaccount_code"],
            "metadata": {"order_id": order_id, "vendor_id": vendor["id"], "purpose": "marketplace_order"},
        })
        authorization_url = payment.get("authorization_url")
        if not authorization_url or not authorization_url.startswith("https://checkout.paystack.com/"):
            raise RuntimeError("Paystack did not return a valid checkout URL.")
        query_db(
            "UPDATE orders SET paystack_reference = ?, paystack_authorization_url = ?, paystack_vendor_id = ? WHERE id = ? AND payment_status != 'Paid'",
            (reference, authorization_url, vendor["id"], order_id),
        )
        return redirect(authorization_url)
    except Exception as exc:
        logger.exception("Could not initialize Paystack for order %s", order_id)
        return redirect(url_for("order_history", error=f"Could not start payment: {exc}"))


@app.route("/orders/<int:order_id>/pay-wallet", methods=["POST"])
def pay_marketplace_order_from_wallet(order_id):
    """Pay for an order straight from the BizHub Wallet.

    No provider round-trip: the balance is already inside BizHub, so the ledger
    moves it from the customer's wallet to the vendor's payable and books the
    2% commission as Tozots Wallet revenue in the same breath.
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

    vendor = query_db(
        "SELECT id FROM users WHERE username = ?",
        (order.get("vendor_username") or "",),
        one=True,
    )
    amount_minor = int(round(total * 100))
    commission_minor = engine.fee_for("marketplace", amount_minor)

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
        "UPDATE orders SET payment_status = 'Paid', paystack_paid_at = ?, paystack_transaction_id = ? "
        "WHERE id = ? AND payment_status != 'Paid'",
        (now, intent["reference"], order_id),
    )
    paid_order = query_db("SELECT * FROM orders WHERE id = ?", (order_id,), one=True)
    _notify_vendor_order_paid(paid_order)
    notify_buyer_payment_settled(paid_order, method="BizHub Wallet")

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

    return redirect(
        url_for("order_history", success="Paid GH₵%.2f from your BizHub Wallet." % total)
    )


@app.route("/orders/<int:order_id>/refund", methods=["POST"])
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
        vendor_share = total_minor - int(round(total_minor * 0.02))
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
        customer_username = f"guest_{guest_digits}"
        is_guest_order = True
        guest_region = (session.get("cart_region") or "").strip()
        guest_town = (session.get("cart_town") or "").strip()
        existing_guest = query_db("SELECT id FROM users WHERE username = ?", (customer_username,), one=True)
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
    by_id = {int(item["id"]): item for item in items}
    if len(by_id) != len(ids):
        return redirect(url_for("home", listing_error="One or more cart items are no longer available."))
    for item in items:
        qty = cart[str(item["id"])]
        # Kitchen meals are made to order, so they are never capped by stock.
        if item.get("category") != "Fast Food" and qty > int(item["stock_quantity"]):
            return redirect(url_for("home", listing_error=f"Only {item['stock_quantity']} available for {item['title']}."))
    # Buyers may keep several vendors in one basket and pay them one at a time.
    # Each "Pay Vendor" form posts its own seller, so narrow the order to that
    # vendor instead of refusing the checkout.
    requested_seller = (request.form.get("seller") or "").strip()
    checkout_vendors = {str(item["seller"]) for item in items}
    if requested_seller:
        items = [item for item in items if str(item["seller"]) == requested_seller]
        if not items:
            return redirect(url_for("cart_page", guest_error="Those items are no longer in your basket. Refresh and try again."))
        checkout_vendors = {requested_seller}
    elif len(checkout_vendors) != 1:
        return redirect(url_for("cart_page", guest_error="Choose a vendor to pay first."))
    # "order_request" is the cart's default: the order is created and sent to
    # the vendor for approval, and payment happens later on the Orders page.
    # Coercing it to "paystack" used to abort the insert whenever Paystack was
    # unconfigured or the vendor had no subaccount, which is why a buyer landed
    # on "No orders yet" right after checking out.
    payment_method = (request.form.get("payment_method") or "order_request").strip().lower()
    if payment_method not in ("paystack", "wallet", "order_request"):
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
        subtotal = sum(order_unit_prices[int(item["id"])] * cart[str(item["id"])] for item in items)
        total = max(0.0, subtotal - discount_amount) + gift_wrap_fee
        order_region = (session.get("cart_region") or "").strip()
        order_town = (session.get("cart_town") or "").strip()
        cur = conn.execute(
            "INSERT INTO orders (customer_username, total, status, payment_status, coupon_code, discount_amount, created_at, delivery_address, delivery_latitude, delivery_longitude, delivery_region, delivery_town, vendor_username, approval_status, gift_wrap_fee) VALUES (?, ?, 'Pending', 'Unpaid', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Awaiting vendor approval', ?)",
            (customer_username, round(total, 2), active_coupon["code"] if active_coupon else None, round(discount_amount, 2), created_at, delivery_address, delivery_latitude, delivery_longitude, order_region, order_town, next(iter(checkout_vendors)), round(gift_wrap_fee, 2))
        )
        order_id = cur.lastrowid
        _save_order_gift(conn, order_id)
        external_vendor_notifications = []
        for item in items:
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
            vendor = conn.execute("SELECT id FROM users WHERE username = ? AND role IN ('Vendor', 'Fast Food')", (item["seller"],)).fetchone()
            if vendor:
                buyer_label = f"{guest_name} ({guest_phone})" if is_guest_order else customer_username
                message = f"New purchase from @{buyer_label}: {item['title']} x{qty} for GH₵{order_unit_prices[int(item['id'])] * qty:.2f}. Buyer location: {buyer_location_label}."
                if serving_note:
                    message += f" How they want it served: {serving_note}"
                conn.execute(
                    "INSERT INTO vendor_notifications (vendor_id, order_id, product_id, customer_username, item_name, price, location, message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (vendor["id"], order_id, item["id"], customer_username, item["title"], order_unit_prices[int(item["id"])] * qty, item.get("location"), message, created_at)
                )
                external_vendor_notifications.append((vendor["id"], "New order", message))
        if active_coupon:
            customer = conn.execute("SELECT id FROM users WHERE username = ?", (customer_username,)).fetchone()
            if not customer:
                conn.rollback()
                return redirect(url_for("login"))
            try:
                conn.execute(
                    "INSERT INTO coupon_redemptions (coupon_id, customer_id, order_id, redeemed_at) VALUES (?, ?, ?, ?)",
                    (active_coupon["id"], customer["id"], order_id, created_at)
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
    if gift_wrap_fee > 0:
        _post_gift_wrap_fee_to_ledger(order_id, gift_details.get("wrap") or "gift", gift_wrap_fee)
        gift_details["wrap_fee_charged"] = True
        session["gift"] = gift_details
        session.modified = True
    for recipient_id, title, message in external_vendor_notifications:
        dispatch_external_notifications(query_db("SELECT * FROM users WHERE id = ?", (recipient_id,), one=True), title, message, url_for("order_history"))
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
        return redirect(url_for(
            "order_history",
            success="Order request sent to the seller. You'll be notified the moment it is approved, then you can pay.",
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


@app.route("/orders")
def order_history():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    is_vendor = user["role"] in ["Vendor", "Fast Food"]
    if is_vendor:
        raw_orders = query_db("SELECT DISTINCT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id WHERE oi.seller = ? ORDER BY o.id DESC", (user["username"],)) or []
    else:
        raw_orders = query_db("SELECT * FROM orders WHERE customer_username = ? ORDER BY id DESC", (user["username"],)) or []
    orders = []
    for order in raw_orders:
        if is_vendor:
            items = query_db("""SELECT oi.*, p.image_file AS image, p.location, p.seller AS seller_username, u.company_name AS vendor_company
                               FROM order_items oi LEFT JOIN products p ON p.id = oi.product_id
                               LEFT JOIN users u ON u.username = oi.seller
                               WHERE oi.order_id = ? AND oi.seller = ?""", (order["id"], user["username"])) or []
            customer = query_db("SELECT username, whatsapp_number, alternate_phone, email, company_name FROM users WHERE username = ?", (order["customer_username"],), one=True)
            total = sum(float(item["price"]) * int(item["quantity"]) for item in items)
            location = next((item.get("location""") for item in items if item.get("location")), None)
            order_view = dict(order)
            order_view.update({"items": [{"name": i["title"], "price": i["price"], "quantity": i["quantity"], "serving_note": i.get("serving_note"), "image": i.get("image"), "vendor_name": i.get("vendor_company") or i["seller"], "vendor_id": i["seller"]} for i in items], "total": total, "location": location, "customer_whatsapp": customer.get("whatsapp_number") if customer else None, "customer_phone": ((customer.get("whatsapp_number") or customer.get("alternate_phone")) if customer else None), "customer_email": customer.get("email") if customer else None, "customer_name": ((customer.get("company_name") or order["customer_username"]) if customer else order["customer_username"])})
        else:
            items = query_db("""SELECT oi.*, p.image_file AS image, p.location, u.id AS vendor_id, COALESCE(u.company_name, u.username) AS vendor_name
                               FROM order_items oi LEFT JOIN products p ON p.id = oi.product_id
                               LEFT JOIN users u ON u.username = oi.seller
                               WHERE oi.order_id = ?""", (order["id"],)) or []
            order_view = dict(order)
            order_view.update({"items": [{"name": i["title"], "price": i["price"], "quantity": i["quantity"], "serving_note": i.get("serving_note"), "image": i.get("image"""), "vendor_name": i.get("vendor_name") or i["seller"], "vendor_id": i.get("vendor_id") or i["seller"]} for i in items], "location": next((i.get("location") for i in items if i.get("location")), None)})
        orders.append(order_view)
    vendor_notification_count = 0
    vendor_notifications = []
    if is_vendor:
        vendor_notification_count_row = query_db("SELECT COUNT(*) AS count FROM vendor_notifications WHERE vendor_id = ? AND is_read = 0", (user["id"],), one=True)
        vendor_notification_count = vendor_notification_count_row["count"] if vendor_notification_count_row else 0
        vendor_notifications = query_db("SELECT * FROM vendor_notifications WHERE vendor_id = ? ORDER BY id DESC LIMIT 30", (user["id"],)) or []
    customer_notification_count = 0
    if not is_vendor:
        row = query_db("SELECT COUNT(*) AS count FROM notifications WHERE recipient_id = ? AND is_read = 0", (user["id"],), one=True)
        customer_notification_count = row["count"] if row else 0
    _wallet_balance = 0.0
    try:
        _engine = bh_payments()
        if _engine and user.get("id"):
            _wallet_balance = _engine.wallet_balance(int(user["id"])) / 100.0
    except Exception:
        _wallet_balance = 0.0
    return render_template("orders.html", user=user, orders=orders, notifications=vendor_notifications, unread_notifications_count=vendor_notification_count, customer_notification_count=customer_notification_count, customer_orders=orders if not is_vendor else [], vendor_orders=orders if is_vendor else [], order_items={o["id"]: [] for o in orders}, order_sellers={}, wallet_balance=_wallet_balance, vendor_holds=vendor_payment_holds())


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
    items = query_db("SELECT product_id, quantity FROM order_items WHERE order_id = ?", (order_id,)) or []
    cart = session.get("cart") or {}
    if isinstance(cart, list):
        cart = {str(pid): 1 for pid in cart}
    added = 0
    skipped = 0
    for item in items:
        product = query_db(
            "SELECT id, stock_quantity, status, category FROM products WHERE id = ?",
            (item["product_id"],), one=True,
        )
        if not product or product.get("status") == "Sold":
            skipped += 1
            continue
        qty = max(1, int(item.get("quantity") or 1))
        if product.get("category") != "Fast Food":
            stock = int(product.get("stock_quantity") or 0)
            if stock <= 0:
                skipped += 1
                continue
            qty = min(qty, stock)
        key = str(product["id"])
        cart[key] = int(cart.get(key, 0)) + qty
        added += 1
    session["cart"] = cart
    session.modified = True
    if not added:
        return redirect(url_for("order_history", error="None of those items are available right now."))
    message = f"{added} item{'s' if added != 1 else ''} added back to your cart"
    if skipped:
        message += f" · {skipped} unavailable"
    return redirect(url_for("cart_page", reordered=message))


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
    return {
        "tozots_collection": tozots_collection_account(),
        "subscription": status,
        "wallet_identity": wallet_identity(user),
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
    set_auto_renew(user["id"], enabled)
    message = "Wallet auto-renew is on. We will charge your wallet when the renewal is due." if enabled else "Wallet auto-renew is off."
    return redirect(url_for("wallet_page", success=message))


@app.route("/notifications/feed")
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


@app.route("/orders/notifications/read-all", methods=["POST"])
def mark_all_order_notifications_read():
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    vendor = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if vendor:
        query_db("UPDATE vendor_notifications SET is_read = 1 WHERE vendor_id = ?", (vendor["id"],))
    return redirect(safe_internal_referrer("order_history"))


@app.route("/orders/notifications/<int:notification_id>/read", methods=["POST"])
def mark_order_notification_read(notification_id):
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    vendor = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if vendor:
        query_db("UPDATE vendor_notifications SET is_read = 1 WHERE id = ? AND vendor_id = ?", (notification_id, vendor["id"]))
    return redirect(safe_internal_referrer("order_history"))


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
            
    return redirect(url_for("order_history"))


@app.route("/orders/<int:order_id>/cancel", methods=["POST"])
def cancel_order(order_id):
    if session.get("role") != "Vendor":
        return redirect(url_for("login"))
    conn = open_db()
    customer_username = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        items = conn.execute("SELECT * FROM order_items WHERE order_id = ? AND seller = ?", (order_id, session["username"])).fetchall()
        if order and items:
            if order["status"] in ("Confirmed", "Processing"):
                for item in items:
                    qty = int(item["quantity"] or 1)
                    conn.execute("UPDATE products SET stock_quantity = stock_quantity + ?, status = 'Available' WHERE id = ? AND category != 'Fast Food'", (qty, item["product_id"]))
            conn.execute("UPDATE orders SET status = 'Cancelled' WHERE id = ?", (order_id,))
            conn.execute("INSERT INTO order_events (order_id, actor_username, status, reason, created_at) VALUES (?, ?, 'Cancelled', 'Vendor cancelled order', ?)", (order_id, session["username"], datetime.now(timezone.utc).isoformat()))
            customer_username = order["customer_username"]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if customer_username:
        customer = query_db("SELECT id FROM users WHERE username = ?", (customer_username,), one=True)
        if customer:
            notify_buyer_order_stage(
                order, "Cancelled",
                detail=f"Order #{order_id} was cancelled by the vendor. Any payment is refunded to your wallet.",
            )
    return redirect(url_for("order_history"))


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
    return render_template("product_details.html", product=product)


# Every route module has now registered its handlers, so the fallbacks in core
# can safely fill in whatever is still missing. This must stay at the bottom of
# the last-imported route module: it is import time, which is the only moment
# Flask still accepts new rules.

