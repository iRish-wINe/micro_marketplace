"""Payment providers.

Only Paystack is implemented. The engine talks to this interface, so adding
another provider later means adding a class here — no engine changes.

Capability notes (important, and surfaced to the UI):

* **Collections** — Paystack can charge a card, a bank account and a mobile
  money wallet. ``initialize`` returns a hosted checkout URL; the customer is
  prompted by Paystack itself, so the app never has to redirect them to the
  Paystack dashboard first.
* **Payouts** — Paystack pays out through *Transfers*, which need a transfer
  recipient. Mobile money recipients are supported on Ghanaian accounts; bank
  recipients need the bank code from ``/bank``. Both are implemented below.
* **Direct charge** (``/charge``) — a MoMo prompt pushed straight to the
  customer's phone without a checkout page. It needs a Paystack business that
  has direct charge enabled; when it is not enabled Paystack answers with a
  clear message and the caller falls back to the hosted checkout.
"""
import re

import requests

from paystack_config import active_paystack_secret_key

PAYSTACK_BASE = "https://api.paystack.co"

# Deliberately permissive: one @, a dot in the domain, no spaces. Paystack
# rejects anything stricter than this anyway, and over-validating real
# addresses is what produced the "invalid email address passed" dead end.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

MOMO_NETWORKS = {
    "mtn": "MTN",
    "vod": "Vodafone",
    "vodafone": "Vodafone",
    "atl": "AirtelTigo",
    "airteltigo": "AirtelTigo",
    "tigo": "AirtelTigo",
}


def normalize_email(value):
    """Return a usable email or an empty string.

    A missing or malformed address is the single most common reason a top-up
    dies with "invalid email address passed", so every caller funnels through
    here and gets a fallback instead of a hard failure.
    """
    email = str(value or "").strip()
    if not email:
        return ""
    # Paystack accepts plus-addressing and sub-domains; only reject the shapes
    # that genuinely cannot be delivered.
    if not _EMAIL_RE.match(email):
        return ""
    return email.lower()


def fallback_email(username="", user_id=None):
    """A deliverable-looking address for accounts that never set one.

    Paystack only uses the address for the receipt, so a deterministic
    platform address is better than blocking the payment.
    """
    handle = re.sub(r"[^a-z0-9._-]+", "", str(username or "").strip().lower())
    if not handle:
        handle = "user%s" % (user_id if user_id is not None else "guest")
    return "%s@wallet.bizhub.market" % handle


def resolve_email(*candidates, username="", user_id=None):
    """First valid address from the candidates, else the platform fallback."""
    for candidate in candidates:
        email = normalize_email(candidate)
        if email:
            return email
    return fallback_email(username, user_id)


def normalize_network(value):
    key = str(value or "").strip().lower()
    return MOMO_NETWORKS.get(key, str(value or "").strip())


