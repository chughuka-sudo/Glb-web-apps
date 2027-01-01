import asyncio
import logging
import os
import random
import re
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

import database as db

logging.basicConfig(level=logging.INFO)
TOKEN = os.getenv("BOT_TOKEN", "")
MAIN_ADMIN_ID = int(os.getenv("MAIN_ADMIN_ID", "0"))
PAGE_SIZE = 8

if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable")
if not MAIN_ADMIN_ID:
    raise RuntimeError("Set MAIN_ADMIN_ID environment variable")

bot = Bot(TOKEN)
dp = Dispatcher()


class DuelState:
    """Runtime state for one group chat's takeover game."""
    def __init__(self):
        self.active = False
        self.current_player = None
        self.timer_task = None
        self.announcement_message_id = None
        self.timer_seconds = 120
        self.prize = ""
        self.start_time = None
        self.timer_generation = 0
        self.lock = asyncio.Lock()


duel_games: dict[int, DuelState] = {}


class PhotoSetup(StatesGroup):
    waiting_photo = State()


class AdminInput(StatesGroup):
    waiting_chance = State()
    waiting_reward = State()
    waiting_admin_add = State()
    waiting_admin_remove = State()


async def is_admin(user_id: int) -> bool:
    return await db.is_admin(user_id, MAIN_ADMIN_ID)


def admin_reply_keyboard(main_admin: bool = False):
    rows = [
        [KeyboardButton(text="🎁 Победители"), KeyboardButton(text="📊 Текущий шанс")],
        [KeyboardButton(text="🎲 Изменить шанс"), KeyboardButton(text="➕ Добавить награду")],
        [KeyboardButton(text="➖ Удалить награду")],
        [KeyboardButton(text="🎛 Режим игры")],
        [KeyboardButton(text="▶️ Включить"), KeyboardButton(text="⏸ Выключить")],
        [KeyboardButton(text="🖼 Фото команд"), KeyboardButton(text="👥 Список админов")],
        [KeyboardButton(text="🚫 Игнор-лист")],
        [KeyboardButton(text="❔ Помощь")],
    ]
    if main_admin:
        rows.insert(4, [
            KeyboardButton(text="➕ Добавить админа"),
            KeyboardButton(text="➖ Удалить админа"),
        ])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выбери действие администратора",
    )


def photo_event_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Включение", callback_data="setphoto:enabled")],
        [InlineKeyboardButton(text="Выключение", callback_data="setphoto:disabled")],
        [InlineKeyboardButton(text="Выигрыш", callback_data="setphoto:win")],
        [InlineKeyboardButton(text="Отмена", callback_data="cancelphoto")],
    ])


def format_duration(total_seconds: int) -> str:
    seconds = max(0, int(total_seconds))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if hours:
        parts.append(f"{hours} ч")
    if minutes:
        parts.append(f"{minutes} мин")
    if seconds or not parts:
        parts.append(f"{seconds} сек")
    return " ".join(parts)


DURATION_RE = re.compile(
    r"^\s*((?:\d+\s*(?:час(?:а|ов)?|ч|минут(?:а|ы)?|мин|секунд(?:а|ы|у)?|сек|с)\s*)+)",
    re.IGNORECASE,
)
DURATION_PART_RE = re.compile(
    r"(\d+)\s*(час(?:а|ов)?|ч|минут(?:а|ы)?|мин|секунд(?:а|ы|у)?|сек|с)",
    re.IGNORECASE,
)


def parse_duration_and_prize(value: str):
    match = DURATION_RE.match(value)
    if not match:
        return None, value.strip()
    total = 0
    for amount_text, unit in DURATION_PART_RE.findall(match.group(1)):
        amount = int(amount_text)
        unit = unit.lower()
        if unit.startswith(("час", "ч")):
            total += amount * 3600
        elif unit.startswith("мин"):
            total += amount * 60
        else:
            total += amount
    if not 10 <= total <= 86400:
        return None, value.strip()
    return total, value[match.end():].strip()


def mode_control_keyboard(mode: str, timer_seconds: int):
    chance_label = "✅ 🎲 Шанс" if mode == "chance" else "🎲 Шанс"
    duel_label = "✅ ⚡ Перебив" if mode == "duel" else "⚡ Перебив"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=chance_label, callback_data="mode:chance"),
            InlineKeyboardButton(text=duel_label, callback_data="mode:duel"),
        ],
        [
            InlineKeyboardButton(text="➖ 30 сек", callback_data="dueltimer:-30"),
            InlineKeyboardButton(text=f"⏱ {format_duration(timer_seconds)}", callback_data="dueltimer:show"),
            InlineKeyboardButton(text="➕ 30 сек", callback_data="dueltimer:30"),
        ],
    ])


async def show_mode_settings(message: Message):
    mode = await db.get_setting("mode", "chance")
    timer_seconds = int(await db.get_setting("duel_timer_seconds", "120"))
    mode_name = "Шанс" if mode == "chance" else "Перебив"
    await message.answer(
        f"Текущий режим: {mode_name}\n"
        f"Таймер перебива: {format_duration(timer_seconds)}\n\n"
        "Выбери режим. В режиме «Перебив» игру запускает администратор командой /start_game в группе. Можно указать время и приз: /start_game 2 минуты 30 секунд Телефон.",
        reply_markup=mode_control_keyboard(mode, timer_seconds),
    )


