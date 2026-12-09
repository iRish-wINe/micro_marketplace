"""BizHub Market - notifications, live streaming and YouTube routes.

Handlers register on the shared `app` object from core, so endpoint
names are identical to the original single-file app.py.
"""
from core import *  # noqa: F401,F403
from core import (  # noqa: F401
    _bizhub_vapid_material,
    _complete_live_gift_payment,
    _current_vendor_for_ai,
    _encrypt_youtube_token,
    _live_payout_status_from_paystack,
    _live_session_duration,
    _live_vendor_available_pesewas,
    _notification_scope,
    _notification_unread_count,
    _paystack_api,
    _paystack_verify_transaction,
    _render_notification_centre,
    _subscribe_youtube_pubsub,
    _sync_youtube_live_session,
    _unsubscribe_youtube_pubsub,
    _update_live_payout_from_paystack,
    _wants_json,
    _youtube_api_get,
    _youtube_connection,
    _youtube_live_status,
    _youtube_redirect_uri,
)


@app.route("/youtube/connect")
def youtube_connect():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("login"))
    if not YOUTUBE_CLIENT_ID or not YOUTUBE_CLIENT_SECRET:
        return redirect(url_for("live_studio", youtube_error="YouTube streaming is not configured yet."))
    state = secrets.token_urlsafe(24)
    session["youtube_oauth_state"] = state
    params = {
        "client_id": YOUTUBE_CLIENT_ID,
        "redirect_uri": _youtube_redirect_uri(),
        "response_type": "code",
        "scope": YOUTUBE_OAUTH_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "include_granted_scopes": "true",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))


@app.route("/youtube/oauth/callback")
def youtube_oauth_callback():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("login"))
    if request.args.get("error"):
        return redirect(url_for("live_studio", youtube_error="YouTube connection was cancelled."))
    state = request.args.get("state", "")
    expected = session.pop("youtube_oauth_state", "")
    if not expected or not hmac.compare_digest(state, expected):
        return redirect(url_for("live_studio", youtube_error="The YouTube connection request expired. Please try again."))
    code = request.args.get("code", "")
    if not code:
        return redirect(url_for("live_studio", youtube_error="YouTube did not return an authorization code."))
    token_response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": YOUTUBE_CLIENT_ID,
            "client_secret": YOUTUBE_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": _youtube_redirect_uri(),
        },
        timeout=15,
    )
    if token_response.status_code != 200:
        logger.warning("YouTube OAuth token exchange failed: %s %s", token_response.status_code, token_response.text[:300])
        return redirect(url_for("live_studio", youtube_error="YouTube could not complete the connection. Please try again."))
    tokens = token_response.json()
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    if not access_token:
        return redirect(url_for("live_studio", youtube_error="YouTube did not return an access token."))
    channel_data, channel_error = _youtube_api_get("channels", access_token, {"part": "snippet", "mine": "true"})
    if channel_error or not (channel_data.get("items") or []):
        return redirect(url_for("live_studio", youtube_error="No YouTube channel was found for this account."))
    channel = channel_data["items"][0]
    channel_id = channel.get("id")
    channel_title = ((channel.get("snippet") or {}).get("title") or "YouTube channel")
    expires_in = int(tokens.get("expires_in") or 3600)
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        """INSERT INTO youtube_connections (vendor_id, channel_id, channel_title, access_token, refresh_token, token_expires_at, scope, connected_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(vendor_id) DO UPDATE SET channel_id=excluded.channel_id, channel_title=excluded.channel_title,
        access_token=excluded.access_token, refresh_token=COALESCE(excluded.refresh_token, youtube_connections.refresh_token),
        token_expires_at=excluded.token_expires_at, scope=excluded.scope, updated_at=excluded.updated_at""",
        (vendor["id"], channel_id, channel_title, _encrypt_youtube_token(access_token),
         _encrypt_youtube_token(refresh_token) if refresh_token else None, expires_at,
         tokens.get("scope", YOUTUBE_OAUTH_SCOPE), now, now),
    )
    query_db("DELETE FROM youtube_live_cache WHERE vendor_id=?", (vendor["id"],))
    _subscribe_youtube_pubsub(channel_id)
    return redirect(url_for("live_studio", youtube_connected="1"))


