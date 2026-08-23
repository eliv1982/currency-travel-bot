"""Numeric invariants enforced at the DATABASE boundary itself.

bot.py's safe_parse_number() already rejects NaN/inf and enforces sign at
the Telegram input layer, but that is a UI-layer guard, not a DB-layer one.
These tests call database.py functions directly, bypassing bot.py entirely,
to prove SQLite can never receive NaN/+inf/-inf/invalid-sign values through
any supported write entry point -- and that a rejected call leaves no
partial mutation behind.
"""

from __future__ import annotations

import math

import pytest

import database


INVALID_FINITE_VALUES = [float("nan"), float("inf"), float("-inf")]


def _make_trip(user_id=1, rate=0.1, initial_home=100.0, initial_dest=10.0):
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


@pytest.mark.parametrize("bad_rate", INVALID_FINITE_VALUES + [0.0, -1.0])
def test_create_trip_rejects_invalid_rate(tmp_db, bad_rate):
    with pytest.raises(ValueError):
        database.create_trip(
            user_id=1,
            home_country="Russia",
            home_currency="RUB",
            destination_country="Italy",
            destination_currency="EUR",
            rate=bad_rate,
            initial_home_amount=100.0,
            initial_destination_amount=10.0,
        )
    assert database.get_user_trips(1) == []


@pytest.mark.parametrize("bad_amount", INVALID_FINITE_VALUES + [-1.0])
def test_create_trip_rejects_invalid_starting_amount(tmp_db, bad_amount):
    with pytest.raises(ValueError):
        database.create_trip(
            user_id=1,
            home_country="Russia",
            home_currency="RUB",
            destination_country="Italy",
            destination_currency="EUR",
            rate=0.1,
            initial_home_amount=bad_amount,
            initial_destination_amount=10.0,
        )
    assert database.get_user_trips(1) == []


def test_create_trip_accepts_zero_starting_amount(tmp_db):
    trip_id = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=0.0,
        initial_destination_amount=0.0,
    )
    trip = database.get_active_trip(1)
    assert trip["id"] == trip_id
    assert trip["balance_home"] == 0.0


@pytest.mark.parametrize("bad_amount", INVALID_FINITE_VALUES + [0.0, -5.0])
def test_confirm_expense_rejects_invalid_amount_before_any_write(tmp_db, bad_amount):
    trip_id = _make_trip()

    with pytest.raises(ValueError):
        database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=bad_amount)

    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == 10.0
    assert trip["balance_home"] == 100.0
    assert database.get_trip_expenses(1, trip_id) == []


def test_confirm_expense_accepts_valid_finite_positive_amount(tmp_db):
    trip_id = _make_trip()
    result = database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=1.0)
    assert result["success"] is True


def test_confirm_expense_rejects_corrupted_stored_rate_without_partial_write(tmp_db, monkeypatch):
    """
    Defense in depth: even if a trip row somehow has a non-finite rate
    already persisted (e.g. a hand-edited or pre-existing DB), confirming
    an expense against it must not silently write more bad data -- it must
    reject and roll back cleanly instead.
    """
    trip_id = _make_trip()

    conn = database._get_connection()
    with conn:
        # Bypass create_trip()/update_trip_rate() validation on purpose to
        # simulate a corrupted row already sitting in the database.
        conn.execute("UPDATE trips SET rate = ? WHERE id = ?", (float("inf"), trip_id))

    with pytest.raises(ValueError):
        database.confirm_expense(user_id=1, trip_id=trip_id, amount_destination=1.0)

    assert database.get_trip_expenses(1, trip_id) == []
    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == 10.0


@pytest.mark.parametrize("bad_rate", INVALID_FINITE_VALUES + [0.0, -2.0])
def test_update_trip_rate_rejects_invalid_rate(tmp_db, bad_rate):
    trip_id = _make_trip()

    with pytest.raises(ValueError):
        database.update_trip_rate(trip_id, user_id=1, new_rate=bad_rate)

    trip = database.get_active_trip(1)
    assert trip["rate"] == 0.1


def test_update_trip_rate_accepts_valid_finite_positive_rate(tmp_db):
    trip_id = _make_trip()
    assert database.update_trip_rate(trip_id, user_id=1, new_rate=0.5) is True
    assert database.get_active_trip(1)["rate"] == 0.5


def test_invalid_finite_values_are_actually_non_finite():
    # Sanity check on the fixture data itself.
    assert all(not math.isfinite(v) for v in INVALID_FINITE_VALUES)
