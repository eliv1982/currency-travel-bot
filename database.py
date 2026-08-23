"""SQLite storage layer for Travel Currency Bot."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from typing import Any

DB_PATH = "travel_bot.db"

# Shared column definitions for the trips table. Balances have no CHECK
# constraint: overspending is valid product behavior and must be persisted
# as a negative remaining balance, not rejected by the schema.
_TRIPS_COLUMNS_SQL = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    home_country TEXT NOT NULL,
    home_currency TEXT NOT NULL,
    destination_country TEXT NOT NULL,
    destination_currency TEXT NOT NULL,
    rate REAL NOT NULL CHECK (rate > 0),
    initial_home_amount REAL NOT NULL CHECK (initial_home_amount >= 0),
    initial_destination_amount REAL NOT NULL CHECK (initial_destination_amount >= 0),
    balance_home REAL NOT NULL,
    balance_destination REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
"""

_TRIPS_TABLE_COLUMNS = (
    "id, user_id, home_country, home_currency, destination_country, "
    "destination_currency, rate, initial_home_amount, initial_destination_amount, "
    "balance_home, balance_destination, is_active, created_at"
)

# Markers that identify the pre-migration schema (non-negative balance CHECKs).
_LEGACY_BALANCE_CHECK_MARKERS = (
    "CHECK (balance_home >= 0)",
    "CHECK (balance_destination >= 0)",
)


def _now_iso() -> str:
    """Return current UTC timestamp in ISO format."""
    return datetime.now(timezone.utc).isoformat()


def _get_connection() -> sqlite3.Connection:
    """Create SQLite connection with foreign keys enabled."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _get_manual_transaction_connection() -> sqlite3.Connection:
    """
    Connection in autocommit mode for code that manages its own explicit
    BEGIN/COMMIT/ROLLBACK block instead of relying on the implicit
    transaction handling used elsewhere in this module.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert sqlite row to plain dict."""
    if row is None:
        return None
    return dict(row)


# --- Numeric invariants enforced at the database boundary ---------------
#
# Telegram-facing input parsing already rejects non-finite/invalid numbers
# (see bot.safe_parse_number), but any direct caller of this module -- a
# future feature, a script, a test -- must not be able to smuggle NaN/inf
# or an invalid sign into SQLite. These helpers are the single place that
# defines "valid" for money-shaped values written by this module.


def _require_finite(value: float, name: str) -> float:
    """Return value as float, raising ValueError if it is not finite."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return number


