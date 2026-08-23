"""Ownership regression tests: user B must never be able to read or mutate
user A's trip, across every operation that takes a trip id.
"""

from __future__ import annotations

import database


def test_user_cannot_activate_another_users_trip(tmp_db):
    trip_a = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.01,
        initial_home_amount=1000.0,
        initial_destination_amount=10.0,
    )
    database.create_trip(
        user_id=2,
        home_country="Germany",
        home_currency="EUR",
        destination_country="Japan",
        destination_currency="JPY",
        rate=150.0,
        initial_home_amount=500.0,
        initial_destination_amount=75000.0,
    )

    assert database.set_active_trip(user_id=2, trip_id=trip_a) is False
    # user 2's own active trip must remain untouched.
    assert database.get_active_trip(2)["home_currency"] == "EUR"


def test_user_cannot_confirm_expense_on_another_users_trip(tmp_db):
    trip_a = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.01,
        initial_home_amount=1000.0,
        initial_destination_amount=10.0,
    )

    result = database.confirm_expense(user_id=2, trip_id=trip_a, amount_destination=5.0)

    assert result["success"] is False
    # trip_a's balance and expense history must be untouched.
    trip = database.get_active_trip(1)
    assert trip["balance_destination"] == 10.0
    assert database.get_trip_expenses(1, trip_a) == []


def test_user_cannot_read_another_users_trip_expenses(tmp_db):
    trip_a = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.01,
        initial_home_amount=1000.0,
        initial_destination_amount=10.0,
    )
    database.confirm_expense(user_id=1, trip_id=trip_a, amount_destination=2.0)

    # get_trip_expenses() itself must verify ownership -- a caller who knows
    # (or guesses) another user's trip id must not be able to read its
    # expense history through this low-level function.
    assert database.get_trip_expenses(2, trip_a) == []
    assert len(database.get_trip_expenses(1, trip_a)) == 1


def test_user_cannot_update_rate_of_another_users_trip(tmp_db):
    trip_a = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.01,
        initial_home_amount=1000.0,
        initial_destination_amount=10.0,
    )

    assert database.update_trip_rate(trip_a, user_id=2, new_rate=99.0) is False
    assert database.get_active_trip(1)["rate"] == 0.01


def test_history_and_balance_are_scoped_to_owning_user(tmp_db):
    trip_a = database.create_trip(
        user_id=1,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.01,
        initial_home_amount=1000.0,
        initial_destination_amount=10.0,
    )
    database.confirm_expense(user_id=1, trip_id=trip_a, amount_destination=2.0)

    # user 2 has no trips at all, so their view must be empty regardless
    # of user 1's trip id.
    assert database.get_active_trip(2) is None
    assert database.get_user_trips(2) == []
