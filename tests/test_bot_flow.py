"""Thin end-to-end test of the actual bot.py handlers (not just the DB layer).

pyTelegramBotAPI's @bot.message_handler / @bot.callback_query_handler
decorators return the original function unchanged, so handlers can be
called directly with small fake Message/CallbackQuery objects. bot.send_message
and bot.answer_callback_query are monkeypatched to recorders -- no Telegram
call is ever made.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

import database


class _FakeUser:
    def __init__(self, user_id):
        self.id = user_id


class _FakeChat:
    def __init__(self, chat_id):
        self.id = chat_id


class _FakeMessage:
    def __init__(self, user_id, text, chat_id=None):
        self.from_user = _FakeUser(user_id)
        self.chat = _FakeChat(chat_id if chat_id is not None else user_id)
        self.text = text


class _FakeCallback:
    def __init__(self, user_id, data, call_id="cb1", chat_id=None):
        self.from_user = _FakeUser(user_id)
        self.message = _FakeMessage(user_id, "", chat_id)
        self.data = data
        self.id = call_id


def _make_recorder(monkeypatch, bot_module):
    sent = []
    monkeypatch.setattr(bot_module.bot, "send_message", lambda chat_id, text, **kw: sent.append(text))
    monkeypatch.setattr(bot_module.bot, "answer_callback_query", lambda call_id, **kw: None)
    return sent


def test_expense_flow_persists_and_allows_overspend(tmp_db, monkeypatch):
    # bot.py does `from database import confirm_expense, ...`, so these names
    # already reference the same function objects as database.*; the tmp_db
    # fixture's monkeypatch of database.DB_PATH applies to calls made through
    # either name, since both point at the same code reading the same module
    # global at call time. No extra patching of bot.* is needed here.
    import bot as bot_module

    sent = _make_recorder(monkeypatch, bot_module)
    user_id = 777

    trip_id = database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )

    # User sends an expense amount larger than the remaining destination balance.
    bot_module.handle_text(_FakeMessage(user_id, "15"))
    state, state_data = bot_module.get_state(user_id)
    assert state == bot_module.STATE_WAIT_EXPENSE_CONFIRM
    assert state_data["trip_id"] == trip_id
    assert state_data["amount_destination"] == 15.0

    # User confirms via the inline button callback.
    bot_module.handle_callbacks(_FakeCallback(user_id, "expense_confirm"))

    trip = database.get_active_trip(user_id)
    assert trip["balance_destination"] < 0
    assert database.get_trip_expenses(user_id, trip_id)

    # A negative-balance warning must be part of the confirmation message.
    assert any("минус" in text for text in sent)

    # State is cleared after confirmation.
    assert bot_module.get_state(user_id) == (None, {})


def test_stale_expense_confirmation_is_rejected(tmp_db, monkeypatch):
    import bot as bot_module

    sent = _make_recorder(monkeypatch, bot_module)
    user_id = 778

    trip_id = database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )

    bot_module.clear_state(user_id)
    bot_module.handle_callbacks(_FakeCallback(user_id, "expense_confirm"))

    assert any("устарело" in text for text in sent)
    assert database.get_trip_expenses(user_id, trip_id) == []


def test_retry_after_successful_commit_does_not_duplicate_expense(tmp_db, monkeypatch):
    """
    Simulates: DB commit succeeds, then sending the Telegram success message
    fails. The draft must already be gone (claimed before the DB call), so
    a client-side retry of the same "expense_confirm" callback must not be
    able to record a second expense.
    """
    import bot as bot_module

    user_id = 780
    trip_id = database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )
    bot_module.set_state(
        user_id, bot_module.STATE_WAIT_EXPENSE_CONFIRM, trip_id=trip_id, amount_destination=5.0
    )

    def failing_send_message(chat_id, text, **kw):
        raise RuntimeError("simulated Telegram send failure")

    monkeypatch.setattr(bot_module.bot, "send_message", failing_send_message)
    monkeypatch.setattr(bot_module.bot, "answer_callback_query", lambda call_id, **kw: None)

    call = _FakeCallback(user_id, "expense_confirm")

    # First attempt: DB commit succeeds, then send_message raises. In real
    # polling this exception is swallowed by the framework's dispatch loop;
    # here the test just needs to observe that it doesn't corrupt state.
    with pytest.raises(RuntimeError):
        bot_module.handle_callbacks(call)

    assert len(database.get_trip_expenses(user_id, trip_id)) == 1

    # Retry (e.g. a client-side resend of the same tap): the draft was
    # already claimed and removed before the first DB call, so this must be
    # a safe no-op, not a second expense.
    with pytest.raises(RuntimeError):
        bot_module.handle_callbacks(call)

    assert len(database.get_trip_expenses(user_id, trip_id)) == 1


def test_concurrent_duplicate_confirmations_record_exactly_one_expense(tmp_db, monkeypatch):
    """
    Two threads race to confirm the same draft (e.g. a double-tap dispatched
    to TeleBot's worker thread pool). Deterministic regardless of exact
    scheduling: a Barrier releases both threads together, and the lock
    inside claim_expense_draft() guarantees exactly one of them ever sees
    the draft, so exactly one expense is ever written -- not "usually one".
    """
    import bot as bot_module

    user_id = 781
    trip_id = database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )
    bot_module.set_state(
        user_id, bot_module.STATE_WAIT_EXPENSE_CONFIRM, trip_id=trip_id, amount_destination=5.0
    )

    _make_recorder(monkeypatch, bot_module)

    barrier = threading.Barrier(2)
    call = _FakeCallback(user_id, "expense_confirm")

    def worker():
        barrier.wait(timeout=5)
        bot_module.handle_callbacks(call)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(database.get_trip_expenses(user_id, trip_id)) == 1


def test_db_failure_before_commit_consumes_draft_and_asks_to_reenter(tmp_db, monkeypatch):
    """
    Documents the chosen retry policy: if database.confirm_expense() raises
    (its own transaction is rolled back before it re-raises), the already-
    claimed draft is NOT restored. The user is told to re-enter the amount
    instead of the bot silently retrying against an operation whose outcome
    this call site cannot independently re-verify.
    """
    import bot as bot_module

    user_id = 782
    trip_id = database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )
    bot_module.set_state(
        user_id, bot_module.STATE_WAIT_EXPENSE_CONFIRM, trip_id=trip_id, amount_destination=5.0
    )

    def failing_confirm_expense(**kwargs):
        raise sqlite3.OperationalError("simulated DB failure before commit")

    monkeypatch.setattr(bot_module, "confirm_expense", failing_confirm_expense)
    sent = _make_recorder(monkeypatch, bot_module)

    bot_module.handle_callbacks(_FakeCallback(user_id, "expense_confirm"))

    assert any("Попробуйте еще раз" in text for text in sent)
    assert database.get_trip_expenses(user_id, trip_id) == []
    # Draft is gone -- retrying must be treated as stale, not re-attempted.
    assert bot_module.get_state(user_id) == (None, {})

    bot_module.handle_callbacks(_FakeCallback(user_id, "expense_confirm"))
    assert any("устарело" in text for text in sent)


def test_zero_expense_is_rejected_before_any_draft_state(tmp_db, monkeypatch):
    import bot as bot_module

    sent = _make_recorder(monkeypatch, bot_module)
    user_id = 779

    database.create_trip(
        user_id=user_id,
        home_country="Russia",
        home_currency="RUB",
        destination_country="Italy",
        destination_currency="EUR",
        rate=0.1,
        initial_home_amount=100.0,
        initial_destination_amount=10.0,
    )

    bot_module.handle_text(_FakeMessage(user_id, "0"))

    assert bot_module.get_state(user_id) == (None, {})
    assert any("больше 0" in text for text in sent)
