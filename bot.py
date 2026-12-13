
import asyncio
import logging
import os
import uuid
import hashlib
import hmac
import time
import json

from urllib.parse import parse_qsl

from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)
from aiogram.client.session.aiohttp import AiohttpSession
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PROXY_URL = os.getenv("PROXY_URL")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

if not BOT_TOKEN or not ADMIN_ID:
    raise ValueError("Проверь BOT_TOKEN и ADMIN_ID в .env")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("Проверь SUPABASE_URL и SUPABASE_KEY в .env")

session = (
    AiohttpSession(proxy=PROXY_URL)
    if PROXY_URL
    else AiohttpSession()
)

bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher(storage=MemoryStorage())
def verify_telegram_init_data(init_data):
    if not init_data:
        return None

    try:
        parsed_data = dict(parse_qsl(init_data, keep_blank_values=True))

        received_hash = parsed_data.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(parsed_data.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(parsed_data.get("auth_date", "0"))

        if time.time() - auth_date > 86400:
            return None

        return parsed_data

    except Exception:
        logging.exception("Ошибка проверки Telegram initData")
        return None

logging.basicConfig(level=logging.INFO)

COLORS_URL = f"{SUPABASE_URL}/rest/v1/colors"

DEFAULT_COLORS = [
    {"id": "black", "name": "Чёрный", "hex": "#202020", "enabled": True},
    {"id": "white", "name": "Белый", "hex": "#F4F4F4", "enabled": True},
    {"id": "red", "name": "Красный", "hex": "#D92E36", "enabled": True},
    {"id": "blue", "name": "Синий", "hex": "#2468C8", "enabled": True},
    {"id": "gray", "name": "Серый", "hex": "#888888", "enabled": True},
    {"id": "orange", "name": "Оранжевый", "hex": "#EF852A", "enabled": True},
    {"id": "bd49529905e9", "name": "Бирюзовый", "hex": "#28B6B0", "enabled": True},
]

# Кэш цветов в оперативной памяти
COLORS = []
db_session = None
db_write_lock = asyncio.Lock()
background_tasks = set()


async def supabase_request(method, params=None, data=None):
    async with db_session.request(
        method,
        COLORS_URL,
        params=params,
        json=data,
        headers={
            "apikey": SUPABASE_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    ) as response:
        result = await response.text()

        if response.status >= 400:
            raise RuntimeError(
                f"Supabase error {response.status}: {result}"
            )

        if result:
            return await response.json(content_type=None)

        return None


async def load_colors_from_db():
    return await supabase_request(
        "GET",
        params={
            "select": "id,name,hex,enabled",
            "order": "name",
        },
    )


async def initialize_colors():
    global COLORS

    COLORS = await load_colors_from_db()

    if not COLORS:
        await supabase_request("POST", data=DEFAULT_COLORS)
        COLORS = await load_colors_from_db()

    logging.info("Загружено цветов: %s", len(COLORS))


def is_admin(user_id):
    return user_id == ADMIN_ID


def colors_keyboard():
    buttons = []

    for color in COLORS:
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


async def save_in_background(method, params=None, data=None):
    try:
        # Не допускаем одновременной записи изменений в базу
        async with db_write_lock:
            await supabase_request(method, params=params, data=data)

        logging.info("Изменения сохранены в Supabase")

    except Exception:
        logging.exception("Ошибка фонового сохранения")

        try:
            await bot.send_message(
                ADMIN_ID,
                "⚠️ Не удалось сохранить изменение цвета в Supabase. "
                "Проверь соединение с базой."
            )
        except Exception:
            logging.exception("Не удалось отправить уведомление админу")


def schedule_save(method, params=None, data=None):
    task = asyncio.create_task(
        save_in_background(method, params=params, data=data)
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


class ColorStates(StatesGroup):
    waiting_for_color = State()


@dp.message(CommandStart())
async def start(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(
            "Привет! 👋\n\n"
            "Панель администратора сервиса 3D-печати.\n\n"
            "Для управления цветами используй /colors"
        )
    else:
        await message.answer(
            "Привет! 👋\n\n"
            "Добро пожаловать в сервис заказов 3D-печати!\n\n"
            "Нажми кнопку «Оформить заказ» в меню бота."
        )


@dp.message(Command("colors"))
async def show_colors(message: Message):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "🎨 Управление цветами пластика\n\n"
        "🟢 — цвет доступен клиентам\n"
        "🔴 — цвет отключён\n\n"
        "Нажми на цвет, чтобы изменить статус.\n"
        "Нажми 🗑, чтобы удалить его.",
        reply_markup=colors_keyboard()
    )


@dp.callback_query(F.data.startswith("toggle:"))
async def toggle_color(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    color_id = callback.data.split(":", 1)[1]

    color = next(
        (c for c in COLORS if c["id"] == color_id),
        None
    )

    if color is None:
        await callback.answer("Цвет не найден", show_alert=True)
        return

    color["enabled"] = not color["enabled"]

    # Сначала мгновенно обновляем интерфейс
    await callback.answer("Изменено")
    await callback.message.edit_reply_markup(
        reply_markup=colors_keyboard()
    )

    # Затем сохраняем изменение в облачной базе
    schedule_save(
        "PATCH",
        params={"id": f"eq.{color_id}"},
        data={"enabled": color["enabled"]}
    )


@dp.callback_query(F.data.startswith("delete:"))
async def delete_color(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    color_id = callback.data.split(":", 1)[1]

    color = next(
        (c for c in COLORS if c["id"] == color_id),
        None
    )

    if color is None:
        await callback.answer("Цвет не найден", show_alert=True)
        return

    COLORS.remove(color)

    await callback.answer("Цвет удалён")
    await callback.message.edit_reply_markup(
        reply_markup=colors_keyboard()
    )

    schedule_save(
        "DELETE",
        params={"id": f"eq.{color_id}"}
    )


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
        "Бирюзовый | #28B6B0"
    )

    await callback.answer()


@dp.message(ColorStates.waiting_for_color)
async def add_color_finish(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer("Отправь название и HEX-код текстом.")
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

        if any(c["name"].lower() == name.lower() for c in COLORS):
            await message.answer("Такой цвет уже есть.")
            return

        new_color = {
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "hex": hex_code.upper(),
            "enabled": True
        }

        COLORS.append(new_color)
        await state.clear()

        await message.answer(
            f"✅ Цвет «{name}» добавлен!",
            reply_markup=colors_keyboard()
        )

        schedule_save("POST", data=new_color)

    except Exception:
        logging.exception("Ошибка добавления цвета")
        await message.answer(
            "❌ Неверный формат. Пример: Бирюзовый | #28B6B0"
        )

@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"

    return response
async def get_available_colors(request):
    # Отдаём данные из памяти, без запроса к Supabase
    available = [
        {
            "id": c["id"],
            "name": c["name"],
            "hex": c["hex"]
        }
        for c in COLORS
        if c["enabled"]
    ]

    return web.json_response(
        available,
        headers={"Access-Control-Allow-Origin": "*"}
    )


async def create_order(request):
    try:
        reader = await request.multipart()

        order = {}
        files = []

        while True:
            part = await reader.next()

            if part is None:
                break

            if part.name == "files":
                if part.filename:
                    if len(files) >= 8:
                        return web.json_response(
                            {"error": "Можно прикрепить не более 8 файлов"},
                            status=400
                        )

                    file_data = await part.read(decode=False)

                    if file_data:
                        files.append(
                            BufferedInputFile(
                                file_data,
                                filename=part.filename
                            )
                        )
            else:
                order[part.name] = await part.text()

        # Проверяем подлинность Telegram
        init_data = order.get("initData", "")
        verified_data = verify_telegram_init_data(init_data)

        if not verified_data:
            return web.json_response(
                {"error": "Проверка Telegram не пройдена"},
                status=403
            )

        try:
            telegram_user = json.loads(
                verified_data.get("user", "{}")
            )
        except (ValueError, TypeError):
            telegram_user = {}

        telegram_id = telegram_user.get("id")

        if not telegram_id or str(telegram_id) != str(order.get("userId")):
            return web.json_response(
                {"error": "Несовпадение пользователя"},
                status=403
            )

        order["userId"] = str(telegram_id)
        order["userName"] = telegram_user.get(
            "first_name", "Клиент"
        )

        # Проверяем данные заказа
        model_url = order.get("modelUrl", "").strip()
        quantity = order.get("quantity", "1").strip()

        if not files and not model_url:
            return web.json_response(
                {"error": "Нет файла или ссылки на модель"},
                status=400
            )

        if model_url and not model_url.startswith(("https://", "http://")):
            return web.json_response(
                {"error": "Ссылка должна начинаться с http:// или https://"},
                status=400
            )

        if len(model_url) > 2000:
            return web.json_response(
                {"error": "Слишком длинная ссылка"},
                status=400
            )

        try:
            quantity = int(quantity)
            if quantity < 1 or quantity > 999:
                raise ValueError
        except (ValueError, TypeError):
            return web.json_response(
                {"error": "Некорректное количество изделий"},
                status=400
            )

        comment = order.get("comment", "").strip()

        if len(comment) > 1000:
            return web.json_response(
                {"error": "Комментарий слишком длинный"},
                status=400
            )

        # Формируем сообщение администратору
        text = (
            "📦 НОВЫЙ ЗАКАЗ НА 3D-ПЕЧАТЬ\n\n"
            f"👤 Клиент: {order['userName']}\n"
            f"🆔 Telegram ID: {order['userId']}\n\n"
            f"🧵 Материал: {order.get('material', 'Не указан')}\n"
            f"🎨 Цвет: {order.get('color', 'Не указан')}\n"
            f"🔢 Количество: {quantity}\n"
            f"💬 Комментарий: {comment or 'Нет'}\n\n"
            f"🔗 Ссылка на модель: {model_url or 'Не указана'}\n"
            f"📎 Файлов: {len(files)}"
        )

        await bot.send_message(ADMIN_ID, text)

        for file in files:
            await bot.send_document(
                ADMIN_ID,
                document=file
            )

        return web.json_response({"success": True})

    except Exception:
        logging.exception("Ошибка приёма заказа")

        return web.json_response(
            {"error": "Не удалось принять заказ"},
            status=500
        )

@dp.message()
async def receive_order(message: Message):
    user = message.from_user

    if not user or is_admin(user.id):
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
        logging.exception("Ошибка передачи сообщения")
        await message.answer(
            "Не удалось передать сообщение. Попробуй ещё раз."
        )


async def main():
    global db_session

    db_session = ClientSession(
        timeout=ClientTimeout(total=20)
    )

    try:
        await initialize_colors()

        app = web.Application(
    middlewares=[cors_middleware],
    client_max_size=50 * 1024 * 1024
)
        app.router.add_get("/api/colors", get_available_colors)
        app.router.add_post("/api/orders", create_order)
        logging.info("ПРОВЕРКА: маршрут POST /api/orders зарегистрирован")
        logging.info("ПРОВЕРКА: маршрут POST /api/orders зарегистрирован")

        runner = web.AppRunner(app)
        await runner.setup()

        port = int(os.getenv("PORT", "8080"))
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()

        logging.info("API запущен на порту %s", port)

        try:
            await dp.start_polling(bot)
        finally:
            await runner.cleanup()

    finally:
        if background_tasks:
            await asyncio.gather(
                *background_tasks,
                return_exceptions=True
            )

        await db_session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
