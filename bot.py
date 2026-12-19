
import asyncio
import logging
import os
import uuid
import hashlib
import hmac
import time
import json
from pathlib import Path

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
    WebAppInfo,
)
from aiogram.client.session.aiohttp import AiohttpSession
from dotenv import load_dotenv
from order_service import OrderStore, install_portal
from telegram_web_auth import install_web_auth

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
    if not init_data or not isinstance(init_data, str):
        return None

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True)

        # Отклоняем повторяющиеся параметры.
        if len(dict(pairs)) != len(pairs):
            return None

        parsed_data = dict(pairs)
        received_hash = parsed_data.pop("hash", None)

        if not received_hash or len(received_hash) != 64:
            return None

        try:
            int(received_hash, 16)
        except ValueError:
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
        current_time = int(time.time())

        if auth_date <= 0:
            return None

        # Авторизация не должна быть старше 24 часов.
        if current_time - auth_date > 86400:
            return None

        # Допускаем небольшую разницу часов, но не дату из будущего.
        if auth_date - current_time > 60:
            return None

        if not parsed_data.get("user"):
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
ADMIN_IDS = {ADMIN_ID}
admin_lock = asyncio.Lock()

order_store = OrderStore(lambda: db_session, SUPABASE_URL,
                         lambda: os.getenv("SUPABASE_SERVICE_ROLE_KEY") or SUPABASE_KEY)
PORTAL_BASE_URL = os.getenv("PORTAL_BASE_URL", "https://besari11-3d-print-miniapp.fadehost.app").rstrip("/")

_catalog_defaults = None

async def apply_catalog():
    global _catalog_defaults
    if _catalog_defaults is None:
        import copy
        _catalog_defaults = copy.deepcopy(SERVER_CATALOG)
    settings = await order_store.request("GET", "print_catalog_settings", params={"select": "*"})
    SERVER_CATALOG.clear()
    import copy
    SERVER_CATALOG.update(copy.deepcopy(_catalog_defaults))
    for item in settings:
        service = SERVER_CATALOG.get(item["id"])
        if service is not None:
            service["enabled"] = item["enabled"]
            if item["price"] is not None and not service.get("custom"):
                service["price"] = item["price"]

def make_portal_keyboard(admin=False):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Каталог и оформление заказа",
                              web_app=WebAppInfo(url=PORTAL_BASE_URL + "/shop/"))],
        [InlineKeyboardButton(text="📊 Панель администратора" if admin else "📦 Мои заказы",
                              web_app=WebAppInfo(url=PORTAL_BASE_URL + "/portal"))]
    ])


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
    return user_id in ADMIN_IDS


async def load_admins():
    rows = await order_store.request("GET", "print_admins", params={"select": "*", "status": "eq.active"})
    ADMIN_IDS.clear()
    ADMIN_IDS.add(ADMIN_ID)
    ADMIN_IDS.update(int(row["telegram_id"]) for row in rows)


def invite_token():
    return hmac.new(BOT_TOKEN.encode(), b"print-admin-invitation-v1", hashlib.sha256).hexdigest()[:24]


async def request_admin_access(message):
    user = message.from_user
    if not user or user.id == ADMIN_ID:
        return
    if is_admin(user.id):
        await message.answer("У тебя уже есть права администратора.")
        return
    await order_store.request("POST", "print_admins", data={
        "telegram_id": user.id, "name": user.full_name[:100], "status": "pending"
    })
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"adm_yes:{user.id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"adm_no:{user.id}")
    ]])
    await bot.send_message(ADMIN_ID, f"Запрос прав администратора\n{user.full_name}\nTelegram ID: {user.id}", reply_markup=keyboard)
    await message.answer("Запрос отправлен владельцу. Дождись подтверждения.")


