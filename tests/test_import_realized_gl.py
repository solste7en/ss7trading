"""Tests for scripts/import_realized_gl.py — parsing and realized_gains import."""
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.migrate_db import REALIZED_GAINS_SCHEMA

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "import_realized_gl.py"
_SPEC = importlib.util.spec_from_file_location("import_realized_gl", _SCRIPT)
igl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(igl)

CSV_HEADER = (
    '"Symbol","Name","Closed Date","Quantity","Closing Price","Cost Basis Method",'
    '"Proceeds","Cost Basis (CB)","Total Gain/Loss ($)","Total Gain/Loss (%)",'
    '"Long Term (LT) Gain/Loss ($)","Long Term (LT) Gain/Loss (%)",'
    '"Short Term (ST) Gain/Loss ($)","Short Term (ST) Gain/Loss (%)",'
    '"Wash Sale?","Disallowed Loss"'
)


def _csv_row(
    symbol="NVDA",
    name="NVIDIA CORP",
    closed="01/15/2026",
    qty="10",
    price="$100.00",
    method="FIFO",
    proceeds="$1,000.00",
    cost="$800.00",
    gl="$200.00",
    gl_pct="25%",
    lt_gl="",
    lt_pct="",
    st_gl="$200.00",
    st_pct="25%",
    wash="No",
    disallowed="",
):
    cells = [
        symbol, name, closed, qty, price, method, proceeds, cost, gl, gl_pct,
        lt_gl, lt_pct, st_gl, st_pct, wash, disallowed,
    ]
    return ",".join(f'"{c}"' for c in cells)


def _write_csv(path: Path, rows: list[str], *, preamble: str = "", bom: bool = False,
               header: str = CSV_HEADER, unquoted_header: bool = False) -> Path:
    hdr = header
    if unquoted_header:
        hdr = "Symbol,Name,Closed Date,Quantity,Closing Price,Cost Basis Method,Proceeds,Cost Basis (CB),Total Gain/Loss ($),Total Gain/Loss (%),Long Term (LT) Gain/Loss ($),Long Term (LT) Gain/Loss (%),Short Term (ST) Gain/Loss ($),Short Term (ST) Gain/Loss (%),Wash Sale?,Disallowed Loss"
    body = preamble + hdr + "\n" + "\n".join(rows) + "\n"
    data = body.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path


def _make_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(REALIZED_GAINS_SCHEMA)
    conn.commit()
    conn.close()
    return path


