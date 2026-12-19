"""Order storage and authenticated Telegram portal endpoints."""
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from aiohttp import web

STATUS_LABELS = {
    "new": "Новый", "accepted": "Принят", "working": "В работе",
    "ready": "Готов к выдаче", "completed": "Завершён", "cancelled": "Отменён",
}


class OrderStore:
    def __init__(self, session_getter, base_url, key_getter):
        self.session_getter = session_getter
        self.base_url = base_url
        self.key_getter = key_getter

    async def request(self, method, table, params=None, data=None):
        key = self.key_getter()
        headers = {"apikey": key, "Authorization": "Bearer " + key,
                   "Content-Type": "application/json", "Prefer": "return=representation"}
        if method == "POST" and table in ("print_catalog_settings", "print_admins"):
            headers["Prefer"] = "resolution=merge-duplicates,return=representation"
        async with self.session_getter().request(
            method, self.base_url + "/rest/v1/" + table,
            headers=headers, params=params, json=data
        ) as response:
            body = await response.text()
            if response.status >= 400:
                raise RuntimeError("Supabase request failed: HTTP " + str(response.status))
            return json.loads(body) if body else []

    async def create(self, order):
        await self.request("POST", "print_orders", data=order)

    async def list_orders(self, customer=None, start=None, end=None, date_column="created_at", paid_only=False):
        filters = {"select": "*", "order": "created_at.desc,id.desc", "limit": "500"}
        if customer is not None:
            filters["telegram_id"] = "eq." + str(customer)
        if start:
            filters[date_column] = "gte." + start
        if paid_only:
            filters["payment_status"] = "eq.paid"
        # Use repeated filters for both bounds.
        rows = []
        while True:
            params = list(filters.items()) + [("offset", str(len(rows)))]
            if end:
                params.append((date_column, "lt." + end))
            page = await self.request("GET", "print_orders", params=params)
            rows.extend(page)
            if len(page) < 500:
                return rows

    async def get(self, order_id):
        rows = await self.request("GET", "print_orders", params={"id": "eq." + order_id, "limit": "1"})
        return rows[0] if rows else None

    async def update(self, order_id, fields):
        fields["updated_at"] = datetime.now(timezone.utc).isoformat()
        rows = await self.request("PATCH", "print_orders", params={"id": "eq." + order_id}, data=fields)
        return rows[0] if rows else None


