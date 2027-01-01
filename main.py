import asyncio
import logging
import os
import random
from io import BytesIO

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import database as db
from renderer import render_winners

logging.basicConfig(level=logging.INFO)
TOKEN = os.getenv("BOT_TOKEN", "")
MAIN_ADMIN_ID = int(os.getenv("MAIN_ADMIN_ID", "0"))
PAGE_SIZE = 5

if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable")
if not MAIN_ADMIN_ID:
    raise RuntimeError("Set MAIN_ADMIN_ID environment variable")

bot = Bot(TOKEN)
dp = Dispatcher()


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
        [KeyboardButton(text="▶️ Включить"), KeyboardButton(text="⏸ Выключить")],
        [KeyboardButton(text="🖼 Фото команд"), KeyboardButton(text="👥 Список админов")],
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


def panel_keyboard(rows, page, total):
    keyboard = []
    for row in rows:
        winner_id, chat_id, user_id, full_name, username, reward, status, created = row
        label = f"{full_name[:22]} · {reward[:18]}"
        keyboard.append([InlineKeyboardButton(
            text=label, callback_data=f"winner:{winner_id}:{page}"
        )])
    nav = [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"panel:{page}")]
    if page > 0:
        nav.insert(0, InlineKeyboardButton(text="⬅️ Назад", callback_data=f"panel:{page-1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"panel:{page+1}"))
    keyboard.append(nav)
    keyboard.append([InlineKeyboardButton(text="⚙️ Настроить фото", callback_data="photos")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def winner_keyboard(user_id, winner_id, page):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 Открыть профиль", url=f"tg://user?id={user_id}")],
        [
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"panel:{page}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delete:{winner_id}:{page}"),
        ],
        [InlineKeyboardButton(text="✅ Подтвердить выдачу", callback_data=f"issued:{winner_id}:{page}")],
    ])


async def get_avatar(user_id):
    try:
        photos = await bot.get_user_profile_photos(user_id, limit=1)
        if not photos.total_count or not photos.photos:
            return None
        photo = photos.photos[0][-1]
        file = await bot.get_file(photo.file_id)
        buffer = BytesIO()
        await bot.download_file(file.file_path, destination=buffer)
        return buffer.getvalue()
    except Exception:
        logging.info("Avatar unavailable for Telegram user %s", user_id)
        return None


async def render_page(page):
    rows, total = await db.get_winners(page, PAGE_SIZE)
    avatars = {}
    for row in rows:
        avatars[row[2]] = await get_avatar(row[2])
    image = await render_winners(rows, total, page, avatars)
    image.seek(0)
    return image, rows, total


async def show_panel(message: Message, page=0):
    image, rows, total = await render_page(page)
    photo = BufferedInputFile(image.read(), filename="winners.png")
    sent = await message.answer_photo(
        photo,
        caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
        reply_markup=panel_keyboard(rows, page, total),
    )
    await db.save_panel_message(message.from_user.id, sent.chat.id, sent.message_id)


async def send_panel_to_admin(user_id, chat_id, page=0):
    image, rows, total = await render_page(page)
    photo = BufferedInputFile(image.read(), filename="winners.png")
    sent = await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
        reply_markup=panel_keyboard(rows, page, total),
    )
    await db.save_panel_message(user_id, sent.chat.id, sent.message_id)


async def replace_with_panel(call: CallbackQuery, page):
    image, rows, total = await render_page(page)
    photo_bytes = image.read()
    markup = panel_keyboard(rows, page, total)

    # Inline navigation can originate from the image itself or from a winner details message.
    if call.message.photo:
        await call.message.edit_media(
            media=InputMediaPhoto(
                media=BufferedInputFile(photo_bytes, filename="winners.png"),
                caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
            ),
            reply_markup=markup,
        )
        await db.save_panel_message(call.from_user.id, call.message.chat.id, call.message.message_id)
        return

    for user_id, chat_id, message_id in await db.get_panel_messages():
        if user_id == call.from_user.id:
            await bot.edit_message_media(
                chat_id=chat_id,
                message_id=message_id,
                media=InputMediaPhoto(
                    media=BufferedInputFile(photo_bytes, filename="winners.png"),
                    caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
                ),
                reply_markup=markup,
            )
            return

    await send_panel_to_admin(call.from_user.id, call.message.chat.id, page)