def _fetch_all(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM realized_gains ORDER BY id").fetchall()
    conn.close()
    return rows


# ── parse_num ─────────────────────────────────────────────────────────────────

class TestParseNum:
    def test_none(self):
        assert igl.parse_num(None) is None

    def test_plain(self):
        assert igl.parse_num("100.50") == 100.50

    def test_dollar_and_commas(self):
        assert igl.parse_num("$1,234.56") == 1234.56

    def test_percent(self):
        assert igl.parse_num("12.5%") == 12.5

    def test_negative_dollar(self):
        assert igl.parse_num("-$1,000.25") == -1000.25

    def test_placeholders(self):
        assert igl.parse_num("--") is None
        assert igl.parse_num("N/A") is None
        assert igl.parse_num("") is None
        assert igl.parse_num("   ") is None

    def test_bad_string(self):
        assert igl.parse_num("not_a_number") is None

    def test_zero(self):
        assert igl.parse_num("0") == 0.0
        assert igl.parse_num("$0.00") == 0.0


# ── parse_date ────────────────────────────────────────────────────────────────

class TestParseDate:
    def test_mdy(self):
        assert igl.parse_date("01/15/2026") == "2026-01-15"

    def test_with_time(self):
        assert igl.parse_date("03/27/2026 16:00:00") == "2026-03-27"

    def test_empty(self):
        assert igl.parse_date("") is None
        assert igl.parse_date(None) is None

    def test_iso_rejected(self):
        assert igl.parse_date("2026-01-15") is None

    def test_garbage(self):
        assert igl.parse_date("not a date") is None


# ── parse_symbol ──────────────────────────────────────────────────────────────

class TestParseSymbol:
    def test_equity(self):
        assert igl.parse_symbol("NVDA") == ("NVDA", 0, None, None, None)

    def test_equity_with_dot(self):
        assert igl.parse_symbol("BRK.B") == ("BRK.B", 0, None, None, None)

    def test_csv_put(self):
        underlying, is_opt, opt_type, strike, exp = igl.parse_symbol(
            "NVDA 03/27/2026 177.50 P"
        )
        assert underlying == "NVDA"
        assert is_opt == 1
        assert opt_type == "PUT"
        assert strike == 177.50
        assert exp == "2026-03-27"

    def test_csv_call(self):
        underlying, is_opt, opt_type, strike, exp = igl.parse_symbol(
            "AAPL 01/15/2027 200.00 C"
        )
        assert underlying == "AAPL"
        assert is_opt == 1
        assert opt_type == "CALL"
        assert strike == 200.0
        assert exp == "2027-01-15"

    def test_whitespace_padding(self):
        underlying, is_opt, *_ = igl.parse_symbol("  NVDA 03/27/2026 177.50 P  ")
        assert underlying == "NVDA"
        assert is_opt == 1

    def test_empty(self):
        assert igl.parse_symbol("") == ("", 0, None, None, None)
        assert igl.parse_symbol(None) == ("", 0, None, None, None)


# ── parse_wash_sale ───────────────────────────────────────────────────────────

class TestParseWashSale:
    def test_yes_variants(self):
        assert igl.parse_wash_sale("Yes") == 1
        assert igl.parse_wash_sale("YES") == 1
        assert igl.parse_wash_sale("true") == 1
        assert igl.parse_wash_sale("1") == 1

    def test_no_and_blank(self):
        assert igl.parse_wash_sale("No") == 0
        assert igl.parse_wash_sale("") == 0
        assert igl.parse_wash_sale(None) == 0
        assert igl.parse_wash_sale("false") == 0


# ── CSV parsing ───────────────────────────────────────────────────────────────

class TestParseCsvRows:
    def test_equity_and_option_rows(self, tmp_path):
        csv_path = _write_csv(tmp_path / "rg.csv", [
            _csv_row(),
            _csv_row(
                symbol="NVDA 03/27/2026 177.50 P",
                name="NVIDIA CORP PUT",
                closed="03/20/2026",
                qty="1",
                proceeds="$250.00",
                cost="$400.00",
                gl="-$150.00",
                gl_pct="-37.5%",
                st_gl="-$150.00",
                st_pct="-37.5%",
                wash="Yes",
                disallowed="$50.00",
            ),
        ])
        rows = igl.parse_csv_rows(csv_path)
        assert len(rows) == 2
        equity, option = rows
        assert equity[0] == "NVDA"
        assert equity[1] == "NVDA"
        assert equity[3] == "2026-01-15"
        assert equity[4] == 10.0
        assert equity[7] == 1000.0
        assert equity[9] == 200.0
        assert equity[15] == 0
        assert equity[17] == 0
        assert option[0] == "NVDA 03/27/2026 177.50 P"
        assert option[1] == "NVDA"
        assert option[15] == 1
        assert option[16] == 50.0
        assert option[17] == 1
        assert option[18] == "PUT"
        assert option[19] == 177.50
        assert option[20] == "2026-03-27"

    def test_preamble_and_bom(self, tmp_path):
        csv_path = _write_csv(
            tmp_path / "rg.csv",
            [_csv_row()],
            preamble='"Realized Gain/Loss"\n"Account 123"\n\n',
            bom=True,
        )
        rows = igl.parse_csv_rows(csv_path)
        assert len(rows) == 1
        assert rows[0][0] == "NVDA"

    def test_unquoted_header(self, tmp_path):
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()], unquoted_header=True)
        rows = igl.parse_csv_rows(csv_path)
        assert len(rows) == 1

    def test_skips_total_and_blank_rows(self, tmp_path):
        csv_path = _write_csv(tmp_path / "rg.csv", [
            _csv_row(),
            _csv_row(symbol="", closed=""),
            _csv_row(symbol="Total", name="", closed="", gl="$200.00"),
            _csv_row(symbol="AAPL", closed="not-a-date"),
            _csv_row(symbol="MSFT", closed="02/01/2026"),
        ])
        rows = igl.parse_csv_rows(csv_path)
        symbols = [r[0] for r in rows]
        assert symbols == ["NVDA", "MSFT"]

    def test_missing_header(self, tmp_path):
        path = tmp_path / "bad.csv"
        path.write_text("foo,bar\n1,2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="header"):
            igl.parse_csv_rows(path)

    def test_no_valid_rows(self, tmp_path):
        csv_path = _write_csv(tmp_path / "rg.csv", [
            _csv_row(symbol="Total", closed=""),
            _csv_row(symbol="", closed=""),
        ])
        with pytest.raises(ValueError, match="No valid data rows"):
            igl.parse_csv_rows(csv_path)

    def test_insert_columns_match_schema(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(REALIZED_GAINS_SCHEMA)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(realized_gains)")]
        conn.close()
        assert cols[0] == "id"
        assert list(igl.INSERT_COLUMNS) == cols[1:]


# ── import_csv DB replacement ─────────────────────────────────────────────────

class TestImportCsv:
    def test_inserts_rows(self, tmp_path):
        db = _make_db(tmp_path / "trades.db")
        csv_path = _write_csv(tmp_path / "rg.csv", [
            _csv_row(),
            _csv_row(symbol="AAPL", name="APPLE INC", closed="01/20/2026"),
        ])
        result = igl.import_csv(db, csv_path, verbose=False)
        assert result["inserted"] == 2
        assert result["deleted"] == 0
        assert result["min_date"] == "2026-01-15"
        assert result["max_date"] == "2026-01-20"
        rows = _fetch_all(db)
        assert len(rows) == 2
        assert rows[0]["symbol"] == "NVDA"
        assert rows[0]["imported_at"]
        assert rows[1]["underlying"] == "AAPL"

    def test_date_range_replacement_is_idempotent(self, tmp_path):
        db = _make_db(tmp_path / "trades.db")
        conn = sqlite3.connect(db)
        conn.execute(
            """
            INSERT INTO realized_gains (symbol, underlying, closed_date, total_gl_amt)
            VALUES
                ('OLD', 'OLD', '2025-12-31', 1.0),
                ('STALE', 'STALE', '2026-01-16', 2.0),
                ('KEEP', 'KEEP', '2026-02-01', 3.0)
            """
        )
        conn.commit()
        conn.close()

        csv_path = _write_csv(tmp_path / "rg.csv", [
            _csv_row(closed="01/15/2026"),
            _csv_row(symbol="AAPL", closed="01/20/2026"),
        ])
        first = igl.import_csv(db, csv_path, verbose=False)
        assert first["deleted"] == 1  # STALE inside [01-15, 01-20]
        assert first["inserted"] == 2
        symbols = [r["symbol"] for r in _fetch_all(db)]
        assert symbols == ["OLD", "KEEP", "NVDA", "AAPL"]

        second = igl.import_csv(db, csv_path, verbose=False)
        assert second["deleted"] == 2
        assert second["inserted"] == 2
        rows = _fetch_all(db)
        assert [r["symbol"] for r in rows] == ["OLD", "KEEP", "NVDA", "AAPL"]
        assert len(rows) == 4

    def test_rollback_on_insert_error(self, tmp_path):
        db = tmp_path / "trades.db"
        conn = sqlite3.connect(db)
        # Table missing imported_at so INSERT fails after DELETE.
        conn.execute(
            """
            CREATE TABLE realized_gains (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT, underlying TEXT, name TEXT, closed_date TEXT,
                quantity REAL, closing_price REAL, cb_method TEXT,
                proceeds REAL, cost_basis REAL, total_gl_amt REAL, total_gl_pct REAL,
                lt_gl_amt REAL, lt_gl_pct REAL, st_gl_amt REAL, st_gl_pct REAL,
                wash_sale INTEGER, disallowed_loss REAL, is_option INTEGER,
                option_type TEXT, option_strike REAL, option_expiry TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO realized_gains (symbol, underlying, closed_date) VALUES ('KEEP', 'KEEP', '2026-01-16')"
        )
        conn.commit()
        conn.close()

        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row(closed="01/16/2026")])
        with pytest.raises(sqlite3.OperationalError):
            igl.import_csv(db, csv_path, verbose=False)

        rows = _fetch_all(db)
        assert len(rows) == 1
        assert rows[0]["symbol"] == "KEEP"

    def test_missing_table(self, tmp_path):
        db = tmp_path / "empty.db"
        sqlite3.connect(db).close()
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()])
        with pytest.raises(ValueError, match="realized_gains"):
            igl.import_csv(db, csv_path, verbose=False)

    def test_missing_header_does_not_touch_db(self, tmp_path):
        db = _make_db(tmp_path / "trades.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO realized_gains (symbol, closed_date) VALUES ('KEEP', '2026-01-16')"
        )
        conn.commit()
        conn.close()
        bad = tmp_path / "bad.csv"
        bad.write_text("no header here\n", encoding="utf-8")
        with pytest.raises(ValueError, match="header"):
            igl.import_csv(db, bad, verbose=False)
        assert [r["symbol"] for r in _fetch_all(db)] == ["KEEP"]

    def test_verbose_summary(self, tmp_path, capsys):
        db = _make_db(tmp_path / "trades.db")
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()])
        igl.import_csv(db, csv_path, verbose=True)
        out = capsys.readouterr().out
        assert "Date range replaced: 2026-01-15 to 2026-01-15" in out
        assert "Inserted: 1" in out


# ── CLI / --db default wiring ─────────────────────────────────────────────────

class TestCli:
    def test_parser_db_defaults_to_none(self):
        args = igl.build_parser().parse_args(["lots.csv"])
        assert args.csv == Path("lots.csv")
        assert args.db is None

    def test_parser_db_override(self):
        args = igl.build_parser().parse_args(["lots.csv", "--db", "/tmp/custom.db"])
        assert args.db == Path("/tmp/custom.db")

    def test_resolve_db_path_uses_config_default(self, monkeypatch, tmp_path):
        fake = tmp_path / "from_config.db"
        monkeypatch.setenv("SCHWAB_APP_KEY", "test-key")
        monkeypatch.setenv("SCHWAB_APP_SECRET", "test-secret")
        import core.config as cfg

        monkeypatch.setattr(cfg, "DB_PATH", fake)
        assert igl.resolve_db_path(None) == fake

    def test_resolve_db_path_cli_wins(self, tmp_path):
        cli = tmp_path / "cli.db"
        assert igl.resolve_db_path(cli) == cli

    def test_main_uses_db_flag(self, tmp_path):
        db = _make_db(tmp_path / "cli.db")
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()])
        rc = igl.main(["--db", str(db), str(csv_path)])
        assert rc == 0
        assert len(_fetch_all(db)) == 1

    def test_main_defaults_db_to_config(self, tmp_path, monkeypatch):
        db = _make_db(tmp_path / "default.db")
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()])
        monkeypatch.setattr(igl, "resolve_db_path", lambda cli_db: db if not cli_db else Path(cli_db))
        rc = igl.main([str(csv_path)])
        assert rc == 0
        assert len(_fetch_all(db)) == 1

    def test_main_missing_csv(self, tmp_path, capsys):
        rc = igl.main(["--db", str(tmp_path / "x.db"), str(tmp_path / "missing.csv")])
        assert rc == 1
        assert "CSV not found" in capsys.readouterr().err

    def test_main_missing_db(self, tmp_path, capsys):
        csv_path = _write_csv(tmp_path / "rg.csv", [_csv_row()])
        rc = igl.main(["--db", str(tmp_path / "missing.db"), str(csv_path)])
        assert rc == 1
        assert "database not found" in capsys.readouterr().err

    def test_main_import_error(self, tmp_path, capsys):
        db = _make_db(tmp_path / "trades.db")
        bad = tmp_path / "bad.csv"
        bad.write_text("nope\n", encoding="utf-8")
        rc = igl.main(["--db", str(db), str(bad)])
        assert rc == 1
        assert "header" in capsys.readouterr().err
