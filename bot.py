"""Telegram bot for Currency Travel Bot project."""

from __future__ import annotations

import logging
import math
import os
import threading
from datetime import datetime
from typing import Any

import telebot
from dotenv import load_dotenv
from telebot import types

from countries import get_currency_by_country
from current_api import convert_currency
from database import (
    confirm_expense,
    create_trip,
    get_active_trip,
    get_trip_expenses,
    get_user_trips,
    init_db,
    set_active_trip,
    update_trip_rate,
)

load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

if not TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env")

# Key: Telegram user_id. Value: dialog state + temporary data.
user_states: dict[int, dict[str, Any]] = {}

# TeleBot dispatches updates from a thread pool by default, so two callbacks
# for the same user (a genuine retry after a failed Telegram send, or two
# near-simultaneous taps of the same button) can run concurrently. All reads
# and mutations of user_states go through this lock so "check the state,
# then act on it" is one atomic step instead of a race.
_user_states_lock = threading.RLock()

# State names for simple step-by-step scenarios.
STATE_WAIT_HOME_COUNTRY = "wait_home_country"
STATE_WAIT_DEST_COUNTRY = "wait_dest_country"
STATE_WAIT_RATE_CONFIRM = "wait_rate_confirm"
STATE_WAIT_MANUAL_RATE = "wait_manual_rate"
STATE_WAIT_START_AMOUNT = "wait_start_amount"
STATE_WAIT_SETRATE_VALUE = "wait_setrate_value"
STATE_WAIT_EXPENSE_CONFIRM = "wait_expense_confirm"

bot = telebot.TeleBot(TOKEN, parse_mode="HTML")