@app.route("/youtube/disconnect", methods=["POST"])
def youtube_disconnect():
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("login"))
    connection = _youtube_connection(vendor["id"])
    if connection:
        _unsubscribe_youtube_pubsub(connection["channel_id"])
    query_db("DELETE FROM youtube_connections WHERE vendor_id=?", (vendor["id"],))
    query_db("DELETE FROM youtube_live_cache WHERE vendor_id=?", (vendor["id"],))
    return redirect(url_for("live_studio", youtube_disconnected="1"))


@app.route("/youtube/pubsub", methods=["GET", "POST"])
def youtube_pubsub():
    if request.method == "GET":
        mode = request.args.get("hub.mode", "")
        challenge = request.args.get("hub.challenge", "")
        verify_token = request.args.get("hub.verify_token", "")
        if not YOUTUBE_PUBSUB_SECRET or not hmac.compare_digest(verify_token, YOUTUBE_PUBSUB_SECRET):
            return "Forbidden", 403
        if mode in {"subscribe", "unsubscribe"}:
            return challenge, 200
        return "OK", 200
    body = request.get_data(as_text=True)
    channel_match = re.search(r"<yt:channelId>([^<]+)</yt:channelId>", body)
    if channel_match:
        connection = query_db(
            "SELECT vendor_id FROM youtube_connections WHERE channel_id=?",
            (channel_match.group(1),), one=True,
        )
        if connection:
            query_db("DELETE FROM youtube_live_cache WHERE vendor_id=?", (connection["vendor_id"],))
            try:
                _youtube_live_status(connection["vendor_id"], force=True)
                _sync_youtube_live_session(connection["vendor_id"])
            except Exception:
                logger.exception("Could not refresh YouTube live status from PubSubHubbub")
    return "OK", 200


@app.route("/live")
@app.route("/live/studio")
def live_studio():
    admin_text_sparks_only = is_admin()
    vendor = _current_vendor_for_ai()
    if not vendor and not admin_text_sparks_only:
        return redirect(url_for("login"))
    if admin_text_sparks_only:
        vendor = query_db("SELECT * FROM users WHERE username=?", (session.get("username"),), one=True)
    if not vendor:
        return redirect(url_for("login"))
    if not admin_text_sparks_only and not subscription_status(vendor)["is_super"]:
        return redirect(url_for("subscription", error="Go Live and Sparks require an active Super subscription."))
    youtube_connection = None if admin_text_sparks_only else _youtube_connection(vendor["id"])
    youtube_status = _youtube_live_status(vendor["id"]) if youtube_connection else {"connected": False, "is_live": False}
    youtube_notice = ""
    if request.args.get("youtube_connected"):
        youtube_notice = "YouTube connected successfully."
    elif request.args.get("youtube_disconnected"):
        youtube_notice = "YouTube disconnected."
    elif request.args.get("youtube_error"):
        youtube_notice = request.args.get("youtube_error")
    return render_template(
        "live_room.html",
        studio=True,
        user=vendor,
        admin_text_sparks_only=admin_text_sparks_only,
        csrf_token=get_csrf_token(),
        agora_configured=bool(AGORA_APP_ID and AGORA_APP_CERTIFICATE),
        youtube_configured=bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET),
        youtube_connected=bool(youtube_connection),
        youtube_channel_title=(youtube_connection or {}).get("channel_title") or "",
        youtube_live=youtube_status,
        youtube_notice=youtube_notice,
    )


