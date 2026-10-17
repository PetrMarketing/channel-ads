import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request

from ..middleware.auth import get_current_user, get_channel_for_user
from ..config import settings
from ..database import fetch_one, fetch_all, execute, execute_returning_id, get_pool
from ..services.promocodes import resolve_promo, calculate_discount, consume_promo

router = APIRouter()
public_router = APIRouter()
staff_invite_router = APIRouter()

# --- Pricing model: loaded from DB ---
CHANNEL_DISCOUNT_PERCENT = 10  # 10% скидка за каждый дополнительный канал


async def get_duration_options() -> dict:
    """Load tariffs from DB."""
    rows = await fetch_all("SELECT months, label, price FROM tariffs WHERE is_active = true ORDER BY months")
    if not rows:
        raise HTTPException(status_code=500, detail="Тарифы не настроены. Добавьте тарифы в админ-панели.")
    return {r["months"]: {"months": r["months"], "label": r["label"], "price": r["price"]} for r in rows}

STAFF_ROLES = {
    "advertiser": {
        "name": "Рекламодатель",
        "description": "Только трекинг-ссылки",
        "permissions": ["links"],
    },
    "editor": {
        "name": "Редактор",
        "description": "Публикации, закрепы, лид-магниты, розыгрыши",
        "permissions": ["content", "pins", "lead_magnets", "giveaways", "broadcasts"],
    },
    "admin": {
        "name": "Администратор",
        "description": "Доступ ко всем инструментам",
        "permissions": ["all"],
    },
}


async def calculate_price(users: int, months: int, channels: int = 1) -> dict:
    """Calculate total price for N users for M months with progressive channel discount.
    1st channel = full price, 2nd = -10%, 3rd = -20%, 4th = -30%, etc (max 90% discount).

    Без знания конкретных каналов — все считаются как 1 уровень. Используется
    в UI для приблизительной оценки, точная цена идёт через calculate_multi_price.
    """
    DURATION_OPTIONS = await get_duration_options()
    duration = DURATION_OPTIONS.get(months)
    if not duration:
        raise ValueError(f"Invalid duration: {months}")
    base_price = duration["price"]

    # Progressive discount: each additional channel gets bigger discount
    total = 0
    breakdown = []
    for i in range(channels):
        discount_pct = min(i * CHANNEL_DISCOUNT_PERCENT, 90)
        channel_price = round(base_price * (1 - discount_pct / 100))
        total += channel_price
        breakdown.append({"channel": i + 1, "discount": discount_pct, "price": channel_price})

    total *= users
    avg_discount = round((1 - total / (base_price * channels * users)) * 100) if channels > 0 else 0

    return {
        "users": users,
        "months": months,
        "channels": channels,
        "base_price": base_price,
        "channel_discount_percent": avg_discount,
        "price_per_user": total // max(users, 1),
        "total": total,
        "label": duration["label"],
        "breakdown": breakdown,
    }


async def calculate_multi_price(resolved_channels: list, months: int) -> dict:
    """Точная цена для конкретного списка каналов с учётом:
    1) уровня каждого канала (skill min) — multiplier vs base price;
    2) progressive multi-channel discount (1й канал full, 2й −10%, ...);
    3) количества пользователей на канал.

    resolved_channels: list[{"channel": <db row>, "users": int, "tracking_code": str}]
    Сортируется по убыванию цены так, чтобы максимальная скидка применялась
    к самому дорогому каналу — это даёт лучшую UX (и предсказуемо).
    """
    from ..services.channel_levels import channel_overall_level, SUBSCRIPTION_PRICES
    DURATION_OPTIONS = await get_duration_options()
    duration = DURATION_OPTIONS.get(months)
    if not duration:
        raise ValueError(f"Invalid duration: {months}")
    base_price = int(duration["price"])
    base_lvl1 = SUBSCRIPTION_PRICES.get(1, 490)

    # Шаг 1: для каждого канала считаем "монопольную" цену с учётом уровня.
    items = []
    for r in resolved_channels:
        ch = r["channel"]
        lvl = await channel_overall_level(ch["id"])
        # Множитель: цена_уровня / цена_1_уровня
        lvl_price_month = SUBSCRIPTION_PRICES.get(lvl, base_lvl1)
        lvl_multiplier = lvl_price_month / base_lvl1 if base_lvl1 else 1.0
        ch_base = round(base_price * lvl_multiplier)
        items.append({
            "tracking_code": r.get("tracking_code"),
            "channel_id": ch["id"],
            "title": ch.get("title") or "—",
            "level": lvl,
            "level_price_month": lvl_price_month,
            "level_multiplier_pct": round((1 - lvl_multiplier) * 100),
            "users": int(r.get("users", 1)),
            "base_after_level": ch_base,  # цена за 1 пользователя после level discount
        })

    # Шаг 2: сортируем по убыванию base_after_level чтобы максимальную скидку
    # за объём отдать самому дорогому каналу — иначе пользователь чувствует
    # себя обделённым.
    items.sort(key=lambda x: -x["base_after_level"])

    # Шаг 3: per-channel multi-discount
    total = 0
    for i, it in enumerate(items):
        discount_pct = min(i * CHANNEL_DISCOUNT_PERCENT, 90)
        per_user_price = round(it["base_after_level"] * (1 - discount_pct / 100))
        ch_amount = per_user_price * it["users"]
        it["multi_discount_pct"] = discount_pct
        it["price_per_user"] = per_user_price
        it["amount"] = ch_amount
        total += ch_amount

    return {
        "months": months,
        "label": duration["label"],
        "base_price": base_price,
        "base_lvl1_month": base_lvl1,
        "items": items,
        "total": total,
    }


def generate_tinkoff_token(params: dict) -> str:
    """Generate Tinkoff payment token: sort keys, concat values (incl Password), SHA-256.

    Per Tinkoff spec: exclude Receipt, DATA, Token keys; convert booleans to 'true'/'false'.
    """
    d = dict(params)
    d["Password"] = settings.TINKOFF_PASSWORD
    # Exclude non-primitive / special keys
    exclude_keys = {"Token", "Receipt", "DATA"}
    sorted_keys = sorted(k for k in d.keys() if k not in exclude_keys)
    parts = []
    for k in sorted_keys:
        v = d[k]
        if isinstance(v, bool):
            parts.append("true" if v else "false")
        else:
            parts.append(str(v))
    concat = "".join(parts)
    return hashlib.sha256(concat.encode()).hexdigest()


