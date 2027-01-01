"""BizHub Market - delivery, dispatch and BizRides routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403


@app.route("/delivery-area", methods=["POST"])
def save_delivery_area():
    """Persist the delivery area chosen from the header picker."""
    region = (request.form.get("delivery_region") or "").strip()
    town = (request.form.get("delivery_town") or "").strip()
    if region and region not in GHANA_REGIONS:
        region = ""
    if town and region and town not in towns_for(region):
        town = ""
    if region:
        session["cart_region"] = region
        session["cart_town"] = town
    else:
        session.pop("cart_region", None)
        session.pop("cart_town", None)
    session.modified = True
    next_url = (request.form.get("next") or "").strip()
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("home")
    return redirect(next_url)


@app.route("/delivery/request/<int:service_id>", methods=["POST"])
def request_delivery(service_id):
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
        or request.is_json
    )
    if session.get("role") not in ["Vendor", "Fast Food"]:
        if wants_json:
            return jsonify({"ok": False, "error": "Sign in as a vendor to request delivery."}), 401
        return redirect(url_for("login"))
    sync_delivery_availability()
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    service = query_db(
        """SELECT ds.*, u.id AS user_id, u.username AS service_username,
        u.whatsapp_number AS service_whatsapp, u.company_name, u.account_status
        FROM delivery_services ds JOIN users u ON u.id = ds.user_id
        WHERE ds.id = ? AND ds.availability = 'Available'
        AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')""",
        (service_id,), one=True,
    )
    delivery_user = query_db("SELECT * FROM users WHERE id=?", (service["user_id"],), one=True) if service else None
    if not vendor:
        if wants_json:
            return jsonify({"ok": False, "error": "Sign in as a vendor to request delivery."}), 401
        return redirect(url_for("login"))
    if not service or not delivery_user:
        if wants_json:
            return jsonify({"ok": False, "error": "This delivery service is no longer available."}), 404
        return redirect(url_for("delivery_services", error="This delivery service is no longer available."))
    if service and delivery_user and delivery_request_limit_reached(delivery_user):
        sync_delivery_availability()
        if wants_json:
            return jsonify({"ok": False, "error": "This delivery service has reached its monthly request limit and is now offline."}), 409
        return redirect(url_for("delivery_services", error="This delivery service has reached its monthly request limit and is now offline."))
    message = request.form.get("message", "Delivery request from BizHub.").strip() or "Delivery request from BizHub."
    urgency = (request.form.get("urgency") or "urgent").strip().lower()
    if urgency not in {"urgent", "hour", "later"}:
        urgency = "urgent"
    scheduled_for = (request.form.get("scheduled_for") or "").strip()[:40]
    if urgency == "later" and not scheduled_for:
        if wants_json:
            return jsonify({"ok": False, "error": "Choose a time for a later delivery."}), 400
        return redirect(url_for("delivery_services", error="Choose a time for a later delivery."))
    if urgency != "later":
        scheduled_for = ""
    now = datetime.now(timezone.utc).isoformat()
    # Optional order link: when the vendor requests from an order, the buyer
    # name and drop-off address ride along so the driver's hero card is ready.
    order_id = request.form.get("order_id", type=int)
    buyer_name = (request.form.get("buyer_name") or "").strip()[:120]
    buyer_phone = (request.form.get("buyer_phone") or "").strip()[:40]
    dropoff_address = (request.form.get("dropoff_address") or "").strip()[:300]
    fee_raw = (request.form.get("fee_amount") or "").strip()
    try:
        fee_amount = round(max(0.0, float(fee_raw)), 2) if fee_raw else None
    except ValueError:
        fee_amount = None
    if order_id:
        owned_order = query_db(
            "SELECT * FROM orders WHERE id = ? AND vendor_username = ?",
            (order_id, vendor["username"]), one=True,
        )
        if not owned_order:
            order_id = None
        else:
            buyer_name = buyer_name or (owned_order.get("customer_username") or "")
            dropoff_address = dropoff_address or ", ".join(
                [part for part in (owned_order.get("delivery_address"), owned_order.get("delivery_town"),
                                   owned_order.get("delivery_region")) if part]
            )
    query_db(
        "INSERT INTO delivery_requests (vendor_id, service_id, order_id, message, urgency, scheduled_for, "
        "buyer_name, buyer_phone, dropoff_address, fee_amount, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (vendor["id"], service["id"], order_id, message, urgency, scheduled_for or None,
         buyer_name or None, buyer_phone or None, dropoff_address or None, fee_amount, now, now),
    )
    request_row = query_db(
        "SELECT id FROM delivery_requests WHERE vendor_id=? AND service_id=? AND created_at=? ORDER BY id DESC LIMIT 1",
        (vendor["id"], service["id"], now), one=True,
    )
    urgency_labels = {"urgent": "Urgent (right now)", "hour": "In an hour time", "later": "Later in the day"}
    urgency_label = urgency_labels.get(urgency, "Urgent (right now)")
    if scheduled_for:
        urgency_label += f" · {scheduled_for}"
    vendor_label = vendor.get('company_name') or vendor.get('username')
    notification_title = "New urgent delivery request" if urgency == "urgent" else "New delivery request"
    create_notification(
        service["user_id"], "delivery", notification_title,
        f"@{session['username']} ({vendor_label}) requested delivery: {message[:80]}. Urgency: {urgency_label}. Tap to view & WhatsApp vendor.",
        url_for("delivery_dashboard") + "#requestArea",
    )
    sync_delivery_availability()
    if wants_json:
        return jsonify({
            "ok": True,
            "request_id": request_row["id"] if request_row else None,
            "created_at": now,
            "urgency": urgency,
            "urgency_label": urgency_label,
            "scheduled_for": scheduled_for,
            "message": "Delivery request sent successfully. The service will contact you shortly.",
        })
    return redirect(url_for("delivery_services", request_sent="1"))


