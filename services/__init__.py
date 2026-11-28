"""Domain services shared by BizHub's Flask routes."""
"""BizHub Payments — schema, ledger, engine and providers.

``app.py`` calls :func:`init_payments` once at boot. The returned engine is
shared by the wallet blueprint and any other module that needs to move money.
"""
from .schema import DEFAULT_FEE_RULES, detect_dialect, ensure_schema
from .ledger import CREDIT, DEBIT, Ledger, LedgerError
from .engine import PaymentEngine, PaymentError
from .providers import PaystackProvider
from .utils import to_major, to_minor, utcnow

__all__ = [
    "CREDIT",
    "DEBIT",
    "Ledger",
    "LedgerError",
    "PaymentEngine",
    "PaymentError",
    "PaystackProvider",
    "detect_dialect",
    "ensure_schema",
    "init_payments",
    "to_major",
    "to_minor",
    "utcnow",
]


def _seed_fee_rules(db):
    """Insert the default commission rates once, without overwriting custom rules."""
    existing = db("SELECT COUNT(*) AS c FROM fee_rules", one=True)
    if existing and int(existing.get("c") or 0) > 0:
        return
    now = utcnow()
    for category, rate_bps, flat_minor in DEFAULT_FEE_RULES:
        db(
            "INSERT INTO fee_rules "
            "(category, scope, rate_bps, flat_minor, cap_minor, currency, active, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (category, "platform", rate_bps, flat_minor, None, "GHS", 1, now),
        )


def init_payments(db, app=None):
    """Create the schema, seed the chart of accounts and return the engine."""
    dialect = detect_dialect()
    ensure_schema(db, dialect)
    _seed_fee_rules(db)
    ledger = Ledger(db, dialect)
    ledger.seed_system_accounts()
    providers = {"paystack": PaystackProvider()}
    engine = PaymentEngine(db, ledger, providers, dialect)
    if app is not None:
        app.extensions["bizhub_payments"] = engine
    return engine