def get_main_menu_keyboard() -> types.InlineKeyboardMarkup:
    """Build inline main menu keyboard."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Создать новое путешествие", callback_data="menu_newtrip"),
        types.InlineKeyboardButton("Мои путешествия", callback_data="menu_trips"),
    )
    kb.add(
        types.InlineKeyboardButton("Баланс", callback_data="menu_balance"),
        types.InlineKeyboardButton("История расходов", callback_data="menu_history"),
    )
    kb.add(types.InlineKeyboardButton("Изменить курс", callback_data="menu_setrate"))
    return kb


def format_money(value: float, currency: str) -> str:
    """Pretty amount formatter for bot messages."""
    return f"{value:,.2f} {currency}".replace(",", " ")


def safe_parse_number(text: str) -> float | None:
    """Parse float from user text safely (supports comma decimal separator).

    Rejects non-finite results (NaN, inf, -inf): Python's float() accepts
    strings like "nan"/"inf" as valid numbers, which must not reach money
    calculations or persistence.
    """
    if not text:
        return None
    cleaned = text.strip().replace(" ", "").replace(",", ".")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value


def format_datetime(value: str) -> str:
    """Convert ISO datetime string to readable format."""
    if not value:
        return "-"
    normalized = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def set_state(user_id: int, state: str, **data: Any) -> None:
    """Set/update state for user."""
    with _user_states_lock:
        user_states[user_id] = {"state": state, "data": data}


def clear_state(user_id: int) -> None:
    """Clear dialog state for user."""
    with _user_states_lock:
        user_states.pop(user_id, None)


def get_state(user_id: int) -> tuple[str | None, dict[str, Any]]:
    """Get user state and data payload."""
    with _user_states_lock:
        payload = user_states.get(user_id, {})
        return payload.get("state"), payload.get("data", {})


def claim_expense_draft(user_id: int) -> dict[str, Any] | None:
    """
    Atomically check that user_id has an expense draft awaiting confirmation
    and remove it in the same locked step, so it can be used at most once.

    This makes expense confirmation one-shot: whichever caller sees the
    draft first -- a genuine retry after a Telegram send failure that
    followed a successful DB commit, or a second thread handling a
    near-simultaneous duplicate tap of the same button -- consumes it.
    Every other caller sees no draft and must treat the confirmation as
    stale/expired instead of being able to call database.confirm_expense()
    again for the same draft.
    """
    with _user_states_lock:
        payload = user_states.get(user_id)
        if not payload or payload.get("state") != STATE_WAIT_EXPENSE_CONFIRM:
            return None
        del user_states[user_id]
        return payload.get("data", {})


def show_main_menu(chat_id: int, text: str = "Выберите действие 👇") -> None:
    bot.send_message(chat_id, text, reply_markup=get_main_menu_keyboard())


def start_newtrip_flow(chat_id: int, user_id: int) -> None:
    logger.info("Start new trip flow | user_id=%s", user_id)
    clear_state(user_id)
    set_state(user_id, STATE_WAIT_HOME_COUNTRY)
    bot.send_message(
        chat_id,
        "✈️ Начнем путешествие!\nВведите страну отправления (например: Россия, RU, RUS, Germany):",
    )


def send_balance(chat_id: int, user_id: int) -> None:
    trip = get_active_trip(user_id)
    if not trip:
        show_main_menu(chat_id, "🌍 Активной поездки пока нет.\nНажмите «Создать новое путешествие», и я помогу все настроить.")
        return

    text = (
        "💰 Баланс активной поездки:\n"
        f"• Дома: <b>{format_money(trip['balance_home'], trip['home_currency'])}</b>\n"
        f"• В поездке: <b>{format_money(trip['balance_destination'], trip['destination_currency'])}</b>\n"
        f"• Курс: 1 {trip['home_currency']} = {trip['rate']:.6f} {trip['destination_currency']}"
    )
    show_main_menu(chat_id, text)


def send_history(chat_id: int, user_id: int) -> None:
    trip = get_active_trip(user_id)
    if not trip:
        show_main_menu(chat_id, "🌍 Сейчас нет активной поездки.\nСначала создайте новую поездку.")
        return

    expenses = get_trip_expenses(user_id, trip["id"])
    if not expenses:
        show_main_menu(chat_id, "🧾 Расходов пока нет.\nОтправьте сумму числом, и я предложу сохранить расход.")
        return

    lines = ["🧾 История расходов (сначала новые):"]
    for item in expenses[:20]:
        lines.append(
            f"{format_datetime(str(item.get('created_at', '')))} — "
            f"{format_money(item['amount_destination'], trip['destination_currency'])} "
            f"= {format_money(item['amount_home'], trip['home_currency'])}"
        )
    show_main_menu(chat_id, "\n".join(lines))


def send_trips_menu(chat_id: int, user_id: int) -> None:
    trips = get_user_trips(user_id)
    if not trips:
        show_main_menu(chat_id, "✈️ У вас пока нет поездок.\nНажмите «Создать новое путешествие».")
        return

    kb = types.InlineKeyboardMarkup(row_width=1)
    for trip in trips:
        active_mark = " (активна)" if trip["is_active"] else ""
        label = (
            f"{trip['home_country']} ({trip['home_currency']}) -> "
            f"{trip['destination_country']} ({trip['destination_currency']}){active_mark}"
        )
        kb.add(types.InlineKeyboardButton(label, callback_data=f"trip_set:{trip['id']}"))

    kb.add(types.InlineKeyboardButton("Назад в меню", callback_data="menu_main"))
    bot.send_message(chat_id, "🌍 Ваши поездки.\nВыберите, какую сделать активной:", reply_markup=kb)


def start_setrate_flow(chat_id: int, user_id: int) -> None:
    trip = get_active_trip(user_id)
    if not trip:
        show_main_menu(chat_id, "🌍 Нет активной поездки.\nСначала создайте поездку.")
        return

    set_state(user_id, STATE_WAIT_SETRATE_VALUE)
    bot.send_message(
        chat_id,
        "💱 Введите новый курс вручную в формате:\n"
        f"1 {trip['home_currency']} = ? {trip['destination_currency']}",
    )


@bot.message_handler(commands=["start"])
def handle_start(message: types.Message) -> None:
    logger.info("/start command | user_id=%s", message.from_user.id)
    clear_state(message.from_user.id)
    text = (
        "👋 Привет! Я <b>Currency Travel Bot</b>.\n\n"
        "Помогу удобно вести бюджет в поездке 🌍\n"
        "• ✈️ создавать поездки\n"
        "• 💱 конвертировать валюты и хранить курс\n"
        "• 💸 учитывать расходы\n"
        "• 💰 показывать баланс\n"
        "• 🧾 хранить историю трат\n\n"
        "Выберите действие в меню ниже 👇"
    )
    show_main_menu(message.chat.id, text)


@bot.message_handler(commands=["newtrip"])
def handle_newtrip_command(message: types.Message) -> None:
    start_newtrip_flow(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["balance"])
def handle_balance_command(message: types.Message) -> None:
    send_balance(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["history"])
def handle_history_command(message: types.Message) -> None:
    send_history(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["setrate"])
def handle_setrate_command(message: types.Message) -> None:
    start_setrate_flow(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["trips"])
def handle_trips_command(message: types.Message) -> None:
    send_trips_menu(message.chat.id, message.from_user.id)


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call: types.CallbackQuery) -> None:
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    data = call.data or ""

    try:
        if data == "menu_newtrip":
            start_newtrip_flow(chat_id, user_id)
        elif data == "menu_trips":
            send_trips_menu(chat_id, user_id)
        elif data == "menu_balance":
            send_balance(chat_id, user_id)
        elif data == "menu_history":
            send_history(chat_id, user_id)
        elif data == "menu_setrate":
            start_setrate_flow(chat_id, user_id)
        elif data == "menu_main":
            show_main_menu(chat_id)
        elif data == "rate_accept":
            state, state_data = get_state(user_id)
            if state != STATE_WAIT_RATE_CONFIRM:
                bot.send_message(chat_id, "⚠️ Этот шаг уже неактуален.\nНачните создание поездки заново: /newtrip")
            else:
                set_state(user_id, STATE_WAIT_START_AMOUNT, **state_data)
                bot.send_message(chat_id, "💰 Введите стартовую сумму в домашней валюте:")
        elif data == "rate_manual":
            state, state_data = get_state(user_id)
            if state != STATE_WAIT_RATE_CONFIRM:
                bot.send_message(chat_id, "⚠️ Этот шаг уже неактуален.\nНачните создание поездки заново: /newtrip")
            else:
                set_state(user_id, STATE_WAIT_MANUAL_RATE, **state_data)
                bot.send_message(chat_id, "💱 Введите курс вручную (положительное число):")
        elif data.startswith("trip_set:"):
            trip_id = int(data.split(":", maxsplit=1)[1])
            if set_active_trip(user_id, trip_id):
                show_main_menu(chat_id, "✅ Готово! Активная поездка переключена.")
            else:
                bot.send_message(chat_id, "⚠️ Не удалось переключить поездку.\nПроверьте, что она принадлежит вам.")
        elif data == "expense_confirm":
            # claim_expense_draft() atomically checks-and-removes the draft.
            # Only the caller that wins the claim may write to the DB, so a
            # duplicate tap, a retry after a failed Telegram send, or two
            # near-simultaneous callbacks can never confirm the same draft
            # twice -- every loser simply sees no draft.
            claimed_data = claim_expense_draft(user_id)
            if claimed_data is None:
                bot.send_message(chat_id, "⚠️ Подтверждение устарело или уже обработано.\nОтправьте сумму заново.")
                return

            trip_id = claimed_data.get("trip_id")
            if trip_id is None:
                bot.send_message(chat_id, "⚠️ Не удалось определить поездку для расхода.\nОтправьте сумму заново.")
                return

            amount_destination = float(claimed_data["amount_destination"])

            try:
                result = confirm_expense(
                    user_id=user_id,
                    trip_id=int(trip_id),
                    amount_destination=amount_destination,
                )
            except Exception:
                # The draft was already claimed (removed) above, and
                # database.confirm_expense() rolls back its own transaction
                # before re-raising on any error. Deliberately do NOT
                # restore the draft here: the user just re-enters the
                # amount instead of risking a retry against a commit whose
                # outcome this call site cannot re-verify.
                logger.exception(
                    "DB error while saving expense | user_id=%s trip_id=%s", user_id, trip_id
                )
                bot.send_message(chat_id, "⚠️ Не удалось сохранить расход.\nПопробуйте еще раз чуть позже.")
                return

            if not result.get("success"):
                show_main_menu(chat_id, "⚠️ Поездка для этого расхода не найдена.")
                return

            logger.info(
                "Expense confirmed | user_id=%s trip_id=%s amount_dest=%.2f amount_home=%.2f",
                user_id,
                trip_id,
                result["amount_destination"],
                result["amount_home"],
            )

            new_balance_home = result["balance_home"]
            new_balance_destination = result["balance_destination"]

            warning = ""
            if new_balance_home < 0 or new_balance_destination < 0:
                warning = "\n\n⚠️ Внимание: баланс ушел в минус."

            bot.send_message(
                chat_id,
                "✅ Расход учтен.\n"
                f"Новый остаток: {format_money(new_balance_destination, result['destination_currency'])} "
                f"и {format_money(new_balance_home, result['home_currency'])}{warning}",
            )
        elif data == "expense_cancel":
            clear_state(user_id)
            bot.send_message(chat_id, "👌 Расход отменен.")
    finally:
        bot.answer_callback_query(call.id)


@bot.message_handler(func=lambda message: True, content_types=["text"])
def handle_text(message: types.Message) -> None:
    user_id = message.from_user.id
    chat_id = message.chat.id
    text = (message.text or "").strip()
    state, state_data = get_state(user_id)

    if state == STATE_WAIT_HOME_COUNTRY:
        country_info = get_currency_by_country(text)
        if not country_info.get("success"):
            bot.send_message(
                chat_id,
                f"⚠️ Не удалось определить страну: {country_info.get('error')}\n"
                "Пожалуйста, попробуйте еще раз.",
            )
            return

        logger.info(
            "Home country resolved | user_id=%s country=%s currency=%s",
            user_id,
            country_info.get("country_name_ru"),
            country_info.get("currency_code"),
        )
        set_state(
            user_id,
            STATE_WAIT_DEST_COUNTRY,
            home_country=country_info.get("country_name_ru", country_info["country_name"]),
            home_currency=country_info["currency_code"],
        )
        bot.send_message(chat_id, "✅ Отлично! Теперь введите страну назначения:")
        return

    if state == STATE_WAIT_DEST_COUNTRY:
        country_info = get_currency_by_country(text)
        if not country_info.get("success"):
            bot.send_message(
                chat_id,
                f"⚠️ Не удалось определить страну: {country_info.get('error')}\n"
                "Пожалуйста, попробуйте еще раз.",
            )
            return

        logger.info(
            "Destination country resolved | user_id=%s country=%s currency=%s",
            user_id,
            country_info.get("country_name_ru"),
            country_info.get("currency_code"),
        )
        home_currency = state_data["home_currency"]
        destination_currency = country_info["currency_code"]
        rate_payload = convert_currency(1.0, home_currency, destination_currency)

        if rate_payload.get("success"):
            rate = float(rate_payload["rate"])
            source = str(rate_payload.get("source", ""))
            source_text = "Currencylayer"
            if source == "fallback_live":
                source_text = "Currencylayer (резервный расчет через USD)"

            logger.info(
                "Rate fetched | user_id=%s %s->%s rate=%.6f source=%s",
                user_id,
                home_currency,
                destination_currency,
                rate,
                source,
            )
            set_state(
                user_id,
                STATE_WAIT_RATE_CONFIRM,
                home_country=state_data["home_country"],
                home_currency=home_currency,
                destination_country=country_info.get("country_name_ru", country_info["country_name"]),
                destination_currency=destination_currency,
                rate=rate,
            )
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("Да", callback_data="rate_accept"),
                types.InlineKeyboardButton("Ввести вручную", callback_data="rate_manual"),
            )
            bot.send_message(
                chat_id,
                "💱 Нашел курс:\n"
                f"1 {home_currency} = {rate:.6f} {destination_currency}\n"
                f"Источник курса: {source_text}\n\nПодходит?",
                reply_markup=kb,
            )
            return

        # If API fails, user can continue with manual rate.
        logger.error(
            "API rate error | user_id=%s %s->%s error=%s",
            user_id,
            home_currency,
            destination_currency,
            rate_payload,
        )
        set_state(
            user_id,
            STATE_WAIT_MANUAL_RATE,
            home_country=state_data["home_country"],
            home_currency=home_currency,
            destination_country=country_info.get("country_name_ru", country_info["country_name"]),
            destination_currency=destination_currency,
        )
        bot.send_message(
            chat_id,
            "⚠️ Не получилось получить курс автоматически.\n"
            "Введите курс вручную (положительное число):",
        )
        return

    if state == STATE_WAIT_MANUAL_RATE:
        value = safe_parse_number(text)
        if value is None or value <= 0:
            bot.send_message(chat_id, "⚠️ Курс должен быть положительным числом.\nПопробуйте еще раз.")
            return

        next_data = dict(state_data)
        next_data["rate"] = value
        set_state(user_id, STATE_WAIT_START_AMOUNT, **next_data)
        bot.send_message(chat_id, "✅ Принято. Теперь введите стартовую сумму в домашней валюте:")
        return

    if state == STATE_WAIT_START_AMOUNT:
        start_home_amount = safe_parse_number(text)
        if start_home_amount is None or start_home_amount < 0:
            bot.send_message(chat_id, "⚠️ Сумма должна быть числом не меньше 0.\nПопробуйте еще раз.")
            return

        rate = float(state_data["rate"])
        initial_destination_amount = start_home_amount * rate

        try:
            trip_id = create_trip(
                user_id=user_id,
                home_country=state_data["home_country"],
                home_currency=state_data["home_currency"],
                destination_country=state_data["destination_country"],
                destination_currency=state_data["destination_currency"],
                rate=rate,
                initial_home_amount=start_home_amount,
                initial_destination_amount=initial_destination_amount,
            )
            logger.info(
                "Trip created | user_id=%s trip_id=%s %s->%s",
                user_id,
                trip_id,
                state_data["home_country"],
                state_data["destination_country"],
            )
        except Exception:
            logger.exception("DB error while creating trip | user_id=%s", user_id)
            bot.send_message(chat_id, "⚠️ Не удалось создать поездку.\nПопробуйте чуть позже.")
            clear_state(user_id)
            return

        clear_state(user_id)
        show_main_menu(
            chat_id,
            "✅ Поездка создана и активирована!\n"
            f"• Откуда: {state_data['home_country']} ({state_data['home_currency']})\n"
            f"• Куда: {state_data['destination_country']} ({state_data['destination_currency']})\n"
            f"• Курс: 1 {state_data['home_currency']} = {rate:.6f} {state_data['destination_currency']}\n"
            f"• Стартовый баланс: {format_money(start_home_amount, state_data['home_currency'])}\n"
            f"• В валюте поездки: {format_money(initial_destination_amount, state_data['destination_currency'])}",
        )
        return

    if state == STATE_WAIT_SETRATE_VALUE:
        trip = get_active_trip(user_id)
        if not trip:
            clear_state(user_id)
            bot.send_message(chat_id, "🌍 Активная поездка не найдена.")
            return

        new_rate = safe_parse_number(text)
        if new_rate is None or new_rate <= 0:
            bot.send_message(chat_id, "⚠️ Нужен положительный числовой курс.\nПопробуйте еще раз.")
            return

        ok = update_trip_rate(trip["id"], user_id, new_rate)
        clear_state(user_id)
        if not ok:
            bot.send_message(chat_id, "⚠️ Не удалось обновить курс.\nПопробуйте позже.")
            return

        bot.send_message(
            chat_id,
            f"✅ Курс обновлен: 1 {trip['home_currency']} = {new_rate:.6f} {trip['destination_currency']}",
        )
        return

    # If user has active trip, any number is treated as expense draft.
    value = safe_parse_number(text)
    if value is None:
        bot.send_message(chat_id, "🙂 Не совсем понял сообщение.\nВыберите действие в меню или отправьте сумму расхода числом.")
        return

    if value <= 0:
        bot.send_message(chat_id, "⚠️ Расход должен быть числом больше 0.\nВведите положительную сумму.")
        return

    trip = get_active_trip(user_id)
    if not trip:
        bot.send_message(chat_id, "🌍 Нет активной поездки.\nСначала создайте новую.")
        return

    rate = float(trip["rate"])
    if rate <= 0:
        bot.send_message(chat_id, "⚠️ Текущий курс поездки некорректный.\nИспользуйте /setrate для обновления.")
        return

    # amount_home here is a preview only (computed from the rate at draft time).
    # The actual confirmation recomputes it from the trip's live rate/balances,
    # so a stale draft can never desync from what gets persisted.
    amount_destination = value
    amount_home = amount_destination / rate

    set_state(
        user_id,
        STATE_WAIT_EXPENSE_CONFIRM,
        trip_id=trip["id"],
        amount_destination=amount_destination,
    )

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Учесть как расход", callback_data="expense_confirm"),
        types.InlineKeyboardButton("Отмена", callback_data="expense_cancel"),
    )
    bot.send_message(
        chat_id,
        f"{format_money(amount_destination, trip['destination_currency'])} = "
        f"{format_money(amount_home, trip['home_currency'])}\n"
        "💸 Подтвердить расход?",
        reply_markup=kb,
    )


if __name__ == "__main__":
    init_db()
    logger.info("Currency Travel Bot is running...")
    bot.infinity_polling(skip_pending=True)
