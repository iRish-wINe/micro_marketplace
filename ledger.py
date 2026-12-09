"""Double-entry ledger used by the payment engine.

Every money movement is a balanced transaction: the sum of debits equals the
sum of credits. Accounts are identified by a code plus an optional owner id,
so each vendor, dispatcher, and customer wallet gets its own sub-account.
"""

from utils import utcnow

CREDIT = "credit"
DEBIT = "debit"

ACCOUNT_NAMES = {
    "1000": "Clearing",
    "1100": "Platform wallet (Tozots)",
    "2000": "Wallet liability",
    "2010": "Vendor payable",
    "2020": "Dispatcher payable",
    "2110": "Vendor receivable",
    "3000": "Tozots drawings",
    "3010": "Owner contributions",
    "3020": "Platform drawings",
    "4000": "Subscription revenue",
    "4010": "Commission revenue",
    "4020": "Service fee revenue",
}

ACCOUNT_TYPES = {
    "1000": "asset",
    "1100": "asset",
    "2000": "liability",
    "2010": "liability",
    "2020": "liability",
    "2110": "asset",
    "3000": "equity",
    "3010": "equity",
    "3020": "equity",
    "4000": "revenue",
    "4010": "revenue",
    "4020": "revenue",
}


class LedgerError(Exception):
    pass


class Ledger:
    def __init__(self, db):
        self.db = db

    def _account(self, code, owner_id=0):
        code = str(code)
        owner_id = int(owner_id or 0)
        row = self.db(
            "SELECT * FROM ledger_accounts WHERE code = ? AND owner_id = ?",
            (code, owner_id),
            one=True,
        )
        if row:
            return row
        self.db(
            "INSERT INTO ledger_accounts (code, owner_id, name, type, created_at) "
            "VALUES (?,?,?,?,?)",
            (
                code,
                owner_id,
                ACCOUNT_NAMES.get(code, code),
                ACCOUNT_TYPES.get(code, "asset"),
                utcnow(),
            ),
        )
        return self.db(
            "SELECT * FROM ledger_accounts WHERE code = ? AND owner_id = ?",
            (code, owner_id),
            one=True,
        )

    def post(self, reference, category, description="", lines=None, intent_id=None, currency="GHS"):
        lines = list(lines or [])
        if not lines:
            raise LedgerError("A ledger transaction needs at least one line")

        debits = sum(int(amount) for _, _, direction, amount in lines if direction == DEBIT)
        credits = sum(int(amount) for _, _, direction, amount in lines if direction == CREDIT)
        if debits != credits:
            raise LedgerError(
                f"Unbalanced ledger transaction: debits {debits} != credits {credits}"
            )

        existing = self.db(
            "SELECT id FROM ledger_transactions WHERE reference = ?",
            (reference,),
            one=True,
        )
        if existing:
            return existing["id"]

        now = utcnow()
        self.db(
            "INSERT INTO ledger_transactions "
            "(reference, category, description, intent_id, currency, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (reference, category, description or "", intent_id, currency, now),
        )
        transaction = self.db(
            "SELECT id FROM ledger_transactions WHERE reference = ?",
            (reference,),
            one=True,
        )
        transaction_id = transaction["id"]

        for code, owner_id, direction, amount in lines:
            account = self._account(code, owner_id)
            self.db(
                "INSERT INTO ledger_entries "
                "(transaction_id, account_id, direction, amount_minor, created_at) "
                "VALUES (?,?,?,?,?)",
                (transaction_id, account["id"], direction, int(amount), now),
            )
        return transaction_id

    def reverse(self, reference, category, description="", lines=None, intent_id=None, currency="GHS"):
        reversed_lines = [
            (code, owner_id, CREDIT if direction == DEBIT else DEBIT, amount)
            for code, owner_id, direction, amount in (lines or [])
        ]
        return self.post(
            reference=reference,
            category=category,
            description=description,
            lines=reversed_lines,
            intent_id=intent_id,
            currency=currency,
        )

    def raw_net(self, code, owner_id=0):
        row = self.db(
            "SELECT COALESCE(SUM(CASE WHEN e.direction = ? THEN e.amount_minor "
            "ELSE -e.amount_minor END), 0) AS net "
            "FROM ledger_entries e "
            "JOIN ledger_accounts a ON a.id = e.account_id "
            "WHERE a.code = ? AND a.owner_id = ?",
            (CREDIT, str(code), int(owner_id or 0)),
            one=True,
        )
        return int((row or {}).get("net") or 0)

    def balance(self, code, owner_id=0):
        return self.raw_net(code, owner_id)

    def wallet_balance(self, user_id):
        return self.raw_net("2000", user_id)

    def payable_balance(self, owner_id, account_code="2010"):
        return self.raw_net(account_code, owner_id)

    def platform_balance(self):
        """Money the Tozots wallet can actually draw, straight from the ledger.

        Fees collected (4000/4010/4020) plus owner top-ups (3010) minus every
        drawing (3020). Drawings are posted as debits, so their raw net is
        negative and is subtracted here — that is what makes a withdrawal
        reduce the balance instead of inflating it.
        """
        revenue = sum(self.raw_net(code) for code in ("4000", "4010", "4020"))
        contributions = self.raw_net("3010")
        drawings = -self.raw_net("3020")
        return revenue + contributions - drawings

    def platform_fee_breakdown(self):
        """Fees collected per revenue account, in minor units."""
        return {
            "subscriptions": self.raw_net("4000"),
            "commission": self.raw_net("4010"),
            "service_fees": self.raw_net("4020"),
        }

    def trial_balance(self):
        """Difference between total debits and total credits, in minor units."""
        row = self.db(
            "SELECT "
            "COALESCE(SUM(CASE WHEN direction = 'debit' THEN amount_minor ELSE 0 END), 0) AS debits, "
            "COALESCE(SUM(CASE WHEN direction = 'credit' THEN amount_minor ELSE 0 END), 0) AS credits "
            "FROM ledger_entries",
            one=True,
        ) or {}
        return int(row.get("debits") or 0) - int(row.get("credits") or 0)