def install_portal(app, store, verify_init_data, is_admin, bot, catalog, apply_catalog):
    def identity(request, admin=False):
        data = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        try:
            user_id = json.loads(data["user"])["id"] if data else None
        except (ValueError, TypeError, KeyError):
            user_id = None
        if not user_id and request.get("web_user"):
            user_id = request["web_user"].get("id")
        if not isinstance(user_id, int) or user_id <= 0 or (admin and not is_admin(user_id)):
            raise web.HTTPForbidden(text="Нет доступа")
        return user_id

    async def portal_page(request):
        return web.FileResponse(Path(__file__).parent / "web" / "portal.html",
                                headers={"Cache-Control": "no-store"})

    async def shop_page(request):
        return web.FileResponse(Path(__file__).parent / "web" / "index.html")

    async def shop_logo(request):
        return web.FileResponse(Path(__file__).parent / "web" / "logo.png")

    async def repeat_api(request):
        user_id = identity(request)
        order_id = request.match_info["order_id"]
        if len(order_id) != 8 or not all(c in "0123456789ABCDEF" for c in order_id):
            raise web.HTTPNotFound()
        row = await store.get(order_id)
        if not row or row["telegram_id"] != user_id:
            raise web.HTTPNotFound()
        return web.json_response({"items": row["items"]})

    async def list_api(request):
        user_id = identity(request)
        admin = is_admin(user_id) and request.query.get("scope") == "admin"
        start, end = request.query.get("start"), request.query.get("end")
        for value in (start, end):
            if value:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        raise ValueError()
                except ValueError:
                    raise web.HTTPBadRequest(text="Некорректный период")
        rows = await store.list_orders(None if admin else user_id, start, end)
        if not admin:
            for row in rows:
                row.pop("customer_contact", None)
                row.pop("telegram_id", None)
        payments = []
        if admin:
            payments = await store.list_orders(start=start, end=end, date_column="paid_at", paid_only=True)
            payments = [{"amount": r["amount"], "paid_at": r["paid_at"]} for r in payments if r.get("paid_at")]
        return web.json_response({"admin": is_admin(user_id), "orders": rows, "payments": payments})

    async def update_api(request):
        identity(request, admin=True)
        try:
            data = await request.json()
            order_id = str(data["id"])
            if len(order_id) != 8 or not all(c in "0123456789ABCDEF" for c in order_id):
                raise ValueError()
            existing = await store.get(order_id)
            if not existing:
                raise web.HTTPNotFound(text="Заказ не найден")
            fields = {}
            if "status" in data:
                if data["status"] not in STATUS_LABELS:
                    raise ValueError()
                fields["status"] = data["status"]
            if "amount" in data:
                amount = Decimal(str(data["amount"]))
                if not amount.is_finite() or amount <= 0 or amount > 999999999 or amount != amount.quantize(Decimal("0.01")):
                    raise ValueError()
                if existing["payment_status"] == "paid":
                    raise web.HTTPConflict(text="Сумма оплаченного заказа защищена от изменения")
                fields["amount"] = str(amount)
                fields["needs_quote"] = False
            if data.get("cash_received") is True:
                if existing["amount"] is None and "amount" not in fields:
                    raise web.HTTPBadRequest(text="Сначала назначь сумму")
                if existing["payment_status"] == "paid":
                    raise web.HTTPConflict(text="Заказ уже оплачен")
                fields["payment_status"] = "paid"
                fields["paid_at"] = datetime.now(timezone.utc).isoformat()
            if not fields:
                raise ValueError()
            row = await store.update(order_id, fields)
            messages = []
            if "status" in fields:
                messages.append("Статус: " + STATUS_LABELS[fields["status"]])
            if "amount" in fields:
                messages.append("Согласованная сумма: " + str(fields["amount"]) + " ₽")
            if "payment_status" in fields:
                messages.append("Оплата наличными отмечена администратором")
            payment_amount = fields.get("amount")
            if payment_amount is None and fields.get("status") == "accepted" and existing["payment_status"] != "paid":
                payment_amount = existing.get("amount")
            if payment_amount is not None:
                amount = Decimal(str(payment_amount))
                due = (amount * Decimal("0.10")).quantize(Decimal("0.01")) if amount >= 3000 else amount
                kind = "Предоплата 10%" if amount >= 3000 else "К оплате"
                messages.append(
                    f"💳 {kind}: {due:.2f} ₽\n"
                    "Перевод через Сбер по номеру +7 922 872-46-54. "
                    "Перед переводом проверь имя получателя. После перевода сообщи администратору."
                )
            notified = True
            try:
                await bot.send_message(row["telegram_id"], "Заказ №" + order_id + "\n" + "\n".join(messages))
            except Exception:
                notified = False
                logging.warning("Could not notify customer for order %s", order_id)
            return web.json_response({"order": row, "notified": notified})
        except (ValueError, KeyError, TypeError, InvalidOperation):
            raise web.HTTPBadRequest(text="Некорректные данные")

    async def catalog_api(request):
        identity(request, admin=True)
        if request.method == "POST":
            try:
                data = await request.json()
                service_id = data["id"]
                if service_id not in catalog:
                    raise ValueError()
                price = data.get("price")
                if price is not None and (isinstance(price, bool) or not isinstance(price, int) or price < 0 or price > 10000000):
                    raise ValueError()
                if not isinstance(data["enabled"], bool):
                    raise ValueError()
                if catalog[service_id].get("custom") and price is not None:
                    raise ValueError()
                discount = catalog[service_id].get("discount_price")
                if price is not None and discount is not None and price < discount:
                    raise web.HTTPBadRequest(text="Цена не может быть ниже цены со скидкой")
                await store.request("POST", "print_catalog_settings",
                                    data={"id": service_id, "price": price, "enabled": data["enabled"]})
            except (ValueError, KeyError, TypeError):
                raise web.HTTPBadRequest(text="Некорректная услуга")
            await apply_catalog()
        return web.json_response({"catalog": catalog})

    async def export_api(request):
        identity(request, admin=True)
        start, end = request.query.get("start"), request.query.get("end")
        for value in (start, end):
            if value:
                try:
                    if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
                        raise ValueError()
                except ValueError:
                    raise web.HTTPBadRequest(text="Некорректный период")
        rows = await store.list_orders(start=start, end=end)
        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        book = Workbook(write_only=True)
        sheet = book.create_sheet("Заказы")
        sheet.append(["Номер", "Дата", "Клиент", "Telegram ID", "Статус", "Оплата", "Сумма, ₽"])
        for row in rows:
            values = [row["id"], row["created_at"], row["customer_name"], str(row["telegram_id"]),
                      STATUS_LABELS.get(row["status"], row["status"]), row["payment_status"], row["amount"]]
            cells = []
            for value in values:
                cell = WriteOnlyCell(sheet, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"
                cells.append(cell)
            sheet.append(cells)
        output = BytesIO()
        book.save(output)
        return web.Response(body=output.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition": 'attachment; filename="orders.xlsx"'})

    app.router.add_get("/api/portal/export", export_api)
    app.router.add_get("/shop/", shop_page)
    app.router.add_get("/shop/logo.png", shop_logo)
    app.router.add_get("/api/portal/repeat/{order_id}", repeat_api)
    app.router.add_get("/portal", portal_page)
    app.router.add_get("/api/portal/orders", list_api)
    app.router.add_post("/api/portal/update", update_api)
    app.router.add_get("/api/portal/catalog", catalog_api)
    app.router.add_post("/api/portal/catalog", catalog_api)