def _require_positive_finite(value: float, name: str) -> float:
    """Return value as float, raising ValueError unless it is finite and > 0."""
    number = _require_finite(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be a finite number greater than 0, got {value!r}")
    return number


def _require_non_negative_finite(value: float, name: str) -> float:
    """Return value as float, raising ValueError unless it is finite and >= 0."""
    number = _require_finite(value, name)
    if number < 0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return number


def _trips_table_needs_migration(conn: sqlite3.Connection) -> bool:
    """Detect the legacy trips schema with non-negative balance CHECKs."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'trips'"
    ).fetchone()
    if row is None or row[0] is None:
        return False
    schema_sql = row[0]
    return any(marker in schema_sql for marker in _LEGACY_BALANCE_CHECK_MARKERS)


def _get_sqlite_sequence(conn: sqlite3.Connection, table_name: str) -> int | None:
    """
    Return sqlite_sequence.seq for table_name, or None if no such row exists
    (including when the sqlite_sequence table itself does not exist yet,
    which is the case until the first AUTOINCREMENT insert ever happens).
    """
    try:
        row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (table_name,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row is not None else None


def _restore_sqlite_sequence(conn: sqlite3.Connection, table_name: str, target_seq: int) -> None:
    """Raise sqlite_sequence.seq for table_name up to target_seq, never lowering it."""
    current = _get_sqlite_sequence(conn, table_name)
    if current is not None and current >= target_seq:
        return
    if current is None:
        conn.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table_name, target_seq)
        )
    else:
        conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (target_seq, table_name)
        )


def _migrate_trips_allow_negative_balances() -> None:
    """
    Idempotent migration: drop the non-negative CHECK constraints on
    trips.balance_home/balance_destination so overspending can be persisted.

    SQLite cannot ALTER/DROP a CHECK constraint directly, so the table is
    rebuilt under a temporary name and then swapped in. The old table is
    never renamed to a name other tables reference, because ALTER TABLE
    RENAME rewrites other tables' FOREIGN KEY clauses to follow a renamed
    referenced table -- rebuilding under a new name and dropping the old
    one afterward avoids leaving expenses.trip_id pointing at a dropped
    table.

    The rebuild also loses the AUTOINCREMENT high-water mark if not handled
    explicitly: DROP TABLE trips deletes trips' sqlite_sequence row, and the
    bulk copy into trips_new only re-derives a sequence value equal to the
    highest *currently existing* id, which can be lower than the highest id
    ever issued (e.g. old trips were deleted). That would let a future
    INSERT reuse an id that was already used historically. The previous
    sqlite_sequence value is therefore captured before the drop and restored
    (never lowered) after the rename.
    """
    conn = _get_manual_transaction_connection()
    try:
        if not _trips_table_needs_migration(conn):
            return

        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("BEGIN;")
        try:
            old_seq = _get_sqlite_sequence(conn, "trips")
            max_id_row = conn.execute("SELECT MAX(id) FROM trips").fetchone()
            max_existing_id = max_id_row[0] if max_id_row is not None else None

            conn.execute(f"CREATE TABLE trips_new ({_TRIPS_COLUMNS_SQL})")
            conn.execute(
                f"""
                INSERT INTO trips_new ({_TRIPS_TABLE_COLUMNS})
                SELECT {_TRIPS_TABLE_COLUMNS} FROM trips
                """
            )
            conn.execute("DROP TABLE trips;")
            conn.execute("ALTER TABLE trips_new RENAME TO trips;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trips_user_id ON trips(user_id)"
            )

            target_seq = max(old_seq or 0, max_existing_id or 0)
            if target_seq > 0:
                _restore_sqlite_sequence(conn, "trips", target_seq)

            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

        fk_problems = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_problems:
            raise RuntimeError(f"Migration left dangling foreign keys: {fk_problems}")
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.close()


def init_db() -> None:
    """Create all required tables if they do not exist, migrating legacy schemas first."""
    _migrate_trips_allow_negative_balances()

    with _get_connection() as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS trips ({_TRIPS_COLUMNS_SQL})")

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
    rate = _require_positive_finite(rate, "rate")
    initial_home_amount = _require_non_negative_finite(initial_home_amount, "initial_home_amount")
    initial_destination_amount = _require_non_negative_finite(
        initial_destination_amount, "initial_destination_amount"
    )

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


def get_trip_expenses(user_id: int, trip_id: int) -> list[dict[str, Any]]:
    """Return all expenses for trip (latest first), only if trip belongs to user_id."""
    with _get_connection() as conn:
        owned = conn.execute(
            "SELECT id FROM trips WHERE id = ? AND user_id = ?",
            (trip_id, user_id),
        ).fetchone()
        if not owned:
            return []

        rows = conn.execute(
            "SELECT * FROM expenses WHERE trip_id = ? ORDER BY id DESC",
            (trip_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def confirm_expense(
    user_id: int,
    trip_id: int,
    amount_destination: float,
) -> dict[str, Any]:
    """
    Atomically confirm an expense against the trip's CURRENT persisted state.

    Runs in one transaction: verifies the trip belongs to user_id, reads the
    live rate/balances (ignoring any stale precomputed values a caller might
    have drafted earlier), inserts the expense, and updates both balances.
    Either everything commits or nothing does. Overspending is allowed --
    resulting balances may be negative.

    Returns {"success": False, "error": "trip_not_found"} when the trip does
    not exist or does not belong to user_id. On success, returns the trip_id,
    the (possibly recomputed) amount_home, and the new balances so the caller
    can render the resulting state without a second query.

    Raises ValueError -- before any DB write is attempted -- if
    amount_destination is not a finite number > 0. Also defends against a
    corrupted/pre-existing row: if the trip's stored rate or balances are
    somehow non-finite, or the computed amount_home/new balances would be
    non-finite, the transaction is rolled back and ValueError is raised
    instead of writing NaN/inf into SQLite.
    """
    amount_destination = _require_positive_finite(amount_destination, "amount_destination")

    created_at = _now_iso()
    conn = _get_manual_transaction_connection()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        trip_row = conn.execute(
            "SELECT * FROM trips WHERE id = ? AND user_id = ?",
            (trip_id, user_id),
        ).fetchone()
        if trip_row is None:
            conn.execute("ROLLBACK;")
            return {"success": False, "error": "trip_not_found"}

        trip = dict(trip_row)
        rate = _require_positive_finite(trip["rate"], "trip.rate")
        current_balance_destination = _require_finite(
            trip["balance_destination"], "trip.balance_destination"
        )
        current_balance_home = _require_finite(trip["balance_home"], "trip.balance_home")

        amount_home = _require_finite(amount_destination / rate, "amount_home")
        new_balance_destination = _require_finite(
            current_balance_destination - amount_destination, "balance_destination"
        )
        new_balance_home = _require_finite(current_balance_home - amount_home, "balance_home")

        conn.execute(
            """
            INSERT INTO expenses (trip_id, amount_destination, amount_home, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (trip_id, amount_destination, amount_home, created_at),
        )
        conn.execute(
            """
            UPDATE trips
            SET balance_home = ?, balance_destination = ?
            WHERE id = ? AND user_id = ?
            """,
            (new_balance_home, new_balance_destination, trip_id, user_id),
        )
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    return {
        "success": True,
        "trip_id": trip_id,
        "amount_destination": amount_destination,
        "amount_home": amount_home,
        "rate": rate,
        "balance_home": new_balance_home,
        "balance_destination": new_balance_destination,
        "home_currency": trip["home_currency"],
        "destination_currency": trip["destination_currency"],
        "created_at": created_at,
    }


def update_trip_rate(trip_id: int, user_id: int, new_rate: float) -> bool:
    """Update trip exchange rate for a trip owned by user_id. Return True when trip exists."""
    new_rate = _require_positive_finite(new_rate, "new_rate")
    with _get_connection() as conn:
        cursor = conn.execute(
            "UPDATE trips SET rate = ? WHERE id = ? AND user_id = ?",
            (new_rate, trip_id, user_id),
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

    result = confirm_expense(user_id=test_user_id, trip_id=trip_id, amount_destination=25.5)
    print("Confirmed expense:", result)

    expenses = get_trip_expenses(test_user_id, trip_id)
    print("Trip expenses:", expenses)
