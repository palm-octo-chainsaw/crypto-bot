"""Integration tests for the Postgres data layer.

They run in a Postgres that is started for the run and removed after it, unless
DATABASE_URL is set in the environment, as CI does. The one in .env is never used.
Each test gets a schema of its own.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture
def db(monkeypatch, database_url):
    """Provision an isolated schema, point the module at it, and drop it after."""
    import psycopg

    schema = "test_" + uuid.uuid4().hex[:12]
    base = psycopg.connect(database_url, autocommit=True)
    base.execute(f'CREATE SCHEMA "{schema}"')

    # Route every connection the module opens into the throwaway schema.
    import data.database as database

    def connect_in_schema():
        conn = psycopg.connect(database_url)
        conn.execute(f'SET search_path TO "{schema}"')
        return conn

    monkeypatch.setattr(database, "get_connection", connect_in_schema)
    database.init_db()
    try:
        yield database
    finally:
        base.execute(f'DROP SCHEMA "{schema}" CASCADE')
        base.close()


def test_init_db_is_idempotent(db):
    db.init_db()  # second call must not raise (IF NOT EXISTS / ADD COLUMN IF NOT EXISTS)


def test_record_signal_returns_id(db):
    sid = db.record_signal({"BTC": 60.0, "ETH": 40.0}, message_timestamp="2026-06-26 00:12")
    assert isinstance(sid, int)
    assert sid > 0
    assert db.get_latest_signal_id() == sid
    assert db.get_latest_allocations() == {"BTC": 60.0, "ETH": 40.0}
    assert db.get_latest_message_timestamp() == "2026-06-26 00:12"


def test_a_pending_signal_stays_pending_until_it_is_traded(db):
    assert not db.signal_is_pending(), "no signal at all"
    db.record_signal({"BTC": 100.0}, pending=True)
    assert db.signal_is_pending()

    db.mark_signal_traded()
    assert not db.signal_is_pending()


def test_only_the_newest_signal_can_be_pending(db):
    db.record_signal({"BTC": 100.0}, pending=True)
    db.record_signal({"ETH": 100.0})
    assert not db.signal_is_pending()


def test_signals_stored_before_the_pending_mark_are_settled(db):
    db.record_signal({"BTC": 100.0}, pending=True)
    with db.get_connection() as conn:
        conn.execute("ALTER TABLE signals DROP COLUMN pending")

    db.init_db()

    assert not db.signal_is_pending()


def test_record_signal_keeps_shorts_signed_and_totals_gross(db):
    sid = db.record_signal({"BTC": 90.0, "SOL": -10.0})
    with db.get_connection() as conn:
        total_pct = conn.execute("SELECT total_pct FROM signals WHERE id = %s", (sid,)).fetchone()[0]
    assert total_pct == 100.0
    assert db.get_latest_allocations() == {"BTC": 90.0, "SOL": -10.0}


def test_snapshot_at_or_before_picks_nearest_older(db):
    now = datetime.now(timezone.utc)
    # Insert two snapshots at known times via the real recorder, then backdate them.
    db.record_snapshot(None, 9000.0, {}, {}, {}, {})
    db.record_snapshot(None, 10000.0, {}, {}, {}, {})
    conn = db.get_connection()
    old = now - timedelta(days=10)
    new = now - timedelta(days=1)
    conn.execute("UPDATE snapshots SET timestamp = %s WHERE total_value_usd = 9000.0", (old,))
    conn.execute("UPDATE snapshots SET timestamp = %s WHERE total_value_usd = 10000.0", (new,))
    conn.commit()
    conn.close()

    # A 7d-ago cutoff must resolve to the 10-day-old snapshot, not the 1-day-old one.
    snap = db.get_snapshot_at_or_before(now - timedelta(days=7))
    assert snap["total_value_usd"] == 9000.0
    assert db.get_earliest_snapshot()["total_value_usd"] == 9000.0


def test_timestamps_are_stored_as_timestamptz(db):
    """Range queries must compare real timestamps, not ISO strings byte by byte."""
    db.record_snapshot(None, 9000.0, {}, {}, {}, {})
    conn = db.get_connection()
    types = dict(conn.execute(
        """SELECT table_name, data_type FROM information_schema.columns
           WHERE column_name = 'timestamp'
             AND table_name IN ('signals', 'snapshots', 'trades')
             AND table_schema = current_schema()"""
    ).fetchall())
    conn.close()
    assert types == {
        "signals": "timestamp with time zone",
        "snapshots": "timestamp with time zone",
        "trades": "timestamp with time zone",
    }
    assert isinstance(db.get_latest_snapshot()["timestamp"], datetime)


def test_init_db_converts_legacy_text_timestamps(db):
    """The prod schema came from SQLite with TEXT timestamps; init_db must promote it."""
    conn = db.get_connection()
    conn.execute("ALTER TABLE snapshots ALTER COLUMN timestamp TYPE TEXT")
    conn.execute(
        "INSERT INTO snapshots (timestamp, total_value_usd, balances, prices, values_usd, targets) "
        "VALUES ('2026-08-16T00:32:19.160505+00:00', 9000.0, '{}', '{}', '{}', '{}')"
    )
    conn.commit()
    conn.close()

    db.init_db()

    snap = db.get_latest_snapshot()
    assert snap["timestamp"] == datetime(2026, 8, 16, 0, 32, 19, 160505, tzinfo=timezone.utc)
    # The converted rows must be reachable by a real range query, not a string compare.
    cutoff = datetime(2026, 8, 16, 0, 44, tzinfo=timezone.utc)
    assert db.get_snapshot_at_or_before(cutoff)["total_value_usd"] == 9000.0


def test_init_db_converts_naive_timestamps(db):
    """A naive column raises when compared with the aware datetimes this module writes."""
    conn = db.get_connection()
    conn.execute("ALTER TABLE snapshots ALTER COLUMN timestamp TYPE TIMESTAMP WITHOUT TIME ZONE")
    conn.commit()
    conn.close()

    db.init_db()
    db.record_snapshot(None, 9000.0, {}, {}, {}, {})

    assert db.get_latest_snapshot()["timestamp"].tzinfo is not None


def test_record_snapshot_stores_collapsed_total_as_partial(db):
    """A failed venue read reports ~$0; keep the row, but never use it as a baseline."""
    db.record_snapshot(None, 10000.0, {}, {}, {}, {})
    db.record_snapshot(None, 2.64, {}, {}, {}, {})  # every exchange returned nothing

    assert db.get_latest_snapshot()["total_value_usd"] == 10000.0
    conn = db.get_connection()
    rows = conn.execute(
        "SELECT total_value_usd, partial FROM snapshots ORDER BY total_value_usd"
    ).fetchall()
    conn.close()
    assert rows == [(2.64, True), (10000.0, False)]


def test_a_total_collapses_against_the_last_clean_snapshot(db):
    assert not db.has_collapsed(2.64), "nothing to compare with yet"
    db.record_snapshot(None, 10000.0, {}, {}, {}, {})
    db.record_snapshot(None, 2.64, {}, {}, {}, {})

    assert db.has_collapsed(2.64)
    assert not db.has_collapsed(9000.0)


def test_a_partial_row_cannot_disarm_the_gate(db):
    """Benchmarking against the last row — partial included — admitted every later one."""
    db.record_snapshot(None, 10000.0, {}, {}, {}, {})
    for _ in range(3):
        db.record_snapshot(None, 2.64, {}, {}, {}, {})

    assert db.get_latest_snapshot()["total_value_usd"] == 10000.0
    conn = db.get_connection()
    clean = conn.execute("SELECT count(*) FROM snapshots WHERE NOT partial").fetchone()[0]
    conn.close()
    assert clean == 1


def test_partial_snapshots_are_excluded_from_every_baseline(db):
    """Explicitly partial rows are audit trail only."""
    db.record_snapshot(None, 5.0, {}, {}, {}, {}, partial=True)
    db.record_snapshot(None, 9000.0, {}, {}, {}, {})

    assert db.get_earliest_snapshot()["total_value_usd"] == 9000.0
    assert db.get_latest_snapshot()["total_value_usd"] == 9000.0
    assert db.get_snapshot_at_or_before(
        datetime.now(timezone.utc) + timedelta(minutes=1)
    )["total_value_usd"] == 9000.0


def test_record_snapshot_allows_collapse_once_baseline_is_stale(db):
    """A real collapse must not wedge snapshots forever behind an old high."""
    db.record_snapshot(None, 10000.0, {}, {}, {}, {})
    conn = db.get_connection()
    conn.execute(
        "UPDATE snapshots SET timestamp = %s",
        (datetime.now(timezone.utc) - timedelta(days=5),),
    )
    conn.commit()
    conn.close()

    db.record_snapshot(None, 100.0, {}, {}, {}, {})
    assert db.get_latest_snapshot()["total_value_usd"] == 100.0


def test_record_snapshot_allows_large_gains(db):
    """The gate is one-sided: deposits and rallies must still be recorded."""
    db.record_snapshot(None, 1000.0, {}, {}, {}, {})
    db.record_snapshot(None, 50000.0, {}, {}, {}, {})
    assert db.get_latest_snapshot()["total_value_usd"] == 50000.0


def test_record_trade_and_recent(db):
    sid = db.record_signal({"BTC": 100.0})
    db.record_trade(sid, "BTC", "buy", 0.01, 60000.0, 600.0, "filled", "oid-1", dry_run=False)
    db.record_trade(sid, "ETH", "sell", 0.5, 3000.0, 1500.0, "filled", "oid-2", dry_run=True)
    trades = db.get_recent_trades(limit=5)
    assert len(trades) == 2
    assert trades[0]["symbol"] == "ETH"
    assert trades[0]["dry_run"] is True
    assert trades[1]["symbol"] == "BTC"
    assert trades[1]["dry_run"] is False
    assert trades[1]["direction"] is None  # not given, as on rows written before it was


def test_record_trade_keeps_the_direction(db):
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "oid-3",
                    dry_run=False, direction="short", perp=True)
    trade = db.get_recent_trades(limit=1)[0]
    assert (trade["direction"], trade["perp"]) == ("short", True)


def test_record_trade_stores_the_fee_in_its_columns(db):
    db.record_trade(None, "BTC/USDC", "buy", 0.01, 60000.0, 600.0, "filled", "oid-4",
                    dry_run=False, fee=db.Fee(0.6, "USDC", 0.001))
    with db.get_connection() as conn:
        row = conn.execute("SELECT fee_amount, fee_currency, fee_rate FROM trades").fetchone()
    assert row == (0.6, "USDC", 0.001)


def test_record_trade_keeps_the_display_rate(db):
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "oid-5",
                    dry_run=False, display_rate=db.DisplayRate("EUR", 0.95))
    trade = db.get_recent_trades(limit=1)[0]
    assert (trade["fx_currency"], trade["fx_rate"]) == ("EUR", 0.95)


def test_record_snapshot_keeps_the_display_rate(db):
    db.record_snapshot(None, 9000.0, {}, {}, {}, {}, display_rate=db.DisplayRate("EUR", 0.95))
    with db.get_connection() as conn:
        row = conn.execute("SELECT fx_currency, fx_rate FROM snapshots").fetchone()
    assert row == ("EUR", 0.95)


def test_sqlite_migration_preserves_ids_and_advances_sequences(db, tmp_path, monkeypatch):
    """End-to-end check of scripts/migrate_sqlite_to_pg against real Postgres."""
    import sqlite3

    # Build a minimal SQLite DB mirroring the pre-migration schema, with
    # non-contiguous ids to prove the FK references and sequence reset.
    sqlite_path = str(tmp_path / "portfolio.db")
    s = sqlite3.connect(sqlite_path)
    s.executescript(
        """
        CREATE TABLE signals (id INTEGER PRIMARY KEY, timestamp TEXT, allocations TEXT,
                              total_pct REAL, message_timestamp TEXT);
        CREATE TABLE snapshots (id INTEGER PRIMARY KEY, timestamp TEXT, signal_id INTEGER,
                                total_value_usd REAL, balances TEXT, prices TEXT,
                                values_usd TEXT, targets TEXT);
        CREATE TABLE trades (id INTEGER PRIMARY KEY, timestamp TEXT, signal_id INTEGER,
                             symbol TEXT, side TEXT, amount REAL, price REAL, usd_value REAL,
                             status TEXT, order_id TEXT, dry_run INTEGER, fee_amount REAL,
                             fee_currency TEXT, fee_rate REAL);
        """
    )
    s.execute("INSERT INTO signals VALUES (5,'2026-06-01T00:00:00+00:00','{\"BTC\": 100.0}',100.0,'2026-06-01 00:00')")
    s.execute("INSERT INTO snapshots VALUES (9,'2026-06-01T00:01:00+00:00',5,10000.0,'{}','{}','{}','{}')")
    s.execute("INSERT INTO trades VALUES (3,'2026-06-01T00:02:00+00:00',5,'BTC','buy',0.1,60000.0,6000.0,'filled','o1',0,NULL,NULL,NULL)")
    s.commit()
    s.close()

    # Point the migration script at the test schema (it binds its own names).
    import scripts.migrate_sqlite_to_pg as mig
    monkeypatch.setattr(mig, "get_connection", db.get_connection)
    monkeypatch.setattr(mig, "init_db", db.init_db)

    counts = mig.migrate(sqlite_path)
    assert counts == {"signals": 1, "snapshots": 1, "trades": 1}

    # Ids preserved; FK intact; sequence advanced so the next insert is id 6.
    assert db.get_latest_signal_id() == 5
    assert db.get_snapshot_at_or_before(datetime.now(timezone.utc))["total_value_usd"] == 10000.0
    assert db.get_recent_trades()[0]["symbol"] == "BTC"
    assert db.record_signal({"ETH": 100.0}) == 6

    # Re-running is idempotent (ON CONFLICT DO NOTHING) — no duplicates/errors.
    assert mig.migrate(sqlite_path) == {"signals": 1, "snapshots": 1, "trades": 1}


def test_settings_round_trip(db):
    assert db.get_setting("display_currency") is None
    db.set_setting("display_currency", "EUR")
    db.set_setting("display_currency", "GBP")
    assert db.get_setting("display_currency") == "GBP"


def _opened_closed(db, order_id):
    with db.get_connection() as conn:
        return conn.execute("SELECT opened, closed FROM trades WHERE order_id = %s",
                            (order_id,)).fetchone()


def test_record_trade_stores_what_it_opened_and_closed(db):
    db.record_trade(None, "ETH/BTC", "buy", 1.0, 3000.0, 3000.0, "filled", "oid-x", dry_run=False,
                    direction="long", perp=False)
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "oid-s",
                    dry_run=False, direction="short", perp=True)
    assert _opened_closed(db, "oid-x") == ("ETH", "BTC")
    assert _opened_closed(db, "oid-s") == ("SOL", None)


def test_init_db_backfills_opened_and_closed_once(db):
    db.record_trade(None, "ETH/USDC", "sell", 1.0, 3000.0, 3000.0, "filled", "spot", dry_run=False)
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "perp-old",
                    dry_run=False)
    db.record_trade(None, "SOL/USDC:USDC", "buy", 10.0, 100.0, 1000.0, "filled", "perp-new",
                    dry_run=False, direction="short", perp=True)
    with db.get_connection() as conn:
        conn.execute("ALTER TABLE trades DROP COLUMN opened, DROP COLUMN closed")

    db.init_db()

    assert _opened_closed(db, "spot") == (None, "ETH")
    # No direction on an old perp row: a short opened and a long closed look alike.
    assert _opened_closed(db, "perp-old") == (None, None)
    assert _opened_closed(db, "perp-new") == (None, "SOL")


def test_backfill_new_columns_fills_only_what_is_null(db, monkeypatch):
    import scripts.backfill_new_columns as bf
    monkeypatch.setattr(bf, "get_connection", db.get_connection)
    monkeypatch.setattr(bf.fx, "_selected", "EUR")
    monkeypatch.setattr(bf.constants, "HYPERLIQUID_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setattr(bf, "hyperliquid_directions", lambda address, since: {"77": "short"})
    monkeypatch.setattr(bf, "daily_usd_rates", lambda code, first, last: [(first, 0.9)])
    db.record_trade(None, "ETH/USDC", "buy", 1.0, 3000.0, 3000.0, "filled", "spot", dry_run=False)
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "77", dry_run=False)
    db.record_trade(None, "SOL/USDC:USDC", "sell", 10.0, 100.0, 1000.0, "filled", "88", dry_run=False)
    db.record_snapshot(None, 9000.0, {}, {}, {}, {})

    assert bf.backfill(apply=False)["trades"] == 3
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM trades WHERE direction IS NOT NULL").fetchone()[0] == 0

    result = bf.backfill(apply=True)

    assert result["unresolved"] == [3]
    with db.get_connection() as conn:
        rows = conn.execute("""SELECT order_id, direction, perp, opened, closed, fx_currency, fx_rate
                               FROM trades ORDER BY id""").fetchall()
        snapshot = conn.execute("SELECT fx_currency, fx_rate FROM snapshots").fetchone()
    assert rows == [("spot", "long", False, "ETH", None, "EUR", 0.9),
                    ("77", "short", True, "SOL", None, "EUR", 0.9),
                    ("88", None, True, None, None, "EUR", 0.9)]
    assert snapshot == ("EUR", 0.9)
