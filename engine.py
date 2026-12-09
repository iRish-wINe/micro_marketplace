"""Payment orchestration.

The engine is the only component that knows both the business categories and
the ledger. Modules above it (marketplace, subscriptions, rides, delivery)
call ``create_intent`` / ``initialize`` / ``capture`` and never touch a
provider directly.
"""
import json
import uuid

from ledger import CREDIT, DEBIT, LedgerError
from utils import utcnow

WALLET_FUNDING = "wallet_funding"
WALLET_TRANSFER = "wallet_transfer"
MARKETPLACE = "marketplace"
SUBSCRIPTION = "subscription"
PLATFORM_FEE = "platform_fee"
SERVICE = "service"

CATEGORIES = {
    WALLET_FUNDING,
    WALLET_TRANSFER,
    MARKETPLACE,
    SUBSCRIPTION,
    PLATFORM_FEE,
    SERVICE,
}

# Terminal states never transition again.
FINAL_STATES = {"captured", "settled", "failed", "refunded", "reversed"}

CLEARING = "1000"
WALLET_LIABILITY = "2000"
VENDOR_PAYABLE = "2010"
DISPATCHER_PAYABLE = "2020"
VENDOR_RECEIVABLE = "2110"
SUBSCRIPTION_REVENUE = "4000"
COMMISSION_REVENUE = "4010"
SERVICE_FEE_REVENUE = "4020"


class PaymentError(Exception):
    pass


