#!/usr/bin/env python3
"""Copy a BizHub SQLite database into PostgreSQL.

Usage:
    export DATABASE_URL=postgresql://user:pass@host:5432/bizhub
    python migrate_sqlite_to_postgres.py
    python migrate_sqlite_to_postgres.py --sqlite /data/marketplace.db
    python migrate_sqlite_to_postgres.py --dry-run

The script is idempotent: existing rows are skipped with ON CONFLICT DO NOTHING.
Foreign keys are added only after every table and row has been copied, so the
existing SQLite table order (delivery_requests before delivery_services) works.
"""

import argparse
import os
import sqlite3
import sys

import db_compat


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sqlite", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not db_compat.is_postgres_url():
        print("DATABASE_URL is not set to a PostgreSQL URL.", file=sys.stderr)
        return 1
    if not db_compat.PSYCOPG2_AVAILABLE:
        print(
            "psycopg2 is not installed. Run: pip install psycopg2-binary",
            file=sys.stderr,
        )
        return 1

    sqlite_path = args.sqlite or db_compat.sqlite_path()
    if not os.path.exists(sqlite_path):
        print(f"SQLite database not found: {sqlite_path}", file=sys.stderr)
        return 1

    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    dst = db_compat.connect_from_env()

    tables = [
        row[0]
        for row in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    indexes = [
        row[0]
        for row in src.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]

    print(f"Source: {sqlite_path}")
    print("Target: PostgreSQL")
    print(f"Tables: {len(tables)}")

    if args.dry_run:
        for name in tables:
            count = src.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            print(f"  {name}: {count} rows")
        return 0

    # Keep foreign keys out of the way until every table and row is present.
    dst._defer_fk_flush = True

    # 1. Create tables. db_compat translates AUTOINCREMENT/REAL and defers FKs.
    for name in tables:
        row = src.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        if not row or not row[0]:
            continue
        try:
            dst.execute(row[0])
            dst.commit()
            print(f"  schema ok: {name}")
        except Exception as exc:
            dst.rollback()
            print(f"  schema FAILED: {name}: {exc}", file=sys.stderr)

    # 2. Create indexes.
    for sql in indexes:
        try:
            dst.execute(sql)
            dst.commit()
        except Exception as exc:
            dst.rollback()
            print(f"  index skipped: {exc}", file=sys.stderr)

    # 3. Copy rows.
    total = 0
    for name in tables:
        rows = src.execute(f'SELECT * FROM "{name}"').fetchall()
        if not rows:
            print(f"  {name}: 0 rows")
            continue
        columns = [
            d[0]
            for d in src.execute(f'SELECT * FROM "{name}" LIMIT 0').description
        ]
        placeholders = ", ".join(["?"] * len(columns))
        column_sql = ", ".join(f'"{c}"' for c in columns)
        insert_sql = (
            f'INSERT INTO "{name}" ({column_sql}) VALUES ({placeholders}) '
            "ON CONFLICT DO NOTHING"
        )
        copied = 0
        for row in rows:
            try:
                dst.execute(insert_sql, tuple(row))
                copied += 1
            except Exception as exc:
                dst.rollback()
                print(f"  row skipped in {name}: {exc}", file=sys.stderr)
        dst.commit()
        total += copied
        print(f"  {name}: {copied}/{len(rows)} rows")

    # 4. Reset SERIAL sequences so new inserts do not collide with copied ids.
    for name in tables:
        try:
            dst.execute(
                f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM \"{name}\"), 1), "
                f"(SELECT MAX(id) FROM \"{name}\") IS NOT NULL)"
            )
            dst.commit()
        except Exception:
            dst.rollback()

    # 5. Add the foreign keys that were waiting on later tables.
    dst._defer_fk_flush = False
    dst.flush_deferred_foreign_keys()
    dst.commit()

    print(f"Done. Copied {total} rows.")
    src.close()
    dst.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
