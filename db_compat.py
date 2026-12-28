"""SQLite/PostgreSQL compatibility layer for BizHub Market.

The application was written against sqlite3. This module lets the same code run
on PostgreSQL by wrapping psycopg2 connections/cursors and translating the
small set of SQLite-specific SQL constructs the app uses.

Design goals:
- ``conn.execute(...)`` keeps working (psycopg2 connections have no execute()).
- ``cursor.lastrowid`` keeps working (psycopg2 cursors have no lastrowid).
- Rows support both ``row["column"]`` and ``for a, b, c in rows``.
- ``except sqlite3.IntegrityError`` / ``except sqlite3.OperationalError`` keep
  working because PostgreSQL errors are re-raised as subclasses of those.
- Foreign keys are deferred until the referenced table exists, so the existing
  CREATE TABLE order (delivery_requests before delivery_services) still works.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from urllib.parse import urlparse

try:  # psycopg2 is optional for SQLite-only deployments
    import psycopg2
    import psycopg2.errors

    PSYCOPG2_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only when psycopg2 is absent
    psycopg2 = None
    PSYCOPG2_AVAILABLE = False

logger = logging.getLogger(__name__)


class PgOperationalError(sqlite3.OperationalError):
    """PostgreSQL error the app already handles as an operational error."""


class PgIntegrityError(sqlite3.IntegrityError):
    """PostgreSQL constraint violation the app already handles."""


class CompatRow:
    """Row that behaves like sqlite3.Row and psycopg2 RealDictRow.

    - ``row["column"]`` and ``row[0]`` both work.
    - Iterating yields values, so ``for a, b, c in rows`` keeps working.
    - ``dict(row)`` works because keys()/__getitem__ form a mapping.
    """

    __slots__ = ("_values", "_mapping")

    def __init__(self, values, mapping):
        self._values = tuple(values)
        self._mapping = dict(mapping)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        return self._mapping[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        return key in self._mapping

    def keys(self):
        return self._mapping.keys()

    def values(self):
        return self._values

    def items(self):
        return self._mapping.items()

    def get(self, key, default=None):
        return self._mapping.get(key, default)

    def __repr__(self):
        return repr(self._mapping)


def _row_from_cursor(cursor, row):
    if row is None:
        return None
    if isinstance(row, CompatRow):
        return row
    if isinstance(row, dict):
        return CompatRow(row.values(), row)
    names = [d[0] for d in (cursor.description or [])]
    return CompatRow(row, dict(zip(names, row)))


def split_sql_list(body):
    """Split a CREATE TABLE body on top-level commas."""
    parts = []
    current = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        nxt = body[i + 1] if i + 1 < n else ""
        if in_single:
            current.append(ch)
            if ch == "'" and nxt == "'":
                current.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            current.append(ch)
            if ch == '"' and nxt == '"':
                current.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            current.append(ch)
            in_single = True
            i += 1
            continue
        if ch == '"':
            current.append(ch)
            in_double = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            current.append(ch)
            i += 1
            continue
        if ch == ")":
            depth -= 1
            current.append(ch)
            i += 1
            continue
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    if current:
        parts.append("".join(current).strip())
    return parts


def strip_foreign_keys(create_sql):
    """Return (create_sql_without_fks, [fk_clause, ...])."""
    start = create_sql.find("(")
    end = create_sql.rfind(")")
    if start == -1 or end == -1 or end <= start:
        return create_sql, []
    body = create_sql[start + 1:end]
    kept = []
    fks = []
    for part in split_sql_list(body):
        if re.match(r"^\s*FOREIGN\s+KEY\b", part, re.I):
            fks.append(part.strip())
        else:
            kept.append(part)
    new_sql = create_sql[: start + 1] + ", ".join(kept) + create_sql[end:]
    return new_sql, fks


def translate_placeholders(sql):
    """Convert sqlite ``?`` placeholders to psycopg2 ``%s``.

    Skips single-quoted strings, double-quoted identifiers, and SQL comments so
    a literal question mark is never treated as a placeholder.
    """
    out = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            out.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            out.append(ch)
            if ch == "*" and nxt == "/":
                out.append(nxt)
                i += 2
                in_block_comment = False
                continue
            i += 1
            continue
        if in_single:
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"' and nxt == '"':
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "-" and nxt == "-":
            out.append(ch)
            out.append(nxt)
            i += 2
            in_line_comment = True
            continue
        if ch == "/" and nxt == "*":
            out.append(ch)
            out.append(nxt)
            i += 2
            in_block_comment = True
            continue
        if ch == "'":
            out.append(ch)
            in_single = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_double = True
            i += 1
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def escape_percent(sql):
    """Escape literal % so psycopg2 does not treat it as a placeholder."""
    return sql.replace("%", "%%")


def _is_duplicate_error(exc):
    code = getattr(exc, "pgcode", "") or ""
    if code in {"42701", "42P07", "42710", "42P06", "42P16"}:
        return True
    message = str(exc).lower()
    return "already exists" in message or "duplicate column" in message


_RETURNING_ID_RE = re.compile(r"\s+RETURNING\s+id\s*;?\s*$", re.I)

# Tables known to key on something other than ``id``. Only consulted when no
# catalog probe is available (translate_sql called without a cursor).
_ID_LESS_TABLES = frozenset({"live_pinned_comments", "spark_of_week", "order_gifts"})


def _strip_returning_id(sql):
    """Drop a trailing ``RETURNING id``. Returns None when there is none."""
    if not sql:
        return None
    stripped = _RETURNING_ID_RE.sub("", sql)
    return stripped if stripped != sql else None


def _is_missing_id_error(exc):
    """True for PostgreSQL's 'column "id" does not exist' (SQLSTATE 42703)."""
    if getattr(exc, "pgcode", "") == "42703":
        return True
    message = str(exc).lower()
    return (
        'column "id" does not exist' in message
        or "column 'id' does not exist" in message
    )


