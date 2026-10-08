import hashlib
import hmac
import json
from urllib.parse import parse_qs, unquote
from typing import Optional, Dict, Any

from fastapi import Request, HTTPException, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt, JWTError

from ..config import settings
from ..database import fetch_one, execute_returning_id

security = HTTPBearer(auto_error=False)


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Dict[str, Any]:
    """Verify JWT token and return user dict. Raises 401 if invalid."""
    if not credentials:
        raise HTTPException(status_code=401, detail="Требуется авторизация")

    token = credentials.credentials
    if token.startswith("mmk_"):
        from ..services.integration_keys import authenticate_key
        return await authenticate_key(token, request)
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=["HS256"])
    except JWTError:
        raise HTTPException(status_code=401, detail="Невалидный токен")

    user_id = payload.get("userId")
    if not user_id:
        raise HTTPException(status_code=401, detail="Невалидный токен")

    user = await fetch_one("SELECT * FROM users WHERE id = $1", user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден")

    return user


async def optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Optional[Dict[str, Any]]:
    """Try to verify JWT; return user or None (no error)."""
    if not credentials:
        return None
    try:
        return await get_current_user(request, credentials)
    except HTTPException:
        return None


def verify_max_webapp(init_data: str) -> Optional[Dict[str, Any]]:
    """Верифицировать MAX WebApp initData через HMAC-SHA256.

    MAX Mini App повторяет Telegram-паттерн: клиент присылает
    `initData` — querystring вида `user=...&auth_date=...&hash=...`.
    hash считается как HMAC-SHA256(HMAC-SHA256(bot_token, "WebAppData"),
    data_check_string), где data_check_string — отсортированные по ключу
    пары `key=value` через \\n (без hash).

    Возвращает dict с полями user или None если подпись не совпадает,
    bot_token не задан, или user отсутствует. НИКОГДА не должен
    возвращать user_data без проверки подписи — иначе повторим
    CRITICAL-1 (обход аутентификации по подставленному user_id)."""
    bot_token = settings.MAX_BOT_TOKEN
    if not bot_token or not init_data:
        return None
    parsed = parse_qs(init_data)
    if any(len(values) != 1 for values in parsed.values()):
        return None
    import time
    try:
        age = time.time() - int(parsed.get("auth_date", [""])[0])
        if age < -60 or age > 86400:
            return None
    except (ValueError, TypeError):
        return None
    received_hash = parsed.get("hash", [None])[0]
    if not received_hash:
        return None
    items = []
    for key, vals in parsed.items():
        if key == "hash":
            continue
        items.append(f"{key}={vals[0]}")
    items.sort()
    data_check_string = "\n".join(items)
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None
    user_str = parsed.get("user", [None])[0]
    if not user_str:
        return None
    try:
        user = json.loads(user_str)
        return user if isinstance(user, dict) and (user.get("id") or user.get("user_id")) else None
    except (json.JSONDecodeError, TypeError):
        return None


def verify_telegram_webapp(init_data: str) -> Optional[Dict[str, Any]]:
    """Verify Telegram WebApp initData using HMAC-SHA256."""
    bot_token = settings.TELEGRAM_BOT_TOKEN
    if not bot_token:
        return None

    parsed = parse_qs(init_data)
    received_hash = parsed.get("hash", [None])[0]
    if not received_hash:
        return None

    # Build check string: sort all params except hash, join with \n
    items = []
    for key, vals in parsed.items():
        if key == "hash":
            continue
        items.append(f"{key}={vals[0]}")
    items.sort()
    data_check_string = "\n".join(items)

    # HMAC secret: HMAC_SHA256(bot_token, "WebAppData")
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        return None

    # Parse user JSON
    user_str = parsed.get("user", [None])[0]
    if not user_str:
        return None

    try:
        return json.loads(unquote(user_str))
    except (json.JSONDecodeError, TypeError):
        return None


async def find_or_create_tg_user(tg_user: Dict[str, Any]) -> Dict[str, Any]:
    """Look up or create a user from Telegram data, returning user dict and JWT."""
    tg_id = tg_user.get("id")
    username = tg_user.get("username")
    first_name = tg_user.get("first_name", "")

    user = await fetch_one("SELECT * FROM users WHERE telegram_id = $1", tg_id)
    if not user:
        uid = await execute_returning_id(
            "INSERT INTO users (telegram_id, username, first_name) VALUES ($1, $2, $3) RETURNING id",
            tg_id, username, first_name,
        )
        user = await fetch_one("SELECT * FROM users WHERE id = $1", uid)

    token = jwt.encode({"userId": user["id"]}, settings.JWT_SECRET, algorithm="HS256")
    return {"user": user, "token": token}


async def find_or_create_max_user(max_user_id: str, name: str = "", dialog_chat_id: str = "") -> Dict[str, Any]:
    """Look up or create a user from MAX data, returning user dict and JWT.

    Также подхватывает каналы-сироты (pending_owner_max_user_id) — если бот
    был добавлен в канал админом ДО первой регистрации пользователя в сервисе.
    Если name из MAX отличается от того что в БД — обновляет (юзер мог
    поменять отображаемое имя в мессенджере)."""
    user = await fetch_one("SELECT * FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        uid = await execute_returning_id(
            "INSERT INTO users (max_user_id, first_name) VALUES ($1, $2) RETURNING id",
            max_user_id, name,
        )
        user = await fetch_one("SELECT * FROM users WHERE id = $1", uid)
    elif name and name.strip() and name.strip() != (user.get("first_name") or "").strip():
        # MAX вернул имя, и оно отличается от сохранённого — обновляем
        from ..database import execute
        try:
            await execute("UPDATE users SET first_name = $1 WHERE id = $2", name.strip(), user["id"])
            user = {**dict(user), "first_name": name.strip()}
            print(f"[Auth] user {user['id']} first_name updated: '{user.get('first_name')}'")
        except Exception as e:
            print(f"[Auth] update first_name failed: {e}")

    # Store dialog chat_id for future messaging
    if dialog_chat_id and user:
        from ..database import execute
        try:
            await execute("UPDATE users SET max_dialog_chat_id = $1 WHERE id = $2", dialog_chat_id, user["id"])
        except Exception:
            pass  # Column might not exist yet

    # Привязываем каналы-сироты этого max_user_id (бот был добавлен админом
    # ДО регистрации владельца — записан в pending_owner_max_user_id).
    if user:
        from ..database import execute as _exec
        try:
            await _exec(
                """UPDATE channels
                   SET user_id = $1, owner_id = $1, pending_owner_max_user_id = NULL
                   WHERE pending_owner_max_user_id = $2 AND user_id IS NULL""",
                user["id"], str(max_user_id),
            )
        except Exception as e:
            print(f"[Auth] orphan channel attach error for max_user_id={max_user_id}: {e}")

    token = jwt.encode({"userId": user["id"]}, settings.JWT_SECRET, algorithm="HS256")
    return {"user": user, "token": token}


def create_jwt(user_id: int) -> str:
    return jwt.encode({"userId": user_id}, settings.JWT_SECRET, algorithm="HS256")


# ── Staff role permissions ──

STAFF_PERMISSIONS = {
    "advertiser": ["links", "analytics", "offline_conversions"],
    "editor": ["links", "content", "pins", "lead_magnets", "giveaways", "broadcasts",
                "funnels", "analytics", "notifications", "comments", "offline_conversions"],
    "admin": ["all"],
}


async def get_channel_for_user(
    tracking_code: str,
    user_id: int,
    permission: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Get channel if user is owner or has staff access with required permission.

    Returns channel dict with _is_owner and _staff_role fields, or None.
    """
    # Check ownership first
    channel = await fetch_one(
        "SELECT * FROM channels WHERE tracking_code = $1 AND user_id = $2 AND deleted_at IS NULL",
        tracking_code, user_id,
    )
    if channel:
        channel = dict(channel)
        channel["_is_owner"] = True
        channel["_staff_role"] = None
        return channel

    # Check staff access
    row = await fetch_one(
        """SELECT c.*, cs.role as _staff_role
           FROM channel_staff cs
           JOIN channels c ON c.id = cs.channel_id
           WHERE c.tracking_code = $1 AND cs.user_id = $2""",
        tracking_code, user_id,
    )
    if not row:
        return None

    role = row.get("_staff_role", "")
    perms = STAFF_PERMISSIONS.get(role, [])

    # Check permission
    if permission and "all" not in perms and permission not in perms:
        return None

    channel = dict(row)
    channel["_is_owner"] = False
    return channel