async def stop_all_duel_games(reason: str):
    for chat_id, game_state in list(duel_games.items()):
        async with game_state.lock:
            if game_state.timer_task and not game_state.timer_task.done():
                game_state.timer_task.cancel()
            game_state.timer_task = None
            game_state.active = False
            game_state.current_player = None
            message_id = game_state.announcement_message_id
            game_state.announcement_message_id = None
            if message_id:
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=message_id,
                        text=f"⏹ Игра остановлена: {reason}.",
                    )
                except Exception:
                    logging.exception("Could not edit stopped duel message in chat_id=%s", chat_id)


async def start_duel(message: Message, arguments: str = ""):
    chat_id = message.chat.id
    game_state = duel_games.setdefault(chat_id, DuelState())
    requested_timer, prize = parse_duration_and_prize(arguments)
    timer_seconds = requested_timer or max(10, int(await db.get_setting("duel_timer_seconds", "120")))
    async with game_state.lock:
        game_state.timer_generation += 1
        if game_state.timer_task and not game_state.timer_task.done():
            game_state.timer_task.cancel()
        old_message_id = game_state.announcement_message_id
        if old_message_id:
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=old_message_id, text="⏹ Предыдущая игра остановлена.")
            except Exception:
                logging.exception("Could not edit previous duel message in chat_id=%s", chat_id)
        game_state.active = True
        game_state.current_player = None
        game_state.timer_task = None
        game_state.announcement_message_id = None
        game_state.timer_seconds = timer_seconds
        game_state.prize = prize
        game_state.start_time = datetime.now()

    prize_text = f"\n🎁 Приз: {prize}" if prize else ""
    await message.answer(
        "🐉 Игра «Перебив» началась!\n"
        f"Таймер: {format_duration(timer_seconds)}{prize_text}\n"
        "Отправьте любое сообщение, чтобы стать текущим игроком."
    )
    logging.info("Duel game started in chat_id=%s; timer=%s prize=%r", chat_id, timer_seconds, prize)


async def run_duel_timer(chat_id: int, player, message_id: int, total_seconds: int):
    game_state = duel_games.get(chat_id)
    if game_state is None:
        return
    remaining = total_seconds
    countdown_messages = {
        30: "⏰ Осталось 30 секунд!",
        15: "⚡ Осталось 15 секунд!",
        10: "🔔 Осталось 10 секунд!",
        5: "🔥 Осталось 5 секунд!",
        3: "💀 3!",
        2: "😱 2!",
        1: "☠️ 1!",
    }
    try:
        while remaining > 0:
            await asyncio.sleep(1)
            remaining -= 1

            async with game_state.lock:
                current = game_state.current_player
                if not game_state.active or current is None or current.id != player.id:
                    return

                if remaining == 0:
                    winner_name = f"@{player.username}" if player.username else player.full_name
                    prize_text = f"\n🎁 Приз: {game_state.prize}" if game_state.prize else ""
                    duration_text = ""
                    if game_state.start_time:
                        elapsed = int((datetime.now() - game_state.start_time).total_seconds())
                        duration_text = f"\n⏱ Ивент шёл: {format_duration(elapsed)}"
                    text = f"🎉 Ивент закончился!\n🏆 Приз выиграл: {winner_name}{prize_text}{duration_text}"
                    game_state.active = False
                    game_state.current_player = None
                    game_state.timer_task = None
                    game_state.announcement_message_id = None
                elif remaining % 30 == 0:
                    text = f"⏳ Текущий игрок: {player.full_name}\nОсталось {format_duration(remaining)}."
                else:
                    text = None

            if remaining in countdown_messages:
                try:
                    await bot.send_message(chat_id, countdown_messages[remaining])
                except Exception:
                    logging.exception("Could not send duel countdown in chat_id=%s", chat_id)

            if text is not None:
                try:
                    await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
                except Exception:
                    logging.exception(
                        "Could not update duel timer message in chat_id=%s message_id=%s",
                        chat_id, message_id,
                    )
                    if remaining == 0:
                        await bot.send_message(chat_id=chat_id, text=text)

        logging.info("Duel game finished in chat_id=%s; winner=%s", chat_id, player.full_name)
    except asyncio.CancelledError:
        logging.info("Duel timer cancelled in chat_id=%s; player=%s", chat_id, player.full_name)
        raise


async def handle_duel_message(message: Message, user):
    chat_id = message.chat.id
    game_state = duel_games.setdefault(chat_id, DuelState())
    if await db.is_ignored(user.id):
        return
    timer_seconds = game_state.timer_seconds or max(10, int(await db.get_setting("duel_timer_seconds", "120")))

    async with game_state.lock:
        if not game_state.active:
            return
        if game_state.current_player and game_state.current_player.id == user.id:
            return

        previous_task = game_state.timer_task
        if previous_task and not previous_task.done():
            previous_task.cancel()

        previous_message_id = game_state.announcement_message_id
        if previous_message_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=previous_message_id,
                    text="Вас перебили😔",
                )
            except Exception:
                logging.exception("Could not mark previous player as overtaken in chat_id=%s", chat_id)

        game_state.current_player = user
        sent = await message.reply(
            f"⚡ Перебито, {user.full_name}!\n"
            f"До конца: {format_duration(timer_seconds)}."
        )
        game_state.announcement_message_id = sent.message_id
        game_state.timer_task = asyncio.create_task(
            run_duel_timer(chat_id, user, sent.message_id, timer_seconds)
        )
        logging.info("Duel player changed in chat_id=%s; player=%s id=%s", chat_id, user.full_name, user.id)


