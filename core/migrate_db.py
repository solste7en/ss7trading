"""
migrate_db.py — trades.db schema migration manager
----------------------------------------------------
Tracks applied migrations in a `schema_migrations` table and applies any
pending ones in version order.

Usage (from project root):
  python3 -m core.migrate_db          # apply all pending migrations (safe to re-run)
  python3 -m core.migrate_db --check  # report pending migrations without applying

Import API (used by sync_trades.py):
  from core.migrate_db import get_pending_migrations, apply_migrations
"""

import argparse
import sqlite3
import sys

from core.config import DB_PATH

# ── Canonical schema (single source of truth) ─────────────────────────────────
# Used by tests (via import) and documents the expected table shape.

TRANSACTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date    TEXT,
    action        TEXT,
    category      TEXT,
    symbol        TEXT,
    underlying    TEXT,
    description   TEXT,
    quantity      REAL,
    price         REAL,
    fees          REAL,
    amount        REAL,
    is_option     INTEGER DEFAULT 0,
    option_type   TEXT,
    option_strike REAL,
    option_expiry TEXT,
    imported_at   TEXT DEFAULT (datetime('now')),
    is_from_option_event INTEGER DEFAULT 0,
    linked_option_id      INTEGER,
    linked_option_action  TEXT,
    activity_id   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tx_date        ON transactions(trade_date);
CREATE INDEX IF NOT EXISTS idx_tx_underlying  ON transactions(underlying);
CREATE INDEX IF NOT EXISTS idx_tx_category    ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_tx_activity_id ON transactions(activity_id);
"""

# Canonical realized_gains shape. Historical trades.db files already have this
# table from the original CSV import; migration 003 creates it on fresh DBs
# and adds imported_at when an older copy of the table is missing that column.
REALIZED_GAINS_SCHEMA = """
CREATE TABLE IF NOT EXISTS realized_gains (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol          TEXT,
    underlying      TEXT,
    name            TEXT,
    closed_date     TEXT,
    quantity        REAL,
    closing_price   REAL,
    cb_method       TEXT,
    proceeds        REAL,
    cost_basis      REAL,
    total_gl_amt    REAL,
    total_gl_pct    REAL,
    lt_gl_amt       REAL,
    lt_gl_pct       REAL,
    st_gl_amt       REAL,
    st_gl_pct       REAL,
    wash_sale       INTEGER,
    disallowed_loss REAL,
    is_option       INTEGER DEFAULT 0,
    option_type     TEXT,
    option_strike   REAL,
    option_expiry   TEXT,
    imported_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_rg_closed_date ON realized_gains(closed_date);
CREATE INDEX IF NOT EXISTS idx_rg_underlying  ON realized_gains(underlying);
"""

# ── migration registry ────────────────────────────────────────────────────────
# Each entry: (version_str, description, list_of_sql_statements)
# Keep sorted by version. Use zero-padded integers so ordering is unambiguous.
# Always add new migrations at the END — never edit existing entries.

MIGRATIONS: list[tuple[str, str, list[str]]] = [
    (
        "001",
        "Add activity_id column to transactions for Schwab dedup",
        [
            "ALTER TABLE transactions ADD COLUMN activity_id INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_tx_activity_id ON transactions(activity_id)",
        ],
    ),
    (
        "002",
        "Add earnings_cache table for persistent per-symbol TTL caching",
        [
            """CREATE TABLE IF NOT EXISTS earnings_cache (
                symbol        TEXT PRIMARY KEY,
                earnings_date TEXT,
                fetched_at    REAL NOT NULL
            )""",
        ],
    ),
    (
        "003",
        "Create realized_gains table for Schwab portal Realized G/L CSV imports",
        [
            """CREATE TABLE IF NOT EXISTS realized_gains (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol          TEXT,
                underlying      TEXT,
                name            TEXT,
                closed_date     TEXT,
                quantity        REAL,
                closing_price   REAL,
                cb_method       TEXT,
                proceeds        REAL,
                cost_basis      REAL,
                total_gl_amt    REAL,
                total_gl_pct    REAL,
                lt_gl_amt       REAL,
                lt_gl_pct       REAL,
                st_gl_amt       REAL,
                st_gl_pct       REAL,
                wash_sale       INTEGER,
                disallowed_loss REAL,
                is_option       INTEGER DEFAULT 0,
                option_type     TEXT,
                option_strike   REAL,
                option_expiry   TEXT,
                imported_at     TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_rg_closed_date ON realized_gains(closed_date)",
            "CREATE INDEX IF NOT EXISTS idx_rg_underlying ON realized_gains(underlying)",
            "ALTER TABLE realized_gains ADD COLUMN imported_at TEXT",
        ],
    ),
]

