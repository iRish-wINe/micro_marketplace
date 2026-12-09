"""Payment providers and the engine factory.

``init_payments(db=..., app=...)`` builds the PaymentEngine, the Ledger, and
the provider registry. The selected Paystack secret is controlled by
PAYSTACK_MODE; a manual provider keeps local development working without keys.
"""

import os

import requests

from engine import PaymentEngine, PaymentError
from ledger import Ledger
from paystack_config import active_paystack_secret_key


def to_minor(amount):
    """Convert a major-unit amount (GH₵) to minor units (pesewas)."""
    return int(round(float(amount or 0) * 100))


def to_major(amount_minor):
    """Convert minor units (pesewas) to a major-unit float (GH₵)."""
    return round(int(amount_minor or 0) / 100.0, 2)


class PaystackProvider:
    name = "paystack"

    def __init__(self, secret_key=None, base_url="https://api.paystack.co"):
        self.secret_key = secret_key or active_paystack_secret_key()
        self.base_url = base_url.rstrip("/")
        self.enabled = bool(self.secret_key)

    def _headers(self):
        return {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json",
        }

    def initialize(self, intent, callback_url=None):
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured"}
        metadata = intent.get("metadata") or {}
        payload = {
            "email": metadata.get("email") or "customer@bizhub.local",
            "amount": int(intent.get("amount_minor") or 0),
            "currency": intent.get("currency") or "GHS",
            "reference": intent.get("reference"),
            "callback_url": callback_url or "",
            "metadata": metadata,
        }
        try:
            response = requests.post(
                f"{self.base_url}/transaction/initialize",
                json=payload,
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not data.get("status"):
            return {"ok": False, "error": data.get("message") or "Paystack initialization failed"}
        result = data.get("data") or {}
        return {
            "ok": True,
            "provider_reference": result.get("reference") or intent.get("reference"),
            "authorization_url": result.get("authorization_url"),
            "access_code": result.get("access_code"),
        }

    def verify(self, reference):
        if not self.enabled:
            return False, {"message": "Paystack is not configured"}
        try:
            response = requests.get(
                f"{self.base_url}/transaction/verify/{reference}",
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return False, {"message": str(exc)}
        if not data.get("status"):
            return False, {"message": data.get("message") or "Paystack verification failed"}
        result = data.get("data") or {}
        if result.get("status") != "success":
            return False, {"message": f"Paystack status: {result.get('status')}"}
        return True, {
            "amount": int(result.get("amount") or 0),
            "currency": result.get("currency"),
            "reference": result.get("reference"),
            "raw": result,
        }

    NETWORK_CODES = {
        "mtn": "MTN",
        "telecel": "VOD",
        "vodafone": "VOD",
        "airteltigo": "ATL",
        "airtel": "ATL",
        "tigo": "ATL",
    }

    def transfer(self, amount_minor, destination, network="", reason="BizHub withdrawal",
                 name="BizHub user", reference=None):
        """Send money to a Ghana mobile-money wallet through Paystack Transfers."""
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured"}
        bank_code = self.NETWORK_CODES.get((network or "").strip().lower())
        if not bank_code:
            return {"ok": False, "error": f"Unsupported mobile money network: {network or 'unknown'}"}
        if not destination:
            return {"ok": False, "error": "A mobile money number is required"}
        try:
            recipient_response = requests.post(
                f"{self.base_url}/transferrecipient",
                json={
                    "type": "mobile_money",
                    "name": name,
                    "account_number": destination,
                    "bank_code": bank_code,
                    "currency": "GHS",
                },
                headers=self._headers(),
                timeout=20,
            )
            recipient_data = recipient_response.json()
            if not recipient_data.get("status"):
                return {
                    "ok": False,
                    "error": recipient_data.get("message") or "Could not create transfer recipient",
                }
            recipient_code = (recipient_data.get("data") or {}).get("recipient_code")
            payload = {
                "source": "balance",
                "amount": int(amount_minor),
                "recipient": recipient_code,
                "reason": reason,
                "currency": "GHS",
            }
            if reference:
                payload["reference"] = reference
            transfer_response = requests.post(
                f"{self.base_url}/transfer",
                json=payload,
                headers=self._headers(),
                timeout=20,
            )
            transfer_data = transfer_response.json()
            if not transfer_data.get("status"):
                return {
                    "ok": False,
                    "error": transfer_data.get("message") or "Transfer failed",
                }
            result = transfer_data.get("data") or {}
            return {
                "ok": True,
                "transfer_code": result.get("transfer_code"),
                "status": result.get("status"),
                "recipient_code": recipient_code,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def refund(self, reference, amount_minor=None):
        if not self.enabled:
            return {"ok": False, "error": "Paystack is not configured"}
        payload = {"transaction": reference}
        if amount_minor:
            payload["amount"] = int(amount_minor)
        try:
            response = requests.post(
                f"{self.base_url}/refund",
                json=payload,
                headers=self._headers(),
                timeout=20,
            )
            data = response.json()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not data.get("status"):
            return {"ok": False, "error": data.get("message") or "Paystack refund failed"}
        return {"ok": True, "data": data.get("data") or {}}


class ManualProvider:
    """Local-development provider that confirms every payment."""

    name = "manual"
    enabled = True

    def initialize(self, intent, callback_url=None):
        return {"ok": True, "provider_reference": intent.get("reference")}

    def verify(self, reference):
        return True, {"amount": None, "currency": None, "reference": reference}

    def refund(self, reference, amount_minor=None):
        return {"ok": True}


def init_payments(db, app=None):
    """Build the payment engine with the ledger and provider registry."""
    ledger = Ledger(db)
    providers = {"paystack": PaystackProvider()}
    if not providers["paystack"].enabled:
        providers["manual"] = ManualProvider()
    dialect = "postgres" if os.environ.get("DATABASE_URL") else "sqlite"
    return PaymentEngine(db=db, ledger=ledger, providers=providers, dialect=dialect)