@dp.message(Command("addadmin"))
async def invite_admin(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    me = await bot.get_me()
    await message.answer("Передай будущему администратору эту ссылку. После перехода подтверди запрос в чате.\n"
                         f"https://t.me/{me.username}?start=adm_{invite_token()}")


@dp.message(Command("admins"))
async def list_admins(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    rows = await order_store.request("GET", "print_admins", params={"select": "*", "status": "eq.active"})
    buttons = [[InlineKeyboardButton(text="Снять права: " + row["name"][:40],
                                    callback_data=f"adm_remove:{row['telegram_id']}")]
               for row in rows if int(row["telegram_id"]) != ADMIN_ID]
    text = f"Владелец: {ADMIN_ID}\n" + "\n".join(
        f"{row['name']} · {row['telegram_id']}" for row in rows if int(row["telegram_id"]) != ADMIN_ID)
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)


@dp.callback_query(F.data.startswith("adm_"))
async def manage_admin(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    action, raw = callback.data.split(":", 1)
    if not raw.isdigit() or int(raw) == ADMIN_ID:
        await callback.answer("Некорректный ID", show_alert=True)
        return
    user_id = int(raw)
    async with admin_lock:
        rows = await order_store.request("GET", "print_admins", params={"select": "*", "telegram_id": f"eq.{user_id}"})
        if not rows:
            await callback.answer("Запрос не найден", show_alert=True)
            return
        row = rows[0]
        if action in ("adm_yes", "adm_no") and row["status"] != "pending":
            await callback.answer("Запрос уже обработан", show_alert=True)
            return
        status = {"adm_yes": "active", "adm_no": "rejected", "adm_remove": "removed"}.get(action)
        if not status:
            await callback.answer("Неизвестное действие")
            return
        await order_store.request("PATCH", "print_admins", params={"telegram_id": f"eq.{user_id}"}, data={"status": status})
        await load_admins()
    await callback.answer("Готово")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer({"active": "Права выданы.", "rejected": "Запрос отклонён.", "removed": "Права сняты."}[status])
    try:
        await bot.send_message(user_id, {"active": "Тебе выданы права администратора. Отправь /start.",
                                        "rejected": "Запрос прав отклонён.", "removed": "Права администратора сняты."}[status])
    except Exception:
        logging.warning("Не удалось уведомить администратора %s", user_id)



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


class AdminReplyStates(StatesGroup):
    waiting_for_reply = State()


@dp.message(CommandStart())
async def start(message: Message):
    args = (message.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].startswith("adm_"):
        if hmac.compare_digest(args[1][4:], invite_token()):
            await request_admin_access(message)
        else:
            await message.answer("Приглашение недействительно.")
        return
    if is_admin(message.from_user.id):
        await message.answer(
            "Привет! 👋\n\n"
            "Панель администратора сервиса 3D-печати.\n\n"
            "Для управления цветами используй /colors",
            reply_markup=make_portal_keyboard(True)
        )
    else:
        await message.answer(
            "Привет! 👋\n\n"
            "Добро пожаловать в сервис заказов 3D-печати!\n\n"
            "Нажми кнопку «Оформить заказ» в меню бота.",
            reply_markup=make_portal_keyboard()
        )


@dp.message(Command("orders", "admin"))
async def open_portal(message: Message):
    if not message.from_user:
        return
    await message.answer("Открыть заказы", reply_markup=make_portal_keyboard(is_admin(message.from_user.id)))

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
    origin = request.headers.get("Origin", "")

    allowed_origins = {
        "https://besari11.github.io",
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "http://127.0.0.1:5500",
        "http://localhost:5500",
    }

    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)

    if origin in allowed_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Vary"] = "Origin"

    return response



async def get_available_colors(request):
    available = [
        {
            "id": c["id"],
            "name": c["name"],
            "hex": c["hex"]
        }
        for c in COLORS
        if c["enabled"]
    ]

    return web.json_response(available)


# Единый серверный каталог.
# Цены здесь являются источником истины для оформления заказа.
SERVER_CATALOG = {
    "color_a4": {
        "name": "Цветная печать А4",
        "unit": "лист",
        "price": 15,
        "discount_from": 10,
        "discount_price": 10
    },
    "bw_a4": {
        "name": "Ч/б печать А4",
        "unit": "лист",
        "price": 10
    },
    "copy_color": {
        "name": "Цветная ксерокопия А4",
        "unit": "лист",
        "price": 15,
        "discount_from": 10,
        "discount_price": 10
    },
    "copy_bw": {
        "name": "Ч/б ксерокопия А4",
        "unit": "лист",
        "price": 10,
        "discount_from": 10,
        "discount_price": 10
    },
    "scan_bw": {
        "name": "Ч/б сканирование",
        "unit": "лист",
        "price": 10
    },
    "scan_color": {
        "name": "Цветное сканирование",
        "unit": "лист",
        "price": 15,
        "discount_from": 10,
        "discount_price": 10
    },
    "photo_id": {
        "name": "Фото на документы",
        "unit": "комплект",
        "price": 400
    },
    "photo_10x15": {
        "name": "Печать фото 10×15",
        "unit": "шт.",
        "price": 25,
        "discount_from": 10,
        "discount_price": 20
    },
    "photo_a5": {
        "name": "Печать фото А5",
        "unit": "шт.",
        "price": 50,
        "discount_from": 10,
        "discount_price": 40
    },
    "photo_a4": {
        "name": "Печать фото А4",
        "unit": "шт.",
        "price": 100,
        "discount_from": 5,
        "discount_price": 80
    },
    "photo_a3": {
        "name": "Печать фото А3",
        "unit": "шт.",
        "price": 200,
        "discount_from": 5,
        "discount_price": 150
    },
    "stickers_a4": {
        "name": "Печать наклеек А4",
        "unit": "лист",
        "price": 120
    },
    "cut": {
        "name": "Фигурная резка",
        "unit": "лист",
        "price": 20
    },
    "lam_a4": {
        "name": "Ламинирование А4",
        "unit": "шт.",
        "price": 35
    },
    "lam_a3": {
        "name": "Ламинирование А3",
        "unit": "шт.",
        "price": 70
    },
    "postcard": {
        "name": "Открытки",
        "unit": "шт.",
        "price": 100,
        "from": True
    },
    "business": {
        "name": "Визитки",
        "unit": "шт.",
        "price": 8
    },
    "flyer": {
        "name": "Листовки",
        "unit": "шт.",
        "price": 7
    },
    "booklet": {
        "name": "Буклеты",
        "unit": "шт.",
        "price": 20
    },
    "certificate": {
        "name": "Сертификаты",
        "unit": "шт.",
        "price": 25,
        "from": True
    },
    "invitation": {
        "name": "Пригласительные",
        "unit": "шт.",
        "price": 20,
        "from": True
    },
    "envelope": {
        "name": "Конверты",
        "unit": "шт.",
        "price": 20,
        "from": True
    },
    "stickerpack": {
        "name": "Стикерпаки",
        "unit": "шт.",
        "price": 130,
        "from": True
    },
    "notebook": {
        "name": "Блокноты на кольцах",
        "unit": "шт.",
        "price": 200,
        "from": True
    },
    "case17": {
        "name": "Чехол для iPhone 17 Pro Max",
        "unit": "шт.",
        "price": 350
    },
    "case16pro": {
        "name": "Чехол для iPhone 16 Pro",
        "unit": "шт.",
        "price": 350
    },
    "case16": {
        "name": "Чехол для iPhone 16",
        "unit": "шт.",
        "price": 350
    },
    "design": {
        "name": "Разработка дизайна",
        "unit": "заказ",
        "price": 500,
        "from": True
    },
    "3d": {
        "name": "3D-печать",
        "unit": "заказ",
        "price": None,
        "custom": True
    }
}


# Каталог готовой продукции хранится вместе с фотографиями.
PRODUCTS = json.loads((Path(__file__).parent / "products.json").read_text(encoding="utf-8"))
SERVER_CATALOG.update({
    key: {field: value for field, value in product.items() if field != "file"}
    for key, product in PRODUCTS.items()
})

MAX_FILE_SIZE = 15 * 1024 * 1024
MAX_TOTAL_FILE_SIZE = 50 * 1024 * 1024


async def create_order(request):
    try:
        reader = await request.multipart()
        order = {}
        files = []
        total_file_size = 0

        while True:
            part = await reader.next()

            if part is None:
                break

            if part.name == "files":
                if not part.filename:
                    continue

                if len(files) >= 8:
                    return web.json_response(
                        {"error": "Можно прикрепить не более 8 файлов"},
                        status=400
                    )

                file_data = await part.read(decode=False)
                file_size = len(file_data)

                if file_size > MAX_FILE_SIZE:
                    return web.json_response(
                        {"error": "Один файл не должен превышать 15 МБ"},
                        status=400
                    )

                total_file_size += file_size

                if total_file_size > MAX_TOTAL_FILE_SIZE:
                    return web.json_response(
                        {"error": "Общий размер файлов не должен превышать 50 МБ"},
                        status=400
                    )

                if file_data:
                    filename = part.filename.replace("\\", "/").split("/")[-1]
                    filename = filename[:128] or "attachment"

                    files.append(
                        BufferedInputFile(
                            file_data,
                            filename=filename
                        )
                    )

            else:
                order[part.name] = await part.text()

        verified_data = verify_telegram_init_data(order.get("initData", ""))
        if not verified_data and request.get("web_user"):
            verified_data = {"user": json.dumps(request["web_user"])}

        if not verified_data:
            return web.json_response(
                {"error": "Проверка Telegram не пройдена. Открой приложение через бота."},
                status=403
            )

        try:
            telegram_user = json.loads(
                verified_data.get("user", "{}")
            )
        except (ValueError, TypeError):
            telegram_user = {}

        telegram_id = telegram_user.get("id")

        if not isinstance(telegram_id, int) or telegram_id <= 0:
            return web.json_response(
                {"error": "Не удалось определить пользователя Telegram"},
                status=403
            )

        try:
            cart = json.loads(order.get("cart", "[]"))
        except (ValueError, TypeError):
            cart = []

        if not isinstance(cart, list) or not cart or len(cart) > 60:
            return web.json_response(
                {"error": "Корзина пуста или содержит слишком много позиций"},
                status=400
            )

        lines = []
        stored_items = []
        total = 0
        custom_count = 0
        from_count = 0

        for item in cart:
            if not isinstance(item, dict):
                return web.json_response(
                    {"error": "Некорректная позиция в заказе"},
                    status=400
                )

            item_id = str(item.get("id", ""))
            service = SERVER_CATALOG.get(item_id)

            if service is None or not service.get("enabled", True):
                return web.json_response(
                    {"error": "Неизвестная услуга в корзине"},
                    status=400
                )

            try:
                qty = int(item.get("qty", 1))
            except (ValueError, TypeError):
                qty = 0

            if qty < 1 or qty > 999:
                return web.json_response(
                    {"error": "Некорректное количество"},
                    status=400
                )

            # Название и единица измерения берутся только с сервера.
            name = service["name"]
            unit = service["unit"]

            detail = str(item.get("detail", ""))[:300]
            detail = detail.replace("\x00", "").strip()
            color_id = str(item.get("color", "")).strip()
            color_name = ""

            if item_id == "3d":
                selected_color = next(
                    (
                        color for color in COLORS
                        if color["id"] == color_id and color["enabled"]
                    ),
                    None
                )

                if not selected_color:
                    logging.warning(
                        "COLOR_DEBUG: received_color_id=%r; enabled_color_ids=%r",
                        color_id,
                        [str(color.get("id", "")) for color in COLORS if color.get("enabled")],
                    )
                    return web.json_response(
                        {"error": "Выбери доступный цвет пластика"},
                        status=400
                    )

                color_name = selected_color["name"]

            elif color_id:
                return web.json_response(
                    {"error": "Цвет можно выбрать только для 3D-печати"},
                    status=400
                )

            if service.get("custom"):
                custom_count += 1
                amount_text = "стоимость уточняется"

            elif service.get("from"):
                from_count += 1
                starting_amount = service["price"] * qty
                amount_text = (
                    f"от {starting_amount:.2f} ₽ — "
                    "окончательная стоимость уточняется"
                )

            else:
                base_price = service["price"]
                discount_from = service.get("discount_from")
                discount_price = service.get("discount_price")

                price = (
                    discount_price
                    if discount_from and qty >= discount_from
                    else base_price
                )

                amount = price * qty
                total += amount
                amount_text = f"{amount:.2f} ₽"

            line = (
                f"• {name} — {qty} × {unit} — {amount_text}"
            )

            if detail:
                line += f"\n  Детали: {detail}"

            if color_name:
                line += f"\n  Цвет пластика: {color_name}"

            stored_items.append({"id": item_id, "name": name, "qty": qty, "unit": unit,
                                 "detail": detail, "color": color_id, "color_name": color_name})
            lines.append(line)            

            
        model_url = order.get("modelUrl", "").strip()

        if model_url and (
            not model_url.startswith(("https://", "http://"))
            or len(model_url) > 2000
        ):
            return web.json_response(
                {"error": "Проверь ссылку: нужен корректный адрес http:// или https://"},
                status=400
            )

        comment = order.get("comment", "").strip()[:1000]
        customer_name = order.get("customerName", "").strip()[:80]
        customer_contact = order.get("customerContact", "").strip()[:100]

        username = telegram_user.get("username")
        username_line = f"\n🔗 Username: @{username}" if username else ""

        order_id = uuid.uuid4().hex[:8].upper()

        await order_store.create({
            "id": order_id, "telegram_id": telegram_id,
            "customer_name": customer_name or telegram_user.get("first_name", "Клиент"),
            "customer_contact": customer_contact, "username": username or "",
            "items": stored_items, "comment": comment, "model_url": model_url,
            "attachment_count": len(files), "fixed_total": total,
            "needs_quote": bool(custom_count or from_count),
            "amount": None if custom_count or from_count else total,
            "status": "new", "payment_status": "unpaid"
        })

        text = (
            f"📦 НОВЫЙ ЗАКАЗ №{order_id}\n\n"
            f"👤 Клиент: {customer_name or telegram_user.get('first_name', 'Клиент')}\n"
            f"🆔 Telegram ID: {telegram_id}{username_line}\n"
            f"☎️ Контакт: {customer_contact or 'Не указан'}\n\n"
            "🧾 СОСТАВ ЗАКАЗА\n"
            + "\n".join(lines)
            + f"\n\n💰 Итого по фиксированным ценам: {total:.2f} ₽"
            + (
                f"\n🧮 Позиций с индивидуальным расчётом: {custom_count}"
                if custom_count else ""
            )
            + (
                f"\n📌 Позиций с ценой «от»: {from_count}"
                if from_count else ""
            )
            + f"\n\n💬 Комментарий: {comment or 'Нет'}"
            + f"\n🔗 Ссылка: {model_url or 'Нет'}"
            + f"\n📎 Файлов: {len(files)}"
        )

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✉️ Ответить клиенту",
                        callback_data=f"reply:{telegram_id}"
                    )
                ]
            ]
        )

        for recipient in list(ADMIN_IDS):
            try:
                await bot.send_message(recipient, text, reply_markup=keyboard)
                for file in files:
                    await bot.send_document(recipient, document=file)
            except Exception:
                logging.warning("Не удалось отправить заказ %s администратору %s", order_id, recipient)

        return web.json_response(
            {"success": True, "order_id": order_id}
        )

    except Exception:
        logging.exception("Ошибка приёма заказа")

        return web.json_response(
            {"error": "Не удалось принять заказ"},
            status=500
        )