# --- Public routes ---

@public_router.get("/plans")
async def get_plans():
    durations = await get_duration_options()
    return {
        "success": True,
        "durations": durations,
        "channel_discount_percent": CHANNEL_DISCOUNT_PERCENT,
        "roles": STAFF_ROLES,
    }


@public_router.post("/webhook/tinkoff")
async def tinkoff_webhook(request: Request):
    # Serialize callbacks and bind every helper to the payment transaction.
    # Paid, subscription extension, promo entitlement, credit and usage commit together.
    from ..database import request_connection
    from ..services import ai_tokens
    async with ai_tokens.transaction() as conn:
        token = request_connection.set(conn)
        try:
            return await _tinkoff_webhook(request)
        finally:
            request_connection.reset(token)


async def _tinkoff_webhook(request: Request):
    body = await request.json()
    order_id = body.get("OrderId", "")
    status = body.get("Status", "")
    token = body.get("Token", "")
    print(f"[Tinkoff webhook] received: order_id={order_id} status={status}")

    if not settings.TINKOFF_PASSWORD or not settings.TINKOFF_TERMINAL_KEY:
        raise HTTPException(503, 'Платёжная система не настроена')

    # Verify token
    check_params = {k: v for k, v in body.items() if k not in ("Token", "Receipt", "DATA")}
    expected_token = generate_tinkoff_token(check_params)
    if not hmac.compare_digest(str(token), expected_token):
        print(f"[Tinkoff webhook] INVALID TOKEN for order_id={order_id}")
        raise HTTPException(status_code=400, detail="Invalid token")

    # Find payment
    payment = await fetch_one(
        "SELECT * FROM billing_payments WHERE payment_id = $1", order_id
    )
    if not payment:
        payment = await fetch_one(
            "SELECT * FROM billing_payments WHERE provider_payment_id = $1", order_id
        )
    if not payment:
        print(f"[Tinkoff webhook] payment NOT FOUND for order_id={order_id} — игнорируем (возможно был от другого сервиса)")
        return {"success": True}
    # Canonical key also serializes callbacks addressed by provider_payment_id.
    await execute('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',
                  f"subscription-payment:{payment.get('payment_id') or payment['id']}")
    payment = await fetch_one('SELECT * FROM billing_payments WHERE id=$1 FOR UPDATE', payment['id'])
    print(f"[Tinkoff webhook] payment found: id={payment['id']} status={payment.get('status')} channel_id={payment.get('channel_id')} months={payment.get('months')}")

    if status == "CONFIRMED":
        # IDEMPOTENCY GUARD — Tinkoff может ретраить вебхук много раз пока
        # не получит успешный 200, даже после первого CONFIRMED. Без этой
        # проверки каждый ретрай продлевал expires_at ещё на N месяцев и
        # повторно начислял реферальную комиссию.
        if payment.get("status") == "paid":
            return {"success": True}

        # For multi-channel payments, update ALL payment records with the same payment_id
        all_payments = await fetch_all(
            "SELECT * FROM billing_payments WHERE payment_id = $1 ORDER BY id FOR UPDATE", payment.get("payment_id") or order_id
        )
        if not all_payments:
            payment = await fetch_one("SELECT * FROM billing_payments WHERE id=$1 FOR UPDATE", payment["id"])
            all_payments = [payment]

        # Доп guard: если хоть один из multi-payment строк уже paid — выходим.
        # Это защищает от партиальной обработки (если предыдущий вебхук
        # успел обновить часть, но упал на середине).
        if any(p.get("status") == "paid" for p in all_payments):
            return {"success": True}

        from decimal import Decimal, InvalidOperation
        try:
            paid_amount = Decimal(str(body.get('Amount', -1)))
        except (InvalidOperation, ValueError, TypeError):
            raise HTTPException(400, 'Некорректная сумма оплаты')
        expected_amount = sum(Decimal(str(p['amount'])) for p in all_payments) * 100
        if (not paid_amount.is_finite() or paid_amount != expected_amount
                or body.get('Success') is not True
                or str(body.get('TerminalKey', '')) != settings.TINKOFF_TERMINAL_KEY):
            raise HTTPException(400, 'Параметры оплаты подписки не совпадают с заказом')

        # Собираем (pay, billing) пары один раз чтобы потом передать в реферальную
        # логику, без scope-leak'а billing из предыдущей итерации.
        pay_with_billing = []
        for pay in all_payments:
            await execute(
                "UPDATE billing_payments SET status = 'paid', gateway_response = $1 WHERE id = $2",
                json.dumps(body), pay["id"],
            )
            billing = None
            if pay.get("channel_billing_id"):
                billing = await fetch_one("SELECT * FROM channel_billing WHERE id = $1 FOR UPDATE", pay["channel_billing_id"])
            if not billing and pay.get("channel_id"):
                billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1 FOR UPDATE", pay["channel_id"])
            if billing:
                # ВАЖНО: months берём с payment-записи (зафиксировано при создании),
                # а не с billing.billing_months (мутабельно — может перетереться
                # другим платежом за этот же канал, пока этот ждал CONFIRMED).
                months = pay.get("months") or billing.get("billing_months") or 1
                current_expires = billing.get("expires_at")
                base = current_expires if current_expires and current_expires > datetime.utcnow() else datetime.utcnow()
                new_expires = base + timedelta(days=30 * months)
                await execute(
                    """UPDATE channel_billing SET status = 'active', expires_at = $1,
                       billing_months = $3,
                       notified_7d = FALSE, notified_1d = FALSE, notified_expired = FALSE
                       WHERE id = $2""",
                    new_expires, billing["id"], months,
                )
            pay_with_billing.append((pay, billing))

        # Process referral commission — каждое начисление привязано к
        # конкретному payment_id, повторно не начислится (см. UNIQUE индекс
        # в миграции).
        try:
            from ..services.ai_tokens import transaction
            async with transaction():
                from .referrals import process_referral_commission
                for pay, billing in pay_with_billing:
                    if not billing:
                        continue
                    months = pay.get("months") or billing.get("billing_months") or 1
                    amount = float(pay.get("amount", 0))
                    ch = await fetch_one("SELECT user_id FROM channels WHERE id = $1",
                                         billing.get("channel_id") or pay.get("channel_id"))
                    if ch and amount > 0:
                        await process_referral_commission(ch["user_id"], amount, months, payment_id=pay["id"])
        except Exception as e:
            print(f"[Billing] Referral commission error: {e}")

        # Применение промокода: начисляем бонусные ИИ-токены + инкремент
        # счётчика использований. Promo-данные кладутся только на первый
        # pay в multi-серии (см. /pay-multi), поэтому отрабатываем разово.
        from ..services import ai_tokens
        for pay, billing in pay_with_billing:
            promo_code = pay.get("promo_code")
            if not promo_code:
                continue
            bonus = int(pay.get("promo_bonus_tokens") or 0)
            channel_id = (billing.get("channel_id") if billing else None) or pay.get("channel_id")
            ch_user = await fetch_one("SELECT user_id FROM channels WHERE id=$1", channel_id)
            if bonus > 0:
                if not ch_user:
                    raise HTTPException(409, "Не найден владелец бонуса подписки")
                await ai_tokens.credit(ch_user['user_id'], bonus, 'promo_bonus',
                    f'Бонус по промокоду {promo_code}', key=f"subscription-promo:{pay['id']}")
            promo_row = await fetch_one("SELECT id FROM billing_promocodes WHERE LOWER(code)=LOWER($1)", promo_code)
            if promo_row:
                await consume_promo(promo_row['id'])

    elif status == "REJECTED" or status == "CANCELED":
        all_payments = await fetch_all(
            "SELECT * FROM billing_payments WHERE payment_id = $1 ORDER BY id FOR UPDATE", payment.get("payment_id") or order_id
        )
        if not all_payments:
            payment = await fetch_one("SELECT * FROM billing_payments WHERE id=$1 FOR UPDATE", payment["id"])
            all_payments = [payment]
        for pay in all_payments:
            await execute(
                "UPDATE billing_payments SET status = 'failed', gateway_response = $1 WHERE id = $2 AND status <> 'paid'",
                json.dumps(body), pay["id"],
            )

    return {"success": True}


