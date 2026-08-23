"""Database-layer tests: trip lifecycle, atomic expense confirmation, migration.

All tests use a temporary SQLite file (tmp_db fixture) -- never the real
travel_bot.db.
"""

from __future__ import annotations

import sqlite3

import pytest

import database


def _make_trip(user_id=1, rate=0.01, initial_home=1000.0, initial_dest=10.0):
    return database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=rate,
        initial_home_amount=initial_home,
        initial_destination_amount=initial_dest,
    )


def test_create_trip_becomes_active(tmp_db):
    trip_id = _make_trip(user_id=1)
    trip = database.get_active_trip(1)
    assert trip is not None
    assert trip["id"] == trip_id
    assert trip["balance_home"] == 1000.0
    assert trip["balance_destination"] == 10.0


def test_new_trip_deactivates_previous_trip(tmp_db):
    first_id = _make_trip(user_id=1)
    second_id = _make_trip(user_id=1)

    trips = {t["id"]: t["is_active"] for t in database.get_user_trips(1)}
    assert trips[first_id] == 0
    assert trips[second_id] == 1


def test_active_trip_isolated_by_user(tmp_db):
    trip_a = _make_trip(user_id=1)
    trip_b = _make_trip(user_id=2)

    active_a = database.get_active_trip(1)
    active_b = database.get_active_trip(2)

    assert active_a["id"] == trip_a
    assert active_b["id"] == trip_b
    assert active_a["id"] != active_b["id"]


def test_confirm_expense_updates_balances_atomically(tmp_db):
    trip_id = _make_trip(user_id=1, rate=0.1, initial_home=1000.0, initial_dest=100.0)

    result = database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=30.0)

    assert result["success"] is True
    assert result["amount_destination"] == 30.0
    assert result["amount_home"] == pytest.approx(300.0)
    assert result["balance_destination"] == pytest.approx(70.0)
    assert result["balance_home"] == pytest.approx(700.0)

    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == pytest.approx(70.0)
    assert trip["balance_home"] == pytest.approx(700.0)

    expenses = database.get_trip_expenses(1, trip_id)
    assert len(expenses) == 1
    assert expenses[0]["amount_destination"] == 30.0


def test_overspending_produces_negative_balance(tmp_db):
    trip_id = _make_trip(user_id=1, rate=0.1, initial_home=100.0, initial_dest=10.0)

    result = database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=15.0)

    assert result["success"] is True
    assert result["balance_destination"] == pytest.approx(-5.0)
    assert result["balance_home"] == pytest.approx(-50.0)

    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == pytest.approx(-5.0)
    assert trip["balance_home"] == pytest.approx(-50.0)

    expenses = database.get_trip_expenses(1, trip_id)
    assert len(expenses) == 1


def test_confirm_expense_unknown_trip_is_rejected_without_writes(tmp_db):
    result = database.confirm_expense(user_id=1, trip_id=999, amount_destination=5.0)
    assert result == {"success": False, "error": "trip_not_found"}


def test_confirm_expense_uses_current_persisted_balance_not_stale_draft(tmp_db):
    """
    Simulates the race described in the audit: a draft is computed from an
    old balance, then the trip's balance changes (e.g. via another expense)
    before the draft is confirmed. confirm_expense must use the live
    balance at commit time, not any value the caller precomputed earlier.
    """
    trip_id = _make_trip(user_id=1, rate=0.1, initial_home=1000.0, initial_dest=100.0)

    # First expense changes the persisted balance "behind the back" of a
    # hypothetical earlier draft.
    first = database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=20.0)
    assert first["balance_destination"] == pytest.approx(80.0)

    # Second confirmation must be computed from the now-current balance (80),
    # not from the balance that existed when a draft might have been made (100).
    second = database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=10.0)
    assert second["balance_destination"] == pytest.approx(70.0)

    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == pytest.approx(70.0)


def test_confirm_expense_failure_mid_transaction_leaves_no_partial_writes(tmp_db, monkeypatch):
    """
    Forces the balance UPDATE to fail after the expense INSERT has already
    been sent to SQLite, to prove the whole operation rolls back as one unit
    (this is the exact partial-commit failure mode the audit found: expense
    insert commits while the balance update fails).
    """
    trip_id = _make_trip(user_id=1, rate=0.1, initial_home=1000.0, initial_dest=100.0)

    real_get_conn = database._get_manual_transaction_connection

    class _FailingConnection:
        def __init__(self, real_conn):
            self._real = real_conn

        def execute(self, sql, params=()):
            if sql.strip().upper().startswith("UPDATE TRIPS"):
                raise sqlite3.OperationalError("injected failure for atomicity test")
            return self._real.execute(sql, params)

        def close(self):
            self._real.close()

    def _patched_get_conn():
        return _FailingConnection(real_get_conn())

    monkeypatch.setattr(database, "_get_manual_transaction_connection", _patched_get_conn)

    with pytest.raises(sqlite3.OperationalError):
        database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=25.0)

    # Neither the expense insert nor the balance update should be visible.
    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == pytest.approx(100.0)
    assert trip["balance_home"] == pytest.approx(1000.0)
    assert database.get_trip_expenses(1, trip_id) == []