def _insert_can_return_id(table, has_id_column=None):
    """Whether ``INSERT INTO <table> ... RETURNING id`` is safe to build.

    ``RETURNING id`` is a *read* of a column, so it fails on any table whose
    primary key is not called ``id``. ``order_gifts`` keys on ``order_id``,
    which is why every gift-wrap save died with 'column "id" does not exist'.
    Ask the catalog when a probe is available; fall back to the known list.
    """
    if has_id_column is not None:
        try:
            return bool(has_id_column(table))
        except Exception:
            return False
    return table not in _ID_LESS_TABLES


def _find_top_level_keyword(sql, keyword, start=0):
    """Index of ``keyword`` at paren depth 0 outside quotes, or -1."""
    depth = 0
    in_single = False
    in_double = False
    i = start
    n = len(sql)
    kw = keyword.upper()
    kw_len = len(kw)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            i += 1
            continue
        if depth == 0 and sql[i:i + kw_len].upper() == kw:
            before = sql[i - 1] if i > 0 else " "
            after = sql[i + kw_len] if i + kw_len < n else " "
            if not (before.isalnum() or before == "_") and not (
                after.isalnum() or after == "_"
            ):
                return i
        i += 1
    return -1


def _select_aliases(sql):
    """Map lower-cased select-list alias -> the expression it names."""
    select_idx = _find_top_level_keyword(sql, "SELECT", 0)
    if select_idx == -1:
        return {}
    start = select_idx + len("SELECT")
    from_idx = _find_top_level_keyword(sql, "FROM", start)
    if from_idx == -1:
        return {}
    aliases = {}
    for item in split_sql_list(sql[start:from_idx]):
        alias_match = re.match(
            r"^(.*?)\s+AS\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", item, re.I | re.S
        )
        if alias_match:
            aliases[alias_match.group(2).lower()] = alias_match.group(1).strip()
    return aliases