# ── internal helpers ──────────────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ensure_base_schema(conn: sqlite3.Connection) -> None:
    """Create the transactions and realized_gains tables if they don't exist yet."""
    conn.executescript(TRANSACTIONS_SCHEMA)
    conn.executescript(REALIZED_GAINS_SCHEMA)
    conn.commit()


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     TEXT PRIMARY KEY,
            description TEXT,
            applied_at  TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()


def _applied_versions(conn: sqlite3.Connection) -> set[str]:
    cur = conn.execute("SELECT version FROM schema_migrations")
    return {row[0] for row in cur.fetchall()}


# ── public API ────────────────────────────────────────────────────────────────

def get_pending_migrations(conn: sqlite3.Connection | None = None) -> list[tuple[str, str]]:
    """
    Return a list of (version, description) for migrations that have not yet
    been applied to the database.  Pass an open connection or one will be
    opened and closed internally.
    """
    close_after = conn is None
    if conn is None:
        conn = _connect()
    try:
        _ensure_base_schema(conn)
        _ensure_migrations_table(conn)
        applied = _applied_versions(conn)
        return [
            (ver, desc)
            for ver, desc, _ in MIGRATIONS
            if ver not in applied
        ]
    finally:
        if close_after:
            conn.close()


def apply_migrations(conn: sqlite3.Connection | None = None, verbose: bool = True) -> int:
    """
    Apply all pending migrations in version order.  Returns the number of
    migrations that were applied.
    """
    close_after = conn is None
    if conn is None:
        conn = _connect()
    try:
        _ensure_base_schema(conn)
        _ensure_migrations_table(conn)
        applied = _applied_versions(conn)
        count = 0
        for ver, desc, statements in MIGRATIONS:
            if ver in applied:
                continue
            if verbose:
                print(f"  Applying migration {ver}: {desc} ...", end=" ", flush=True)
            try:
                for sql in statements:
                    try:
                        conn.execute(sql)
                    except sqlite3.OperationalError as col_err:
                        if "duplicate column" in str(col_err).lower():
                            continue
                        raise
                conn.execute(
                    "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                    (ver, desc),
                )
                conn.commit()
                count += 1
                if verbose:
                    print("OK")
            except Exception as exc:
                conn.rollback()
                print(f"FAILED\n  ERROR: {exc}")
                sys.exit(1)
        return count
    finally:
        if close_after:
            conn.close()


# ── CLI entry point ───────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Apply pending schema migrations to trades.db"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report pending migrations without applying them (exits 1 if any are pending)",
    )
    args = parser.parse_args()

    conn = _connect()
    pending = get_pending_migrations(conn)

    if not pending:
        print("trades.db schema is up to date — no migrations needed.")
        conn.close()
        sys.exit(0)

    if args.check:
        print(f"trades.db has {len(pending)} pending migration(s):")
        for ver, desc in pending:
            print(f"  [{ver}] {desc}")
        print("\nRun `python3 -m core.migrate_db` (from project root) to apply them.")
        conn.close()
        sys.exit(1)

    print(f"Applying {len(pending)} pending migration(s) to {DB_PATH}:")
    applied = apply_migrations(conn, verbose=True)
    conn.close()
    print(f"\nDone — {applied} migration(s) applied. trades.db is now up to date.")


if __name__ == "__main__":
    main()
