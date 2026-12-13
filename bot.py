
import asyncio
import json
import logging
import os
import uuid
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiohttp import web
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from dotenv import load_dotenv
from aiogram.client.session.aiohttp import AiohttpSession

# Настройки
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

if not BOT_TOKEN or not ADMIN_ID:
    raise ValueError("Проверь BOT_TOKEN и ADMIN_ID в .env")

# Подключение к Telegram через GRUVPN
session = AiohttpSession(proxy="http://127.0.0.1:9697")
bot = Bot(token=BOT_TOKEN, session=session)

dp = Dispatcher(storage=MemoryStorage())

logging.basicConfig(level=logging.INFO)

# Файл хранения цветов
COLORS_FILE = Path(__file__).with_name("colors.json")


# Начальный ассортимент
DEFAULT_COLORS = [
    {"id": "black", "name": "Чёрный", "hex": "#202020", "enabled": True},
    {"id": "white", "name": "Белый", "hex": "#F4F4F4", "enabled": True},
    {"id": "red", "name": "Красный", "hex": "#D92E36", "enabled": True},
    {"id": "blue", "name": "Синий", "hex": "#2468C8", "enabled": True},
    {"id": "gray", "name": "Серый", "hex": "#888888", "enabled": True},
    {"id": "orange", "name": "Оранжевый", "hex": "#EF852A", "enabled": True},
]


def load_colors():
    if not COLORS_FILE.exists():
        save_colors(DEFAULT_COLORS)
        return DEFAULT_COLORS.copy()

    try:
        with open(COLORS_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (json.JSONDecodeError, OSError):
        logging.exception("Не удалось прочитать colors.json")
        return DEFAULT_COLORS.copy()



def save_colors(colors):
    with open(COLORS_FILE, "w", encoding="utf-8") as file:
        json.dump(colors, file, ensure_ascii=False, indent=4)


async def get_available_colors(request):
    colors = load_colors()

    available = [
        {
            "id": color["id"],
            "name": color["name"],
            "hex": color["hex"]
        }
        for color in colors
        if color["enabled"]
    ]

    return web.json_response(available)

def is_admin(user_id):
    return user_id == ADMIN_ID


class ColorStates(StatesGroup):
    waiting_for_color = State()


# Клавиатура управления цветами
def colors_keyboard():
    colors = load_colors()
    buttons = []

    for color in colors:
        status = "🟢" if color["enabled"] else "🔴"

        buttons.append([
            InlineKeyboardButton(
                text=f"{status} {color['name']}",
                callback_data=f"toggle:{color['id']}"
            ),
            InlineKeyboardButton(
                text="🗑",
                callback_data=f"delete:{color['id']}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            text="➕ Добавить цвет",
            callback_data="add_color"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


# Старт
@dp.message(CommandStart())
async def start(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(
            "Привет! 👋\n\n"
            "Панель администратора сервиса 3D-печати.\n\n"
            "Для управления ассортиментом используй команду /colors"
        )
    else:
        await message.answer(
            "Привет! 👋\n\n"
            "Добро пожаловать в сервис заказов 3D-печати!\n\n"
            "Нажми кнопку «Оформить заказ» в меню бота."
        )


# Открытие управления цветами
@dp.message(Command("colors"))
async def show_colors(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🎨 Управление цветами пластика\n\n"
        "🟢 — цвет доступен клиентам\n"
        "🔴 — цвет временно отключён\n\n"
        "Нажми на цвет, чтобы изменить его статус.\n"
        "Нажми 🗑, чтобы удалить его.",
        reply_markup=colors_keyboard()
    )


# Переключение доступности цвета
@dp.callback_query(F.data.startswith("toggle:"))
async def toggle_color(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    color_id = callback.data.split(":", 1)[1]
    colors = load_colors()

    for color in colors:
        if color["id"] == color_id:
            color["enabled"] = not color["enabled"]
            break

    save_colors(colors)

    await callback.message.edit_reply_markup(
        reply_markup=colors_keyboard()
    )
    await callback.answer("Статус цвета изменён")


# Удаление цвета
@dp.callback_query(F.data.startswith("delete:"))
async def delete_color(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    color_id = callback.data.split(":", 1)[1]
    colors = load_colors()
    colors = [c for c in colors if c["id"] != color_id]

    save_colors(colors)

    await callback.message.edit_reply_markup(
        reply_markup=colors_keyboard()
    )
    await callback.answer("Цвет удалён")


# Добавление нового цвета
@dp.callback_query(F.data == "add_color")
async def add_color_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    await state.set_state(ColorStates.waiting_for_color)

    await callback.message.answer(
        "Отправь новый цвет в формате:\n\n"
        "Название | HEX-код\n\n"
        "Например:\n"
        "Бирюзовый | #28B6B0\n\n"
        "HEX-код должен начинаться с #."
    )

    await callback.answer()


# Получение нового цвета

@dp.message(ColorStates.waiting_for_color)
async def add_color_finish(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Отправь текст в формате: Бирюзовый | #28B6B0")
        return

    try:
        parts = message.text.split("|", 1)

        if len(parts) != 2:
            raise ValueError

        name = parts[0].strip()
        hex_code = parts[1].strip()

        if not name or len(name) > 40:
            raise ValueError

        if (
            len(hex_code) != 7
            or not hex_code.startswith("#")
            or any(c not in "0123456789ABCDEFabcdef" for c in hex_code[1:])
        ):
            raise ValueError

        colors = load_colors()

        if any(c["name"].lower() == name.lower() for c in colors):
            await message.answer("Такой цвет уже есть.")
            return

        colors.append({
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "hex": hex_code.upper(),
            "enabled": True
        })

        save_colors(colors)
        await state.clear()

        await message.answer(
            f"✅ Цвет «{name}» добавлен!",
            reply_markup=colors_keyboard()
        )

    except Exception:
        logging.exception("Ошибка добавления цвета")
        await message.answer("❌ Ошибка при добавлении цвета. Проверь терминал.") 


# Пересылка сообщений клиентов администратору
@dp.message()
async def receive_order(message: Message):
    user = message.from_user

    if not user:
        return

    if is_admin(user.id):
        return

    username = f"@{user.username}" if user.username else "нет username"

    try:
        await bot.send_message(
            ADMIN_ID,
            f"📦 Новое сообщение для заказа!\n\n"
            f"👤 Клиент: {user.full_name}\n"
            f"🔗 Username: {username}\n"
            f"🆔 ID: {user.id}"
        )

        await bot.copy_message(
            chat_id=ADMIN_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id
        )

        await message.answer(
            "✅ Получено! Твоё сообщение передано администратору."
        )

    except Exception:
        logging.exception("Ошибка при передаче сообщения")
        await message.answer(
            "Не удалось передать сообщение. Попробуй ещё раз."
        )



async def main():
    app = web.Application()
    app.router.add_get("/api/colors", get_available_colors)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", 8080)
    await site.start()

    logging.info("API запущен: http://localhost:8080/api/colors")

    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()



if __name__ == "__main__":
    asyncio.run(main())