def _replace_identifiers(text, replacements):
    """Replace whole-word identifiers outside quoted strings."""
    out = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_single:
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"' and nxt == '"':
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            word = text[i:j]
            qualified = i > 0 and text[i - 1] == "."
            if not qualified and word.lower() in replacements:
                out.append("(" + replacements[word.lower()] + ")")
            else:
                out.append(word)
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def rewrite_having_aliases(sql):
    """Inline select-list aliases used inside HAVING.

    SQLite resolves ``HAVING fee_minor > 0`` against the select list, so the
    admin wallet page was written that way. PostgreSQL only accepts the
    aggregate expression itself and failed the whole route with
    ``column "fee_minor" does not exist``. Substituting the expression keeps
    one query valid on both engines.
    """
    having = re.search(r"\bHAVING\b", sql, re.I)
    if not having:
        return sql
    aliases = _select_aliases(sql)
    if not aliases:
        return sql
    end = len(sql)
    for keyword in ("ORDER BY", "LIMIT", "OFFSET", "RETURNING"):
        idx = _find_top_level_keyword(sql, keyword, having.end())
        if idx != -1:
            end = min(end, idx)
    clause = sql[having.end():end]
    rewritten = _replace_identifiers(clause, aliases)
    if rewritten == clause:
        return sql
    return sql[: having.end()] + rewritten + sql[end:]