@app.route("/live/<int:live_id>")
def live_room(live_id):
    for ended in end_expired_live_sessions(query_db) or []:
        create_notification(
            ended["vendor_id"], "live", "Your live has ended",
            f"'{ended['title']}' reached the {int(_live_session_duration().total_seconds() // 60)}-minute limit and was closed automatically.",
            url_for("live_earnings"),
        )
    live = query_db(
        """SELECT ls.*, u.username, u.company_name, u.company_logo, u.role
        FROM live_sessions ls JOIN users u ON u.id=ls.vendor_id WHERE ls.id=?""",
        (live_id,), one=True,
    )
    if not live:
        return "Live session not found.", 404
    expires_at = parse_subscription_expiry(live.get("ends_at"))
    if live["status"] != "live" or not expires_at or expires_at <= datetime.now(timezone.utc):
        if live["status"] == "live":
            query_db("UPDATE live_sessions SET status='ended', ended_at=? WHERE id=? AND status='live'", (datetime.now(timezone.utc).isoformat(), live_id))
        # FIX (issue 4): a bare "This live session has ended." string looked like
        # a broken page. Explain what happened and offer the replay hub instead.
        return render_template_string("""<!DOCTYPE html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live has ended | BizHub Market</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:'Segoe UI',system-ui,sans-serif;background:#0a0718;color:#f4f2ff;padding:24px}
.card{max-width:420px;width:100%;text-align:center;padding:34px 24px;border-radius:26px;
background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.18)}
h1{margin:0 0 10px;font-size:22px}p{margin:0 0 20px;color:rgba(244,242,255,.65);font-size:14px;line-height:1.6}
a{display:inline-block;padding:11px 22px;border-radius:999px;text-decoration:none;
font-weight:700;font-size:14px;color:#0a0718;background:linear-gradient(120deg,#fff,#cfc6ff)}
</style></head><body><div class="card">
<div style="font-size:40px;margin-bottom:12px">&#128308;</div>
<h1>This live has ended</h1>
<p>The broadcast is over. If the host saved a replay it is available in Sparks for 48 hours.</p>
<a href="/sparks">Watch replays in Sparks</a>
</div></body></html>"""), 410
    viewer = query_db("SELECT id FROM users WHERE username=?", (session.get("username"),), one=True) if session.get("username") else None
    is_host = bool(viewer and viewer["id"] == live["vendor_id"]) or bool(
        session.get("username") and session.get("username") == live.get("username")
    )
    featured_items = query_db(
        "SELECT * FROM live_featured_items WHERE live_session_id=? ORDER BY id ASC",
        (live_id,),
    ) or []
    youtube_live = None
    if (live.get("stream_source") or "agora") == "youtube":
        youtube_live = _youtube_live_status(live["vendor_id"])
    return render_template(
        "live_room.html",
        studio=False,
        live=live,
        user=viewer,
        is_host=is_host,
        featured_items=featured_items,
        youtube_live=youtube_live,
        csrf_token=get_csrf_token(),
        agora_configured=bool(AGORA_APP_ID and AGORA_APP_CERTIFICATE),
    )


@app.route("/live/gifts/callback")
def live_gift_callback():
    reference = request.args.get("reference", "")
    gift = query_db("SELECT * FROM live_gifts WHERE reference=?", (reference,), one=True) if reference else None
    if not gift:
        return redirect(url_for("home", error="Live gift payment reference was not found."))
    verified, details = _paystack_verify_transaction(reference)
    if verified:
        completed, _ = _complete_live_gift_payment(reference, details)
        if completed:
            return redirect(url_for("live_room", live_id=gift["live_session_id"]) + "?gift=success")
    return redirect(url_for("live_room", live_id=gift["live_session_id"]) + "?gift=not-confirmed")