@app.route("/delivery/requests/<int:request_id>/status", methods=["POST"])
def update_delivery_request(request_id):
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
        or request.is_json
    )
    if session.get("role") != "Delivery Service":
        if wants_json:
            return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    if not user:
        if wants_json:
            return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
        return redirect(url_for("login"))
    delivery_req = query_db(
        "SELECT dr.*, ds.service_name, ds.user_id AS service_user_id FROM delivery_requests dr JOIN delivery_services ds ON ds.id = dr.service_id WHERE dr.id = ? AND ds.user_id = ?",
        (request_id, user["id"]), one=True
    )
    if not delivery_req:
        if wants_json:
            return jsonify({"ok": False, "error": "Request not found."}), 404
        return redirect(safe_internal_referrer("delivery_dashboard"))
    requested_status = request.form.get("status", "")
    now = datetime.now(timezone.utc).isoformat()
    # 🛵 "In Transit" is a board stage, not a new stored status: the run stays
    # "Picked Up" for the vendor, while in_transit_at moves the card forward.
    if requested_status == "In Transit":
        if delivery_req["status"] != "Picked Up" or delivery_req.get("in_transit_at"):
            if wants_json:
                return jsonify({"ok": False, "error": "Start transit after pickup, once per run."}), 409
            return redirect(safe_internal_referrer("delivery_dashboard"))
        query_db(
            "UPDATE delivery_requests SET in_transit_at = ?, updated_at = ? WHERE id = ? AND service_id = (SELECT id FROM delivery_services WHERE user_id = ?)",
            (now, now, request_id, user["id"]),
        )
        create_notification(
            delivery_req["vendor_id"], "delivery", "Delivery in transit",
            f"{delivery_req['service_name']} is on the way to the buyer now.",
            url_for("features"),
        )
        if wants_json:
            return jsonify({
                "ok": True,
                "request_id": request_id,
                "status": "In Transit",
                "stage": "in_transit",
                "success_message": "On the way. The vendor knows you are moving.",
                "delivered": False,
            })
        return redirect(safe_internal_referrer("delivery_dashboard"))
    transitions = {
        "Requested": {"Accepted", "Declined"},
        "Accepted": {"Picked Up", "Declined"},
        "Picked Up": {"Delivered"},
        "Delivered": set(),
        "Declined": set(),
    }
    if requested_status not in transitions.get(delivery_req["status"], set()):
        if wants_json:
            return jsonify({"ok": False, "error": "That status change is not allowed."}), 409
        return redirect(safe_internal_referrer("delivery_dashboard"))
    query_db(
        "UPDATE delivery_requests SET status = ?, updated_at = ? WHERE id = ? AND service_id = (SELECT id FROM delivery_services WHERE user_id = ?) AND status = ?",
        (requested_status, now, request_id, user["id"], delivery_req["status"])
    )
    # 💰 Auto-capture the fee when the vendor already settled it through the
    # BizHub wallet; otherwise the driver adds it from the earnings strip.
    if requested_status == "Delivered":
        service_row = get_delivery_service(user["id"])
        fee = delivery_req.get("fee_amount")
        if service_row and fee not in (None, "") and float(fee or 0) > 0:
            paid_via_wallet = False
            if delivery_req.get("order_id"):
                linked_order = query_db(
                    "SELECT payment_status FROM orders WHERE id = ?", (delivery_req["order_id"],), one=True,
                )
                paid_via_wallet = bool(linked_order and (linked_order.get("payment_status") or "") == "Paid")
            delivery_record_earning(
                service_row["id"], request_id, fee,
                source="wallet" if paid_via_wallet else "manual",
                note="Auto-captured on delivery",
            )

    status_messages = {
        "Accepted": f"{delivery_req['service_name']} accepted your delivery request.",
        "Picked Up": f"{delivery_req['service_name']} has picked up your order.",
        "Delivered": f"{delivery_req['service_name']} marked your order as delivered. Go to features then logistics to rate the service.",
        "Declined": f"{delivery_req['service_name']} declined your delivery request.",
    }
    msg = status_messages.get(requested_status)
    if msg:
        create_notification(delivery_req["vendor_id"], "delivery", f"Delivery {requested_status}", msg, url_for("features"))
        # Buyers get the same delivery stage as a phone push + in-app alert.
        buyer_order = None
        if delivery_req.get("order_id"):
            buyer_order = query_db("SELECT * FROM orders WHERE id = ?", (delivery_req["order_id"],), one=True)
        if not buyer_order:
            buyer_order = query_db(
                "SELECT o.* FROM orders o JOIN order_items oi ON oi.order_id = o.id "
                "WHERE oi.seller = (SELECT username FROM users WHERE id = ?) "
                "ORDER BY o.id DESC LIMIT 1",
                (delivery_req["vendor_id"],), one=True,
            )
        if buyer_order:
            notify_buyer_order_stage(
                buyer_order, requested_status,
                detail=f"{delivery_req['service_name']} · {msg}",
            )
    success_message = {
        "Accepted": "Request accepted. The vendor has been notified.",
        "Picked Up": "Marked as picked up. The vendor has been notified.",
        "Delivered": "Trip fulfilled — 100%. Well done, tell vendor to rate your service.",
        "Declined": "Request declined. The vendor has been notified.",
    }.get(requested_status, "Request updated.")
    if wants_json:
        stage = {
            "Accepted": "assigned",
            "Picked Up": "picked_up",
            "Delivered": "delivered",
            "Declined": "closed",
        }.get(requested_status, "assigned")
        return jsonify({
            "ok": True,
            "request_id": request_id,
            "status": requested_status,
            "stage": stage,
            "success_message": success_message,
            "delivered": requested_status == "Delivered",
        })
    return redirect(safe_internal_referrer("delivery_dashboard"))