def translate_sql(sql, return_id=False, has_id_column=None):
    """Translate SQLite SQL to PostgreSQL.

    Returns ``(translated_sql, wants_returning_id)``. ``translated_sql`` is
    ``None`` for SQLite-only statements that should be a no-op on PostgreSQL.
    """
    if not sql or not sql.strip():
        return sql, False
    stripped = sql.strip()
    upper = stripped.upper()
    # SQLite's PRAGMA table_info is how the app probes for a column before an
    # ALTER TABLE. Dropping it as a no-op made every probe report "no columns",
    # so the ALTER ran again and raised DuplicateColumn. Answer it from the
    # PostgreSQL catalog instead, with the same column names SQLite returns.
    pragma_info = re.match(
        r"^\s*PRAGMA\s+(?:table_info|table_xinfo)\s*\(\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*\)\s*;?\s*$",
        stripped,
        re.I,
    )
    if pragma_info:
        table = pragma_info.group(1).replace("'", "''")
        return (
            "SELECT (ordinal_position - 1) AS cid, column_name AS name, "
            "data_type AS type, "
            "CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull, "
            "column_default AS dflt_value, 0 AS pk "
            "FROM information_schema.columns "
            f"WHERE table_schema = current_schema() AND table_name = '{table}' "
            "ORDER BY ordinal_position",
            False,
        )
    if upper.startswith(("PRAGMA", "VACUUM", "ATTACH", "DETACH")):
        return None, False
    # SQLite accepts BEGIN IMMEDIATE / BEGIN EXCLUSIVE / BEGIN DEFERRED to grab
    # a write lock up front. PostgreSQL has no such syntax and rejects the
    # statement with a syntax error, which aborted every route that used it
    # (order cancellation was the visible one). The transaction itself is
    # already open on the connection, so the statement is a no-op here.
    if upper in {
        "BEGIN",
        "BEGIN TRANSACTION",
        "BEGIN IMMEDIATE",
        "BEGIN IMMEDIATE TRANSACTION",
        "BEGIN EXCLUSIVE",
        "BEGIN EXCLUSIVE TRANSACTION",
        "BEGIN DEFERRED",
        "BEGIN DEFERRED TRANSACTION",
        "START TRANSACTION",
    }:
        return None, False

    # DDL type translations
    sql = re.sub(
        r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "SERIAL PRIMARY KEY",
        sql,
        flags=re.I,
    )
    sql = re.sub(r"\bAUTOINCREMENT\b", "", sql, flags=re.I)
    sql = re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql, flags=re.I)
    sql = re.sub(r"\bBLOB\b", "BYTEA", sql, flags=re.I)
    sql = re.sub(r"\bDATETIME\b", "TIMESTAMP", sql, flags=re.I)

    # SQLite function translations
    sql = re.sub(
        r"strftime\s*\(\s*'%Y-%m-%d'\s*,\s*([^)]+)\)",
        r"substring(\1, 1, 10)",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"strftime\s*\(\s*'%Y-%m'\s*,\s*([^)]+)\)",
        r"substring(\1, 1, 7)",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"strftime\s*\(\s*'%Y'\s*,\s*([^)]+)\)",
        r"substring(\1, 1, 4)",
        sql,
        flags=re.I,
    )
    sql = re.sub(r"datetime\s*\(\s*'now'\s*\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
    sql = re.sub(r"date\s*\(\s*'now'\s*\)", "CURRENT_DATE", sql, flags=re.I)
    sql = re.sub(r"time\s*\(\s*'now'\s*\)", "CURRENT_TIME", sql, flags=re.I)
    sql = re.sub(r"\bIFNULL\s*\(", "COALESCE(", sql, flags=re.I)
    sql = re.sub(
        r"GROUP_CONCAT\s*\(\s*DISTINCT\s+([^)]+)\)",
        r"STRING_AGG(DISTINCT \1, ',')",
        sql,
        flags=re.I,
    )
    sql = re.sub(
        r"GROUP_CONCAT\s*\(\s*([^)]+)\)",
        r"STRING_AGG(\1, ',')",
        sql,
        flags=re.I,
    )

    # SQLite LIKE is case-insensitive for ASCII; PostgreSQL LIKE is not.
    sql = re.sub(r"\bLIKE\b", "ILIKE", sql, flags=re.I)

    # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
    if re.search(r"\bINSERT\s+OR\s+IGNORE\b", sql, flags=re.I):
        sql = re.sub(
            r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", sql, flags=re.I
        )
        if re.search(r"\bRETURNING\b", sql, flags=re.I):
            sql = re.sub(
                r"\bRETURNING\b",
                "ON CONFLICT DO NOTHING RETURNING",
                sql,
                count=1,
                flags=re.I,
            )
        else:
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

    # INSERT OR REPLACE -> upsert (live_viewers has a known unique key)
    if re.search(r"\bINSERT\s+OR\s+REPLACE\b", sql, flags=re.I):
        sql = re.sub(
            r"\bINSERT\s+OR\s+REPLACE\s+INTO\s+live_viewers\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)",
            lambda m: (
                f"INSERT INTO live_viewers ({m.group(1)}) VALUES ({m.group(2)}) "
                "ON CONFLICT (live_session_id, uid) DO UPDATE "
                "SET last_seen = EXCLUDED.last_seen"
            ),
            sql,
            flags=re.I,
        )

    # lastrowid support: append RETURNING id to plain INSERTs.
    wants_id = False
    if (
        return_id
        and re.match(r"^\s*INSERT\s+INTO\b", sql, flags=re.I)
        and not re.search(r"\bRETURNING\b", sql, flags=re.I)
    ):
        table_match = re.match(
            r"^\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", sql, flags=re.I
        )
        table = table_match.group(1).lower() if table_match else ""
        # ``RETURNING id`` is a read of a column, so it fails on any table
        # whose primary key is not called ``id``. order_gifts keys on
        # order_id, and the gift-wrap save failed with 'column "id" does not
        # exist' on every attempt. Ask the catalog instead of maintaining a
        # blocklist that every new table has to be added to.
        if table and _insert_can_return_id(table, has_id_column):
            sql = sql.rstrip().rstrip(";") + " RETURNING id"
            wants_id = True

    # SQLite resolves select-list aliases inside HAVING; PostgreSQL does not.
    sql = rewrite_having_aliases(sql)

    sql = escape_percent(sql)
    sql = translate_placeholders(sql)
    return sql, wants_id


class PgCursor:
    """sqlite3.Cursor-compatible wrapper around a psycopg2 cursor."""

    def __init__(self, connection, cursor_factory=None):
        self._conn = connection
        self._cur = connection._raw.cursor(cursor_factory=cursor_factory)
        self._lastrowid = None
        self._want_lastrowid = True

    @property
    def description(self):
        return self._cur.description

    @property
    def rowcount(self):
        return self._cur.rowcount

    @property
    def lastrowid(self):
        return self._lastrowid

    def _guarded(self, method, sql, params):
        """Run one statement without poisoning the surrounding transaction.

        PostgreSQL aborts the whole transaction after any failed statement.
        The app deliberately catches some errors (for example a duplicate
        ``ALTER TABLE ... ADD COLUMN``) and keeps going, so each statement runs
        inside a savepoint. A failure rolls back to that savepoint and is then
        re-raised for the caller's existing ``except`` handling.
        """
        raw = self._conn._raw
        if raw.autocommit:
            method(sql, params)
            return
        try:
            if (
                psycopg2 is not None
                and raw.get_transaction_status()
                == psycopg2.extensions.TRANSACTION_STATUS_INERROR
            ):
                raw.rollback()
        except Exception:
            pass
        savepoint = raw.cursor()
        try:
            savepoint.execute("SAVEPOINT bizhub_stmt")
            try:
                method(sql, params)
            except Exception:
                try:
                    savepoint.execute("ROLLBACK TO SAVEPOINT bizhub_stmt")
                    savepoint.execute("RELEASE SAVEPOINT bizhub_stmt")
                except Exception:
                    try:
                        raw.rollback()
                    except Exception:
                        pass
                raise
            savepoint.execute("RELEASE SAVEPOINT bizhub_stmt")
        finally:
            try:
                savepoint.close()
            except Exception:
                pass

    def execute(self, sql, params=()):
        translated, wants_id = translate_sql(
            sql,
            return_id=self._want_lastrowid,
            has_id_column=self._table_has_id_column,
        )
        if translated is None:
            self._lastrowid = None
            return self
        is_create_table = bool(
            re.match(r"^\s*CREATE\s+TABLE\b", translated, re.I)
        )
        table_name = ""
        if is_create_table:
            match = re.match(
                r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
                r"([A-Za-z_][A-Za-z0-9_]*)",
                translated,
                re.I,
            )
            table_name = match.group(1) if match else ""
            if table_name:
                # A table created now was not in the catalog when an earlier
                # probe ran, so drop whatever that probe cached.
                self._conn._id_column_cache.pop(table_name.lower(), None)
            if table_name and not self._table_exists(table_name):
                translated, fks = strip_foreign_keys(translated)
                for fk in fks:
                    self._conn._deferred_fks.append((table_name, fk))
        try:
            self._guarded(self._cur.execute, translated, params)
        except Exception as exc:
            # Safety net for a table the probe could not see: created after the
            # cache was filled, or probed while the transaction was aborted.
            # The INSERT itself is valid — only the read-back is not — so drop
            # RETURNING id and retry once instead of failing the checkout.
            retry_sql = _strip_returning_id(translated) if wants_id else None
            if retry_sql and _is_missing_id_error(exc):
                self._forget_id_column(translated)
                self._guarded(self._cur.execute, retry_sql, params)
                wants_id = False
            else:
                self._raise_compat(exc)
        self._lastrowid = None
        if wants_id:
            try:
                row = self._cur.fetchone()
            except Exception:
                row = None
            if row:
                self._lastrowid = row.get("id") if isinstance(row, dict) else row[0]
        if is_create_table and not self._conn._defer_fk_flush:
            self._conn.flush_deferred_foreign_keys()
        return self

    def _table_has_id_column(self, table):
        """True when ``table`` really has an ``id`` column.

        Cached on the connection: the answer cannot change while the process
        runs, and the checkout path asks on every order. A probe that fails
        (aborted transaction, missing catalog) answers True so the INSERT is
        attempted as before; ``execute`` then strips RETURNING id and retries.
        """
        key = str(table or "").strip().strip('"').lower()
        if not key:
            return False
        cache = self._conn._id_column_cache
        if key in cache:
            return cache[key]
        has = True
        cur = None
        try:
            cur = self._conn._raw.cursor()
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = %s AND column_name = 'id' "
                "AND table_schema = ANY (current_schemas(false)) LIMIT 1",
                (key.split(".")[-1],),
            )
            has = cur.fetchone() is not None
        except Exception:
            has = True
        finally:
            try:
                if cur is not None:
                    cur.close()
            except Exception:
                pass
        cache[key] = has
        return has

    def _forget_id_column(self, sql):
        """Remember that the table in ``sql`` has no id column."""
        match = re.match(
            r"^\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", sql or "", re.I
        )
        if match:
            self._conn._id_column_cache[match.group(1).lower()] = False

    def executemany(self, sql, seq_of_params):
        translated, _ = translate_sql(sql, return_id=False)
        if translated is None:
            return self
        try:
            self._guarded(self._cur.executemany, translated, seq_of_params)
        except Exception as exc:
            self._raise_compat(exc)
        return self

    def fetchone(self):
        return _row_from_cursor(self._cur, self._cur.fetchone())

    def fetchall(self):
        return [_row_from_cursor(self._cur, row) for row in self._cur.fetchall()]

    def fetchmany(self, size=None):
        rows = (
            self._cur.fetchmany(size)
            if size is not None
            else self._cur.fetchmany()
        )
        return [_row_from_cursor(self._cur, row) for row in rows]

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass

    def _table_exists(self, table_name):
        try:
            cur = self._raw_cursor()
            cur.execute("SELECT to_regclass(%s)", (table_name,))
            row = cur.fetchone()
            cur.close()
            return bool(row and row[0])
        except Exception:
            return False

    def _raw_cursor(self):
        return self._conn._raw.cursor()

    def _raise_compat(self, exc):
        if psycopg2 is None:
            raise
        if isinstance(exc, psycopg2.IntegrityError):
            raise PgIntegrityError(str(exc)) from exc
        if isinstance(exc, psycopg2.OperationalError):
            raise PgOperationalError(str(exc)) from exc
        if isinstance(exc, psycopg2.ProgrammingError):
            if _is_duplicate_error(exc):
                raise PgOperationalError(str(exc)) from exc
            raise
        raise