@app.route("/live/payout-account", methods=["POST"])
def live_payout_account_save():
    if not session.get("username"):
        return redirect(url_for("login"))
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("home", error="Only vendors can set a live earnings payout account."))
    if not PAYSTACK_SECRET:
        return redirect(url_for("live_earnings", error="Paystack is not configured yet."))
    recipient_type = str(request.form.get("recipient_type") or "").strip().lower()
    if recipient_type not in {"mobile_money", "ghipss"}:
        return redirect(url_for("live_earnings", error="Choose Mobile Money or bank transfer."))
    account_name = str(request.form.get("account_name") or "").strip()[:100]
    account_number = re.sub(r"\s+", "", str(request.form.get("account_number") or ""))[:40]
    bank_code = str(request.form.get("bank_code") or "").strip()[:30]
    bank_name = str(request.form.get("bank_name") or "").strip()[:100]
    if not account_name or not account_number or not bank_code:
        return redirect(url_for("live_earnings", error="Enter the registered account name, number and provider/bank."))
    if not re.fullmatch(r"[A-Za-z0-9+().-]{5,40}", account_number):
        return redirect(url_for("live_earnings", error="Check the account or Mobile Money number."))
    try:
        recipient = _paystack_api("POST", "/transferrecipient", {
            "type": recipient_type,
            "name": account_name,
            "account_number": account_number,
            "bank_code": bank_code,
            "currency": "GHS",
            "description": f"BizHub live earnings payout for @{vendor['username']}",
        })
        recipient_code = recipient.get("recipient_code")
        if not recipient_code or recipient.get("active") is False:
            raise RuntimeError("Paystack did not return an active payout recipient.")
        recipient_details = recipient.get("details") or {}
        account_name = str(recipient_details.get("account_name") or recipient.get("name") or account_name)[:100]
        bank_name = str(recipient_details.get("bank_name") or bank_name)[:100]
    except Exception as exc:
        logger.warning("Live payout recipient setup failed for vendor %s: %s", vendor["id"], exc)
        return redirect(url_for("live_earnings", error="Paystack could not verify this payout destination. Check the details and try again."))
    masked = ("•" * max(0, len(account_number)-4)) + account_number[-4:]
    now = datetime.now(timezone.utc).isoformat()
    query_db(
        """INSERT INTO live_payout_accounts(vendor_id,recipient_code,recipient_type,bank_code,bank_name,account_name,masked_account,updated_at)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(vendor_id) DO UPDATE SET recipient_code=excluded.recipient_code,
        recipient_type=excluded.recipient_type,bank_code=excluded.bank_code,bank_name=excluded.bank_name,
        account_name=excluded.account_name,masked_account=excluded.masked_account,updated_at=excluded.updated_at""",
        (vendor["id"], recipient_code, recipient_type, bank_code, bank_name, account_name, masked, now),
    )
    return redirect(url_for("live_earnings", success="Your Paystack payout destination has been saved."))