# --- Protected routes ---
# NOTE: fixed-path routes MUST be registered before parameterized /{tracking_code}/... routes

@router.get("/plans")
async def get_plans_protected(user=Depends(get_current_user)):
    """Get pricing info."""
    durations = await get_duration_options()
    channels = await fetch_all("SELECT id FROM channels WHERE user_id = $1", user["id"])
    channel_count = len(channels) if channels else 1
    return {
        "success": True,
        "durations": {str(k): v for k, v in durations.items()},
        "channel_discount_percent": CHANNEL_DISCOUNT_PERCENT,
        "channel_count": channel_count,
        "roles": STAFF_ROLES,
    }


@router.get("/overview")
async def billing_overview(user=Depends(get_current_user)):
    from datetime import timezone
    import math
    channels = await fetch_all("SELECT * FROM channels WHERE user_id = $1", user["id"])
    result = []
    for ch in channels:
        billing = await fetch_one(
            "SELECT * FROM channel_billing WHERE channel_id = $1 ORDER BY created_at DESC LIMIT 1",
            ch["id"],
        )
        ch_with_billing = dict(ch)
        ch_with_billing["billing"] = billing
        if billing and billing.get("expires_at"):
            expires_at = billing["expires_at"]
            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at)
            if expires_at.tzinfo is None:
                now = datetime.utcnow()
            else:
                now = datetime.now(timezone.utc)
            days_left = max(0, math.ceil((expires_at - now).total_seconds() / 86400))
            ch_with_billing["billing_status"] = billing["status"]
            ch_with_billing["billing_active"] = billing["status"] == "active" and days_left > 0
            ch_with_billing["billing_days_left"] = days_left
            ch_with_billing["expires_at"] = billing["expires_at"].isoformat() if hasattr(billing["expires_at"], "isoformat") else str(billing["expires_at"])
            ch_with_billing["max_users"] = billing.get("max_users", 1)
        else:
            ch_with_billing["billing_status"] = None
            ch_with_billing["billing_active"] = False
            ch_with_billing["billing_days_left"] = 0
            ch_with_billing["expires_at"] = None
            ch_with_billing["max_users"] = 1
        result.append(ch_with_billing)
    return {"success": True, "overview": result, "channels": result}


@router.post("/calculate")
async def calculate(request: Request, user=Depends(get_current_user)):
    """Calculate price for given users and duration."""
    body = await request.json()
    users = max(1, int(body.get("users", 1)))
    months = int(body.get("months", 1))
    durations = await get_duration_options()
    if months not in durations:
        raise HTTPException(status_code=400, detail="Неверный срок подписки")
    channels = await fetch_all("SELECT id FROM channels WHERE user_id = $1", user["id"])
    channel_count = len(channels) if channels else 1
    price = await calculate_price(users, months, channel_count)
    return {"success": True, **price}