@app.route("/delivery/requests/<int:request_id>/rate", methods=["POST"])
def rate_delivery(request_id):
    """🏆 BIZHUB QUARTERLY DRIVER LEADERBOARD ENGINE (0 404 ERRORS)"""
    if session.get("role") not in ["Vendor", "Fast Food"]:
        return redirect(url_for("login"))
    vendor = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return redirect(url_for("features"))
        
    delivery_req = query_db("SELECT dr.*, ds.service_name, ds.user_id AS service_user_id FROM delivery_requests dr JOIN delivery_services ds ON ds.id = dr.service_id WHERE dr.id = ?", (request_id,), one=True)
    if not delivery_req:
        return redirect(url_for("features"))
        
    try: rating = int(request.form.get("rating", 5))
    except ValueError: rating = 5
    comment = request.form.get("comment", "").strip()
    
    query_db("INSERT INTO delivery_ratings (vendor_id, service_id, request_id, rating, comment, created_at) VALUES (?, ?, ?, ?, ?, ?)", (vendor["id"], delivery_req["service_id"], request_id, rating, comment, datetime.now(timezone.utc).isoformat()))

    # A delivery service earns loyalty points for the ratings vendors leave it.
    try:
        import loyalty_engine
        _service = query_db(
            "SELECT user_id FROM delivery_services WHERE id = ?",
            (delivery_req["service_id"],), one=True,
        )
        if _service:
            loyalty_engine.record_rating_points(
                _service["user_id"], "delivery_rating", request_id, rating
            )
    except Exception:
        logger.warning("Delivery rating points failed", exc_info=True)
    
    # 🗓️ QUARTERLY AUTOMATED INSIGHTS GENERATION SYSTEM FOR COURIERS
    current_month = datetime.now(timezone.utc).month
    if current_month in [3, 6, 9, 12] and rating == 5: # Fired during quarter-ending milestone months
        top_fleet = query_db("""
            SELECT ds.user_id, ds.service_name, AVG(dr.rating) as score, COUNT(dr.id) as total_ratings FROM delivery_services ds 
            JOIN delivery_ratings dr ON ds.id = dr.service_id GROUP BY ds.id ORDER BY score DESC, total_ratings DESC LIMIT 20
            """) or []
        if any(f["user_id"] == delivery_req["service_user_id"] for f in top_fleet):
            award_title = "🏆 Elite Fleet Award: Quarterly Top 20 Driver Leaderboard Updated!"
            award_msg = f"🎉 Let's congratulate '{delivery_req['service_name']}' for achieving Top 20 status in our Quarterly Performance Audit Review! Keep trading with high-density couriers."
            for u in query_db("SELECT id FROM users WHERE role IN ('Vendor', 'Fast Food', 'Delivery Service')"):
                query_db("INSERT INTO notifications (recipient_id, notification_type, title, message, link, created_at) VALUES (?, 'announcement', ?, ?, ?, ?)""", (u["id"], award_title, award_msg, url_for("delivery_services"), datetime.now(timezone.utc).isoformat()))
                
    return redirect(url_for("features", rating_logged="1"))


@app.route("/delivery/register", methods=["GET", "POST"])
def delivery_register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        service_name = request.form.get("service_name", "").strip()
        operating_location = request.form.get("operating_location", "").strip()
        phone_number = normalize_whatsapp_number(request.form.get("phone_number"))
        service_area = request.form.get("service_area", "").strip()
        # Fallback if either location or service area was provided
        if not operating_location and service_area:
            operating_location = service_area
        elif not service_area and operating_location:
            service_area = operating_location
        delivery_type = request.form.get("delivery_type", "Motorcycle")
        confirm_password = request.form.get("confirm_password", "")
        logo_upload = request.files.get("logo")
        required_fields = {
            "delivery service name": service_name,
            "username": username,
            "email": email,
            "password": password,
            "phone number": phone_number,
            "operating location": operating_location,
            "service area": service_area,
        }
        missing_fields = [label for label, value in required_fields.items() if not value]
        if missing_fields:
            return render_template("delivery_register.html", error="Complete these required fields: " + ", ".join(missing_fields) + ".", delivery_types=DELIVERY_TYPES)
        if "@" not in email or "." not in email.rsplit("@", 1)[-1]:
            return render_template("delivery_register.html", error="Enter a valid email address.", delivery_types=DELIVERY_TYPES)
        if len(password) < 6:
            return render_template("delivery_register.html", error="Password must be at least 6 characters.", delivery_types=DELIVERY_TYPES)
        if password != confirm_password:
            return render_template("delivery_register.html", error="Password and confirmation do not match.", delivery_types=DELIVERY_TYPES)
        if delivery_type not in DELIVERY_TYPES:
            delivery_type = "Other"
        logo = save_company_logo(logo_upload) if logo_upload and logo_upload.filename else None
        try:
            trial_started_at = datetime.now(timezone.utc)
            trial_expires_at = trial_started_at + timedelta(days=60)
            user_id = query_db("INSERT INTO users (username, email, password_hash, role, seller_type, company_name, whatsapp_number, plan, trial_started_at, subscription_expires_at, registered_at) VALUES (?, ?, ?, 'Delivery Service', 'Delivery Service', ?, ?, 'super', ?, ?, ?)", (username, email, generate_password_hash(password), service_name, phone_number, trial_started_at.isoformat(), trial_expires_at.isoformat(), trial_started_at.isoformat()))
            user = query_db("SELECT id FROM users WHERE username = ?", (username,), one=True)
            if not user:
                raise sqlite3.IntegrityError
            query_db("INSERT INTO delivery_services (user_id, service_name, logo_file, operating_location, phone_number, service_area, delivery_type, availability, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'Available', ?, ?)", (user["id"], service_name, logo, operating_location, phone_number, service_area, delivery_type, datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError:
            return render_template("delivery_register.html", error="That username is already in use.", delivery_types=DELIVERY_TYPES)
        session.clear()
        session.update(username=username, email=email, role="Delivery Service", seller_type="Delivery Service", company_name=service_name, whatsapp_number=phone_number, theme="day")
        session["welcome_message"] = True
        return redirect(url_for("delivery_dashboard"))
    return render_template("delivery_register.html", delivery_types=DELIVERY_TYPES)


@app.route("/delivery")
def delivery_dashboard():
    """Renders the Uber-style driver partner terminal with strict session verification tags."""
    # 👑 HARD BOUNDARY GUARD: Kicks invalid or expired sessions straight out to prevent 500 crashes
    if "username" not in session or session.get("role") != "Delivery Service":
        return redirect(url_for("delivery_register"))
        
    welcome_message = bool(session.pop("welcome_message", False))
    sync_delivery_availability()
    
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("delivery_register"))
        
    service = get_delivery_service(user["id"])
    
    # Extract live incoming shipment dispatch tickets safely - includes vendor WhatsApp for direct chat
    requests_rows = []
    if service:
        requests_rows = query_db("""
            SELECT dr.*, u.username AS vendor_username, u.company_name AS vendor_company_name, u.whatsapp_number AS vendor_whatsapp, u.business_location AS vendor_location
            FROM delivery_requests dr 
            JOIN users u ON u.id = dr.vendor_id 
            WHERE dr.service_id = ? 
            ORDER BY CASE WHEN dr.status IN ('Requested', 'Accepted', 'Picked Up') THEN 0 ELSE 1 END, dr.id DESC 
            LIMIT 50
        """, (service["id"],)) or []
        # Normalize whatsapp numbers for wa.me links
        for r in requests_rows:
            try:
                if r.get('vendor_whatsapp'):
                    r['vendor_whatsapp'] = normalize_whatsapp_number(r['vendor_whatsapp'])
            except:
                pass
    requests_rows = [dict(r) for r in requests_rows]
    urgency_labels = {"urgent": "Urgent (right now)", "hour": "In an hour time", "later": "Later in the day"}
    for r in requests_rows:
        try:
            r["created_label"] = datetime.fromisoformat(r.get("created_at")).strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError):
            r["created_label"] = r.get("created_at") or ""
        label = urgency_labels.get((r.get("urgency") or "urgent").lower(), "Urgent (right now)")
        if r.get("scheduled_for"):
            label += f" · {r['scheduled_for']}"
        r["urgency_label"] = label
    notifications = query_db(
        "SELECT * FROM notifications WHERE recipient_id = ? ORDER BY id DESC LIMIT 20",
        (user["id"],),
    ) or []
    notifications = [dict(notification) for notification in notifications]
    for notification in notifications:
        created_at = notification.get("created_at")
        try:
            created_dt = datetime.fromisoformat(
                str(created_at).replace("Z", "+00:00")
            )
            if created_dt.tzinfo:
                created_dt = created_dt.astimezone(timezone.utc)
            notification["created_label"] = created_dt.strftime("%d %b %Y, %I:%M %p")
        except (TypeError, ValueError):
            notification["created_label"] = (
                str(created_at or "").replace("T", " ")[:16]
            )
    # 🛰️ Live dispatch board: four columns, next stop hero, 7-day earnings strip.
    board = delivery_board_snapshot(service)
    verification_request = query_db(
        "SELECT * FROM verification_requests WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (user["id"],), one=True,
    )
    return render_template(
        "delivery_dashboard.html",
        user=user,
        service=service,
        requests=requests_rows,
        notifications=notifications,
        delivery_types=DELIVERY_TYPES,
        welcome_message=welcome_message,
        board=board,
        board_columns=board["columns"],
        next_stop=board["next_stop"],
        earnings=board["earnings"],
        today_stats=board["stats"],
        verification_request=verification_request,
        verification_sent=request.args.get("verification_sent") == "1",
        earnings_saved=request.args.get("earnings_saved") == "1",
    )


