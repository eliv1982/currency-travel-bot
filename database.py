"""SQLite storage layer for Travel Currency Bot."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

DB_PATH = "travel_bot.db"


def _now_iso() -> str:
    """Return current UTC timestamp in ISO format."""
    return datetime.now(timezone.utc).isoformat()


def _get_connection() -> sqlite3.Connection:
    """Create SQLite connection with foreign keys enabled."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert sqlite row to plain dict."""
    if row is None:
        return None
    return dict(row)


def init_db() -> None:
    """Create all required tables if they do not exist."""
    with _get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trips (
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
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER NOT NULL,
                amount_destination REAL NOT NULL CHECK (amount_destination >= 0),
                amount_home REAL NOT NULL CHECK (amount_home >= 0),
                created_at TEXT NOT NULL,
                FOREIGN KEY(trip_id) REFERENCES trips(id) ON DELETE CASCADE
            )
            """
        )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trips_user_id ON trips(user_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_expenses_trip_id ON expenses(trip_id)"
        )


def create_trip(
    user_id: int,
    home_country: str,
    home_currency: str,
    destination_country: str,
    destination_currency: str,
    rate: float,
    initial_home_amount: float,
    initial_destination_amount: float,
) -> int:
    """
    Create a new trip for user.

    New trip becomes active, all user's other trips become inactive.
    """
    created_at = _now_iso()
    with _get_connection() as conn:
        conn.execute("UPDATE trips SET is_active = 0 WHERE user_id = ?", (user_id,))

        cursor = conn.execute(
            """
            INSERT INTO trips (
                user_id,
                home_country,
                home_currency,
                destination_country,
                destination_currency,
                rate,
                initial_home_amount,
                initial_destination_amount,
                balance_home,
                balance_destination,
                is_active,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                user_id,
                home_country,
                home_currency,
                destination_country,
                destination_currency,
                rate,
                initial_home_amount,
                initial_destination_amount,
                initial_home_amount,
                initial_destination_amount,
                created_at,
            ),
        )

        return int(cursor.lastrowid)


def get_user_trips(user_id: int) -> list[dict[str, Any]]:
    """Return all trips for a user (latest first)."""
    with _get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM trips WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_active_trip(user_id: int) -> dict[str, Any] | None:
    """Return one active trip for user or None."""
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM trips WHERE user_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return _row_to_dict(row)


def set_active_trip(user_id: int, trip_id: int) -> bool:
    """Set one trip as active for user and deactivate others."""
    with _get_connection() as conn:
        exists = conn.execute(
            "SELECT id FROM trips WHERE id = ? AND user_id = ?",
            (trip_id, user_id),
        ).fetchone()
        if not exists:
            return False

        conn.execute("UPDATE trips SET is_active = 0 WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE trips SET is_active = 1 WHERE id = ? AND user_id = ?",
            (trip_id, user_id),
        )
    return True


def add_expense(trip_id: int, amount_destination: float, amount_home: float) -> int:
    """Add one expense record and return new expense id."""
    created_at = _now_iso()
    with _get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO expenses (trip_id, amount_destination, amount_home, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (trip_id, amount_destination, amount_home, created_at),
        )
        return int(cursor.lastrowid)


def get_trip_expenses(trip_id: int) -> list[dict[str, Any]]:
    """Return all expenses for trip (latest first)."""
    with _get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM expenses WHERE trip_id = ? ORDER BY id DESC",
            (trip_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def update_trip_balances(trip_id: int, balance_home: float, balance_destination: float) -> bool:
    """Update trip balances. Return True when trip exists."""
    with _get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE trips
            SET balance_home = ?, balance_destination = ?
            WHERE id = ?
            """,
            (balance_home, balance_destination, trip_id),
        )
        return cursor.rowcount > 0


def update_trip_rate(trip_id: int, new_rate: float) -> bool:
    """Update trip exchange rate. Return True when trip exists."""
    with _get_connection() as conn:
        cursor = conn.execute(
            "UPDATE trips SET rate = ? WHERE id = ?",
            (new_rate, trip_id),
        )
        return cursor.rowcount > 0


if __name__ == "__main__":
    # Small manual test flow.
    init_db()

    test_user_id = 1
    trip_id = create_trip(
        user_id=test_user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.0105,
        initial_home_amount=100000.0,
        initial_destination_amount=1050.0,
    )
    print(f"Created trip id: {trip_id}")

    active_trip = get_active_trip(test_user_id)
    print("Active trip:", active_trip)

    expense_id = add_expense(trip_id=trip_id, amount_destination=25.5, amount_home=2428.57)
    print(f"Added expense id: {expense_id}")

    expenses = get_trip_expenses(trip_id)
    print("Trip expenses:", expenses)