@router.post("/calculate-multi")
async def calculate_multi(request: Request, user=Depends(get_current_user)):
    """Точная цена с учётом уровня каждого выбранного канала."""
    body = await request.json()
    months = int(body.get("months", 1))
    channel_configs = body.get("channels", [])
    durations = await get_duration_options()
    if months not in durations:
        raise HTTPException(status_code=400, detail="Неверный срок подписки")
    if not channel_configs:
        raise HTTPException(status_code=400, detail="Выберите хотя бы один канал")
    if len(channel_configs) > 10:
        raise HTTPException(status_code=400, detail="Можно оплатить максимум 10 каналов за один платёж")

    resolved = []
    for cfg in channel_configs:
        tc = cfg.get("tracking_code")
        ch_users = max(1, int(cfg.get("users", 1)))
        ch = await fetch_one(
            "SELECT id, title FROM channels WHERE tracking_code = $1 AND user_id = $2",
            tc, user["id"],
        )
        if not ch:
            raise HTTPException(status_code=404, detail=f"Канал {tc} не найден")
        resolved.append({"channel": ch, "users": ch_users, "tracking_code": tc})

    data = await calculate_multi_price(resolved, months)

    # Применяем промокод (если ввели и валидный)
    promo_code_raw = (body.get("promo_code") or "").strip()
    promo_info = None
    if promo_code_raw:
        promo = await resolve_promo(promo_code_raw, months=months)
        if promo and not promo.get("_wrong_months"):
            discount = calculate_discount(promo, float(data.get("total", 0)), channels_count=len(resolved))
            promo_info = {
                "valid": True,
                "code": promo["code"],
                "discount_amount": discount,
                "discount_type": promo.get("discount_type"),
                "discount_value": float(promo.get("discount_value") or 0),
                "bonus_ai_tokens": int(promo.get("bonus_ai_tokens") or 0),
                "description": promo.get("description") or "",
            }
            data["total_after_promo"] = round(float(data.get("total", 0)) - discount, 2)
        elif promo and promo.get("_wrong_months"):
            applicable = [int(x) for x in (promo.get("applicable_months") or [])]
            promo_info = {
                "valid": False, "code": promo_code_raw,
                "reason": f"Промокод действует только для сроков: {', '.join(f'{m} мес.' for m in applicable)}",
                "applicable_months": applicable,
            }
        else:
            promo_info = {"valid": False, "code": promo_code_raw, "reason": "Промокод не найден или истёк"}

    return {"success": True, **data, "promo": promo_info}


@router.post("/pay-multi")
async def create_multi_payment(request: Request, user=Depends(get_current_user)):
    """Create a single payment for multiple channels with per-channel user counts."""
    body = await request.json()
    months = int(body.get("months", 1))
    channel_configs = body.get("channels", [])

    durations = await get_duration_options()
    if months not in durations:
        raise HTTPException(status_code=400, detail="Неверный срок подписки")
    if not channel_configs:
        raise HTTPException(status_code=400, detail="Выберите хотя бы один канал")
    if len(channel_configs) > 10:
        raise HTTPException(status_code=400, detail="Можно оплатить максимум 10 каналов за один платёж")

    resolved = []
    for cfg in channel_configs:
        tc = cfg.get("tracking_code")
        ch_users = max(1, int(cfg.get("users", 1)))
        channel = await fetch_one(
            "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
            tc, user["id"],
        )
        if not channel:
            raise HTTPException(status_code=404, detail=f"Канал {tc} не найден")
        resolved.append({"channel": channel, "users": ch_users, "tracking_code": tc})

    selected_count = len(resolved)

    # Цены с учётом уровня канала + multi-channel discount.
    pricing = await calculate_multi_price(resolved, months)
    # Маппинг ch_id → amount чтобы сохранить порядок resolved
    pricing_by_ch = {it["channel_id"]: it for it in pricing["items"]}
    total = pricing["total"]

    # Применяем промокод (если есть и валиден)
    promo_code_raw = (body.get("promo_code") or "").strip()
    promo_obj = await resolve_promo(promo_code_raw, months=months) if promo_code_raw else None
    promo_discount_total = 0.0
    promo_bonus_tokens = 0
    if promo_obj and promo_obj.get("_wrong_months"):
        applicable = [int(x) for x in (promo_obj.get("applicable_months") or [])]
        raise HTTPException(
            status_code=400,
            detail=f"Промокод действует только для сроков: {', '.join(f'{m} мес.' for m in applicable)}",
        )
    if promo_obj:
        promo_discount_total = calculate_discount(promo_obj, float(total), channels_count=len(resolved))
        promo_bonus_tokens = int(promo_obj.get("bonus_ai_tokens") or 0)
        total = round(float(total) - promo_discount_total, 2)
    elif promo_code_raw:
        raise HTTPException(status_code=400, detail="Промокод не найден или истёк")

    billing_ids = []
    channel_amounts = []
    # Скидка от промо распределяется пропорционально по каналам
    raw_total = pricing["total"] or 1
    for r in resolved:
        ch = r["channel"]
        raw_amount = pricing_by_ch[ch["id"]]["amount"]
        ch_amount = round(raw_amount * (total / raw_total), 2) if promo_discount_total > 0 else raw_amount
        billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1", ch["id"])
        if not billing:
            billing_id = await execute_returning_id(
                "INSERT INTO channel_billing (channel_id, plan, max_users, billing_months) VALUES ($1, $2, $3, $4) RETURNING id",
                ch["id"], "paid", r["users"], months,
            )
        else:
            billing_id = billing["id"]
            await execute(
                "UPDATE channel_billing SET plan = $1, max_users = $2, billing_months = $3 WHERE id = $4",
                "paid", r["users"], months, billing_id,
            )
        billing_ids.append(billing_id)
        channel_amounts.append(ch_amount)

    payment_ids = []
    for i, (bid, ch_amount) in enumerate(zip(billing_ids, channel_amounts)):
        # Промо-метаданные кладём ТОЛЬКО на первый payment записи multi-серии,
        # чтобы webhook начислил bonus_tokens и инкрементировал счётчик один раз.
        promo_code_val = promo_obj["code"] if (promo_obj and i == 0) else None
        promo_disc_val = promo_discount_total if (promo_obj and i == 0) else 0
        promo_bonus_val = promo_bonus_tokens if (promo_obj and i == 0) else 0
        pid = await execute_returning_id(
            """INSERT INTO billing_payments
                (channel_billing_id, amount, months, promo_code, promo_discount, promo_bonus_tokens)
               VALUES ($1, $2, $3, $4, $5, $6) RETURNING id""",
            bid, ch_amount, months, promo_code_val, promo_disc_val, promo_bonus_val,
        )
        payment_ids.append(pid)

    amount_kopeks = total * 100
    total_users = sum(r["users"] for r in resolved)
    order_id = f"multi_{payment_ids[0]}"
    for pid in payment_ids:
        await execute("UPDATE billing_payments SET payment_id = $1 WHERE id = $2", order_id, pid)

    duration_label = durations[months]["label"]
    channel_titles = ", ".join(r["channel"].get("title", "") for r in resolved)
    description = f"Подписка {duration_label}, {total_users} польз. — {channel_titles}"
    if len(description) > 250:
        description = description[:247] + "..."

    user_email = body.get("email") or user.get("email") or ""
    if not user_email:
        raise HTTPException(status_code=400, detail="Укажите email для отправки чека")

    # Save email to user profile
    await execute("UPDATE users SET email = $1 WHERE id = $2", user_email, user["id"])

    receipt = {
        "Taxation": "osn",
        "Items": [{
            "Name": description[:128],
            "Price": amount_kopeks,
            "Quantity": 1,
            "Amount": amount_kopeks,
            "PaymentMethod": "full_payment",
            "PaymentObject": "service",
            "Tax": "none",
        }],
        "Email": user_email,
    }

    notification_url = f"{settings.APP_URL}/api/billing/public/webhook/tinkoff"

    init_params = {
        "TerminalKey": settings.TINKOFF_TERMINAL_KEY,
        "Amount": amount_kopeks,
        "OrderId": order_id,
        "Description": description,
        "NotificationURL": notification_url,
        "Receipt": receipt,
    }
    init_params["Token"] = generate_tinkoff_token(init_params)

    async with aiohttp.ClientSession() as session:
        async with session.post("https://securepay.tinkoff.ru/v2/Init", json=init_params) as resp:
            result = await resp.json()

    print(f"[Tinkoff pay-multi] Response: {result}")
    if not result.get("Success"):
        raise HTTPException(status_code=502, detail=result.get("Message", "Payment init failed"))

    return {
        "success": True,
        "paymentUrl": result.get("PaymentURL"),
        "payment_url": result.get("PaymentURL"),
        "paymentId": order_id,
    }