@app.route("/live/payout-request", methods=["POST"])
def live_payout_request():
    if not session.get("username"):
        return redirect(url_for("login"))
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("home"))
    if not PAYSTACK_SECRET:
        return redirect(url_for("live_earnings", error="Paystack payouts are not enabled."))
    account = query_db("SELECT * FROM live_payout_accounts WHERE vendor_id=?", (vendor["id"],), one=True)
    if not account:
        return redirect(url_for("live_earnings", error="Save and verify your payout destination first."))
    try:
        amount_ghs = round(float(request.form.get("amount") or 0), 2)
    except (TypeError, ValueError):
        amount_ghs = 0
    if not math.isfinite(amount_ghs):
        return redirect(url_for("live_earnings", error="Enter a valid payout amount."))
    amount_pesewas = int(round(amount_ghs * 100))
    if amount_pesewas < 1000 or amount_pesewas > 5_000_000:
        return redirect(url_for("live_earnings", error="Paystack Ghana payouts must be between GH₵10 and GH₵50,000 per transfer."))
    active_request = query_db(
        "SELECT id FROM live_gift_payouts WHERE vendor_id=? AND status IN ('initiating','needs_review','otp','pending','processing') LIMIT 1",
        (vendor["id"],), one=True,
    )
    if active_request:
        return redirect(url_for("live_earnings", error="You already have a payout being processed or reviewed. Wait for its status before requesting another."))
    available = _live_vendor_available_pesewas(vendor["id"])
    if amount_pesewas > available:
        return redirect(url_for("live_earnings", error=f"Insufficient available earnings. Current available balance: GH₵{max(0,available)/100:.2f}."))
    now = datetime.now(timezone.utc).isoformat()
    reference = f"bizhub-live-payout-{vendor['id']}-{secrets.token_hex(10)}"
    try:
        query_db(
            """INSERT INTO live_gift_payouts(reference,vendor_id,amount_pesewas,status,requested_at,updated_at)
            VALUES (?,?,?,'initiating',?,?)""", (reference, vendor["id"], amount_pesewas, now, now),
        )
    except Exception:
        active_request = query_db(
            "SELECT id FROM live_gift_payouts WHERE vendor_id=? AND status IN ('initiating','needs_review','otp','pending','processing') LIMIT 1",
            (vendor["id"],), one=True,
        )
        if active_request:
            return redirect(url_for("live_earnings", error="A payout request is already being processed. Please wait."))
        raise
    try:
        transfer = _paystack_api("POST", "/transfer", {
            "source": "balance", "amount": amount_pesewas, "recipient": account["recipient_code"],
            "reason": f"BizHub live gift earnings payout to @{vendor['username']}",
            "currency": "GHS", "reference": reference,
        })
        status = _live_payout_status_from_paystack(transfer)
        _update_live_payout_from_paystack(reference, transfer)
        message = {
            "success": "Paystack has marked your payout successful.",
            "otp": "Paystack requires the BizHub business transfer OTP. Your payout is reserved pending admin finalization.",
            "pending": "Your payout has been accepted by Paystack and is processing.",
        }.get(status, f"Paystack payout status: {status}.")
        if status in {"failed", "reversed"}:
            message = "Paystack did not complete the payout. The reserved amount has been released; contact support if you need help."
        return redirect(url_for("live_earnings", success=message))
    except Exception as exc:
        # A network timeout can occur after Paystack accepts the transfer. Keep the
        # amount reserved and require an admin reconciliation before retrying.
        logger.exception("Live gift payout initiation requires reconciliation: %s", reference)
        query_db("UPDATE live_gift_payouts SET status='needs_review',failure_reason=?,updated_at=? WHERE reference=?",
                 (str(exc)[:300], datetime.now(timezone.utc).isoformat(), reference))
        return redirect(url_for("live_earnings", error="Paystack's response could not be confirmed. Your amount is safely reserved while BizHub checks the transfer; do not submit it again."))


@app.route("/live/earnings")
def live_earnings():
    if not session.get("username"):
        return redirect(url_for("login"))
    vendor = _current_vendor_for_ai()
    if not vendor:
        return redirect(url_for("home"))
    rows = query_db(
        """SELECT live_session_id, COUNT(*) AS gifts, COALESCE(SUM(amount_pesewas),0) AS gross,
        COALESCE(SUM(processor_fee_pesewas),0) AS fees, COALESCE(SUM(bizhub_share_pesewas),0) AS platform,
        COALESCE(SUM(vendor_share_pesewas),0) AS host_net
        FROM live_gifts WHERE vendor_id=? AND status='completed' GROUP BY live_session_id ORDER BY MAX(paid_at) DESC""",
        (vendor["id"],),
    ) or []
    totals = {key: sum(int(row[key] or 0) for row in rows) for key in ("gifts", "gross", "fees", "platform", "host_net")}
    available_pesewas = _live_vendor_available_pesewas(vendor["id"])
    payout_account = query_db("SELECT recipient_type,bank_name,account_name,masked_account,updated_at FROM live_payout_accounts WHERE vendor_id=?", (vendor["id"],), one=True)
    payouts = query_db("SELECT reference,amount_pesewas,status,requested_at,updated_at,completed_at,failure_reason FROM live_gift_payouts WHERE vendor_id=? ORDER BY requested_at DESC LIMIT 30", (vendor["id"],)) or []
    payout_banks = []
    if PAYSTACK_SECRET:
        try:
            payout_banks = _paystack_api("GET", "/bank?currency=GHS") or []
        except Exception as exc:
            logger.info("Could not load Paystack Ghana payout providers: %s", exc)
    return render_template("live_earnings.html", vendor=vendor, rows=rows, totals=totals,
        available_pesewas=available_pesewas, payout_account=payout_account, payouts=payouts,
        payout_banks=payout_banks, csrf_token=get_csrf_token(), paystack_enabled=bool(PAYSTACK_SECRET))


