"""Payment providers.

Only Paystack is implemented. The engine talks to this interface, so adding
another provider later means adding a class here — no engine changes.
"""
import os

import requests

PAYSTACK_BASE = "https://api.paystack.co"


class PaystackProvider:
    name = "paystack"

    def __init__(self, secret_key=None):
        self.secret_key = (secret_key or os.environ.get("PAYSTACK_SECRET_KEY") or "").strip()

    @property
    def enabled(self):
        return bool(self.secret_key)

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json",
        }

    def initialize(self, payload, callback_url=None):
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured. Set PAYSTACK_SECRET_KEY."}

        metadata = payload.get("metadata") or {}
        email = metadata.get("email") or payload.get("email") or ""
        if not email:
            return {"ok": False, "error": "A customer email is required before Paystack can charge."}

        body = {
            "email": email,
            "amount": int(payload.get("amount_minor") or 0),
            "currency": payload.get("currency") or "GHS",
            "reference": payload.get("reference"),
            "metadata": metadata,
        }
        if callback_url:
            body["callback_url"] = callback_url

        try:
            response = requests.post(
                f"{PAYSTACK_BASE}/transaction/initialize",
                json=body,
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return {"ok": False, "error": f"Could not reach Paystack: {exc}"}

        payload_data = data.get("data") or {}
        if data.get("status") and payload_data.get("authorization_url"):
            return {
                "ok": True,
                "authorization_url": payload_data["authorization_url"],
                "provider_reference": payload_data.get("reference") or payload.get("reference"),
                "access_code": payload_data.get("access_code"),
            }
        return {"ok": False, "error": data.get("message") or "Paystack initialization failed."}

    def verify(self, reference):
        if not self.enabled:
            return False, {"message": "Paystack is not configured."}

        try:
            response = requests.get(
                f"{PAYSTACK_BASE}/transaction/verify/{reference}",
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return False, {"message": f"Could not reach Paystack: {exc}"}

        payload = data.get("data") or {}
        if data.get("status") and payload.get("status") == "success":
            return True, {
                "amount": payload.get("amount"),
                "currency": payload.get("currency"),
                "reference": payload.get("reference"),
                "gateway_response": payload.get("gateway_response"),
            }
        return False, {
            "message": payload.get("gateway_response")
            or payload.get("status")
            or data.get("message")
            or "Payment not confirmed."
        }

    def refund(self, reference, amount_minor=None):
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured."}

        body = {"transaction": reference}
        if amount_minor:
            body["amount"] = int(amount_minor)

        try:
            response = requests.post(
                f"{PAYSTACK_BASE}/refund",
                json=body,
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return {"ok": False, "error": f"Could not reach Paystack: {exc}"}

        if data.get("status"):
            return {"ok": True, "data": data.get("data")}
        return {"ok": False, "error": data.get("message") or "Refund failed."}