@router.get("/{tracking_code}/status")
async def get_billing_status(tracking_code: str, user=Depends(get_current_user)):
    channel = await get_channel_for_user(tracking_code, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    billing = await fetch_one(
        "SELECT * FROM channel_billing WHERE channel_id = $1 ORDER BY created_at DESC LIMIT 1",
        channel["id"],
    )

    is_active = False
    days_left = 0
    if billing and billing.get("expires_at"):
        from datetime import timezone
        import math
        expires_at = billing["expires_at"]
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if expires_at.tzinfo is None:
            now = datetime.utcnow()
        else:
            now = datetime.now(timezone.utc)
        days_left = max(0, math.ceil((expires_at - now).total_seconds() / 86400))
        is_active = billing["status"] == "active" and days_left > 0

    # Count staff
    staff_count = 0
    if billing:
        row = await fetch_one(
            "SELECT COUNT(*) as cnt FROM channel_staff WHERE channel_id = $1",
            channel["id"],
        )
        staff_count = row["cnt"] if row else 0

    return {
        "success": True,
        "billing": billing,
        "is_active": is_active,
        "days_left": days_left,
        "staff_count": staff_count,
        "max_users": billing.get("max_users", 1) if billing else 1,
    }


@router.post("/{tracking_code}/pay")
async def create_payment(tracking_code: str, request: Request, user=Depends(get_current_user)):
    body = await request.json()
    users = max(1, int(body.get("users", 1)))
    months = int(body.get("months", 1))

    durations = await get_duration_options()
    if months not in durations:
        raise HTTPException(status_code=400, detail="Неверный срок подписки")

    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    # Count user's channels for discount
    all_channels = await fetch_all("SELECT id FROM channels WHERE user_id = $1", user["id"])
    channel_count = len(all_channels) if all_channels else 1
    price_info = await calculate_price(users, months, channel_count)
    amount_kopeks = price_info["total"] * 100

    # Ensure billing record
    billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1", channel["id"])
    if not billing:
        billing_id = await execute_returning_id(
            "INSERT INTO channel_billing (channel_id, plan, max_users, billing_months) VALUES ($1, $2, $3, $4) RETURNING id",
            channel["id"], "paid", users, months,
        )
    else:
        billing_id = billing["id"]
        await execute(
            "UPDATE channel_billing SET plan = $1, max_users = $2, billing_months = $3 WHERE id = $4",
            "paid", users, months, billing_id,
        )

    # Create payment record (months фиксируем здесь — иначе webhook прочитает
    # мутабельный billing.billing_months и продлит на неверный срок)
    payment_id = await execute_returning_id(
        "INSERT INTO billing_payments (channel_billing_id, amount, months) VALUES ($1, $2, $3) RETURNING id",
        billing_id, price_info["total"], months,
    )

    order_id = f"ch{channel['id']}_p{payment_id}"
    await execute("UPDATE billing_payments SET payment_id = $1 WHERE id = $2", order_id, payment_id)

    duration_label = durations[months]["label"]
    pay_description = f"Подписка {duration_label}, {users} польз. — {channel.get('title', '')}"

    user_email = body.get("email") or user.get("email") or ""
    if not user_email:
        raise HTTPException(status_code=400, detail="Укажите email для отправки чека")

    await execute("UPDATE users SET email = $1 WHERE id = $2", user_email, user["id"])

    receipt = {
        "Taxation": "osn",
        "Items": [{
            "Name": pay_description[:128],
            "Price": amount_kopeks,
            "Quantity": 1,
            "Amount": amount_kopeks,
            "PaymentMethod": "full_payment",
            "PaymentObject": "service",
            "Tax": "none",
        }],
        "Email": user_email,
    }

    # Call Tinkoff Init
    notification_url = f"{settings.APP_URL}/api/billing/public/webhook/tinkoff"

    init_params = {
        "TerminalKey": settings.TINKOFF_TERMINAL_KEY,
        "Amount": amount_kopeks,
        "OrderId": order_id,
        "Description": pay_description,
        "NotificationURL": notification_url,
        "Receipt": receipt,
    }
    init_params["Token"] = generate_tinkoff_token(init_params)

    async with aiohttp.ClientSession() as session:
        async with session.post("https://securepay.tinkoff.ru/v2/Init", json=init_params) as resp:
            result = await resp.json()

    if not result.get("Success"):
        raise HTTPException(status_code=502, detail=result.get("Message", "Payment init failed"))

    return {
        "success": True,
        "paymentUrl": result.get("PaymentURL"),
        "payment_url": result.get("PaymentURL"),
        "paymentId": order_id,
    }


@router.get("/{tracking_code}/payment-status/{payment_id}")
async def get_payment_status(tracking_code: str, payment_id: str, user=Depends(get_current_user)):
    payment = await fetch_one("SELECT * FROM billing_payments WHERE payment_id = $1", payment_id)
    if not payment:
        payment = await fetch_one("SELECT * FROM billing_payments WHERE provider_payment_id = $1", payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="Платёж не найден")
    return {"success": True, "payment": payment}


@router.get("/{tracking_code}/payments")
async def list_payments(tracking_code: str, user=Depends(get_current_user)):
    channel = await get_channel_for_user(tracking_code, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1", channel["id"])
    if not billing:
        return {"success": True, "payments": []}

    payments = await fetch_all(
        "SELECT * FROM billing_payments WHERE channel_billing_id = $1 ORDER BY created_at DESC",
        billing["id"],
    )
    return {"success": True, "payments": payments}


# --- Staff management ---

@router.get("/{tracking_code}/staff")
async def list_staff(tracking_code: str, user=Depends(get_current_user)):
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    staff = await fetch_all(
        """SELECT cs.id, cs.user_id, cs.role, cs.created_at,
                  u.telegram_id, u.max_user_id, u.first_name, u.last_name, u.username
           FROM channel_staff cs
           JOIN users u ON u.id = cs.user_id
           WHERE cs.channel_id = $1
           ORDER BY cs.created_at""",
        channel["id"],
    )
    return {"success": True, "staff": staff, "roles": STAFF_ROLES}


@router.post("/{tracking_code}/staff")
async def add_staff(tracking_code: str, request: Request, user=Depends(get_current_user)):
    body = await request.json()
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    # Сначала полностью проверяем сотрудника. Раньше подписка сокращалась до
    # этой проверки, поэтому при неверном PKid пользователь терял дни, хотя
    # сотрудник в канал так и не добавлялся.
    role = body.get("role", "editor")
    if role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail="Неизвестная роль")

    identifier = body.get("identifier", "").strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="Укажите Telegram ID, MAX ID или username")

    target_user = None
    if identifier.isdigit():
        target_user = await fetch_one("SELECT * FROM users WHERE id = $1", int(identifier))
        if not target_user:
            target_user = await fetch_one("SELECT * FROM users WHERE telegram_id = $1", int(identifier))
        if not target_user:
            target_user = await fetch_one("SELECT * FROM users WHERE max_user_id = $1", identifier)
    else:
        target_user = await fetch_one("SELECT * FROM users WHERE username = $1", identifier.lstrip("@"))

    if not target_user:
        raise HTTPException(status_code=404, detail="Пользователь не найден. Он должен сначала войти в систему.")
    if target_user["id"] == user["id"]:
        raise HTTPException(status_code=400, detail="Вы являетесь владельцем канала")

    existing = await fetch_one(
        "SELECT * FROM channel_staff WHERE channel_id = $1 AND user_id = $2",
        channel["id"], target_user["id"],
    )
    if existing:
        raise HTTPException(status_code=400, detail="Пользователь уже добавлен")

    # Adding staff shortens subscription: remaining time divided by new user count
    billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1", channel["id"])
    confirm = body.get("confirm", False)
    current_count = await fetch_one("SELECT COUNT(*) as cnt FROM channel_staff WHERE channel_id = $1", channel["id"])
    current_staff = current_count["cnt"] if current_count else 0
    current_users = current_staff + 1  # +1 for owner

    billing_update = None
    if billing and billing.get("status") == "active" and billing.get("expires_at"):
        now = datetime.utcnow()
        expires = billing["expires_at"]
        if hasattr(expires, 'replace'):
            expires = expires.replace(tzinfo=None)
        remaining_seconds = max(0, (expires - now).total_seconds())
        remaining_days = remaining_seconds / 86400

        new_users = current_users + 1
        # New remaining = remaining * current_users / new_users
        new_remaining_days = remaining_days * current_users / new_users
        reduction_ratio = f"{new_users}/{current_users}"

        if not confirm:
            # Return preview — frontend shows confirmation modal
            return {
                "success": False,
                "needs_confirm": True,
                "current_users": current_users,
                "new_users": new_users,
                "remaining_days": round(remaining_days, 1),
                "new_remaining_days": round(new_remaining_days, 1),
                "reduction_ratio": reduction_ratio,
            }

        # Изменение применим ниже в одной транзакции с добавлением сотрудника.
        new_expires = now + timedelta(seconds=remaining_seconds * current_users / new_users)
        billing_update = (new_users, new_expires, billing["id"])
    elif not confirm:
        return {
            "success": False,
            "needs_confirm": True,
            "current_users": current_users,
            "new_users": current_users + 1,
            "remaining_days": 0,
            "new_remaining_days": 0,
            "reduction_ratio": "—",
        }

    # Пересчёт подписки и добавление сотрудника атомарны: если INSERT не
    # выполнится, PostgreSQL вернёт прежний срок автоматически.
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            duplicate = await conn.fetchrow(
                "SELECT id FROM channel_staff WHERE channel_id=$1 AND user_id=$2 FOR UPDATE",
                channel["id"], target_user["id"],
            )
            if duplicate:
                raise HTTPException(status_code=400, detail="Пользователь уже добавлен")
            if billing_update:
                await conn.execute(
                    "UPDATE channel_billing SET max_users=$1, expires_at=$2 WHERE id=$3",
                    *billing_update,
                )
            row = await conn.fetchrow(
                "INSERT INTO channel_staff (channel_id, user_id, role) VALUES ($1, $2, $3) RETURNING id",
                channel["id"], target_user["id"], role,
            )
            staff_id = row["id"]

    return {"success": True, "staff_id": staff_id}


