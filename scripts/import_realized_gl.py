#!/usr/bin/env python3
"""
import_realized_gl.py — Import a Schwab Realized Gain/Loss CSV into trades.db

Parses a portal Realized G/L export and replaces `realized_gains` rows whose
`closed_date` falls inside the CSV's date range. Re-running the same file is
idempotent for that range. Rows outside the range are left untouched.

Run from repo root:
  ./venv/bin/python scripts/import_realized_gl.py path/to/realized.csv
  ./venv/bin/python scripts/import_realized_gl.py path/to/realized.csv --db /path/to/trades.db
"""

from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Schwab CSV option symbols look like: 'NVDA 03/27/2026 177.50 P'
OPT_RE = re.compile(r"^([A-Z0-9./-]+)\s+(\d{2}/\d{2}/\d{4})\s+([\d.]+)\s+([CP])$")

# Columns written by this importer. Must stay aligned with realized_gains
# (see core.migrate_db.REALIZED_GAINS_SCHEMA and core.db.get_realized_gains).
INSERT_COLUMNS = (
    "symbol",
    "underlying",
    "name",
    "closed_date",
    "quantity",
    "closing_price",
    "cb_method",
    "proceeds",
    "cost_basis",
    "total_gl_amt",
    "total_gl_pct",
    "lt_gl_amt",
    "lt_gl_pct",
    "st_gl_amt",
    "st_gl_pct",
    "wash_sale",
    "disallowed_loss",
    "is_option",
    "option_type",
    "option_strike",
    "option_expiry",
    "imported_at",
)

_INSERT_SQL = (
    "INSERT INTO realized_gains ("
    + ", ".join(INSERT_COLUMNS)
    + ") VALUES ("
    + ", ".join("?" for _ in INSERT_COLUMNS)
    + ")"
)

_HEADER_PREFIXES = (
    '"Symbol","Name","Closed Date"',
    "Symbol,Name,Closed Date",
)