def format_winners(rows, total, page):
    lines = [
        "🎁 ПОБЕДИТЕЛИ РОЗЫГРЫША",
        f"Всего записей: {total}",
        f"Страница: {page + 1}",
        "",
    ]
    if not rows:
        lines.append("Пока победителей нет.")
        lines.append("Когда кому-нибудь выпадет награда, запись появится здесь.")
        return "\n".join(lines)

    for index, row in enumerate(rows, start=page * PAGE_SIZE + 1):
        winner_id, chat_id, user_id, full_name, username, reward, status, created = row
        public_name = f"@{username}" if username else f"ID {user_id}"
        status_label = "✅ Выдано" if status == "Выдано" else "🟠 Не выдано"
        lines.extend([
            f"{index}. {full_name}",
            f"   {public_name} · {reward}",
            f"   Статус: {status_label}",
            "",
        ])
    lines.append("Нажми на имя в кнопках ниже, чтобы открыть запись.")
    return "\n".join(lines)


def panel_keyboard(rows, page, total):
    keyboard = []
    for row in rows:
        winner_id, chat_id, user_id, full_name, username, reward, status, created = row
        label = f"{full_name[:24]} · {reward[:18]}"
        keyboard.append([InlineKeyboardButton(
            text=label, callback_data=f"winner:{winner_id}:{page}"
        )])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"panel:{page - 1}"))
    nav.append(InlineKeyboardButton(text="🔄 Обновить", callback_data=f"panel:{page}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"panel:{page + 1}"))
    keyboard.append(nav)
    keyboard.append([InlineKeyboardButton(text="⚙️ Настроить фото", callback_data="photos")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def winner_keyboard(user_id, username, winner_id, page):
    profile_url = f"https://t.me/{username}" if username else f"tg://user?id={user_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 Открыть профиль", url=profile_url)],
        [
            InlineKeyboardButton(text="⬅️ К списку", callback_data=f"panel:{page}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delete:{winner_id}:{page}"),
        ],
        [InlineKeyboardButton(text="✅ Подтвердить выдачу", callback_data=f"issued:{winner_id}:{page}")],
    ])


async def render_page(page):
    rows, total = await db.get_winners(page, PAGE_SIZE)
    return rows, total, format_winners(rows, total, page)


async def save_panel_message(user_id, chat_id, message_id):
    await db.save_panel_message(user_id, chat_id, message_id)


async def show_panel(message: Message, page=0):
    rows, total, text = await render_page(page)
    sent = await message.answer(text, reply_markup=panel_keyboard(rows, page, total))
    await save_panel_message(message.from_user.id, sent.chat.id, sent.message_id)


async def edit_or_send_callback_message(call: CallbackQuery, text, keyboard):
    try:
        await call.message.edit_text(text, reply_markup=keyboard)
        message_id = call.message.message_id
    except Exception:
        # Handles old panel messages that were photos in the previous bot version.
        sent = await call.message.answer(text, reply_markup=keyboard)
        message_id = sent.message_id
    await save_panel_message(call.from_user.id, call.message.chat.id, message_id)


async def replace_with_panel(call: CallbackQuery, page):
    rows, total, text = await render_page(page)
    await edit_or_send_callback_message(call, text, panel_keyboard(rows, page, total))


async def refresh_live_panels():
    # Keep open admin lists in sync when a new winner is added.
    rows, total, text = await render_page(0)
    for user_id, chat_id, message_id in await db.get_panel_messages():
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=panel_keyboard(rows, 0, total),
            )
        except Exception:
            try:
                # A panel message from the old image-based version cannot be edited as text.
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=panel_keyboard(rows, 0, total),
                )
                await db.save_panel_message(user_id, sent.chat.id, sent.message_id)
            except Exception:
                logging.exception("Could not refresh admin list for user %s", user_id)
                await db.remove_panel_message(user_id)


async def show_photo_settings(message: Message):
    await message.answer(
        "Выбери событие, затем отправь боту фотографию:",
        reply_markup=photo_event_keyboard(),
    )


async def complete_chance(message: Message, state: FSMContext, value: str):
    try:
        normalized = value.strip().replace(",", ".")
        chance = float(normalized)
        decimal_places = len(normalized.partition(".")[2]) if "." in normalized else 0
        if not 0.001 <= chance <= 100 or decimal_places > 3:
            raise ValueError
    except ValueError:
        await message.answer("Укажи число от 0.001 до 100, максимум 3 знака после точки. Например: 0.125")
        return
    await db.set_setting("chance", chance)
    await state.clear()
    await message.answer(
        f"✅ Шанс установлен: {chance:g}%",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )


async def complete_reward(message: Message, state: FSMContext, value: str):
    reward = value.strip()
    if not reward:
        await message.answer("❌ Название награды не может быть пустым. Введи название ещё раз.")
        return
    if len(reward) > 100:
        await message.answer("❌ Название слишком длинное. Максимум — 100 символов.")
        return
    added = await db.add_reward(reward)
    if not added:
        await message.answer(f"⚠️ Награда «{reward}» уже есть в списке. Введи другое название или отправь «Отмена».")
        return
    await state.clear()
    await message.answer(
        f"✅ Награда добавлена: {reward}",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_messages(message: Message):
    # Joining notifications are service events, not participant messages.
    if message.new_chat_members:
        return

    user = message.from_user
    if user is None or user.is_bot:
        # Ignore anonymous/channel senders and all Telegram bot accounts.
        return

    text = (message.text or message.caption or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
    mode = await db.get_setting("mode", "chance")

    if command in {"/dragon", "/start_game"}:
        if not await is_admin(user.id):
            await message.reply("❌ Только администратор может начать игру.")
            return
        if mode != "duel":
            await message.reply("Сначала переключи режим на «Перебив» в личной админ-панели.")
            return
        parts = text.split(maxsplit=1)
        await start_duel(message, parts[1] if len(parts) > 1 else "")
        return

    if command in {"/stop_game", "/stop"}:
        if not await is_admin(user.id):
            return
        game_state = duel_games.get(message.chat.id)
        if not game_state or not game_state.active:
            await message.reply("❌ Сейчас нет активной игры.")
            return
        async with game_state.lock:
            game_state.timer_generation += 1
            if game_state.timer_task and not game_state.timer_task.done():
                game_state.timer_task.cancel()
            game_state.active = False
            game_state.current_player = None
            game_state.timer_task = None
            old_message_id = game_state.announcement_message_id
            game_state.announcement_message_id = None
            if old_message_id:
                try:
                    await bot.edit_message_text(chat_id=message.chat.id, message_id=old_message_id, text="Игра остановлена администратором.")
                except Exception:
                    logging.exception("Could not edit stopped duel message in chat_id=%s", message.chat.id)
        await message.reply("🛑 Игра остановлена.")
        return

    if await db.is_ignored(user.id):
        return

    if mode == "duel":
        await handle_duel_message(message, user)
        return

    # Existing chance-based raffle mode.
    if await db.get_setting("enabled", "0") != "1":
        return

    rewards = await db.get_rewards()
    if not rewards:
        return
    try:
        chance = float(await db.get_setting("chance", "1"))
    except (TypeError, ValueError):
        chance = 1.0

    if random.random() * 100 >= chance:
        return

    reward = random.choice(rewards)
    await db.add_winner(message.chat.id, user, reward)
    await refresh_live_panels()

    win_text = (
        "🎉 Поздравляю!\n"
        f"🎁 Ты выиграл {reward} от организатора\n"
        "✅ Подарок будет отправлен когда админ заметит!\n\n"
        "🚨 пишите сообщения в чате, и получайте возможность так же залутать подарки."
    )
    photo_id = await db.get_photo("win")
    if photo_id:
        win_message = await message.reply_photo(photo_id, caption=win_text)
    else:
        win_message = await message.reply(win_text)

    # Pin the winning announcement in the group so participants can find it.
    try:
        await bot.pin_chat_message(
            chat_id=win_message.chat.id,
            message_id=win_message.message_id,
            disable_notification=True,
        )
        logging.info(
            "Pinned winner announcement in chat_id=%s message_id=%s",
            win_message.chat.id,
            win_message.message_id,
        )
    except Exception:
        # The raffle must still succeed if the bot lacks permission to pin messages.
        logging.exception(
            "Could not pin winner announcement in chat_id=%s",
            win_message.chat.id,
        )

@dp.message(CommandStart())
async def start(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        if not await is_admin(message.from_user.id):
            await message.answer("⛔ Бот только для крутых!")
            return
        # Clear Telegram's previously displayed reply keyboard before sending the current one.
        await message.answer("Обновляю клавиатуру администратора.", reply_markup=ReplyKeyboardRemove())
        await message.answer(
            "Панель администратора. Используй клавиатуру для управления ботом.",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
        await show_panel(message)
    else:
        await message.answer("Бот добавлен. Розыгрышами управляют администраторы в личных сообщениях.")


@dp.message(Command("panel"))
async def panel_command(message: Message):
    if message.chat.type != ChatType.PRIVATE:
        return
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ Бот только для крутых!")
        return
    # Force-refresh the reply keyboard in Telegram clients that keep showing an old layout.
    await message.answer("Обновляю клавиатуру администратора.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        "Открываю список победителей.",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )
    await show_panel(message)


@dp.callback_query(F.data == "rewards:delete")
async def show_reward_delete_list(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    rewards = await db.get_rewards_with_ids()
    if not rewards:
        await call.message.answer("Список наград пуст — удалять нечего.")
        await call.answer()
        return
    keyboard = [
        [InlineKeyboardButton(
            text=f"🗑 {name[:45]}",
            callback_data=f"rewarddel:{reward_id}"
        )]
        for reward_id, name in rewards
    ]
    keyboard.append([InlineKeyboardButton(text="Отмена", callback_data="rewarddel:cancel")])
    await call.message.answer("Выбери награду, которую нужно удалить:", reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
    await call.answer()


@dp.callback_query(F.data.startswith("rewarddel:"))
async def confirm_reward_delete(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    value = call.data.split(":", 1)[1]
    if value == "cancel":
        await call.message.edit_text("Удаление награды отменено.")
        await call.answer()
        return
    try:
        reward_id = int(value)
    except ValueError:
        await call.answer("Некорректный идентификатор награды.", show_alert=True)
        return
    reward = await db.get_reward(reward_id)
    if reward is None:
        await call.answer("Награда уже удалена или не найдена.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, удалить", callback_data=f"rewarddel_yes:{reward_id}"),
        InlineKeyboardButton(text="Отмена", callback_data="rewarddel:cancel"),
    ]])
    await call.message.edit_text(f"Удалить награду «{reward}»? Новые выигрыши с ней больше выпадать не будут.", reply_markup=keyboard)
    await call.answer()


@dp.callback_query(F.data.startswith("rewarddel_yes:"))
async def delete_reward_confirmed(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    try:
        reward_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректный идентификатор награды.", show_alert=True)
        return
    reward = await db.get_reward(reward_id)
    if reward is None:
        await call.message.edit_text("Эта награда уже удалена или не найдена.")
        await call.answer()
        return
    await db.delete_reward(reward_id)
    await call.message.edit_text(f"✅ Награда «{reward}» удалена.")
    logging.info("Reward deleted by admin_id=%s: reward_id=%s name=%r", call.from_user.id, reward_id, reward)
    await call.answer("Награда удалена")


@dp.callback_query(F.data.startswith("mode:"))
async def change_game_mode(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    mode = call.data.split(":", 1)[1]
    if mode not in {"chance", "duel"}:
        await call.answer("Неизвестный режим", show_alert=True)
        return

    await db.set_setting("mode", mode)
    if mode == "chance":
        await stop_all_duel_games("включён режим «Шанс»")

    timer_seconds = int(await db.get_setting("duel_timer_seconds", "120"))
    mode_name = "Шанс" if mode == "chance" else "Перебив"
    await call.message.edit_text(
        f"✅ Режим переключён: {mode_name}\n"
        f"Таймер перебива: {format_duration(timer_seconds)}\n\n"
        "Для режима «Перебив» запускай /start_game в группе. Можно указать время и приз: /start_game 2 минуты 30 секунд Телефон.",
        reply_markup=mode_control_keyboard(mode, timer_seconds),
    )
    await call.answer("Режим сохранён")


@dp.callback_query(F.data.startswith("dueltimer:"))
async def adjust_duel_timer(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    action = call.data.split(":", 1)[1]
    current = int(await db.get_setting("duel_timer_seconds", "120"))
    if action == "show":
        new_value = current
    else:
        try:
            delta = int(action)
        except ValueError:
            await call.answer("Некорректное значение", show_alert=True)
            return
        new_value = max(10, min(86400, current + delta))
        await db.set_setting("duel_timer_seconds", str(new_value))

    mode = await db.get_setting("mode", "chance")
    mode_name = "Шанс" if mode == "chance" else "Перебив"
    await call.message.edit_text(
        f"Текущий режим: {mode_name}\n"
        f"Таймер перебива: {format_duration(new_value)}\n\n"
        "Выбери режим и настрой длительность таймера.",
        reply_markup=mode_control_keyboard(mode, new_value),
    )
    await call.answer("Таймер обновлён" if action != "show" else "Текущий таймер")


@dp.callback_query(F.data == "photos")
async def choose_photo(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    await show_photo_settings(call.message)
    await call.answer()


@dp.callback_query(F.data.startswith("setphoto:"))
async def set_photo_start(call: CallbackQuery, state: FSMContext):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    key = call.data.split(":", 1)[1]
    await state.update_data(photo_key=key)
    await state.set_state(PhotoSetup.waiting_photo)
    await call.message.answer("Теперь отправь фотографию одним сообщением.")
    await call.answer()


@dp.callback_query(F.data == "cancelphoto")
async def cancel_photo(call: CallbackQuery, state: FSMContext):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await call.answer("Настройка отменена")


@dp.message(F.chat.type == ChatType.PRIVATE, F.photo, PhotoSetup.waiting_photo)
async def receive_photo(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ Бот только для крутых!")
        await state.clear()
        return
    data = await state.get_data()
    key = data.get("photo_key")
    if not key:
        await state.clear()
        return
    await db.set_photo(key, message.photo[-1].file_id)
    await state.clear()
    await message.answer(
        f"✅ Фото для события «{key}» сохранено.",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )


@dp.callback_query(F.data.startswith("panel:"))
async def panel_page(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    page = max(0, int(call.data.split(":")[1]))
    await replace_with_panel(call, page)
    await call.answer()


@dp.callback_query(F.data.startswith("winner:"))
async def winner_details(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    _, winner_id, page = call.data.split(":")
    row = await db.get_winner(int(winner_id))
    if not row:
        await call.answer("Запись не найдена", show_alert=True)
        return

    _, _, user_id, full_name, username, reward, status, created = row
    nickname = f"@{username}" if username else "нет username"
    status_label = "✅ Выдано" if status == "Выдано" else "🟠 Не выдано"
    text = (
        "🎁 КАРТОЧКА ПОБЕДИТЕЛЯ\n\n"
        f"Имя: {full_name}\n"
        f"Username: {nickname}\n"
        f"Telegram ID: {user_id}\n"
        f"Награда: {reward}\n"
        f"Статус: {status_label}\n"
        f"Дата: {created}"
    )
    keyboard = winner_keyboard(user_id, username, int(winner_id), int(page))
    await edit_or_send_callback_message(call, text, keyboard)
    await call.answer()


@dp.callback_query(F.data.startswith("issued:"))
async def issued(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    _, winner_id, page = call.data.split(":")
    await db.mark_issued(int(winner_id))
    await call.answer("Выдача отмечена")
    await replace_with_panel(call, int(page))


@dp.callback_query(F.data.startswith("delete:"))
async def delete_prompt(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    _, winner_id, page = call.data.split(":")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, удалить", callback_data=f"deleteyes:{winner_id}:{page}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"panel:{page}"),
    ]])
    await call.message.answer("Удалить запись о выигрыше?", reply_markup=keyboard)
    await call.answer()


@dp.callback_query(F.data.startswith("deleteyes:"))
async def delete_confirm(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    _, winner_id, page = call.data.split(":")
    await db.delete_winner(int(winner_id))
    await call.answer("Запись удалена")
    await replace_with_panel(call, int(page))


@dp.message(
    F.chat.type == ChatType.PRIVATE,
    Command("winners", "chance", "setchance", "addreward", "delreward", "mode",
            "on", "off", "photos", "admins", "addadmin", "removeadmin", "help")
)
async def private_admin_commands(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ Бот только для крутых!")
        return

    command = (message.text or "").split(maxsplit=1)
    name = command[0].split("@", 1)[0].lower().lstrip("/")
    arg = command[1].strip() if len(command) > 1 else ""

    if name == "winners":
        await show_panel(message)
    elif name == "mode":
        await show_mode_settings(message)
    elif name == "chance":
        chance = await db.get_setting("chance", "1")
        enabled = await db.get_setting("enabled", "0") == "1"
        rewards = await db.get_rewards()
        await message.answer(
            f"Шанс: {chance}%\nРозыгрыш: {'включён' if enabled else 'выключен'}\nНаград: {len(rewards)}"
        )
    elif name == "setchance":
        if not arg:
            await message.answer("Формат: /setchance 2.5")
            return
        await complete_chance(message, state, arg)
    elif name == "addreward":
        if not arg:
            await message.answer("Формат: /addreward Название награды")
            return
        await complete_reward(message, state, arg)
    elif name == "delreward":
        rewards = await db.get_rewards_with_ids()
        if not rewards:
            await message.answer("Список наград пуст — удалять нечего.")
            return
        keyboard = [
            [InlineKeyboardButton(text=f"🗑 {reward[:45]}", callback_data=f"rewarddel:{reward_id}")]
            for reward_id, reward in rewards
        ]
        keyboard.append([InlineKeyboardButton(text="Отмена", callback_data="rewarddel:cancel")])
        await message.answer("Выбери награду для удаления:", reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
    elif name == "on":
        rewards = await db.get_rewards()
        if not rewards:
            await message.answer("❌ Сначала добавь награду командой /addreward Название")
            return
        await db.set_setting("enabled", "1")
        photo_id = await db.get_photo("enabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="✅ Розыгрыш включён.")
        else:
            await message.answer("✅ Розыгрыш включён.")
    elif name == "off":
        await db.set_setting("enabled", "0")
        deleted = await db.reset_statistics()
        logging.info("Raffle disabled by admin_id=%s; statistics reset, deleted_winners=%s",
                     message.from_user.id, deleted)
        photo_id = await db.get_photo("disabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="⛔ Розыгрыш выключен.")
        else:
            await message.answer("⛔ Розыгрыш выключен.")
    elif name == "photos":
        await show_photo_settings(message)
    elif name == "admins":
        ids = await db.list_admins(MAIN_ADMIN_ID)
        await message.answer("Администраторы:\n" + "\n".join(str(x) for x in ids))
    elif name in {"addadmin", "removeadmin"}:
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Только главный администратор может управлять списком админов.")
            return
        try:
            user_id = int(arg)
        except ValueError:
            await message.answer(f"Формат: /{name} 123456789")
            return
        if name == "addadmin":
            await db.add_admin(user_id)
            await message.answer(f"✅ Администратор {user_id} добавлен.")
        else:
            if user_id == MAIN_ADMIN_ID:
                await message.answer("Главного администратора удалить нельзя.")
                return
            await db.remove_admin(user_id)
            await message.answer(f"✅ Администратор {user_id} удалён.")
    elif name == "help":
        await message.answer(
            "Команды управления:\n"
            "/mode — выбрать режим «Шанс» или «Перебив»\n"
            "/winners — победители\n"
            "/chance — текущий шанс и состояние\n"
            "/setchance 0.125 — установить шанс в процентах (до 3 знаков после точки)\n"
            "/addreward Название — добавить награду\n"
            "/delreward — удалить награду из списка\n"
            "/on — включить розыгрыш\n"
            "/off — выключить розыгрыш и сбросить статистику\n"
            "/photos — настроить фото событий\n"
            "/admins — список администраторов\n"
            "/addadmin ID и /removeadmin ID — только главный администратор"
        )


@dp.message(F.chat.type == ChatType.PRIVATE)
async def private_admin_text(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ Бот только для крутых!")
        return

    text = (message.text or "").strip()

    # Russian-language aliases are handled as ordinary private-chat text.
    # Telegram's official slash-command names are limited to Latin characters.
    if text.startswith("/"):
        parts = text[1:].split(maxsplit=1)
        russian_command = parts[0].split("@", 1)[0].lower()
        argument = parts[1].strip() if len(parts) > 1 else ""
        aliases = {
            "победители": "🎁 Победители",
            "шанс": "шанс" + (f" {argument}" if argument else ""),
            "изменитьшанс": "шанс" + (f" {argument}" if argument else ""),
            "добавитьнаграду": "+награда" + (f" {argument}" if argument else ""),
            "удалитьнаграду": "➖ Удалить награду",
            "включить": "▶️ Включить",
            "выключить": "⏸ Выключить",
            "фото": "🖼 Фото команд",
            "админы": "👥 Список админов",
            "игнор": "🚫 Игнор-лист",
            "помощь": "❔ Помощь",
        }
        if russian_command in {"добавитьадмина", "удалитьадмина"}:
            if message.from_user.id != MAIN_ADMIN_ID:
                await message.answer("⛔ Только главный администратор может управлять списком админов.")
                return
            try:
                target_id = int(argument)
            except ValueError:
                await message.answer(f"Формат: /{russian_command} 123456789")
                return
            if russian_command == "добавитьадмина":
                await db.add_admin(target_id)
                await message.answer(f"✅ Администратор {target_id} добавлен.")
            elif target_id == MAIN_ADMIN_ID:
                await message.answer("Главного администратора удалить нельзя.")
            else:
                await db.remove_admin(target_id)
                await message.answer(f"✅ Администратор {target_id} удалён.")
            return
        if russian_command in {"ignore", "unignore"}:
            try:
                target_id = int(argument)
            except ValueError:
                await message.answer(f"Формат: /{russian_command} 123456789")
                return
            if russian_command == "ignore":
                await db.add_ignored(target_id)
                await message.answer(f"🚫 Пользователь {target_id} добавлен в игнор-лист.")
            else:
                await db.remove_ignored(target_id)
                await message.answer(f"✅ Пользователь {target_id} удалён из игнор-листа.")
            return
        if russian_command == "list_ignored":
            ignored = await db.get_ignored_users()
            output = "\n".join(f"• {user_id}" for user_id in ignored) if ignored else "Список пуст."
            await message.answer(f"🚫 Игнор-лист:\n{output}")
            return
        text = aliases.get(russian_command, text)

    lowered = text.lower()
    current_state = await state.get_state()

    if lowered in {"↩️ отмена", "отмена"} and current_state:
        await state.clear()
        await message.answer(
            "Действие отменено.",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
        return

    if current_state == PhotoSetup.waiting_photo.state:
        await message.answer("Жду фотографию для выбранного события.")
        return
    if current_state == AdminInput.waiting_chance.state:
        await complete_chance(message, state, text)
        return
    if current_state == AdminInput.waiting_reward.state:
        await complete_reward(message, state, text)
        return
    if current_state == AdminInput.waiting_admin_add.state:
        if message.from_user.id != MAIN_ADMIN_ID:
            await state.clear()
            await message.answer("⛔ Только главный администратор может добавлять админов.")
            return
        try:
            user_id = int(text)
        except ValueError:
            await message.answer("Отправь числовой Telegram ID.")
            return
        await db.add_admin(user_id)
        await state.clear()
        await message.answer(
            f"✅ Администратор {user_id} добавлен.",
            reply_markup=admin_reply_keyboard(True),
        )
        return
    if current_state == AdminInput.waiting_admin_remove.state:
        if message.from_user.id != MAIN_ADMIN_ID:
            await state.clear()
            await message.answer("⛔ Только главный администратор может удалять админов.")
            return
        try:
            user_id = int(text)
        except ValueError:
            await message.answer("Отправь числовой Telegram ID.")
            return
        if user_id == MAIN_ADMIN_ID:
            await message.answer("Главного администратора удалить нельзя.")
            return
        await db.remove_admin(user_id)
        await state.clear()
        await message.answer(
            f"✅ Администратор {user_id} удалён.",
            reply_markup=admin_reply_keyboard(True),
        )
        return

    if text == "🎁 Победители":
        await show_panel(message)
    elif text == "🎛 Режим игры":
        await show_mode_settings(message)
    elif text == "📊 Текущий шанс":
        chance = await db.get_setting("chance", "1")
        enabled = await db.get_setting("enabled", "0") == "1"
        rewards = await db.get_rewards()
        await message.answer(
            f"Шанс: {chance}%\n"
            f"Розыгрыш: {'включён' if enabled else 'выключен'}\n"
            f"Наград: {len(rewards)}",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
    elif text == "🎲 Изменить шанс":
        await state.set_state(AdminInput.waiting_chance)
        await message.answer("Введи шанс от 0.001 до 100 (до 3 знаков после точки, например, 0.125). Для отмены отправь «Отмена».")
    elif text == "➕ Добавить награду":
        await state.set_state(AdminInput.waiting_reward)
        await message.answer("Введи название награды. Для отмены отправь «Отмена».")
    elif text == "➖ Удалить награду":
        rewards = await db.get_rewards_with_ids()
        if not rewards:
            await message.answer("Список наград пуст — удалять нечего.")
        else:
            keyboard = [
                [InlineKeyboardButton(text=f"🗑 {name[:45]}", callback_data=f"rewarddel:{reward_id}")]
                for reward_id, name in rewards
            ]
            keyboard.append([InlineKeyboardButton(text="Отмена", callback_data="rewarddel:cancel")])
            await message.answer("Выбери награду, которую нужно удалить:", reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
    elif text == "▶️ Включить" or lowered == "вкл":
        rewards = await db.get_rewards()
        if not rewards:
            await message.answer(
                "❌ Нельзя включить розыгрыш: список наград пуст.\n"
                "Сначала добавь награду через «➕ Добавить награду» или команду +награда название."
            )
            return
        await db.set_setting("enabled", "1")
        photo_id = await db.get_photo("enabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="✅ Розыгрыш включён.")
        else:
            await message.answer("✅ Розыгрыш включён.")
    elif text == "⏸ Выключить" or lowered == "выкл":
        await db.set_setting("enabled", "0")
        deleted = await db.reset_statistics()
        logging.info("Raffle disabled by admin_id=%s; statistics reset, deleted_winners=%s",
                     message.from_user.id, deleted)
        photo_id = await db.get_photo("disabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="⛔ Розыгрыш выключен.")
        else:
            await message.answer("⛔ Розыгрыш выключен.")
    elif text == "🖼 Фото команд":
        await show_photo_settings(message)
    elif text == "👥 Список админов" or lowered == "админы":
        ids = await db.list_admins(MAIN_ADMIN_ID)
        await message.answer(
            "Администраторы:\n" + "\n".join(str(x) for x in ids),
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
    elif text == "🚫 Игнор-лист":
        ignored = await db.get_ignored_users()
        output = "\n".join(f"• {user_id}" for user_id in ignored) if ignored else "Список пуст."
        await message.answer(
            f"🚫 Игнор-лист:\n{output}\n\nДобавить: /ignore ID\nУбрать: /unignore ID",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
    elif text == "➕ Добавить админа":
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Только главный администратор может добавлять админов.")
            return
        await state.set_state(AdminInput.waiting_admin_add)
        await message.answer("Отправь Telegram ID нового администратора. Для отмены — «Отмена».")
    elif text == "➖ Удалить админа":
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Только главный администратор может удалять админов.")
            return
        await state.set_state(AdminInput.waiting_admin_remove)
        await message.answer("Отправь Telegram ID администратора для удаления. Для отмены — «Отмена».")
    elif lowered.startswith("шанс"):
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            await message.answer(f"Текущий шанс: {await db.get_setting('chance', '1')}%")
        else:
            await complete_chance(message, state, parts[1])
    elif lowered.startswith("+награда "):
        await complete_reward(message, state, text.split(maxsplit=1)[1])
    elif lowered.startswith("+админ "):
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Только главный администратор может добавлять админов.")
            return
        try:
            user_id = int(text.split(maxsplit=1)[1])
        except ValueError:
            await message.answer("Формат: +админ 123456789")
            return
        await db.add_admin(user_id)
        await message.answer(f"✅ Администратор {user_id} добавлен.")
    elif lowered.startswith("-админ "):
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Только главный администратор может удалять админов.")
            return
        try:
            user_id = int(text.split(maxsplit=1)[1])
        except ValueError:
            await message.answer("Формат: -админ 123456789")
            return
        if user_id == MAIN_ADMIN_ID:
            await message.answer("Главного администратора удалить нельзя.")
            return
        await db.remove_admin(user_id)
        await message.answer(f"✅ Администратор {user_id} удалён.")
    elif lowered in {"помощь", "команды"} or text == "❔ Помощь":
        await message.answer(
            "Кнопки администратора:\n"
            "🎛 Режим игры — переключение между режимами «Шанс» и «Перебив»\n"
            "🎁 Победители — текстовый список выигрышей и их статусы\n"
            "📊 Текущий шанс — параметры розыгрыша\n"
            "🎲 Изменить шанс — задать вероятность 0.001–100% (до 3 знаков после точки)\n"
            "➕ Добавить награду — добавить приз\n"
            "➖ Удалить награду — удалить приз из списка\n"
            "▶️ Включить / ⏸ Выключить — управление розыгрышем\n"
            "🖼 Фото команд — загрузить изображения для событий\n"
            "👥 Список админов — доверенные администраторы\n"
            "➕ / ➖ Добавить или удалить админа — только главный администратор",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )
    else:
        await message.answer(
            "Используй кнопки ниже или напиши «команды».",
            reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
        )


@dp.errors()
async def log_unhandled_error(event):
    logging.exception("Unhandled update error: %s", event.exception)
    return True


async def main():
    try:
        await db.init_db()
        me = await bot.get_me()
        chance = await db.get_setting("chance", "1")
        enabled = await db.get_setting("enabled", "0")
        rewards = await db.get_rewards()
        admins = await db.list_admins(MAIN_ADMIN_ID)
        mode = await db.get_setting("mode", "chance")
        duel_timer = await db.get_setting("duel_timer_seconds", "120")
        logging.info("=" * 60)
        logging.info("BOT STARTUP")
        logging.info("Bot: @%s (id=%s, name=%s)", me.username, me.id, me.full_name)
        logging.info("Python: %s", os.sys.version.split()[0])
        logging.info("Database: %s", db.DB_PATH)
        logging.info("Main admin ID: %s", MAIN_ADMIN_ID)
        logging.info("Admin IDs: %s", admins)
        logging.info("Raffle enabled: %s", enabled == "1")
        logging.info("Win chance: %s%%", chance)
        logging.info("Game mode: %s", mode)
        logging.info("Duel timer: %s seconds", duel_timer)
        logging.info("Rewards (%s): %s", len(rewards), rewards if rewards else "NONE")
        logging.info("Telegram polling starting; group updates are handled for GROUP and SUPERGROUP.")
        logging.info("=" * 60)
        await dp.start_polling(bot)
    except Exception:
        logging.exception("Fatal bot startup/runtime error")
        raise
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