@router.put("/{tracking_code}/staff/{staff_id}")
async def update_staff_role(tracking_code: str, staff_id: int, request: Request, user=Depends(get_current_user)):
    body = await request.json()
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    role = body.get("role")
    if role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail="Неизвестная роль")

    await execute(
        "UPDATE channel_staff SET role = $1 WHERE id = $2 AND channel_id = $3",
        role, staff_id, channel["id"],
    )
    return {"success": True}


@router.delete("/{tracking_code}/staff/{staff_id}")
async def remove_staff(tracking_code: str, staff_id: int, user=Depends(get_current_user)):
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    await execute("DELETE FROM channel_staff WHERE id = $1 AND channel_id = $2", staff_id, channel["id"])
    return {"success": True}


@router.post("/{tracking_code}/staff/invite")
async def create_staff_invite(tracking_code: str, request: Request, user=Depends(get_current_user)):
    body = await request.json()
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    # Adding staff shortens subscription
    billing = await fetch_one("SELECT * FROM channel_billing WHERE channel_id = $1", channel["id"])
    confirm = body.get("confirm", False)
    current_count = await fetch_one("SELECT COUNT(*) as cnt FROM channel_staff WHERE channel_id = $1", channel["id"])
    current_staff = current_count["cnt"] if current_count else 0
    current_users = current_staff + 1  # +1 for owner
    if billing and billing.get("status") == "active" and billing.get("expires_at"):
        now = datetime.utcnow()
        expires = billing["expires_at"]
        if hasattr(expires, 'replace'):
            expires = expires.replace(tzinfo=None)
        remaining_seconds = max(0, (expires - now).total_seconds())
        remaining_days = remaining_seconds / 86400
        new_users = current_users + 1
        new_remaining_days = remaining_days * current_users / new_users

        if not confirm:
            return {
                "success": False,
                "needs_confirm": True,
                "current_users": current_users,
                "new_users": new_users,
                "remaining_days": round(remaining_days, 1),
                "new_remaining_days": round(new_remaining_days, 1),
                "reduction_ratio": f"{new_users}/{current_users}",
            }

        # Apply: shorten subscription and increase max_users
        new_expires = now + timedelta(seconds=remaining_seconds * current_users / new_users)
        await execute("UPDATE channel_billing SET max_users = max_users + 1, expires_at = $1 WHERE id = $2",
                      new_expires, billing["id"])

    elif not confirm:
        return {
            "success": False,
            "needs_confirm": True,
            "current_users": current_users,
            "new_users": current_users + 1,
            "remaining_days": 0,
            "new_remaining_days": 0,
            "reduction_ratio": "—",
        }

    role = body.get("role", "editor")
    if role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail="Неизвестная роль")

    token = secrets.token_urlsafe(32)
    await execute_returning_id(
        """INSERT INTO staff_invites (channel_id, invited_by, role, token)
           VALUES ($1, $2, $3, $4) RETURNING id""",
        channel["id"], user["id"], role, token,
    )

    invite_url = f"{settings.APP_URL}/staff-invite/{token}"
    return {"success": True, "invite_url": invite_url, "token": token}