def normalize_phone(value):
    """Ghanaian MSISDN in the 233XXXXXXXXX shape Paystack expects."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("233") and len(digits) == 12:
        return digits
    if digits.startswith("0") and len(digits) == 10:
        return "233" + digits[1:]
    if len(digits) == 9:
        return "233" + digits
    return digits


class PaystackProvider:
    name = "paystack"

    # What this provider can actually do. The wallet UI reads these so it never
    # offers a channel the backend cannot settle.
    supports_card_charge = True
    supports_bank_charge = True
    supports_momo_charge = True
    supports_momo_payout = True
    supports_bank_payout = True
    supports_direct_charge = True

    def __init__(self, secret_key=None):
        self.secret_key = (secret_key or active_paystack_secret_key()).strip()

    @property
    def enabled(self):
        return bool(self.secret_key)

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json",
        }

    def _request(self, method, path, **kwargs):
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured. Check PAYSTACK_MODE and its matching secret key."}
        try:
            response = requests.request(
                method, f"{PAYSTACK_BASE}{path}", headers=self._headers(), timeout=25, **kwargs
            )
            data = response.json()
        except Exception as exc:
            return {"ok": False, "error": f"Could not reach Paystack: {exc}"}
        if data.get("status"):
            return {"ok": True, "data": data.get("data") or {}}
        return {"ok": False, "error": data.get("message") or "Paystack rejected the request."}

    # ------------------------------------------------------------------
    # Collections
    # ------------------------------------------------------------------
    def initialize(self, payload, callback_url=None):
        """Create a hosted checkout. Paystack prompts the customer itself."""
        metadata = dict(payload.get("metadata") or {})
        email = resolve_email(
            metadata.get("email"),
            payload.get("email"),
            username=metadata.get("username") or payload.get("username") or "",
            user_id=payload.get("user_id"),
        )
        metadata["email"] = email

        amount = int(payload.get("amount_minor") or 0)
        if amount <= 0:
            return {"ok": False, "error": "Enter an amount greater than zero."}

        body = {
            "email": email,
            "amount": amount,
            "currency": payload.get("currency") or "GHS",
            "reference": payload.get("reference"),
            "metadata": metadata,
        }
        channels_by_method = {
            "card": ["card"],
            "bank": ["bank", "bank_transfer"],
            "momo": ["mobile_money"],
            "mobile_money": ["mobile_money"],
        }
        method = str(metadata.get("method") or "").strip().lower()
        if method in channels_by_method:
            body["channels"] = channels_by_method[method]
        if callback_url:
            body["callback_url"] = callback_url

        result = self._request("POST", "/transaction/initialize", json=body)
        if not result["ok"]:
            return result
        data = result["data"]
        if not data.get("authorization_url"):
            return {"ok": False, "error": "Paystack did not return a checkout link. Please try again."}
        return {
            "ok": True,
            "authorization_url": data["authorization_url"],
            "access_code": data.get("access_code"),
            "provider_reference": data.get("reference") or payload.get("reference"),
            "email": email,
        }

    def charge_momo(self, payload):
        """Push a MoMo approval prompt straight to the customer's phone.

        Returns ``{"ok": True, "status": "send_otp"|"pending"|"success"}``.
        When the business has not enabled direct charge, ``ok`` is False and
        the caller should fall back to ``initialize``.
        """
        metadata = dict(payload.get("metadata") or {})
        email = resolve_email(
            metadata.get("email"),
            payload.get("email"),
            username=metadata.get("username") or "",
            user_id=payload.get("user_id"),
        )
        phone = normalize_phone(payload.get("phone") or metadata.get("phone"))
        network = normalize_network(payload.get("network") or metadata.get("network"))
        if not phone:
            return {"ok": False, "error": "Enter the mobile money number to charge."}
        body = {
            "email": email,
            "amount": int(payload.get("amount_minor") or 0),
            "currency": payload.get("currency") or "GHS",
            "reference": payload.get("reference"),
            "mobile_money": {"phone": phone, "provider": network},
            "metadata": metadata,
        }
        result = self._request("POST", "/charge", json=body)
        if not result["ok"]:
            return result
        data = result["data"]
        return {
            "ok": True,
            "status": data.get("status") or "pending",
            "display_text": data.get("display_text") or "Approve the prompt on your phone.",
            "reference": data.get("reference") or payload.get("reference"),
        }

    def verify(self, reference):
        if not self.enabled:
            return False, {"message": "Paystack is not configured."}
        result = self._request("GET", f"/transaction/verify/{reference}")
        if not result["ok"]:
            return False, {"message": result.get("error") or "Payment not confirmed."}
        payload = result["data"]
        if payload.get("status") == "success":
            return True, {
                "amount": payload.get("amount"),
                "currency": payload.get("currency"),
                "reference": payload.get("reference"),
                "gateway_response": payload.get("gateway_response"),
                "channel": payload.get("channel"),
                "paid_at": payload.get("paid_at"),
                "fees": payload.get("fees"),
                "customer": payload.get("customer") or {},
                "authorization": payload.get("authorization") or {},
            }
        return False, {
            "message": payload.get("gateway_response")
            or payload.get("status")
            or "Payment not confirmed."
        }

    def refund(self, reference, amount_minor=None):
        body = {"transaction": reference}
        if amount_minor:
            body["amount"] = int(amount_minor)
        result = self._request("POST", "/refund", json=body)
        return result

    # ------------------------------------------------------------------
    # Payouts
    # ------------------------------------------------------------------
    def list_banks(self, currency="GHS"):
        result = self._request("GET", f"/bank?currency={currency}")
        if not result["ok"]:
            return result
        return {"ok": True, "banks": result["data"] or []}

    def create_transfer_recipient(self, name, destination, network=None, bank_code=None, currency="GHS"):
        """Register a payout destination and return its recipient code.

        Mobile money uses ``type=mobile_money`` with the MSISDN; a bank account
        uses ``type=ghipss`` with the bank code and the account number.
        """
        if bank_code:
            body = {
                "type": "ghipss",
                "name": name,
                "account_number": re.sub(r"\s+", "", str(destination or "")),
                "bank_code": str(bank_code),
                "currency": currency,
            }
        else:
            phone = normalize_phone(destination)
            if not phone:
                return {"ok": False, "error": "Enter the mobile money number to pay out to."}
            body = {
                "type": "mobile_money",
                "name": name,
                "account_number": phone,
                "bank_code": normalize_network(network) or "MTN",
                "currency": currency,
            }
        result = self._request("POST", "/transferrecipient", json=body)
        if not result["ok"]:
            return result
        return {
            "ok": True,
            "recipient_code": result["data"].get("recipient_code"),
            "details": result["data"].get("details") or {},
        }

    def initiate_transfer(self, amount_minor, recipient_code, reason="", reference=None):
        body = {
            "source": "balance",
            "amount": int(amount_minor),
            "recipient": recipient_code,
            "reason": reason or "BizHub payout",
            "currency": "GHS",
        }
        if reference:
            body["reference"] = reference
        result = self._request("POST", "/transfer", json=body)
        if not result["ok"]:
            return result
        data = result["data"]
        return {
            "ok": True,
            "status": data.get("status") or "pending",
            "transfer_code": data.get("transfer_code"),
            "reference": data.get("reference") or reference,
        }

    def verify_transfer(self, reference):
        result = self._request("GET", f"/transfer/verify/{reference}")
        if not result["ok"]:
            return result
        data = result["data"]
        return {"ok": True, "status": data.get("status"), "data": data}