@dp.callback_query(F.data.startswith("reply:"))
async def start_admin_reply(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    client_id = callback.data.split(":", 1)[1]
    await state.update_data(reply_client_id=client_id)
    await state.set_state(AdminReplyStates.waiting_for_reply)
    await callback.message.answer(f"Напиши сообщение клиенту (Telegram ID: {client_id}). Следующее отправленное тобой сообщение уйдёт клиенту от имени бота. Для отмены отправь /cancel.")
    await callback.answer()


@dp.message(Command("cancel"), AdminReplyStates.waiting_for_reply)
async def cancel_admin_reply(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("Отправка клиенту отменена.")


@dp.message(AdminReplyStates.waiting_for_reply)
async def send_admin_reply(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    client_id = data.get("reply_client_id")
    if not client_id:
        await state.clear()
        await message.answer("Не найден клиент. Попробуй снова.")
        return
    try:
        await bot.copy_message(chat_id=int(client_id), from_chat_id=message.chat.id, message_id=message.message_id)
        await message.answer("✅ Сообщение отправлено клиенту от имени бота.")
    except Exception:
        logging.exception("Не удалось отправить сообщение клиенту")
        await message.answer("❌ Не удалось отправить сообщение. Возможно, клиент ещё не запускал бота или заблокировал его.")
    await state.clear()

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
        await load_admins()
        await apply_catalog()

        app = web.Application(
    middlewares=[cors_middleware],
    client_max_size=55 * 1024 * 1024
)
        install_web_auth(app, BOT_TOKEN, PORTAL_BASE_URL)
        install_portal(app, order_store, verify_telegram_init_data, is_admin, bot, SERVER_CATALOG, apply_catalog)
        async def public_catalog(request):
            return web.json_response(SERVER_CATALOG)
        async def product_image(request):
            product = PRODUCTS.get(request.match_info["product_id"])
            if not product:
                raise web.HTTPNotFound()
            return web.FileResponse(
                Path(__file__).parent / "product_images" / product["file"],
                headers={"Cache-Control": "public, max-age=3600"}
            )
        app.router.add_get("/product-images/{product_id}", product_image)
        app.router.add_get("/api/catalog", public_catalog)
        app.router.add_get("/api/colors", get_available_colors)
        app.router.add_post("/api/orders", create_order)
        logging.info("ПРОВЕРКА: маршрут POST /api/orders зарегистрирован")

        runner = web.AppRunner(app)
        await runner.setup()

        port = int(os.getenv("PORT", "8080"))
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()

        logging.info("API запущен на порту %s", port)

        try:
            if os.getenv("LOCAL_API_ONLY") == "1":
                logging.info("Локальный режим: API работает без Telegram polling")
                await asyncio.Event().wait()
            else:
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