# --- Public staff invite endpoints ---

@staff_invite_router.get("/invite/{token}")
async def get_staff_invite_info(token: str):
    invite = await fetch_one(
        """SELECT si.*, c.title as channel_title, c.tracking_code,
                  u.first_name as inviter_first_name, u.username as inviter_username
           FROM staff_invites si
           JOIN channels c ON c.id = si.channel_id
           JOIN users u ON u.id = si.invited_by
           WHERE si.token = $1""",
        token,
    )
    if not invite:
        raise HTTPException(status_code=404, detail="Приглашение не найдено")
    if invite["accepted"]:
        raise HTTPException(status_code=400, detail="Приглашение уже принято")
    if invite["expires_at"] and invite["expires_at"] < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Приглашение истекло")

    role_info = STAFF_ROLES.get(invite["role"], STAFF_ROLES["editor"])
    return {
        "success": True,
        "invite": {
            "channel_title": invite["channel_title"],
            "role": invite["role"],
            "role_name": role_info["name"],
            "inviter_name": invite["inviter_first_name"] or invite["inviter_username"] or "—",
            "expires_at": invite["expires_at"].isoformat() if invite["expires_at"] else None,
        },
    }


@staff_invite_router.post("/invite/{token}/accept")
async def accept_staff_invite(token: str, user=Depends(get_current_user)):
    invite = await fetch_one(
        "SELECT * FROM staff_invites WHERE token = $1", token,
    )
    if not invite:
        raise HTTPException(status_code=404, detail="Приглашение не найдено")
    if invite["accepted"]:
        raise HTTPException(status_code=400, detail="Приглашение уже принято")
    if invite["expires_at"] and invite["expires_at"] < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Приглашение истекло")

    if invite["invited_by"] == user["id"]:
        raise HTTPException(status_code=400, detail="Вы не можете принять собственное приглашение")

    # Check if already staff
    existing = await fetch_one(
        "SELECT * FROM channel_staff WHERE channel_id = $1 AND user_id = $2",
        invite["channel_id"], user["id"],
    )
    if existing:
        raise HTTPException(status_code=400, detail="Вы уже являетесь сотрудником этого канала")

    # Add as staff
    await execute_returning_id(
        "INSERT INTO channel_staff (channel_id, user_id, role) VALUES ($1, $2, $3) RETURNING id",
        invite["channel_id"], user["id"], invite["role"],
    )

    # Mark invite as accepted
    await execute(
        "UPDATE staff_invites SET accepted = TRUE, accepted_by = $1 WHERE id = $2",
        user["id"], invite["id"],
    )

    return {"success": True}


# ═══════════════════════════════════════
# AI TOKENS
# ═══════════════════════════════════════

AI_TOKEN_PLANS = [
    {"id": 1, "tokens": 100, "price": 300, "price_per_token": 3.0},
    {"id": 2, "tokens": 300, "price": 800, "original_price": 900, "discount": 11},
    {"id": 3, "tokens": 1000, "price": 2550, "original_price": 3000, "discount": 15},
]