def test_update_trip_rate_requires_matching_owner(tmp_db):
    trip_id = _make_trip(user_id=1)
    assert database.update_trip_rate(trip_id, user_id=2, new_rate=0.5) is False
    assert database.update_trip_rate(trip_id, user_id=1, new_rate=0.5) is True
    assert database.get_active_trip(1)["rate"] == 0.5


def _seed_legacy_schema_db(db_path: str) -> int:
    """Create a pre-migration-schema DB (non-negative balance CHECKs) with data."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE trips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            home_country TEXT NOT NULL,
            home_currency TEXT NOT NULL,
            destination_country TEXT NOT NULL,
            destination_currency TEXT NOT NULL,
            rate REAL NOT NULL CHECK (rate > 0),
            initial_home_amount REAL NOT NULL CHECK (initial_home_amount >= 0),
            initial_destination_amount REAL NOT NULL CHECK (initial_destination_amount >= 0),
            balance_home REAL NOT NULL CHECK (balance_home >= 0),
            balance_destination REAL NOT NULL CHECK (balance_destination >= 0),
            is_active INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trip_id INTEGER NOT NULL,
            amount_destination REAL NOT NULL CHECK (amount_destination >= 0),
            amount_home REAL NOT NULL CHECK (amount_home >= 0),
            created_at TEXT NOT NULL,
            FOREIGN KEY(trip_id) REFERENCES trips(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute("CREATE INDEX idx_trips_user_id ON trips(user_id)")
    conn.execute("CREATE INDEX idx_expenses_trip_id ON expenses(trip_id)")
    conn.execute(
        "INSERT INTO trips (id, user_id, home_country, home_currency, destination_country, "
        "destination_currency, rate, initial_home_amount, initial_destination_amount, "
        "balance_home, balance_destination, is_active, created_at) VALUES "
        "(5, 42, 'Russia', 'RUB', 'Italy', 'EUR', 0.01, 1000, 10, 700, 7, 1, '2026-01-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO expenses (trip_id, amount_destination, amount_home, created_at) "
        "VALUES (5, 3, 300, '2026-01-02T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    return 5


def test_migration_preserves_existing_trip_and_expense_data(tmp_path, monkeypatch):
    db_path = str(tmp_path / "legacy.db")
    trip_id = _seed_legacy_schema_db(db_path)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()

    trips = database.get_user_trips(42)
    assert len(trips) == 1
    assert trips[0]["id"] == trip_id
    assert trips[0]["balance_home"] == 700.0
    assert trips[0]["balance_destination"] == 7.0

    expenses = database.get_trip_expenses(42, trip_id)
    assert len(expenses) == 1
    assert expenses[0]["amount_destination"] == 3.0

    # New schema must allow negative balances now.
    result = database.confirm_expense(user_id=42, trip_id=trip_id, amount_destination=100.0)
    assert result["success"] is True
    assert result["balance_destination"] < 0


def test_migration_is_idempotent(tmp_path, monkeypatch):
    db_path = str(tmp_path / "legacy2.db")
    _seed_legacy_schema_db(db_path)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()
    database.init_db()
    database.init_db()

    trips = database.get_user_trips(42)
    assert len(trips) == 1

    conn = sqlite3.connect(db_path)
    schema_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='trips'"
    ).fetchone()[0]
    conn.close()
    assert "CHECK (balance_home >= 0)" not in schema_sql
    assert "CHECK (balance_destination >= 0)" not in schema_sql


def test_migration_preserves_foreign_key_cascade(tmp_path, monkeypatch):
    db_path = str(tmp_path / "legacy3.db")
    trip_id = _seed_legacy_schema_db(db_path)
    monkeypatch.setattr(database, "DB_PATH", db_path)
    database.init_db()

    conn = database._get_connection()
    with conn:
        conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
    remaining = database.get_trip_expenses(42, trip_id)
    assert remaining == []


# --- AUTOINCREMENT high-water mark preservation across migration --------


def _seed_legacy_db_with_history(
    db_path: str, historical_max_id: int, surviving_id: int, delete_others: bool = True
) -> None:
    """
    Build a pre-migration-schema DB where AUTOINCREMENT previously reached
    historical_max_id (via historical_max_id real inserts, so sqlite_sequence
    is populated the same way SQLite would populate it in production).

    When delete_others is True (the default), every row except surviving_id
    is deleted afterward, simulating trips that were created and later
    removed -- leaving a gap between the surviving row's id and the true
    historical high-water mark. When False, all historical_max_id rows are
    left in place (no gap).
    """
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE trips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            home_country TEXT NOT NULL,
            home_currency TEXT NOT NULL,
            destination_country TEXT NOT NULL,
            destination_currency TEXT NOT NULL,
            rate REAL NOT NULL CHECK (rate > 0),
            initial_home_amount REAL NOT NULL CHECK (initial_home_amount >= 0),
            initial_destination_amount REAL NOT NULL CHECK (initial_destination_amount >= 0),
            balance_home REAL NOT NULL CHECK (balance_home >= 0),
            balance_destination REAL NOT NULL CHECK (balance_destination >= 0),
            is_active INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trip_id INTEGER NOT NULL,
            amount_destination REAL NOT NULL CHECK (amount_destination >= 0),
            amount_home REAL NOT NULL CHECK (amount_home >= 0),
            created_at TEXT NOT NULL,
            FOREIGN KEY(trip_id) REFERENCES trips(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute("CREATE INDEX idx_trips_user_id ON trips(user_id)")
    conn.execute("CREATE INDEX idx_expenses_trip_id ON expenses(trip_id)")
    for _ in range(historical_max_id):
        conn.execute(
            "INSERT INTO trips (user_id, home_country, home_currency, destination_country, "
            "destination_currency, rate, initial_home_amount, initial_destination_amount, "
            "balance_home, balance_destination, is_active, created_at) VALUES "
            "(1, 'A', 'AAA', 'B', 'BBB', 1.0, 100, 100, 100, 100, 0, '2026-01-01T00:00:00+00:00')"
        )
    conn.commit()
    if historical_max_id > 0 and delete_others:
        conn.execute("DELETE FROM trips WHERE id != ?", (surviving_id,))
        conn.commit()
    conn.close()


def test_migration_preserves_autoincrement_high_water_mark(tmp_path, monkeypatch):
    """historical sequence 9, only row id 1 survives -> next created id must be 10."""
    db_path = str(tmp_path / "seq_gap.db")
    _seed_legacy_db_with_history(db_path, historical_max_id=9, surviving_id=1)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()

    assert [t["id"] for t in database.get_user_trips(1)] == [1]

    new_id = database.create_trip(
        user_id=1,
        home_country="X",
        home_currency="XXX",
        destination_country="Y",
        destination_currency="YYY",
        rate=1.0,
        initial_home_amount=1.0,
        initial_destination_amount=1.0,
    )
    assert new_id == 10


def test_migration_sequence_matches_max_existing_id_when_no_gap(tmp_path, monkeypatch):
    """high-water mark equals the max existing id (nothing was ever deleted)."""
    db_path = str(tmp_path / "seq_nogap.db")
    _seed_legacy_db_with_history(db_path, historical_max_id=3, surviving_id=3, delete_others=False)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()

    assert len(database.get_user_trips(1)) == 3
    new_id = database.create_trip(
        user_id=1,
        home_country="X",
        home_currency="XXX",
        destination_country="Y",
        destination_currency="YYY",
        rate=1.0,
        initial_home_amount=1.0,
        initial_destination_amount=1.0,
    )
    assert new_id == 4


def test_migration_with_no_prior_sqlite_sequence_row(tmp_path, monkeypatch):
    """Legacy trips table that was created but never had a row inserted."""
    db_path = str(tmp_path / "seq_empty.db")
    _seed_legacy_db_with_history(db_path, historical_max_id=0, surviving_id=0)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()  # must not crash despite no sqlite_sequence table existing

    assert database.get_user_trips(1) == []
    new_id = database.create_trip(
        user_id=1,
        home_country="X",
        home_currency="XXX",
        destination_country="Y",
        destination_currency="YYY",
        rate=1.0,
        initial_home_amount=1.0,
        initial_destination_amount=1.0,
    )
    assert new_id == 1


def test_migration_run_twice_does_not_regress_sequence(tmp_path, monkeypatch):
    db_path = str(tmp_path / "seq_repeat.db")
    _seed_legacy_db_with_history(db_path, historical_max_id=9, surviving_id=1)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    database.init_db()
    database.init_db()
    database.init_db()

    new_id = database.create_trip(
        user_id=1,
        home_country="X",
        home_currency="XXX",
        destination_country="Y",
        destination_currency="YYY",
        rate=1.0,
        initial_home_amount=1.0,
        initial_destination_amount=1.0,
    )
    assert new_id == 10


def test_restore_sqlite_sequence_never_moves_backwards(tmp_db):
    _make_trip(user_id=1)  # ensures sqlite_sequence has a real 'trips' row

    conn = database._get_connection()
    conn.execute("UPDATE sqlite_sequence SET seq = 100 WHERE name = 'trips'")
    conn.commit()

    database._restore_sqlite_sequence(conn, "trips", 5)
    conn.commit()

    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'trips'").fetchone()
    conn.close()
    assert row[0] == 100