async def refresh_live_panels():
    image, rows, total = await render_page(0)
    png = image.read()
    for user_id, chat_id, message_id in await db.get_panel_messages():
        try:
            await bot.edit_message_media(
                chat_id=chat_id,
                message_id=message_id,
                media=InputMediaPhoto(
                    media=BufferedInputFile(png, filename="winners.png"),
                    caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
                ),
                reply_markup=panel_keyboard(rows, 0, total),
            )
        except Exception:
            logging.info("Could not refresh admin panel for user %s", user_id)
            await db.remove_panel_message(user_id)


async def show_photo_settings(message: Message):
    await message.answer(
        "Выбери событие, затем отправь боту фотографию:",
        reply_markup=photo_event_keyboard(),
    )


async def complete_chance(message: Message, state: FSMContext, value: str):
    try:
        chance = float(value.strip().replace(",", "."))
        if not 0.1 <= chance <= 100:
            raise ValueError
    except ValueError:
        await message.answer("Укажи число от 0.1 до 100. Например: 2.5")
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
        await message.answer("Название награды не может быть пустым.")
        return
    await db.add_reward(reward)
    await state.clear()
    await message.answer(
        f"✅ Награда добавлена: {reward}",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )


@dp.message(CommandStart())
async def start(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        if not await is_admin(message.from_user.id):
            await message.answer("⛔ Бот только для крутых!")
            return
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
    await message.answer(
        "Открываю список победителей.",
        reply_markup=admin_reply_keyboard(message.from_user.id == MAIN_ADMIN_ID),
    )
    await show_panel(message)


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
    nick = f"@{username}" if username else "нет username"
    text = (
        "🎁 Информация о выигрыше\n\n"
        f"Победитель: {full_name}\n"
        f"Username: {nick}\n"
        f"Telegram ID: {user_id}\n"
        f"Награда: {reward}\n"
        f"Статус: {status}\n"
        f"Дата: {created}"
    )
    await call.message.answer(
        text, reply_markup=winner_keyboard(user_id, int(winner_id), int(page))
    )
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


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.text)
async def group_messages(message: Message):
    user = message.from_user
    if user is None or user.is_bot or message.text.startswith("/"):
        return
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
        await message.reply_photo(photo_id, caption=win_text)
    else:
        await message.reply(win_text)


@dp.message(F.chat.type == ChatType.PRIVATE)
async def private_admin_text(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await message.answer("⛔ Бот только для крутых!")
        return

    text = (message.text or "").strip()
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

    # Reply-keyboard navigation
    if text == "🎁 Победители":
        await show_panel(message)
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
        await message.answer("Введи шанс от 0.1 до 100 (например, 2.5). Для отмены отправь «Отмена».")
    elif text == "➕ Добавить награду":
        await state.set_state(AdminInput.waiting_reward)
        await message.answer("Введи название награды. Для отмены отправь «Отмена».")
    elif text == "▶️ Включить" or lowered == "вкл":
        await db.set_setting("enabled", "1")
        photo_id = await db.get_photo("enabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="✅ Розыгрыш включён.")
        else:
            await message.answer("✅ Розыгрыш включён.")
    elif text == "⏸ Выключить" or lowered == "выкл":
        await db.set_setting("enabled", "0")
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
            "🎁 Победители — список выигрышей и их статусы\n"
            "📊 Текущий шанс — параметры розыгрыша\n"
            "🎲 Изменить шанс — задать вероятность 0.1–100%\n"
            "➕ Добавить награду — добавить приз\n"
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


async def main():
    await db.init_db()
    logging.info("Raffle bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