def parse_num(val):
    """Parse a Schwab numeric cell. Returns float or None."""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("--", "N/A"):
        return None
    s = s.replace("$", "").replace(",", "").replace("%", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(val):
    """Parse MM/DD/YYYY (optional trailing time) to ISO YYYY-MM-DD, or None."""
    if not val:
        return None
    s = str(val).strip().split(" ")[0]
    try:
        return datetime.strptime(s, "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def parse_symbol(sym):
    """
    Split a Realized G/L symbol into equity vs option fields.

    Returns (underlying, is_option, option_type, option_strike, option_expiry).
    Equity rows keep the raw symbol as underlying and leave option fields None.
    """
    sym = (sym or "").strip()
    m = OPT_RE.match(sym)
    if m:
        underlying, exp_str, strike_str, cp = m.groups()
        exp_iso = datetime.strptime(exp_str, "%m/%d/%Y").strftime("%Y-%m-%d")
        return underlying, 1, ("CALL" if cp == "C" else "PUT"), float(strike_str), exp_iso
    return sym, 0, None, None, None


def parse_wash_sale(val) -> int:
    """Return 1 when the Wash Sale? cell is yes/true/1, otherwise 0."""
    wash_str = (val or "").strip().lower()
    return 1 if wash_str in ("yes", "true", "1") else 0


def _find_header_idx(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        stripped = line.lstrip("\ufeff")
        if stripped.startswith(_HEADER_PREFIXES):
            return i
    return None


def parse_csv_rows(csv_path) -> list[tuple]:
    """
    Parse a Schwab Realized G/L CSV into INSERT_COLUMNS tuples.

    Skips preamble lines, blank symbols, Total rows, and rows without a
    parseable Closed Date. Raises ValueError if the header is missing or
    no valid data rows remain.
    """
    csv_path = Path(csv_path)
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        lines = f.readlines()

    header_idx = _find_header_idx(lines)
    if header_idx is None:
        raise ValueError("Could not find Schwab Realized G/L CSV header row")

    imported_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    reader = csv.DictReader(lines[header_idx:])
    rows: list[tuple] = []
    for r in reader:
        if r is None:
            continue
        sym = (r.get("Symbol") or "").strip()
        closed = parse_date(r.get("Closed Date"))
        if not sym or sym.lower() == "total" or not closed:
            continue
        underlying, is_opt, opt_type, opt_strike, opt_exp = parse_symbol(sym)
        rows.append((
            sym,
            underlying,
            (r.get("Name") or "").strip(),
            closed,
            parse_num(r.get("Quantity")),
            parse_num(r.get("Closing Price")),
            (r.get("Cost Basis Method") or "").strip(),
            parse_num(r.get("Proceeds")),
            parse_num(r.get("Cost Basis (CB)")),
            parse_num(r.get("Total Gain/Loss ($)")),
            parse_num(r.get("Total Gain/Loss (%)")),
            parse_num(r.get("Long Term (LT) Gain/Loss ($)")),
            parse_num(r.get("Long Term (LT) Gain/Loss (%)")),
            parse_num(r.get("Short Term (ST) Gain/Loss ($)")),
            parse_num(r.get("Short Term (ST) Gain/Loss (%)")),
            parse_wash_sale(r.get("Wash Sale?")),
            parse_num(r.get("Disallowed Loss")),
            is_opt,
            opt_type,
            opt_strike,
            opt_exp,
            imported_at,
        ))

    if not rows:
        raise ValueError("No valid data rows parsed from CSV")
    return rows


def _connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _require_realized_gains_table(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='realized_gains'"
    ).fetchone()
    if not row:
        raise ValueError("table realized_gains not found")


def _print_summary(conn: sqlite3.Connection, db_path, min_d: str, max_d: str,
                   deleted: int, inserted: int, before_total: int, after_total: int) -> None:
    print(f"DB: {db_path}")
    print(
        f"Date range replaced: {min_d} to {max_d} | Deleted: {deleted} | "
        f"Inserted: {inserted} | Total rows: {before_total} -> {after_total}"
    )
    print("\nCounts by year:")
    for yr, cnt, gl, dis in conn.execute(
        """
        SELECT substr(closed_date,1,4), COUNT(*), ROUND(SUM(total_gl_amt),2),
               ROUND(SUM(COALESCE(disallowed_loss,0)),2)
        FROM realized_gains GROUP BY 1 ORDER BY 1
        """
    ):
        gl = gl or 0.0
        dis = dis or 0.0
        print(f"  {yr}: {cnt} lots | Net G/L: ${gl:+,.2f} | Disallowed wash-sale: ${dis:,.2f}")

    years = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT substr(closed_date,1,4) FROM realized_gains "
            "WHERE closed_date >= ? AND closed_date <= ? ORDER BY 1",
            (min_d, max_d),
        )
    ]
    for year in years:
        print(f"\n{year} Breakdown (equity vs option):")
        for is_o, cnt, gl, st, lt, ws, dis in conn.execute(
            """
            SELECT is_option, COUNT(*), ROUND(SUM(total_gl_amt),2),
                   ROUND(SUM(COALESCE(st_gl_amt,0)),2),
                   ROUND(SUM(COALESCE(lt_gl_amt,0)),2), SUM(wash_sale),
                   ROUND(SUM(COALESCE(disallowed_loss,0)),2)
            FROM realized_gains WHERE substr(closed_date,1,4)=? GROUP BY is_option
            """,
            (year,),
        ):
            lbl = "Options" if is_o else "Equity "
            gl = gl or 0.0
            st = st or 0.0
            lt = lt or 0.0
            ws = ws or 0
            dis = dis or 0.0
            print(
                f"  {lbl}: {cnt} lots | Net: ${gl:+,.2f} (ST: ${st:+,.2f}, LT: ${lt:+,.2f}) | "
                f"Wash lots: {ws} (${dis:,.2f})"
            )
        print(f"\n{year} Top 8 Winners:")
        for u, cnt, gl in conn.execute(
            """
            SELECT underlying, COUNT(*), ROUND(SUM(total_gl_amt),2)
            FROM realized_gains WHERE substr(closed_date,1,4)=?
            GROUP BY underlying ORDER BY SUM(total_gl_amt) DESC LIMIT 8
            """,
            (year,),
        ):
            print(f"  {(u or ''):6s} {cnt:3d} lots  ${(gl or 0):+11,.2f}")
        print(f"\n{year} Top 8 Losers:")
        for u, cnt, gl in conn.execute(
            """
            SELECT underlying, COUNT(*), ROUND(SUM(total_gl_amt),2)
            FROM realized_gains WHERE substr(closed_date,1,4)=?
            GROUP BY underlying ORDER BY SUM(total_gl_amt) ASC LIMIT 8
            """,
            (year,),
        ):
            print(f"  {(u or ''):6s} {cnt:3d} lots  ${(gl or 0):+11,.2f}")


def import_csv(db_path, csv_path, *, verbose: bool = True) -> dict:
    """
    Parse *csv_path* and atomically replace realized_gains rows in the CSV's
    closed_date range. Rolls back on error and always closes the connection.

    Returns a dict with deleted/inserted counts and the replaced date range.
    """
    rows = parse_csv_rows(csv_path)
    min_d = min(r[3] for r in rows)
    max_d = max(r[3] for r in rows)

    conn = _connect(db_path)
    try:
        _require_realized_gains_table(conn)
        before_total = conn.execute("SELECT COUNT(*) FROM realized_gains").fetchone()[0]
        try:
            deleted = conn.execute(
                "DELETE FROM realized_gains WHERE closed_date >= ? AND closed_date <= ?",
                (min_d, max_d),
            ).rowcount
            conn.executemany(_INSERT_SQL, rows)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        after_total = conn.execute("SELECT COUNT(*) FROM realized_gains").fetchone()[0]
        result = {
            "db_path": str(db_path),
            "min_date": min_d,
            "max_date": max_d,
            "deleted": deleted,
            "inserted": len(rows),
            "before_total": before_total,
            "after_total": after_total,
        }
        if verbose:
            _print_summary(
                conn, db_path, min_d, max_d, deleted, len(rows), before_total, after_total
            )
        return result
    finally:
        conn.close()


def resolve_db_path(cli_db) -> Path:
    """Return --db when given, otherwise core.config.DB_PATH."""
    if cli_db:
        return Path(cli_db)
    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))
    from core.config import DB_PATH  # noqa: E402

    return Path(DB_PATH)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import a Schwab Realized Gain/Loss CSV into trades.db"
    )
    parser.add_argument("csv", type=Path, help="Path to the Schwab Realized G/L CSV export")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to trades.db (default: core.config.DB_PATH)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    csv_path = args.csv
    if not csv_path.exists():
        print(f"ERROR: CSV not found: {csv_path}", file=sys.stderr)
        return 1

    db_path = resolve_db_path(args.db)
    if not db_path.exists():
        print(f"ERROR: database not found: {db_path}", file=sys.stderr)
        return 1

    try:
        import_csv(db_path, csv_path)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