@app.route("/delivery/requests/<int:request_id>/details", methods=["POST"])
def update_delivery_request_details(request_id):
    """Save the buyer drop-off details the vendor shares over WhatsApp."""
    if session.get("role") != "Delivery Service":
        return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
    user = query_db("SELECT id FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    if not user:
        return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
    service = get_delivery_service(user["id"])
    delivery_req = query_db(
        "SELECT * FROM delivery_requests WHERE id = ? AND service_id = ?",
        (request_id, service["id"] if service else -1), one=True,
    )
    if not delivery_req:
        return jsonify({"ok": False, "error": "Request not found."}), 404
    buyer_name = (request.form.get("buyer_name") or "").strip()[:120]
    buyer_phone = (request.form.get("buyer_phone") or "").strip()[:40]
    dropoff_address = (request.form.get("dropoff_address") or "").strip()[:300]
    zone = (request.form.get("zone") or "").strip()[:80]
    if not zone and dropoff_address:
        zone = dropoff_address.split(",")[0].strip()[:80]
    fee_raw = (request.form.get("fee_amount") or "").strip()
    fee_amount = None
    if fee_raw:
        try:
            fee_amount = round(max(0.0, float(fee_raw)), 2)
        except ValueError:
            return jsonify({"ok": False, "error": "Enter the fee as a number, e.g. 25."}), 400
    # Proof of delivery: a compressed photo and/or a drawn signature, both
    # stored as data URLs so no extra storage bucket is required.
    proof_photo = (request.form.get("proof_photo") or "").strip()
    signature_data = (request.form.get("signature_data") or "").strip()
    if proof_photo and not proof_photo.startswith("data:image/"):
        return jsonify({"ok": False, "error": "The proof photo could not be read. Try another image."}), 400
    if signature_data and not signature_data.startswith("data:image/"):
        return jsonify({"ok": False, "error": "The signature could not be read. Clear and sign again."}), 400
    if len(proof_photo) > 900000:
        return jsonify({"ok": False, "error": "That photo is too large. Try a smaller one."}), 400
    if len(signature_data) > 300000:
        return jsonify({"ok": False, "error": "That signature is too large. Clear and sign again."}), 400
    query_db(
        "UPDATE delivery_requests SET buyer_name = ?, buyer_phone = ?, dropoff_address = ?, zone = ?, "
        "fee_amount = COALESCE(?, fee_amount), "
        "proof_photo = COALESCE(NULLIF(?, ''), proof_photo), "
        "signature_data = COALESCE(NULLIF(?, ''), signature_data), updated_at = ? WHERE id = ?",
        (buyer_name or None, buyer_phone or None, dropoff_address or None, zone or None, fee_amount,
         proof_photo, signature_data, datetime.now(timezone.utc).isoformat(), request_id),
    )
    return jsonify({
        "ok": True,
        "request_id": request_id,
        "buyer_name": buyer_name,
        "buyer_phone": buyer_phone,
        "dropoff_address": dropoff_address,
        "zone": zone,
        "maps_url": delivery_maps_url(dropoff_address, delivery_req.get("message") or ""),
        "fee_amount": fee_amount,
        "has_proof": bool(proof_photo),
        "has_signature": bool(signature_data),
    })


@app.route("/delivery/earnings", methods=["POST"])
def add_delivery_earning():
    """Manual fee entry for a completed run (or a day total)."""
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
        or request.is_json
    )
    if session.get("role") != "Delivery Service":
        if wants_json:
            return jsonify({"ok": False, "error": "Sign in as a delivery service."}), 401
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    service = get_delivery_service(user["id"]) if user else None
    if not service:
        if wants_json:
            return jsonify({"ok": False, "error": "Delivery service profile not found."}), 404
        return redirect(url_for("delivery_dashboard"))
    try:
        amount = round(float(request.form.get("amount") or 0), 2)
    except ValueError:
        amount = 0.0
    if amount <= 0:
        if wants_json:
            return jsonify({"ok": False, "error": "Enter a fee above zero."}), 400
        return redirect(url_for("delivery_dashboard"))
    request_id = request.form.get("request_id", type=int)
    if request_id:
        owned = query_db(
            "SELECT id FROM delivery_requests WHERE id = ? AND service_id = ?",
            (request_id, service["id"]), one=True,
        )
        if not owned:
            if wants_json:
                return jsonify({"ok": False, "error": "Request not found."}), 404
            return redirect(url_for("delivery_dashboard"))
    note = (request.form.get("note") or "").strip()[:160] or None
    earned_on = (request.form.get("earned_on") or "").strip()[:10] or delivery_today_key()
    delivery_record_earning(service["id"], request_id, amount, source="manual", note=note, earned_on=earned_on)
    if request_id:
        query_db("UPDATE delivery_requests SET fee_amount = ? WHERE id = ?", (amount, request_id))
    if wants_json:
        strip = delivery_earnings_strip(service["id"])
        return jsonify({"ok": True, "amount": amount, "earnings": {"days": strip, "totals": delivery_earnings_totals(strip)}})
    return redirect(url_for("delivery_dashboard", earnings_saved="1"))