@router.get("/ai-tokens")
async def get_ai_tokens(user=Depends(get_current_user)):
    """Get current AI token balance and purchase history."""
    current = await fetch_one("SELECT ai_tokens FROM users WHERE id=$1", user["id"])
    balance = (current or {}).get("ai_tokens") or 0
    history = await fetch_all(
        "SELECT * FROM ai_token_purchases WHERE user_id = $1 ORDER BY created_at DESC LIMIT 20",
        user["id"])
    usage = await fetch_all(
        "SELECT * FROM ai_token_usage WHERE user_id = $1 ORDER BY created_at DESC LIMIT 20",
        user["id"])
    return {
        "success": True,
        "balance": balance,
        "plans": AI_TOKEN_PLANS,
        "purchases": [dict(h) for h in history],
        "usage": [dict(u) for u in usage],
    }


@router.post("/ai-tokens/buy")
async def buy_ai_tokens(request: Request, user=Depends(get_current_user)):
    """Initiate AI token purchase."""
    body = await request.json()
    plan_id = body.get("plan_id")
    plan = next((p for p in AI_TOKEN_PLANS if p["id"] == plan_id), None)
    if not plan:
        raise HTTPException(status_code=400, detail="Тариф не найден")

    email = body.get("email", "")
    order_id = f"ait_{user['id']}_{secrets.token_hex(4)}"

    # Save purchase record
    pid = await execute_returning_id(
        """INSERT INTO ai_token_purchases (user_id, tokens, amount, payment_order_id, payment_status, payment_provider)
           VALUES ($1, $2, $3, $4, 'pending', 'tinkoff') RETURNING id""",
        user["id"], plan["tokens"], float(plan["price"]), order_id,
    )

    # Use Tinkoff from global settings (same as billing subscription)
    terminal_key = settings.TINKOFF_TERMINAL_KEY
    password = settings.TINKOFF_PASSWORD
    if not terminal_key:
        raise HTTPException(status_code=400, detail="Платёжная система не настроена")

    amount_kopeks = int(plan["price"] * 100)
    app_url = settings.APP_URL.rstrip("/") if settings.APP_URL else ""

    init_params = {
        "TerminalKey": terminal_key,
        "Amount": amount_kopeks,
        "OrderId": order_id,
        "Description": f"ИИ Токены: {plan['tokens']} шт.",
        "NotificationURL": f"{app_url}/api/payments/webhook/tinkoff",
        "SuccessURL": f"{app_url}/billing?tokens=success",
        "FailURL": f"{app_url}/billing?tokens=fail",
    }
    if email:
        init_params["Receipt"] = {
            "Email": email,
            "Taxation": "usn_income",
            "Items": [{
                "Name": f"ИИ Токены ({plan['tokens']} шт.)",
                "Quantity": 1, "Amount": amount_kopeks, "Price": amount_kopeks,
                "Tax": "none",
            }],
        }

    # Generate token for signature
    sign_params = {k: str(v) for k, v in init_params.items() if k != "Receipt"}
    sign_params["Password"] = password
    sign_str = "".join(v for _, v in sorted(sign_params.items()))
    token = hashlib.sha256(sign_str.encode()).hexdigest()
    init_params["Token"] = token

    async with aiohttp.ClientSession() as session:
        async with session.post("https://securepay.tinkoff.ru/v2/Init", json=init_params) as resp:
            data = await resp.json()

    if not data.get("Success"):
        raise HTTPException(status_code=400, detail=f"Ошибка инициализации платежа: {data.get('Message', '')}")

    payment_url = data.get("PaymentURL", "")
    await execute("UPDATE ai_token_purchases SET payment_provider = 'tinkoff' WHERE id = $1", pid)

    return {"success": True, "payment_url": payment_url, "order_id": order_id}


async def fulfill_ai_tokens(order_id: str, payment: dict):
    """Internal only; called by the authenticated Tinkoff webhook.

    Order status, balance and credit journal commit together. A callback retry
    after process loss either sees the entire credit or can safely apply it.
    """
    from decimal import Decimal, InvalidOperation
    from uuid import uuid4
    from ..services.ai_tokens import transaction
    async with transaction() as conn:
        purchase = await conn.fetchrow(
            'SELECT * FROM ai_token_purchases WHERE payment_order_id=$1 FOR UPDATE', order_id)
        if not purchase:
            raise HTTPException(404, 'Покупка не найдена')
        try:
            paid_amount = Decimal(str(payment.get('Amount', -1)))
        except (InvalidOperation, ValueError, TypeError):
            raise HTTPException(400, 'Некорректная сумма оплаты')
        if not paid_amount.is_finite():
            raise HTTPException(400, 'Некорректная сумма оплаты')
        if (payment.get('Status') != 'CONFIRMED' or payment.get('Success') is not True
                or payment.get('OrderId') != order_id
                or str(payment.get('TerminalKey', '')) != settings.TINKOFF_TERMINAL_KEY
                or paid_amount != purchase['amount'] * 100
                or purchase['payment_provider'] != 'tinkoff'):
            raise HTTPException(400, 'Параметры подтверждённой оплаты не совпадают с заказом')
        if purchase['payment_status'] == 'paid':
            return
        if purchase['payment_status'] not in ('pending', 'failed'):
            raise HTTPException(409, 'Недопустимый статус покупки')
        amount = purchase['tokens']
        if amount <= 0:
            raise HTTPException(400, 'Некорректное количество токенов')
        operation_id = uuid4()
        await conn.execute('''INSERT INTO ai_token_operations(id,user_id,operation_key,action,charged,credited,status)
            VALUES($1,$2,$3,'ai_token_purchase',0,$4,'credited')''', operation_id,
            purchase['user_id'], f'ai-purchase:{purchase["id"]}', amount)
        await conn.execute('UPDATE users SET ai_tokens=COALESCE(ai_tokens,0)+$1 WHERE id=$2', amount, purchase['user_id'])
        await conn.execute('''INSERT INTO ai_token_usage(user_id,tokens_used,action,description,operation_id)
            VALUES($1,$2,'ai_token_purchase',$3,$4)''', purchase['user_id'], -amount,
            f'Покупка ИИ токенов #{purchase["id"]}', operation_id)
        await conn.execute("UPDATE ai_token_purchases SET payment_status='paid',paid_at=NOW() WHERE id=$1", purchase['id'])