class PgConnection:
    """sqlite3.Connection-compatible wrapper around a psycopg2 connection."""

    is_postgres = True

    def __init__(self, raw):
        self._raw = raw
        self._raw.autocommit = False
        self._deferred_fks = []
        self._defer_fk_flush = False
        # table name -> does it really have an `id` column. Filled lazily by
        # PgCursor._table_has_id_column and shared by every cursor on this
        # connection, so the checkout path probes each table once.
        self._id_column_cache = {}

    @property
    def autocommit(self):
        return self._raw.autocommit

    @autocommit.setter
    def autocommit(self, value):
        self._raw.autocommit = bool(value)

    @property
    def closed(self):
        return bool(getattr(self._raw, "closed", 0))

    def cursor(self, cursor_factory=None):
        return PgCursor(self, cursor_factory=cursor_factory)

    def execute(self, sql, params=()):
        return self.cursor().execute(sql, params)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass

    def flush_deferred_foreign_keys(self):
        """Add foreign keys whose referenced table now exists.

        Each attempt runs inside a savepoint. A foreign key that still points
        at a missing table must not roll back the tables created earlier in
        ``init_db`` — that is what left ``live_sessions`` missing on Postgres.

        Connections handed out by ``query_db`` run in autocommit mode, where
        PostgreSQL rejects ``SAVEPOINT`` ("SAVEPOINT can only be used in
        transaction blocks"). There every ALTER is already its own transaction,
        so it is executed directly instead of inside a savepoint.
        """
        if not self._deferred_fks:
            return
        autocommit = bool(getattr(self._raw, "autocommit", False))
        remaining = []
        for table, fk in self._deferred_fks:
            if autocommit:
                cur = None
                try:
                    cur = self._raw.cursor()
                    cur.execute(f"ALTER TABLE {table} ADD {fk}")
                except Exception as exc:
                    message = str(exc).lower()
                    if "already exists" in message or "duplicate" in message:
                        continue
                    if "does not exist" in message or "undefined" in message:
                        remaining.append((table, fk))
                        continue
                    logger.warning(
                        "Could not add foreign key on %s (%s): %s", table, fk, exc
                    )
                finally:
                    try:
                        if cur is not None:
                            cur.close()
                    except Exception:
                        pass
                continue
            cur = None
            savepoint = None
            try:
                if (
                    psycopg2 is not None
                    and self._raw.get_transaction_status()
                    == psycopg2.extensions.TRANSACTION_STATUS_INERROR
                ):
                    self._raw.rollback()
                savepoint = self._raw.cursor()
                savepoint.execute("SAVEPOINT bizhub_fk")
                cur = self._raw.cursor()
                cur.execute(f"ALTER TABLE {table} ADD {fk}")
                savepoint.execute("RELEASE SAVEPOINT bizhub_fk")
                self._raw.commit()
            except Exception as exc:
                try:
                    if savepoint is not None:
                        savepoint.execute("ROLLBACK TO SAVEPOINT bizhub_fk")
                        savepoint.execute("RELEASE SAVEPOINT bizhub_fk")
                except Exception:
                    try:
                        self._raw.rollback()
                    except Exception:
                        pass
                message = str(exc).lower()
                if "already exists" in message or "duplicate" in message:
                    continue
                if "does not exist" in message or "undefined" in message:
                    remaining.append((table, fk))
                    continue
                logger.warning(
                    "Could not add foreign key on %s (%s): %s", table, fk, exc
                )
            finally:
                for cursor in (cur, savepoint):
                    try:
                        if cursor is not None:
                            cursor.close()
                    except Exception:
                        pass
        self._deferred_fks = remaining

    def __getattr__(self, name):
        return getattr(self._raw, name)