@app.route("/delivery/manage-accounts")
def delivery_manage_accounts():
    if "username" not in session or session.get("role") != "Delivery Service":
        return redirect(url_for("login"))
    sync_delivery_availability()
    user = query_db("SELECT * FROM users WHERE username = ? AND role = 'Delivery Service'", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    service = get_delivery_service(user["id"])
    subscription = subscription_status(user)
    receipts = query_db("SELECT * FROM subscription_receipts WHERE user_id = ? ORDER BY id DESC", (user["id"],)) or []
    payment_number = normalize_whatsapp_number(os.environ.get("BIZ_HUB_PAYMENT_WHATSAPP", "233558272972"))
    company_name = (user["company_name"] or (service["service_name"] if service else user["username"]) or user["username"]).strip()
    upgrade_message = f"Hello Biz Hub, {user['username']} from {company_name} wants to upgrade to premium. Send account details."
    whatsapp_upgrade_url = f"https://wa.me/{payment_number}?text={quote(upgrade_message)}"
    return render_template(
        "delivery_subscription.html",
        user=user,
        service=service,
        subscription=subscription,
        receipts=receipts,
        payment_number=payment_number,
        upgrade_message=upgrade_message,
        whatsapp_upgrade_url=whatsapp_upgrade_url,
        requested=request.args.get("requested") == "1",
    )


@app.route("/delivery/availability", methods=["POST"])
def delivery_availability():
    if session.get("role") != "Delivery Service":
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    service = get_delivery_service(user["id"])
    if not service:
        return redirect(url_for("delivery_dashboard"))
    availability = request.form.get("availability", "Unavailable")
    if availability not in ("Available", "Unavailable"):
        availability = "Unavailable"
    if availability == "Available" and delivery_request_limit_reached(user):
        sync_delivery_availability()
        return redirect(url_for("delivery_dashboard", error="monthly_request_limit"))
    now_iso = datetime.now(timezone.utc).isoformat()
    # A manual choice becomes the preferred state used after a quota reset.
    query_db(
        "UPDATE delivery_services SET availability=?, availability_before_limit=?, "
        "limit_offline_month='', updated_at=? WHERE user_id=?",
        (availability, availability, now_iso, user["id"]),
    )
    return redirect(url_for("delivery_dashboard"))


@app.route("/delivery/services")
def delivery_services():
    if not delivery_access_allowed():
        return redirect(url_for("delivery_subscription", feature="delivery"))
    sync_delivery_availability()
    user = query_db("SELECT * FROM users WHERE username = ?", (session.get("username"),), one=True) if session.get("username") else None
    location = request.args.get("location", "").strip()
    company = request.args.get("company", "").strip()
    search_pattern = f"%{company}%"
    location_pattern = f"%{location}%"
    rows = query_db("SELECT ds.*, u.id AS user_id, u.username FROM delivery_services ds JOIN users u ON u.id = ds.user_id WHERE (? = '' OR ds.operating_location LIKE ? OR ds.service_area LIKE ?) AND (? = '' OR ds.service_name LIKE ? OR u.username LIKE ?) ORDER BY CASE WHEN ds.availability = 'Available' THEN 0 ELSE 1 END, ds.operating_location, ds.service_name", (location, location_pattern, location_pattern, company, search_pattern, search_pattern)) or []
    # Attach average rating and count to each service
    rating_rows = query_db("""SELECT service_id, ROUND(AVG(rating), 1) AS avg_rating, COUNT(*) AS rating_count FROM delivery_ratings GROUP BY service_id""") or []
    ratings_map = {r["service_id"]: r for r in rating_rows}
    services = []
    for row in rows:
        r = dict(row)
        stats = ratings_map.get(r["id"], {})
        r["avg_rating"] = stats.get("avg_rating")
        r["rating_count"] = stats.get("rating_count", 0)
        services.append(r)
    return render_template("delivery_service.html", services=services, location=location, company=company, user=user, csrf_token=get_csrf_token())


@app.route("/delivery/contact/<int:service_id>", methods=["POST"])
def contact_delivery(service_id):
    if not delivery_access_allowed():
        return redirect(url_for("delivery_subscription", feature="delivery"))
    sync_delivery_availability()
    service = query_db(
        "SELECT ds.*, u.id AS user_id, u.account_status FROM delivery_services ds "
        "JOIN users u ON u.id = ds.user_id WHERE ds.id = ? AND ds.availability = 'Available' "
        "AND COALESCE(u.account_status, 'Active') NOT IN ('Suspended', 'Terminated')",
        (service_id,), one=True,
    )
    if not service:
        return redirect(url_for("delivery_services"))
    delivery_user = query_db("SELECT * FROM users WHERE id = ?", (service["user_id"],), one=True)
    if not delivery_user or delivery_request_limit_reached(delivery_user):
        sync_delivery_availability()
        return redirect(url_for("delivery_services", error="This delivery service has reached its monthly request limit."))
    vendor = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not vendor:
        return redirect(url_for("login"))
    now_iso = datetime.now(timezone.utc).isoformat()
    request_message = request.form.get("message", "").strip()[:500]
    if not request_message:
        request_message = f"Delivery request from @{session['username']}."
    query_db(
        """INSERT INTO delivery_requests
        (vendor_id, service_id, order_id, message, status, created_at, updated_at)
        VALUES (?,?,NULL,?,'Requested',?,?)""",
        (vendor["id"], service_id, request_message, now_iso, now_iso),
    )
    create_notification(service["user_id"], "delivery", f"Delivery request from @{session['username']}", f"A BizHub vendor is contacting {service['service_name']} for delivery service.", url_for("delivery_dashboard"))
    # The final permitted request may proceed to WhatsApp; the service is then
    # offline and no further contact action will be available this month.
    sync_delivery_availability()
    return redirect("https://wa.me/" + normalize_whatsapp_number(service["phone_number"]) + "?text=" + quote(f"Hello {service['service_name']}, I found your delivery service on BizHub. I would like to arrange delivery."))


@app.route("/delivery/subscription")
def delivery_subscription():
    """Renders driver premium controls and generates bulletproof whatsapp upgrade hyperlinks."""
    if "username" not in session or session.get("role") != "Delivery Service":
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
        
    # 👑 HARD-BOUND DATA ACQUISITION: Fetches driver service attributes to populate link text tags
    service = get_delivery_service(user["id"])
    receipts = query_db("SELECT * FROM subscription_receipts WHERE user_id = ? ORDER BY id DESC", (user["id"],)) or []
    payment_number = normalize_whatsapp_number(os.environ.get("BIZ_HUB_PAYMENT_WHATSAPP", "233558272972"))
    
    # Generate clean text layers on the server side to protect link delimiters
    company_profile_label = (service["service_name"] if service and service.get("service_name") else (user.get("company_name") or user["username"])).strip()
    raw_message = f"Hello BIZ HUB, {user['username']} of {company_profile_label} wants to upgrade to premium. Send account details!"
        
        # 🚀 BULLETPROOF PROTOCOL CONNECTOR FIXED: Restores slashes and query base question marks cleanly
    whatsapp_upgrade_url = f"https://wa.me/{payment_number}?text={quote(raw_message)}"
    user_subscription = subscription_status(user)
    from subscriptions import wallet_balance_for
    subscription_wallet_balance = wallet_balance_for(user)
    return render_template(
        "delivery_subscription.html", user=user, service=service,
        subscription=user_subscription, receipts=receipts,
        subscription_wallet_balance=subscription_wallet_balance,
        payment_number=payment_number, whatsapp_upgrade_url=whatsapp_upgrade_url,
        delivery_request_usage=delivery_request_usage(user),
        requested=request.args.get("requested") == "1",
        billing_subscription=query_db("SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type='delivery' ORDER BY id DESC LIMIT 1", (user["id"],), one=True),
    )


@app.route("/bizrides/map/search", methods=["POST"])
def bizrides_map_search():
    """SAFE: Log map search area - helps analytics which towns riders search"""
    try:
        data = request.get_json() or {}
        area = (data.get("area") or request.form.get("area") or "").strip()
        if area:
            logger.info(f"Map search: {area} by {session.get('username','guest')}")
        return {"status": "ok", "area": area, "message": f"Map will take you to {area}"}
    except Exception as e:
        logger.error(f"Map search error: {e}")
        return {"status": "error", "message": str(e)}, 400


@app.route("/bizrides")
def bizrides_home():
    # Allow riders, customers and guests to view rider page, but hide vendor/driver dashboards
    user = None
    driver = None
    active_sub = None
    my_rides = []
    if "username" in session:
        user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
        if user:
            driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
            if driver:
                active_sub = query_db("SELECT * FROM bizride_subscriptions WHERE driver_id=? AND status='Active' AND expires_at > ? ORDER BY id DESC LIMIT 1", (driver["id"], datetime.now(timezone.utc).isoformat()), one=True)
            my_rides = query_db("SELECT * FROM bizrides WHERE rider_id=? ORDER BY id DESC LIMIT 20", (user["id"],))
    else:
        # Guest user - no vendor/driver access
        user = {"username": "Guest", "role": "Guest", "id": 0}
    return render_template("bizrides.html", user=user, driver=driver, active_sub=active_sub, my_rides=my_rides)


@app.route("/bizrides/driver/dashboard")
def bizrides_driver_dashboard():
    if "username" not in session: return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True) if user else None
    active_sub = None
    my_driver_rides = []
    available_rides = []
    if driver:
        active_sub = query_db("SELECT * FROM bizride_subscriptions WHERE driver_id=? AND status='Active' AND expires_at > ? ORDER BY id DESC LIMIT 1", (driver["id"], datetime.now(timezone.utc).isoformat()), one=True)
        my_driver_rides = query_db("SELECT b.*, u.username as rider_name FROM bizrides b JOIN users u ON b.rider_id=u.id WHERE b.driver_id=? ORDER BY b.id DESC LIMIT 20", (driver["id"],))
        available_rides = query_db("SELECT b.*, u.username as rider_name FROM bizrides b JOIN users u ON b.rider_id=u.id WHERE b.status='Requested' AND (b.region=? OR b.region='Whole Ghana' OR b.region IS NULL OR ?='Whole Ghana') ORDER BY b.id DESC LIMIT 20", (driver["region"], driver["region"]))
    return render_template("bizride_driver_dashboard.html", user=user, driver=driver, active_sub=active_sub, my_driver_rides=my_driver_rides, available_rides=available_rides)


