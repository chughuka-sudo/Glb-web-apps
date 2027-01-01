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
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
    Message, BufferedInputFile,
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


async def is_admin(user_id: int) -> bool:
    return await db.is_admin(user_id, MAIN_ADMIN_ID)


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


async def replace_with_panel(call: CallbackQuery, page):
    image, rows, total = await render_page(page)
    photo = BufferedInputFile(image.read(), filename="winners.png")
    await call.message.edit_media(
        media=InputMediaPhoto(
            media=photo,
            caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
        ),
        reply_markup=panel_keyboard(rows, page, total),
    )
    await db.save_panel_message(call.from_user.id, call.message.chat.id, call.message.message_id)


async def refresh_live_panels():
    image, rows, total = await render_page(0)
    png = image.read()
    for user_id, chat_id, message_id in await db.get_panel_messages():
        try:
            photo = BufferedInputFile(png, filename="winners.png")
            await bot.edit_message_media(
                chat_id=chat_id,
                message_id=message_id,
                media=InputMediaPhoto(
                    media=photo,
                    caption="🎁 Панель розыгрыша\nВыбери победителя ниже, чтобы открыть подробности.",
                ),
                reply_markup=panel_keyboard(rows, 0, total),
            )
        except Exception:
            logging.info("Could not refresh admin panel for user %s", user_id)
            await db.remove_panel_message(user_id)


@dp.message(CommandStart())
async def start(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        if not await is_admin(message.from_user.id):
            await message.answer("⛔ Бот только для крутых!")
            return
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
    await show_panel(message)


@dp.callback_query(F.data == "photos")
async def choose_photo(call: CallbackQuery):
    if not await is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Включение", callback_data="setphoto:enabled")],
        [InlineKeyboardButton(text="Выключение", callback_data="setphoto:disabled")],
        [InlineKeyboardButton(text="Выигрыш", callback_data="setphoto:win")],
        [InlineKeyboardButton(text="Отмена", callback_data="cancelphoto")],
    ])
    await call.message.answer("Выбери событие, затем отправь боту фотографию:", reply_markup=keyboard)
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
    await message.answer(f"✅ Фото для события «{key}» сохранено.")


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
    if await state.get_state() == PhotoSetup.waiting_photo.state:
        await message.answer("Жду фотографию для выбранного события.")
        return
    text = (message.text or "").strip()
    lowered = text.lower()
    if lowered.startswith("шанс"):
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            await message.answer(f"Текущий шанс: {await db.get_setting('chance', '1')}%")
            return
        try:
            chance = float(parts[1].replace(",", "."))
            if not 0.1 <= chance <= 100:
                raise ValueError
        except ValueError:
            await message.answer("Укажи шанс от 0.1 до 100. Например: шанс 2.5")
            return
        await db.set_setting("chance", chance)
        await message.answer(f"✅ Шанс установлен: {chance:g}%")
    elif lowered.startswith("+награда "):
        reward = text.split(maxsplit=1)[1].strip()
        await db.add_reward(reward)
        await message.answer(f"✅ Награда добавлена: {reward}")
    elif lowered == "вкл":
        await db.set_setting("enabled", "1")
        photo_id = await db.get_photo("enabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="✅ Розыгрыш включён.")
        else:
            await message.answer("✅ Розыгрыш включён.")
    elif lowered == "выкл":
        await db.set_setting("enabled", "0")
        photo_id = await db.get_photo("disabled")
        if photo_id:
            await message.answer_photo(photo_id, caption="⛔ Розыгрыш выключен.")
        else:
            await message.answer("⛔ Розыгрыш выключен.")
    elif lowered.startswith("+админ "):
        if message.from_user.id != MAIN_ADMIN_ID:
            await message.answer("⛔ Добавлять администраторов может только главный администратор.")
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
            await message.answer("⛔ Удалять администраторов может только главный администратор.")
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
        await message.answer(f"Администратор {user_id} удалён.")
    elif lowered == "админы":
        ids = await db.list_admins(MAIN_ADMIN_ID)
        await message.answer("Администраторы:\n" + "\n".join(str(x) for x in ids))
    elif lowered in {"помощь", "команды"}:
        await message.answer(
            "Команды администратора:\n"
            "шанс 5 — шанс 5% (0.1–100)\n"
            "+награда мишка — добавить награду\n"
            "вкл / выкл — управление розыгрышем\n"
            "+админ ID / -админ ID — управление админами (только главный)\n"
            "админы — список админов\n"
            "/panel — панель победителей"
        )
    else:
        await message.answer("Напиши «команды», чтобы увидеть список команд.")


async def main():
    await db.init_db()
    logging.info("Raffle bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
