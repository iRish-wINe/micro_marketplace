"""Schema for the BizHub Payments layer.

Every statement is idempotent, so this runs safely on each boot. The DDL is
written once and adapted for PostgreSQL when DATABASE_URL points at Postgres,
mirroring the dialect detection already used by ``open_db()`` in app.py.
"""
import os
import re

SQLITE = "sqlite"
POSTGRES = "postgres"


def detect_dialect():
    url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRESQL_URL")
        or ""
    )
    return POSTGRES if url.startswith(("postgres://", "postgresql://")) else SQLITE


def adapt(sql, dialect):
    """Translate the SQLite-flavoured DDL into PostgreSQL when needed."""
    if dialect != POSTGRES:
        return sql
    sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql)
    return sql


TABLES = [
    # One row per payment attempt. Provider-neutral: the engine owns the
    # lifecycle, the provider only supplies a reference and a verdict.
    """
    CREATE TABLE IF NOT EXISTS payment_intents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reference TEXT NOT NULL UNIQUE,
        provider TEXT NOT NULL DEFAULT 'paystack',
        provider_reference TEXT DEFAULT '',
        category TEXT NOT NULL,
        purpose TEXT DEFAULT '',
        user_id INTEGER NOT NULL DEFAULT 0,
        amount_minor INTEGER NOT NULL,
        currency TEXT NOT NULL DEFAULT 'GHS',
        status TEXT NOT NULL DEFAULT 'created',
        channel TEXT DEFAULT '',
        metadata_json TEXT DEFAULT '{}',
        failure_reason TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        captured_at TEXT DEFAULT '',
        settled_at TEXT DEFAULT ''
    )
    """,
    # Chart of accounts. owner_id = 0 means a platform-level account;
    # any other value scopes the account to a customer, vendor or dispatcher.
    """
    CREATE TABLE IF NOT EXISTS ledger_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL,
        name TEXT NOT NULL,
        type TEXT NOT NULL,
        owner_type TEXT NOT NULL DEFAULT 'platform',
        owner_id INTEGER NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'GHS',
        is_system INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    # Journal header. One per financial event, keyed by a unique reference so
    # a retried webhook can never double-post.
    """
    CREATE TABLE IF NOT EXISTS ledger_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reference TEXT NOT NULL UNIQUE,
        intent_id INTEGER,
        category TEXT NOT NULL,
        description TEXT DEFAULT '',
        currency TEXT NOT NULL DEFAULT 'GHS',
        created_at TEXT NOT NULL
    )
    """,
    # Journal lines. Debits must equal credits for every transaction.
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_id INTEGER NOT NULL,
        account_id INTEGER NOT NULL,
        direction TEXT NOT NULL,
        amount_minor INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    # Wallet identity. Balances are derived from the ledger, never stored here,
    # so a balance can never drift away from its entries.
    """
    CREATE TABLE IF NOT EXISTS wallet_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL UNIQUE,
        currency TEXT NOT NULL DEFAULT 'GHS',
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    # Commission and fee configuration, replacing the hardcoded 2% in app.py.
    """
    CREATE TABLE IF NOT EXISTS fee_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'platform',
        rate_bps INTEGER NOT NULL DEFAULT 0,
        flat_minor INTEGER NOT NULL DEFAULT 0,
        cap_minor INTEGER,
        currency TEXT NOT NULL DEFAULT 'GHS',
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
    # Raw provider webhooks, kept for replay and for idempotency.
    """
    CREATE TABLE IF NOT EXISTS provider_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        event_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        reference TEXT DEFAULT '',
        payload_json TEXT DEFAULT '{}',
        processed INTEGER NOT NULL DEFAULT 0,
        received_at TEXT NOT NULL
    )
    """,
    # Provider settlement batches, used by the reconciliation job.
    """
    CREATE TABLE IF NOT EXISTS provider_settlements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        settlement_ref TEXT NOT NULL,
        amount_minor INTEGER NOT NULL,
        currency TEXT NOT NULL DEFAULT 'GHS',
        settled_at TEXT NOT NULL,
        raw_json TEXT DEFAULT '{}'
    )
    """,
    # Customer withdrawal requests. The ledger entry is posted immediately so
    # the balance cannot be spent twice; the provider transfer is settled later.
    """
    CREATE TABLE IF NOT EXISTS wallet_withdrawals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reference TEXT NOT NULL UNIQUE,
        user_id INTEGER NOT NULL,
        amount_minor INTEGER NOT NULL,
        fee_minor INTEGER NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'GHS',
        destination TEXT DEFAULT '',
        network TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        processed_at TEXT DEFAULT ''
    )
    """,
]

INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_ledger_accounts_code_owner ON ledger_accounts(code, owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_account ON ledger_entries(account_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_tx ON ledger_entries(transaction_id)",
    "CREATE INDEX IF NOT EXISTS idx_payment_intents_user ON payment_intents(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_payment_intents_status ON payment_intents(status, category)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_provider_events_event ON provider_events(provider, event_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_provider_settlements_ref ON provider_settlements(provider, settlement_ref)",
    "CREATE INDEX IF NOT EXISTS idx_wallet_withdrawals_user ON wallet_withdrawals(user_id, status)",
]

# code, name, type
SYSTEM_ACCOUNTS = [
    ("1000", "Provider Clearing", "asset"),
    ("1010", "Bank Settlement", "asset"),
    ("2000", "Customer Wallet Liability", "liability"),
    ("2010", "Vendor Payable", "liability"),
    ("2020", "Dispatcher Payable", "liability"),
    ("2110", "Vendor Receivable", "asset"),
    ("4000", "Subscription Revenue", "revenue"),
    ("4010", "Commission Revenue", "revenue"),
    ("4020", "Service Fee Revenue", "revenue"),
    ("3000", "Owner Drawings", "equity"),
    ("5000", "Provider Fees", "expense"),
    ("5010", "Refunds", "expense"),
]

# category, rate_bps, flat_minor
DEFAULT_FEE_RULES = [
    ("marketplace", 200, 0),
    ("service", 200, 0),
    ("subscription", 0, 0),
    ("platform_fee", 0, 0),
]


MIGRATIONS = [
    # Added when the GH₵1 withdrawal fee shipped. Existing databases need the
    # column before any withdrawal row can record what was charged.
    "ALTER TABLE wallet_withdrawals ADD COLUMN fee_minor INTEGER NOT NULL DEFAULT 0",
]


def ensure_schema(db, dialect=None):
    """Create every table, index and seed row. Safe to call repeatedly."""
    dialect = dialect or detect_dialect()
    for statement in TABLES:
        db(adapt(statement, dialect))
    for statement in INDEXES:
        try:
            db(adapt(statement, dialect))
        except Exception:
            # A duplicate index on a partially-migrated database is not fatal.
            pass
    for statement in MIGRATIONS:
        try:
            db(adapt(statement, dialect))
        except Exception:
            # Column already present — the migration has run before.
            pass
    return dialect