class PaymentEngine:
    def __init__(self, db, ledger, providers, dialect="sqlite"):
        self.db = db
        self.ledger = ledger
        self.providers = providers or {}
        self.dialect = dialect

    # ------------------------------------------------------------------ intents

    def create_intent(self, user_id, category, amount_minor, currency="GHS",
                      purpose="", channel="", metadata=None, provider="paystack"):
        if category not in CATEGORIES:
            raise PaymentError(f"Unknown payment category {category!r}")
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Payment amount must be greater than zero")
        if provider not in self.providers:
            raise PaymentError(f"Unknown payment provider {provider!r}")

        reference = f"BH-{category[:3].upper()}-{uuid.uuid4().hex[:16].upper()}"
        now = utcnow()
        self.db(
            "INSERT INTO payment_intents "
            "(reference, provider, provider_reference, category, purpose, user_id, "
            " amount_minor, currency, status, channel, metadata_json, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                reference, provider, "", category, purpose or "", int(user_id or 0),
                amount_minor, currency, "created", channel or "",
                json.dumps(metadata or {}), now, now,
            ),
        )
        return self.get_intent(reference)

    def get_intent(self, reference):
        return self.db(
            "SELECT * FROM payment_intents WHERE reference = ?", (reference,), one=True
        )

    def intent_metadata(self, intent):
        raw = (intent or {}).get("metadata_json") or "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def _set_status(self, reference, status, failure_reason=None, provider_reference=None):
        now = utcnow()
        fields = ["status = ?", "updated_at = ?"]
        args = [status, now]
        if failure_reason is not None:
            fields.append("failure_reason = ?")
            args.append(failure_reason)
        if provider_reference is not None:
            fields.append("provider_reference = ?")
            args.append(provider_reference)
        if status == "captured":
            fields.append("captured_at = ?")
            args.append(now)
        if status == "settled":
            fields.append("settled_at = ?")
            args.append(now)
        args.append(reference)
        self.db(f"UPDATE payment_intents SET {', '.join(fields)} WHERE reference = ?", tuple(args))

    # ------------------------------------------------------------------ lifecycle

    def initialize(self, reference, callback_url=None):
        intent = self.get_intent(reference)
        if not intent:
            raise PaymentError(f"Unknown payment reference {reference!r}")
        if intent["status"] in FINAL_STATES:
            return {"ok": False, "error": f"Payment is already {intent['status']}."}

        provider = self.providers[intent["provider"]]
        payload = dict(intent)
        payload["metadata"] = self.intent_metadata(intent)
        result = provider.initialize(payload, callback_url=callback_url)

        if result.get("ok"):
            self._set_status(
                reference, "pending",
                provider_reference=result.get("provider_reference") or reference,
            )
        else:
            self._set_status(reference, "failed", failure_reason=result.get("error") or result.get("message") or "Initialization failed")
        return result

    def capture(self, reference, provider_payload=None, provider_name=None):
        """Verify with the provider, then post the ledger entries exactly once."""
        intent = self.get_intent(reference)
        if not intent:
            raise PaymentError(f"Unknown payment reference {reference!r}")
        if provider_name and provider_name != intent["provider"]:
            # A webhook from provider A must never settle an intent created on
            # provider B, even if the reference happens to match.
            return {
                "ok": False,
                "error": f"Provider mismatch: intent uses {intent['provider']}, webhook from {provider_name}",
                "intent": intent,
            }
        if intent["status"] in ("captured", "settled"):
            return {"ok": True, "already_captured": True, "intent": intent}

        provider = self.providers[intent["provider"]]
        verify_ref = intent.get("provider_reference") or reference
        ok, data = provider.verify(verify_ref)
        if not ok:
            reason = (data or {}).get("message") or (data or {}).get("error") or "Payment not confirmed"
            self._set_status(reference, "failed", failure_reason=reason)
            return {"ok": False, "error": reason, "intent": self.get_intent(reference)}

        paid = int((data or {}).get("amount") or 0)
        if paid and paid != int(intent["amount_minor"]):
            reason = f"Amount mismatch: expected {intent['amount_minor']}, provider reported {paid}"
            self._set_status(reference, "failed", failure_reason=reason)
            return {"ok": False, "error": reason, "intent": self.get_intent(reference)}

        paid_currency = (data or {}).get("currency")
        if paid_currency and paid_currency != intent["currency"]:
            reason = f"Currency mismatch: expected {intent['currency']}, provider reported {paid_currency}"
            self._set_status(reference, "failed", failure_reason=reason)
            return {"ok": False, "error": reason, "intent": self.get_intent(reference)}

        lines = self.posting_lines(intent)
        try:
            self.ledger.post(
                reference=reference,
                category=intent["category"],
                description=intent.get("purpose") or intent["category"],
                lines=lines,
                intent_id=intent["id"],
                currency=intent["currency"],
            )
        except LedgerError as exc:
            self._set_status(reference, "failed", failure_reason=str(exc))
            return {"ok": False, "error": str(exc), "intent": self.get_intent(reference)}

        self._set_status(reference, "captured")
        return {"ok": True, "intent": self.get_intent(reference), "provider_data": data}

    def pay_from_wallet(self, user_id, category, amount_minor, metadata=None, purpose=""):
        """Spend wallet balance directly — no provider round-trip.

        Used when a customer chooses to pay for an order from their BizHub
        Wallet instead of a card or MoMo. The ledger entries are the same shape
        as a provider capture; only the funding account differs.
        """
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Amount must be greater than zero")

        balance = self.wallet_balance(user_id)
        if balance < amount_minor:
            raise PaymentError(
                "Insufficient wallet balance: GH₵%.2f available, GH₵%.2f needed"
                % (balance / 100.0, amount_minor / 100.0)
            )

        intent = self.create_intent(
            user_id,
            category,
            amount_minor,
            purpose=purpose or category.replace("_", " ").title(),
            metadata=metadata or {},
        )
        self.ledger.post(
            reference=intent["reference"],
            category=category,
            description=intent.get("purpose") or category,
            lines=self.posting_lines(intent),
            intent_id=intent["id"],
            currency=intent["currency"],
        )
        self._set_status(intent["reference"], "captured")

        recovered = 0
        if category == MARKETPLACE:
            meta = metadata or {}
            payee_id = int(meta.get("payee_id") or meta.get("vendor_id") or 0)
            commission = int(meta.get("commission_minor") or 0)
            recovered = self._settle_vendor_debt(payee_id, amount_minor - commission)

        settled = self.get_intent(intent["reference"])
        settled["debt_recovered_minor"] = recovered
        return settled

    def mark_failed(self, reference, reason="", provider_name=None):
        intent = self.get_intent(reference)
        if not intent or intent["status"] in ("captured", "settled", "refunded"):
            return False
        if provider_name and provider_name != intent["provider"]:
            return False
        self._set_status(reference, "failed", failure_reason=reason or "Provider reported failure")
        return True

    def refund(self, reference, amount_minor=None, reason="Refund"):
        intent = self.get_intent(reference)
        if not intent:
            raise PaymentError(f"Unknown payment reference {reference!r}")
        if intent["status"] not in ("captured", "settled"):
            raise PaymentError("Only captured payments can be refunded")

        provider = self.providers[intent["provider"]]
        result = provider.refund(intent.get("provider_reference") or reference, amount_minor)
        if not result.get("ok"):
            return result

        lines = self.posting_lines(intent)
        self.ledger.reverse(
            reference=f"{reference}-REFUND",
            category=intent["category"],
            description=reason,
            lines=lines,
            intent_id=intent["id"],
            currency=intent["currency"],
        )
        self._set_status(reference, "refunded")
        return {"ok": True, "intent": self.get_intent(reference)}

    def payout(self, owner_id, amount_minor, account_code=VENDOR_PAYABLE,
               reference=None, reason="Payout", provider="paystack"):
        """Move money out of a payable balance to the owner's MoMo or bank."""
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Payout amount must be greater than zero")
        available = self.ledger.payable_balance(owner_id, account_code)
        if amount_minor > available:
            raise PaymentError(
                f"Payout exceeds payable balance ({amount_minor} > {available})"
            )

        reference = reference or f"BH-PAY-{uuid.uuid4().hex[:16].upper()}"
        self.ledger.post(
            reference=reference,
            category="payout",
            description=reason,
            lines=[
                (account_code, int(owner_id), DEBIT, amount_minor),
                (CLEARING, 0, CREDIT, amount_minor),
            ],
        )
        return {"ok": True, "reference": reference}

    # ------------------------------------------------------------------ posting rules

    def posting_lines(self, intent):
        """Translate a payment category into balanced ledger lines.

        This is where the accounting distinction lives: a subscription paid by
        card is revenue, while a wallet top-up is a liability to the customer.
        """
        category = intent["category"]
        amount = int(intent["amount_minor"])
        user_id = int(intent.get("user_id") or 0)
        meta = self.intent_metadata(intent)

        if category == WALLET_FUNDING:
            return [
                (CLEARING, 0, DEBIT, amount),
                (WALLET_LIABILITY, user_id, CREDIT, amount),
            ]

        if category == WALLET_TRANSFER:
            recipient_id = int(meta.get("recipient_id") or 0)
            if not recipient_id:
                raise PaymentError("wallet_transfer requires metadata.recipient_id")
            return [
                (WALLET_LIABILITY, user_id, DEBIT, amount),
                (WALLET_LIABILITY, recipient_id, CREDIT, amount),
            ]

        if category == SUBSCRIPTION:
            # BizHub revenue. Deliberately does not touch wallet liability.
            return [
                (CLEARING, 0, DEBIT, amount),
                (SUBSCRIPTION_REVENUE, 0, CREDIT, amount),
            ]

        if category == PLATFORM_FEE:
            return [
                (WALLET_LIABILITY, user_id, DEBIT, amount),
                (SERVICE_FEE_REVENUE, 0, CREDIT, amount),
            ]

        if category in (MARKETPLACE, SERVICE):
            payee_id = int(meta.get("payee_id") or meta.get("vendor_id") or 0)
            commission = int(meta.get("commission_minor") or 0)
            if commission < 0 or commission > amount:
                raise PaymentError("commission_minor must be between 0 and the payment amount")
            payable_code = DISPATCHER_PAYABLE if category == SERVICE and meta.get("payee_type") == "dispatcher" else VENDOR_PAYABLE
            # Funding source: wallet balance by default, or money arriving from
            # a provider. The revenue split is identical either way — only the
            # account being debited changes.
            if (meta.get("funding") or "wallet").lower() == "clearing":
                debit_line = (CLEARING, 0, DEBIT, amount)
            else:
                debit_line = (WALLET_LIABILITY, user_id, DEBIT, amount)
            lines = [
                debit_line,
                (payable_code, payee_id, CREDIT, amount - commission),
            ]
            if commission:
                lines.append((COMMISSION_REVENUE, 0, CREDIT, commission))
            return lines

        raise PaymentError(f"No posting rule for category {category!r}")

    # ------------------------------------------------------------------ fees

    def fee_for(self, category, amount_minor):
        """Commission in minor units, from fee_rules rather than a hardcoded rate."""
        rule = self.db(
            "SELECT * FROM fee_rules WHERE category = ? AND active = 1 "
            "ORDER BY id DESC LIMIT 1",
            (category,),
            one=True,
        )
        if not rule:
            return 0
        amount_minor = int(amount_minor or 0)
        fee = (amount_minor * int(rule.get("rate_bps") or 0)) // 10000
        fee += int(rule.get("flat_minor") or 0)
        cap = rule.get("cap_minor")
        if cap is not None and int(cap) > 0:
            fee = min(fee, int(cap))
        return max(0, min(fee, amount_minor))

    # ------------------------------------------------------------------ reporting

    def wallet_balance(self, user_id):
        return self.ledger.wallet_balance(user_id)

    def summary(self, user_id=None):
        query = (
            "SELECT category, status, COUNT(*) AS count, "
            "COALESCE(SUM(amount_minor), 0) AS total_minor "
            "FROM payment_intents "
        )
        args = ()
        if user_id:
            query += "WHERE user_id = ? "
            args = (int(user_id),)
        query += "GROUP BY category, status"
        return self.db(query, args) or []

    # ------------------------------------------------------------------ wallet moves

    def transfer_wallet(self, from_user_id, to_user_id, amount_minor, note=""):
        """Move money between two BizHub wallets. No provider involved."""
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Transfer amount must be greater than zero")
        if int(from_user_id) == int(to_user_id):
            raise PaymentError("You cannot transfer to your own wallet")
        if self.ledger.wallet_balance(from_user_id) < amount_minor:
            raise PaymentError("Insufficient wallet balance")

        reference = f"BH-TRF-{uuid.uuid4().hex[:16].upper()}"
        self.ledger.post(
            reference=reference,
            category=WALLET_TRANSFER,
            description=note or "Wallet transfer",
            lines=[
                (WALLET_LIABILITY, int(from_user_id), DEBIT, amount_minor),
                (WALLET_LIABILITY, int(to_user_id), CREDIT, amount_minor),
            ],
        )
        return {"ok": True, "reference": reference}

    def settle_split(self, from_user_id, payee_id, amount_minor, commission_minor,
                     category=SERVICE, payee_type="vendor", note="", metadata=None):
        """Debit one wallet and credit a payee plus BizHub commission atomically.

        All three legs land in a single ledger posting, so either the whole
        split is recorded or none of it is. Prefer this over chaining
        ``transfer_wallet`` + ``pay_from_wallet``: two separate calls can leave
        the ledger half-applied when the second one fails.

        Returns the reference, the payee's share, BizHub's commission and the
        payer's remaining balance.
        """
        amount_minor = int(amount_minor or 0)
        commission_minor = int(commission_minor or 0)
        from_user_id = int(from_user_id or 0)
        payee_id = int(payee_id or 0)

        if amount_minor <= 0:
            raise PaymentError("Split amount must be greater than zero")
        if not from_user_id or not payee_id:
            raise PaymentError("settle_split requires both a payer and a payee")
        if from_user_id == payee_id:
            raise PaymentError("You cannot pay yourself")
        if commission_minor < 0 or commission_minor > amount_minor:
            raise PaymentError("commission_minor must be between 0 and the split amount")

        balance = self.ledger.wallet_balance(from_user_id)
        if balance < amount_minor:
            raise PaymentError(
                "Insufficient wallet balance: GH₵%.2f available, GH₵%.2f needed"
                % (balance / 100.0, amount_minor / 100.0)
            )

        payable_code = DISPATCHER_PAYABLE if payee_type == "dispatcher" else VENDOR_PAYABLE
        payee_minor = amount_minor - commission_minor
        reference = f"BH-SPL-{uuid.uuid4().hex[:16].upper()}"

        lines = [
            (WALLET_LIABILITY, from_user_id, DEBIT, amount_minor),
            (payable_code, payee_id, CREDIT, payee_minor),
        ]
        if commission_minor:
            lines.append((COMMISSION_REVENUE, 0, CREDIT, commission_minor))

        self.ledger.post(
            reference=reference,
            category=category,
            description=note or "Wallet split settlement",
            lines=lines,
            currency=(metadata or {}).get("currency", "GHS"),
        )
        return {
            "ok": True,
            "reference": reference,
            "amount_minor": amount_minor,
            "payee_minor": payee_minor,
            "commission_minor": commission_minor,
            "balance_minor": balance - amount_minor,
        }

    # Withdrawal fee: GH₵1 on every withdrawal, waived below GH₵11.
    WITHDRAWAL_FEE_MINOR = 100
    WITHDRAWAL_FEE_THRESHOLD_MINOR = 1100
    MIN_WITHDRAWAL_MINOR = 1200
    # Debt above this level suspends the vendor's storefront entirely.
    VENDOR_DEBT_CAP_MINOR = 50000

    def withdrawal_fee(self, amount_minor):
        """GH₵1 on every withdrawal, waived when the amount is under GH₵11."""
        amount_minor = int(amount_minor or 0)
        if amount_minor < self.WITHDRAWAL_FEE_THRESHOLD_MINOR:
            return 0
        return min(self.WITHDRAWAL_FEE_MINOR, amount_minor)

    def request_withdrawal(self, user_id, amount_minor, destination="", network=""):
        """Debit the wallet now, settle the provider transfer later.

        The GH₵1 fee is booked as service-fee revenue the moment the request is
        made, so Tozots Wallet sees it immediately rather than at settlement.
        """
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Withdrawal amount must be greater than zero")
        if amount_minor < self.MIN_WITHDRAWAL_MINOR:
            raise PaymentError(
                "The minimum withdrawal is GH₵%.2f" % (self.MIN_WITHDRAWAL_MINOR / 100.0)
            )
        if self.ledger.wallet_balance(user_id) < amount_minor:
            raise PaymentError("Insufficient wallet balance")

        fee = self.withdrawal_fee(amount_minor)
        net = amount_minor - fee
        reference = f"BH-WDR-{uuid.uuid4().hex[:16].upper()}"
        lines = [
            (WALLET_LIABILITY, int(user_id), DEBIT, amount_minor),
            (CLEARING, 0, CREDIT, net),
        ]
        if fee:
            lines.append((SERVICE_FEE_REVENUE, 0, CREDIT, fee))
        self.ledger.post(
            reference=reference,
            category="withdrawal",
            description=f"Withdrawal to {destination or 'MoMo'}",
            lines=lines,
        )

        # Try to pay out immediately through the provider. If the provider is
        # unavailable the request stays pending for an admin to retry.
        provider = self.providers.get("paystack")
        transfer = None
        if provider and hasattr(provider, "transfer"):
            transfer = provider.transfer(
                net,
                destination,
                network,
                reason=f"BizHub withdrawal {reference}",
                reference=reference,
            )
        status = "processing" if transfer and transfer.get("ok") else "pending"

        self.db(
            "INSERT INTO wallet_withdrawals "
            "(reference, user_id, amount_minor, fee_minor, currency, destination, network, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (reference, int(user_id), amount_minor, fee, "GHS",
             destination or "", network or "", status, utcnow()),
        )
        return {
            "ok": True,
            "reference": reference,
            "fee_minor": fee,
            "net_minor": net,
            "status": status,
            "transfer": transfer,
        }

    def fail_withdrawal(self, reference, reason="Transfer failed"):
        """Return a failed withdrawal to the customer's wallet."""
        row = self.db(
            "SELECT * FROM wallet_withdrawals WHERE reference = ?",
            (reference,),
            one=True,
        )
        if not row or row["status"] in ("paid", "failed"):
            return False
        amount = int(row["amount_minor"] or 0)
        fee = int(row["fee_minor"] or 0)
        lines = [
            (WALLET_LIABILITY, int(row["user_id"]), DEBIT, amount),
            (CLEARING, 0, CREDIT, amount - fee),
        ]
        if fee:
            lines.append((SERVICE_FEE_REVENUE, 0, CREDIT, fee))
        self.ledger.reverse(
            reference=f"{reference}-FAILED",
            category="withdrawal",
            description=reason,
            lines=lines,
        )
        self.db(
            "UPDATE wallet_withdrawals SET status = 'failed' WHERE reference = ?",
            (reference,),
        )
        return True

    def settle_withdrawal(self, reference):
        """Mark a Paystack-confirmed wallet withdrawal as paid exactly once."""
        updated = self.db(
            "UPDATE wallet_withdrawals SET status = 'paid' "
            "WHERE reference = ? AND status IN ('pending', 'processing')",
            (reference,),
        )
        return bool(updated)

    def payout_vendor(self, vendor_id, amount_minor, destination="", network=""):
        """Pay a vendor what they have accrued, minus the GH₵1 withdrawal fee."""
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Payout amount must be greater than zero")
        if amount_minor < self.MIN_WITHDRAWAL_MINOR:
            raise PaymentError(
                "The minimum payout is GH₵%.2f" % (self.MIN_WITHDRAWAL_MINOR / 100.0)
            )
        available = self.ledger.payable_balance(vendor_id)
        if available < amount_minor:
            raise PaymentError(
                "Payout exceeds vendor balance: GH₵%.2f available" % (available / 100.0)
            )

        fee = self.withdrawal_fee(amount_minor)
        net = amount_minor - fee
        reference = f"BH-PAY-{uuid.uuid4().hex[:16].upper()}"
        lines = [
            (VENDOR_PAYABLE, int(vendor_id), DEBIT, amount_minor),
            (CLEARING, 0, CREDIT, net),
        ]
        if fee:
            lines.append((SERVICE_FEE_REVENUE, 0, CREDIT, fee))
        self.ledger.post(
            reference=reference,
            category="payout",
            description=f"Vendor payout to {destination or 'MoMo'}",
            lines=lines,
        )
        self.db(
            "INSERT INTO wallet_withdrawals "
            "(reference, user_id, amount_minor, fee_minor, currency, destination, network, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (reference, int(vendor_id), amount_minor, fee, "GHS",
             destination or "", network or "", "pending", utcnow()),
        )
        return {"ok": True, "reference": reference, "fee_minor": fee, "net_minor": net}

    def refund_to_wallet(self, reference, reason="Refund"):
        """Reverse a wallet-funded marketplace payment back into the wallet.

        If the vendor has already drawn their share down, the shortfall is not
        allowed to push their payable negative. It moves to a receivable
        account instead, so BizHub can see exactly who owes what and recover it
        from that vendor's future sales.
        """
        intent = self.get_intent(reference)
        if not intent:
            raise PaymentError(f"Unknown payment reference {reference!r}")
        if intent["status"] not in ("captured", "settled"):
            raise PaymentError("Only captured payments can be refunded")
        if intent["category"] != MARKETPLACE:
            raise PaymentError("Only marketplace payments can be refunded to a wallet")

        meta = self.intent_metadata(intent)
        amount = int(intent["amount_minor"])
        commission = int(meta.get("commission_minor") or 0)
        vendor_id = int(meta.get("payee_id") or meta.get("vendor_id") or 0)
        vendor_share = amount - commission

        available = max(0, self.ledger.payable_balance(vendor_id))
        from_payable = min(available, vendor_share)
        shortfall = vendor_share - from_payable

        lines = [
            (WALLET_LIABILITY, int(intent["user_id"]), CREDIT, amount),
            (VENDOR_PAYABLE, vendor_id, DEBIT, from_payable),
            (COMMISSION_REVENUE, 0, DEBIT, commission),
        ]
        if shortfall:
            lines.append((VENDOR_RECEIVABLE, vendor_id, DEBIT, shortfall))

        self.ledger.post(
            reference=f"{reference}-REFUND",
            category="refund",
            description=reason,
            lines=lines,
            intent_id=intent["id"],
            currency=intent["currency"],
        )
        self._set_status(reference, "refunded")
        return {
            "ok": True,
            "reference": reference,
            "amount_minor": amount,
            "vendor_shortfall_minor": shortfall,
        }

    def vendor_debt(self, vendor_id):
        """Positive when the vendor owes BizHub money."""
        return max(0, int(self.ledger.raw_net(VENDOR_RECEIVABLE, int(vendor_id or 0))))

    def vendor_status(self, vendor_id):
        """clear | recovery | suspended — drives checkout and storefront rules."""
        debt = self.vendor_debt(vendor_id)
        if debt <= 0:
            return "clear"
        if debt > self.VENDOR_DEBT_CAP_MINOR:
            return "suspended"
        return "recovery"

    def _settle_vendor_debt(self, vendor_id, available_minor):
        """Recover what a vendor owes BizHub from money they just earned."""
        vendor_id = int(vendor_id or 0)
        available_minor = int(available_minor or 0)
        if not vendor_id or available_minor <= 0:
            return 0
        debt = self.vendor_debt(vendor_id)
        if debt <= 0:
            return 0
        recover = min(debt, available_minor)
        if recover <= 0:
            return 0
        self.ledger.post(
            reference=f"BH-RCV-{uuid.uuid4().hex[:16].upper()}",
            category="debt_recovery",
            description="Vendor debt recovery",
            lines=[
                (VENDOR_PAYABLE, vendor_id, DEBIT, recover),
                (VENDOR_RECEIVABLE, vendor_id, CREDIT, recover),
            ],
        )
        return recover

    # ------------------------------------------------------------------ Tozots Wallet

    def platform_earnings(self):
        """Everything BizHub has earned: subscriptions, commissions, service fees."""
        return (
            self.ledger.balance(SUBSCRIPTION_REVENUE)
            + self.ledger.balance(COMMISSION_REVENUE)
            + self.ledger.balance(SERVICE_FEE_REVENUE)
        )

    def tozots_wallet_balance(self):
        """Admin-facing balance: earnings minus what has already been drawn."""
        return self.platform_earnings() - self.ledger.raw_net("3000")

    def admin_withdraw(self, amount_minor, destination="", reason="Tozots Wallet withdrawal"):
        amount_minor = int(amount_minor or 0)
        if amount_minor <= 0:
            raise PaymentError("Withdrawal amount must be greater than zero")
        if amount_minor > self.tozots_wallet_balance():
            raise PaymentError("Withdrawal exceeds the Tozots Wallet balance")

        reference = f"TZ-WDR-{uuid.uuid4().hex[:16].upper()}"
        self.ledger.post(
            reference=reference,
            category="admin_withdrawal",
            description=reason,
            lines=[
                ("3000", 0, DEBIT, amount_minor),
                (CLEARING, 0, CREDIT, amount_minor),
            ],
        )
        return {"ok": True, "reference": reference}

    def migrate_hive_fees(self):
        """Move collected Tozots Hive monthly fees onto the BizHub ledger.

        Idempotent: each Hive fee row maps to one ledger reference, so running
        this repeatedly never double-counts revenue.
        """
        try:
            rows = self.db(
                "SELECT * FROM tozots_hive_monthly_fees WHERE fee_collected = 1"
            ) or []
        except Exception:
            return {"migrated": 0, "skipped": 0, "total_minor": 0, "available": False}

        migrated = skipped = total = 0
        for row in rows:
            reference = f"HIVE-FEE-{row['id']}"
            if self.db(
                "SELECT id FROM ledger_transactions WHERE reference = ?",
                (reference,), one=True,
            ):
                skipped += 1
                continue
            amount = int(round(float(row.get("fee_amount") or 0) * 100))
            if amount <= 0:
                skipped += 1
                continue
            self.ledger.post(
                reference=reference,
                category=PLATFORM_FEE,
                description=f"Hive monthly fee migrated (user {row.get('user_id')})",
                lines=[
                    (CLEARING, 0, DEBIT, amount),
                    (SERVICE_FEE_REVENUE, 0, CREDIT, amount),
                ],
            )
            migrated += 1
            total += amount
        return {"migrated": migrated, "skipped": skipped, "total_minor": total, "available": True}