@app.route("/bizrides/request", methods=["POST"])
def bizrides_request():
    # === GUEST ACCESS: Allow guests without registration to request ride ===
    # After service, prompt to register as customer to rate driver
    is_guest = "username" not in session
    if is_guest:
        user = None
        rider_id = 0  # Guest rider
        guest_phone = request.form.get("guest_phone","").strip()
        if not guest_phone:
            return redirect(url_for("bizrides_home", error="Guest ride needs phone number so driver can call you. Enter phone e.g. 024..."))
    else:
        user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
        if not user:
            # Treat as guest if user not found
            is_guest = True
            rider_id = 0
            guest_phone = request.form.get("guest_phone","").strip() or request.form.get("phone","").strip()
        else:
            rider_id = user["id"]
            guest_phone = user.get("whatsapp_number") or user.get("phone") or request.form.get("guest_phone","").strip()
    
    try:
        pickup_address = request.form.get("pickup_address","").strip() or "Current Location"
        dropoff_address = request.form.get("dropoff_address","").strip()
        if not dropoff_address:
            return redirect(url_for("bizrides_home", error="Please enter dropoff address or click map for dropoff"))
        
        region = request.form.get("region","Eastern").strip() or "Eastern"
        
        # Auto-detect priority towns from address for fare
        combined_addr = (pickup_address + " " + dropoff_address).lower()
        if "oda" in combined_addr:
            if "asamankese" in combined_addr:
                region = "Akim Oda"
            elif "akroso" in combined_addr or "achiase" in combined_addr:
                region = "Akim Oda"
            elif "nkwanta" in combined_addr:
                region = "Oda Nkwanta"
            elif "swedru" in combined_addr:
                region = "Akim Oda"
        if "koforidua" in combined_addr or "okorase" in combined_addr or "oyoko" in combined_addr:
            region = "Koforidua"
        if "asamankese" in combined_addr:
            region = region or "Asamankese"
        if "suhum" in combined_addr:
            region = region or "Suhum"
        if "nsawam" in combined_addr:
            region = region or "Nsawam"
        if "nkawkaw" in combined_addr:
            region = region or "Nkawkaw"
        if "akwatia" in combined_addr:
            region = region or "Akwatia"
        
        try:
            pickup_lat = float(request.form.get("pickup_lat",0) or 0)
            pickup_lng = float(request.form.get("pickup_lng",0) or 0)
            drop_lat = float(request.form.get("drop_lat",0) or 0)
            drop_lng = float(request.form.get("drop_lng",0) or 0)
        except Exception as e:
            logger.error(f"Invalid coordinates: {e}")
            return redirect(url_for("bizrides_home", error="Invalid coordinates. Click Use My Location or click map."))
        
        if pickup_lat == 0 or pickup_lng == 0 or drop_lat == 0 or drop_lng == 0:
            return redirect(url_for("bizrides_home", error="Pickup/dropoff location missing. Allow location and click map."))
        
        vehicle_type = request.form.get("vehicle_type","Taxi")
        payment_method = request.form.get("payment_method","Cash")
        
        try:
            distance_km = haversine_km(pickup_lat, pickup_lng, drop_lat, drop_lng)
        except Exception as e:
            logger.error(f"Haversine error: {e}")
            distance_km = 3.0
        
        try:
            price, matched_area = calculate_ghana_fare(region, vehicle_type, distance_km, pickup_address=pickup_address, dropoff_address=dropoff_address)
        except Exception as e:
            logger.error(f"Fare calc error: {e} - using default")
            price = 15.0
            matched_area = region
        
        now = datetime.now(timezone.utc).isoformat()
        
        # Guest phone stored in pickup_address or extra column if exists
        if is_guest:
            pickup_address_with_phone = f"{pickup_address} [Guest Phone: {guest_phone}]"
        else:
            pickup_address_with_phone = pickup_address
        
        try:
            query_db("INSERT INTO bizrides (rider_id, pickup_address, dropoff_address, pickup_lat, pickup_lng, drop_lat, drop_lng, distance_km, price, vehicle_type, payment_method, region, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rider_id, pickup_address_with_phone, dropoff_address, pickup_lat, pickup_lng, drop_lat, drop_lng, round(distance_km,2), price, vehicle_type, payment_method, matched_area, 'Requested', now, now))
        except sqlite3.OperationalError as e:
            if "region" in str(e).lower():
                logger.warning(f"Region column missing, inserting without region: {e}")
                query_db("INSERT INTO bizrides (rider_id, pickup_address, dropoff_address, pickup_lat, pickup_lng, drop_lat, drop_lng, distance_km, price, vehicle_type, payment_method, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rider_id, pickup_address_with_phone, dropoff_address, pickup_lat, pickup_lng, drop_lat, drop_lng, round(distance_km,2), price, vehicle_type, payment_method, 'Requested', now, now))
            else:
                raise
        
        if is_guest:
            return redirect(url_for("bizrides_home", requested="1", fare=str(price), area=matched_area, guest="1", guest_phone=guest_phone, driver_call=f"Driver will call {guest_phone}"))
        else:
            return redirect(url_for("bizrides_home", requested="1", fare=str(price), area=matched_area))
    
    except Exception as e:
        logger.error(f"bizrides_request 500 error: {e}", exc_info=True)
        return redirect(url_for("bizrides_home", error=f"Request failed: {str(e)[:100]}. Try again."))


@app.route("/bizrides/guest-complete/<int:ride_id>")
def bizrides_guest_complete(ride_id):
    # After guest ride completed, prompt to register as customer to rate driver
    ride = query_db("SELECT * FROM bizrides WHERE id=?", (ride_id,), one=True)
    if not ride:
        return redirect(url_for("bizrides_home"))
    driver = query_db("SELECT * FROM bizride_drivers WHERE id=?", (ride["driver_id"],), one=True) if ride.get("driver_id") else None
    driver_name = driver["full_name"] if driver and driver.get("full_name") else driver["username"] if driver else "Driver"
    return redirect(url_for("bizrides_home", completed="1", driver=driver_name, ride_id=str(ride_id), guest="1"))


@app.route("/bizrides/driver/register", methods=["POST"])
def bizride_driver_register():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    existing = query_db("SELECT id FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    if existing:
        return redirect(url_for("bizrides_home"))
    vehicle_type = request.form.get("vehicle_type","Moto")
    plate = request.form.get("plate_number","").strip().upper()
    if not plate or len(plate) < 3:
        return redirect(url_for("bizrides_home", error="Enter valid plate number"))
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    query_db("INSERT INTO bizride_drivers (user_id, vehicle_type, plate_number, status, created_at, last_seen) VALUES (?,?,?,?,?,?)",
             (user["id"], vehicle_type, plate, 'Offline', now_iso, now_iso))
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    if driver:
        # 2 MONTHS FREE TRIAL
        expires = now + timedelta(days=BIZRIDE_FREE_TRIAL_DAYS)
        query_db("INSERT INTO bizride_subscriptions (driver_id, plate_number, plan_type, amount, starts_at, expires_at, status, momo_reference, sender_phone, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (driver["id"], plate, vehicle_type, 0, now_iso, expires.isoformat(), 'Active', 'FREE-TRIAL-60DAYS', user.get("whatsapp_number") or "", now_iso))
    return redirect(url_for("bizrides_home", registered="1"))


@app.route("/bizrides/driver/toggle", methods=["POST"])
def bizride_driver_toggle():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    if not driver:
        return redirect(url_for("bizrides_home"))
    if not is_bizride_subscription_active(driver["id"]):
        return redirect(url_for("bizrides_home", error="Subscription expired. Renew at /bizrides/subscription"))
    new_status = 'Offline' if driver["status"] == 'Online' else 'Online'
    query_db("UPDATE bizride_drivers SET status=?, last_seen=? WHERE id=?",
             (new_status, datetime.now(timezone.utc).isoformat(), driver["id"]))
    return redirect(url_for("bizrides_home"))


@app.route("/bizrides/driver/location", methods=["POST"])
def bizride_driver_location():
    if "username" not in session:
        return {"ok": False}, 401
    data = request.get_json()
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    query_db("UPDATE bizride_drivers SET current_lat=?, current_lng=?, last_seen=? WHERE user_id=?",
             (data.get('lat'), data.get('lng'), datetime.now(timezone.utc).isoformat(), user["id"]))
    return {"ok": True}


@app.route("/bizrides/<int:ride_id>/accept", methods=["POST"])
def bizride_accept(ride_id):
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    ride = query_db("SELECT * FROM bizrides WHERE id=?", (ride_id,), one=True)
    if not driver or not ride or ride["status"] != 'Requested':
        return redirect(url_for("bizrides_home", error="Ride not available"))
    if not is_bizride_subscription_active(driver["id"]):
        return redirect(url_for("bizrides_home", error="Subscription expired. Please renew at /bizrides/subscription"))
    query_db("UPDATE bizrides SET driver_id=?, status='Accepted', updated_at=? WHERE id=?",
             (driver["id"], datetime.now(timezone.utc).isoformat(), ride_id))
    query_db("UPDATE bizride_drivers SET status='OnTrip' WHERE id=?", (driver["id"],))
    create_notification(ride["rider_id"], "order", "Driver accepted! 🛺", f"Driver {user['username']} Plate {driver['plate_number']} is coming.", url_for("bizrides_home"))
    return redirect(url_for("bizrides_home", accepted="1"))


@app.route("/bizrides/<int:ride_id>/status", methods=["POST"])
def bizride_update_status(ride_id):
    if "username" not in session:
        return redirect(url_for("login"))
    new_status = request.form.get("status")
    ride = query_db("SELECT * FROM bizrides WHERE id=?", (ride_id,), one=True)
    if not ride or new_status not in ['Arriving','Started','Completed','Cancelled']:
        return redirect(url_for("bizrides_home"))
    query_db("UPDATE bizrides SET status=?, updated_at=? WHERE id=?", (new_status, datetime.now(timezone.utc).isoformat(), ride_id))
    if new_status == 'Completed':
        query_db("UPDATE bizride_drivers SET status='Online', total_trips = total_trips + 1 WHERE id=?", (ride["driver_id"],))
    if new_status == 'Cancelled':
        query_db("UPDATE bizride_drivers SET status='Online' WHERE id=?", (ride["driver_id"],))
    return redirect(url_for("bizrides_home"))


@app.route("/bizrides/subscription")
def bizride_subscription_page():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    if not driver:
        return redirect(url_for("bizrides_home"))
    sub = query_db("SELECT * FROM bizride_subscriptions WHERE driver_id=? AND status='Active' AND expires_at > ? ORDER BY id DESC LIMIT 1", (driver["id"], datetime.now(timezone.utc).isoformat()), one=True)
    pending_sub = query_db("SELECT * FROM bizride_subscriptions WHERE driver_id=? AND status='Pending' ORDER BY id DESC LIMIT 1", (driver["id"],), one=True)
    return render_template("bizride_subscription.html", user=user, driver=driver, subscription=sub, pending_sub=pending_sub, plans=BIZRIDE_SUBSCRIPTION_PLANS)


@app.route("/bizrides/subscription/pay", methods=["POST"])
def bizride_subscription_pay():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True)
    if not driver:
        return redirect(url_for("bizrides_home"))
    plate_number = request.form.get("plate_number","").strip().upper()
    momo_ref = request.form.get("momo_reference","").strip()
    amount_sent = request.form.get("amount_sent","0").strip()
    sender_phone = request.form.get("sender_phone","").strip()
    if plate_number != (driver["plate_number"] or "").upper():
        return redirect(url_for("bizride_subscription_page", error="Plate number does not match your registered plate"))
    if not momo_ref or len(momo_ref) < 5:
        return redirect(url_for("bizride_subscription_page", error="Invalid Transaction ID"))
    now = datetime.now(timezone.utc)
    query_db("INSERT INTO bizride_subscriptions (driver_id, plate_number, plan_type, amount, starts_at, expires_at, status, momo_reference, sender_phone, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
             (driver["id"], plate_number, driver["vehicle_type"], amount_sent, now.isoformat(), (now + timedelta(days=30)).isoformat(), 'Pending', momo_ref, sender_phone, now.isoformat()))
    return redirect(url_for("bizride_subscription_page", submitted="1"))


@app.route("/bizrides/driver/dashboard/hive")
def bizride_driver_dashboard_hive():
    # Driver dashboard with Hive integration
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username=?", (session["username"],), one=True)
    driver = query_db("SELECT * FROM bizride_drivers WHERE user_id=?", (user["id"],), one=True) if user else None
    active_sub = None
    my_driver_rides = []
    available_rides = []
    if driver:
        active_sub = query_db("SELECT * FROM bizride_subscriptions WHERE driver_id=? AND status='Active' AND expires_at > ? ORDER BY id DESC LIMIT 1", (driver["id"], datetime.now(timezone.utc).isoformat()), one=True)
        my_driver_rides = query_db("SELECT b.*, u.username as rider_name FROM bizrides b JOIN users u ON b.rider_id=u.id WHERE b.driver_id=? ORDER BY b.id DESC LIMIT 20", (driver["id"],))
        available_rides = query_db("SELECT b.*, u.username as rider_name FROM bizrides b JOIN users u ON b.rider_id=u.id WHERE b.status='Requested' AND (b.region=? OR b.region='Whole Ghana' OR b.region IS NULL OR ?='Whole Ghana') ORDER BY b.id DESC LIMIT 20", (driver["region"], driver["region"]))
    # Check Hive subscription for driver
    hive_sub = query_db("SELECT * FROM tozots_hive_subscriptions WHERE subscriber_id=? AND subscriber_type='driver' AND status='Active' ORDER BY id DESC LIMIT 1", (user["id"],)) if user else None
    return render_template("driver_subscription_hive.html", user=user, driver=driver, active_sub=active_sub, my_driver_rides=my_driver_rides, available_rides=available_rides, hive_sub=hive_sub)