@app.route("/notifications/<int:notification_id>/open", methods=["POST"])
def open_notification(notification_id):
    """Open the notification message inside Notifications and mark it read; never follow its stored link."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    notification = query_db("SELECT id FROM notifications WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]), one=True)
    if not notification:
        return redirect(url_for("notifications"))
    query_db("UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    return _render_notification_centre(user, opened_notification_id=notification_id)


@app.route("/notifications/<int:notification_id>")
def view_notification(notification_id):
    """Open one message in the centre. Keeps the page usable without JavaScript."""
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        return redirect(url_for("login"))
    notification = query_db("SELECT id FROM notifications WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]), one=True)
    if not notification:
        return redirect(url_for("notifications"))
    query_db("UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    return _render_notification_centre(user, opened_notification_id=notification_id)


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
def mark_notification_read(notification_id):
    if "username" not in session:
        return ({"ok": False, "error": "Authentication required"}, 401) if _wants_json() else redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    if _wants_json():
        return {"ok": True, "unread_count": _notification_unread_count(user) if user else 0}
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications/<int:notification_id>/unread", methods=["POST"])
def mark_notification_unread(notification_id):
    if "username" not in session:
        return ({"ok": False, "error": "Authentication required"}, 401) if _wants_json() else redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("UPDATE notifications SET is_read = 0 WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    if _wants_json():
        return {"ok": True, "unread_count": _notification_unread_count(user) if user else 0}
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications/<int:notification_id>/delete", methods=["POST"])
def delete_notification(notification_id):
    if "username" not in session:
        return ({"ok": False, "error": "Authentication required"}, 401) if _wants_json() else redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("DELETE FROM notifications WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    if _wants_json():
        return {"ok": True, "unread_count": _notification_unread_count(user) if user else 0}
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications/read-all", methods=["POST"])
def mark_all_notifications_read():
    if "username" not in session:
        return ({"ok": False, "error": "Authentication required"}, 401) if _wants_json() else redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        where, params = _notification_scope(user)
        query_db(f"UPDATE notifications SET is_read = 1 WHERE {where}", params)
    if _wants_json():
        return {"ok": True, "unread_count": _notification_unread_count(user) if user else 0}
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications/clear-read", methods=["POST"])
def clear_read_notifications():
    if "username" not in session:
        return ({"ok": False, "error": "Authentication required"}, 401) if _wants_json() else redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    removed = 0
    if user:
        where, params = _notification_scope(user)
        before = query_db(f"SELECT COUNT(*) AS total FROM notifications WHERE {where} AND is_read = 1", params, one=True) or {}
        query_db(f"DELETE FROM notifications WHERE {where} AND is_read = 1", params)
        removed = int(before.get("total") or 0)
    if _wants_json():
        return {"ok": True, "removed": removed, "unread_count": _notification_unread_count(user) if user else 0}
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications")
def notifications():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT * FROM users WHERE username = ?", (session["username"],), one=True)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    return _render_notification_centre(user)


@app.route("/push/subscribe", methods=["POST"])
def subscribe_push():
    if "username" not in session:
        return {"ok": False, "error": "Authentication required"}, 401
    subscription = request.get_json(silent=True)
    if not isinstance(subscription, dict) or not subscription.get("endpoint"):
        return {"ok": False, "error": "Invalid push subscription"}, 400
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("INSERT OR IGNORE INTO push_subscriptions (user_id, subscription_json, created_at) VALUES (?, ?, ?)", (user["id"], json.dumps(subscription, separators=(",", ":"), sort_keys=True), datetime.now(timezone.utc).isoformat()))
    return {"ok": True}


@app.route("/save-fcm-token", methods=["POST"])
def save_fcm_token():
    if "username" not in session:
        return "", 204
    data = request.get_json() or {}
    token = data.get("token")
    if token:
        try:
            db = get_db()
            # try create column if e no exist
            try:
                db.execute("ALTER TABLE users ADD COLUMN fcm_token TEXT")
            except:
                pass
            db.execute("UPDATE users SET fcm_token = ? WHERE username = ?", (token, session["username"]))
            db.commit()
        except Exception as e:
            print(e)
    return "", 204


@app.route("/push/vapid-public-key")
def vapid_public_key():
    if "username" not in session:
        return {"ok": False}, 401
    public_key, _ = _bizhub_vapid_material()
    if not public_key:
        return {"ok": False, "error": "Browser push support is unavailable on this server."}, 503
    return {"public_key": public_key}


@app.route("/push/firebase-token", methods=["POST"])
def save_firebase_token():
    if "username" not in session:
        return {"ok": False, "error": "Authentication required"}, 401
    payload = request.get_json(silent=True) or {}
    token = payload.get("token", "").strip()
    if not token or len(token) > 4096:
        return {"ok": False, "error": "Invalid Firebase token"}, 400
    query_db("UPDATE users SET firebase_token = ? WHERE username = ?", (token, session["username"]))
    return {"ok": True}


@app.route("/notifications/<int:notification_id>/read-customer", methods=["POST"])
def mark_customer_notification_read(notification_id):
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("UPDATE notifications SET is_read = 1 WHERE id = ? AND recipient_id = ?", (notification_id, user["id"]))
    return redirect(safe_internal_referrer("notifications"))


@app.route("/notifications/customer/read-all", methods=["POST"])
def mark_all_customer_notifications_read():
    if "username" not in session:
        return redirect(url_for("login"))
    user = query_db("SELECT id FROM users WHERE username = ?", (session["username"],), one=True)
    if user:
        query_db("UPDATE notifications SET is_read = 1 WHERE recipient_id = ?", (user["id"],))
    return redirect(safe_internal_referrer("notifications"))


# 👑 MASTER VIDEO CHUNK STREAMING SYSTEM: Fixes blank video screens on mobile browsers
@app.route("/stream-video/<filename>")
def stream_video(filename):
    safe_filename = secure_filename(filename)
    if not safe_filename or safe_filename != filename:
        return "Video not found", 404
    video_path = os.path.join(app.config["UPLOAD_FOLDER"], safe_filename)
    if not os.path.isfile(video_path):
        return "Video not found", 404
    file_size = os.path.getsize(video_path)
    byte_range = request.headers.get("Range", None)
    extension = os.path.splitext(filename)[1].lower()
    mime_type = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}.get(extension, "application/octet-stream")
    if not byte_range:
        # Standard full file stream request
        def full_stream():
            with open(video_path, "rb") as video_file:
                while chunk := video_file.read(40960):
                    yield chunk
        return app.response_class(full_stream(), mimetype=mime_type, headers={"Content-Length": str(file_size), "Accept-Ranges": "bytes"})
    # Parse requested HTTP range bytes (e.g. bytes=0-1024)
    parsed_range = re.search(r"bytes=(\d+)-(\d*)", byte_range)
    if not parsed_range:
        return "Invalid range", 416
    start_byte = int(parsed_range.group(1))
    if start_byte >= file_size:
        return "Range not satisfiable", 416
    end_byte = int(parsed_range.group(2)) if parsed_range.group(2) else file_size - 1
    end_byte = min(end_byte, file_size - 1)
    if end_byte < start_byte:
        return "Range not satisfiable", 416
    chunk_length = (end_byte - start_byte) + 1
    def partial_chunk_stream():
        with open(video_path, "rb") as video_file:
            video_file.seek(start_byte)
            bytes_sent = 0
            while bytes_sent < chunk_length:
                buffer_size = min(40960, chunk_length - bytes_sent)
                data = video_file.read(buffer_size)
                if not data:
                    break
                yield data
                bytes_sent += len(data)
    headers = {
        "Content-Range": f"bytes {start_byte}-{end_byte}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(chunk_length)
    }
    return app.response_class(partial_chunk_stream(), status=206, mimetype=mime_type, headers=headers)