def is_postgres_conn(conn):
    return isinstance(conn, PgConnection) or bool(
        getattr(conn, "is_postgres", False)
    )


def is_postgres_url():
    url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRESQL_URL")
        or ""
    )
    return url.startswith(("postgres://", "postgresql://"))


def sqlite_path():
    persistent_dir = (
        os.environ.get("BIZHUB_DATA_DIR")
        or os.environ.get("RENDER_DATA_DIR")
        or ""
    )
    if persistent_dir and os.path.isdir(persistent_dir):
        return os.path.join(persistent_dir, "marketplace.db")
    if os.path.isdir("/data"):
        return "/data/marketplace.db"
    if os.path.isdir("/opt/render/project/src/data"):
        return "/opt/render/project/src/data/marketplace.db"
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "marketplace.db")


def connect_from_env(sqlite_db_path=None):
    """Open PostgreSQL when DATABASE_URL is set, otherwise SQLite."""
    url = (
        os.environ.get("DATABASE_URL")
        or os.environ.get("POSTGRES_URL")
        or os.environ.get("POSTGRESQL_URL")
        or ""
    )
    if url.startswith(("postgres://", "postgresql://")):
        if not PSYCOPG2_AVAILABLE:
            raise RuntimeError(
                "DATABASE_URL is set but psycopg2 is not installed. "
                "Run: pip install psycopg2-binary"
            )
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        kwargs = {
            "connect_timeout": int(os.environ.get("PGCONNECT_TIMEOUT", "10"))
        }
        if "sslmode=" not in url:
            host = (urlparse(url).hostname or "").lower()
            default_ssl = (
                "disable"
                if host in {"localhost", "127.0.0.1", "::1"}
                else "require"
            )
            kwargs["sslmode"] = os.environ.get("PGSSLMODE", default_ssl)
        raw = psycopg2.connect(url, **kwargs)
        raw.autocommit = False
        return PgConnection(raw)

    path = sqlite_db_path or sqlite_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except Exception:
        pass
    conn = sqlite3.connect(path, timeout=60, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-64000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA mmap_size=268435456")
    except sqlite3.OperationalError:
        pass
    return conn