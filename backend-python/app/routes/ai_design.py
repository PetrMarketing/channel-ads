"""ИИ Оформление — основные роуты: сессии, опрос, аватары, описания, применение."""
import os
import base64
import json as json_mod
import secrets
from uuid import uuid4
from typing import Dict, Any
from functools import wraps
from ..services import ai_tokens

from fastapi import APIRouter, Request, HTTPException, Depends, UploadFile, File
from PIL import Image

from ..config import settings
from ..database import fetch_one, fetch_all, execute, execute_returning_id
from ..middleware.auth import get_current_user
from ..services.max_api import get_max_api
from ..services.ai_openrouter import (
    openrouter_chat,
    openrouter_image_gen,
    save_image_result,
    IDENTITY_LOCK_HINT,
)

router = APIRouter()

SESSION_COST = 150  # Стоимость сессии в ИИ токенах


async def _refund_session(user_id: int, session_id: int, reason: str) -> int:
    async with ai_tokens.transaction() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM ai_design_sessions WHERE id=$1 AND user_id=$2 FOR UPDATE",
            session_id, user_id,
        )
        if not row or row['status'] in ('failed','applied','completed'):
            return 0
        op = await conn.fetchrow('SELECT status FROM ai_token_operations WHERE id=$1 FOR UPDATE', row['token_operation_id']) if row['token_operation_id'] else None
        if op and op['status'] == 'succeeded':
            return 0
        amount = await ai_tokens.refund(user_id, row['token_operation_id'], reason,
                               action='ai_design_refund', conn=conn)
        await conn.execute("UPDATE ai_design_sessions SET status='failed', updated_at=NOW() WHERE id=$1", session_id)
        return amount


def _generation_guard(kind):
    """Cross-process single-flight; PostgreSQL releases lock on process loss."""
    def decorate(fn):
        @wraps(fn)
        async def guarded(tc, session_id, user=Depends(get_current_user)):
            from ..database import get_pool, request_connection
            pool = await get_pool()
            lock_key = f'ai-design:{session_id}:{kind}'
            async with pool.acquire() as conn:
                locked = await conn.fetchval('SELECT pg_try_advisory_lock(hashtextextended($1,0))', lock_key)
                if not locked:
                    raise HTTPException(409, 'Генерация уже выполняется. Дождитесь результата.')
                try:
                    row = await conn.fetchrow('SELECT status,token_operation_id FROM ai_design_sessions WHERE id=$1 AND user_id=$2', session_id, user['id'])
                    if not row:
                        raise HTTPException(404, 'Сессия не найдена')
                    if row['status'] in ('failed','applied','completed'):
                        raise HTTPException(409, 'Сессия завершилась ошибкой. Начните новую сессию; повторного списания за старую не будет.')
                    context_token = request_connection.set(conn)
                    try:
                        try:
                            result = await fn(tc, session_id, user)
                            await ai_tokens.finish_running(row['token_operation_id'], lock_key, conn=conn)
                            return result
                        except Exception as exc:
                            if isinstance(exc, HTTPException) and exc.status_code < 500:
                                raise
                            await _refund_session(user['id'], session_id, 'Ошибка генерации или сохранения оформления')
                            op = await conn.fetchrow("""SELECT o.status FROM ai_token_operations o
                                JOIN ai_design_sessions s ON s.token_operation_id=o.id WHERE s.id=$1""", session_id)
                            note = ('Токены возвращены.' if op and op['status']=='refunded' else
                                    'Готовые результаты и оплата сохранены.' if op and op['status']=='succeeded' else
                                    'Для сверки оплаты старой сессии обратитесь в поддержку.')
                            raise HTTPException(503, f'Не удалось получить или сохранить оформление. {note}') from exc
                    finally:
                        request_connection.reset(context_token)
                finally:
                    await conn.execute('SELECT pg_advisory_unlock(hashtextextended($1,0))', lock_key)
        return guarded
    return decorate


async def _save_generated(session_id, field, value, status):
    if field not in ('generated_grid_url', 'generated_descriptions'):
        raise ValueError('Invalid generated field')
    async with ai_tokens.transaction() as conn:
        session = await conn.fetchrow('SELECT * FROM ai_design_sessions WHERE id=$1 FOR UPDATE', session_id)
        # Preserve the successful half even when the parallel half failed.
        extra = ', regen_count=COALESCE(regen_count,0)+1' if field == 'generated_grid_url' else ''
        await conn.execute(f"""UPDATE ai_design_sessions SET {field}=$1,
            status=CASE WHEN status='failed' THEN status ELSE $2 END,
            updated_at=NOW(){extra} WHERE id=$3""", value, status, session_id)
        other = 'generated_descriptions' if field == 'generated_grid_url' else 'generated_grid_url'
        op_id = session['token_operation_id']
        activity = 'avatars' if field == 'generated_grid_url' else 'descriptions'
        await ai_tokens.finish_running(op_id, f'ai-design:{session_id}:{activity}', conn=conn)
        if session['status'] != 'failed' and _parse_json_field(session.get(other)) and op_id:
            # Regenerations are included in the original session price.
            await conn.execute("""UPDATE ai_token_operations SET status='succeeded',updated_at=NOW()
                WHERE id=$1 AND status='reserved'""", op_id)


async def _get_owned_channel(tc: str, user_id: int):
    """Канал по tracking_code для владельца ИЛИ сотрудника с правом на контент."""
    from ..middleware.auth import get_channel_for_user
    channel = await get_channel_for_user(tc, user_id, "content")
    # Удалённый/отключённый канал недоступен даже владельцу
    if not channel or not channel.get("is_active"):
        return None
    return channel


async def _get_session(session_id: int, user_id: int, channel_id: int):
    """Получить сессию оформления по ID."""
    return await fetch_one(
        "SELECT * FROM ai_design_sessions WHERE id=$1 AND user_id=$2 AND channel_id=$3",
        session_id, user_id, channel_id
    )


def _parse_json_field(val):
    """Парсит JSON-поле из строки или возвращает как есть."""
    if val is None:
        return None
    if isinstance(val, (list, dict)):
        return val
    if isinstance(val, str):
        try:
            return json_mod.loads(val)
        except Exception:
            return val
    return val


# ---- Список сессий канала ----

@router.get("/{tc}/sessions")
async def list_sessions(tc: str, user: Dict[str, Any] = Depends(get_current_user)):
    """Возвращает список прошлых сессий оформления для канала."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    rows = await fetch_all(
        """SELECT id, status, niche, style, created_at,
                  chosen_avatar_url, chosen_description,
                  generated_grid_url, generated_descriptions
           FROM ai_design_sessions
           WHERE user_id=$1 AND channel_id=$2
           ORDER BY created_at DESC LIMIT 20""",
        user["id"], channel["id"]
    )

    sessions = []
    for r in rows:
        sessions.append({
            "id": r["id"],
            "status": r["status"],
            "niche": r.get("niche"),
            "style": r.get("style"),
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "chosen_avatar_url": r.get("chosen_avatar_url"),
            "chosen_description": r.get("chosen_description"),
            "avatars": _parse_json_field(r.get("generated_grid_url")) or [],
            "descriptions": _parse_json_field(r.get("generated_descriptions")) or [],
        })

    return {"success": True, "sessions": sessions}


# ---- Создание сессии (списание токенов) ----

@router.post("/{tc}/session")
async def create_session(tc: str, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Создаёт новую сессию оформления и списывает ИИ токены."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    key = f"ai_design:{user['id']}:{request.headers.get('Idempotency-Key') or uuid4()}"
    if len(key) > 300:
        raise HTTPException(400, 'Слишком длинный ключ запроса')
    async with ai_tokens.transaction() as conn:
        op_id = await ai_tokens.charge(user['id'], SESSION_COST, 'ai_design',
            f"Сессия оформления канала {channel['title']}", key=key, conn=conn,
            payload={'channel_id':channel['id']})
        saved = await conn.fetchval('SELECT result FROM ai_token_operations WHERE id=$1', op_id)
        if saved:
            return _parse_json_field(saved)
        session_id = await conn.fetchval(
            """INSERT INTO ai_design_sessions(user_id,channel_id,tokens_spent,token_operation_id)
               VALUES($1,$2,$3,$4) RETURNING id""", user['id'], channel['id'], SESSION_COST, op_id)
        result = {'success':True,'session_id':session_id,'tokens_spent':SESSION_COST}
        await conn.execute('UPDATE ai_token_operations SET result=$1::jsonb WHERE id=$2', json_mod.dumps(result), op_id)
    return result


# ---- Сохранение данных опроса ----

@router.put("/{tc}/session/{session_id}/survey")
async def save_survey(tc: str, session_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Сохраняет ответы пользователя из опроса."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    body = await request.json()
    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    updated = await fetch_one(
        """UPDATE ai_design_sessions
           SET niche=$1, colors=$2, style=$3, contact_link=$4, description=$5, status='generating', updated_at=NOW()
           WHERE id=$6 AND status NOT IN ('failed','applied','completed') RETURNING id""",
        body.get("niche", ""),
        json_mod.dumps(body.get("colors", [])),
        body.get("style", ""),
        body.get("contact_link", ""),
        body.get("description", ""),
        session_id,
    )
    if not updated:
        raise HTTPException(409, "Сессия уже завершена. Начните новую сессию.")

    return {"success": True}


# ---- Загрузка фото для сессии ----

@router.post("/{tc}/session/{session_id}/photo")
async def upload_photo(
    tc: str, session_id: int,
    file: UploadFile = File(...),
    user: Dict[str, Any] = Depends(get_current_user),
):
    """Загрузка фото пользователя для генерации аватарок."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    session = await fetch_one("SELECT id FROM ai_design_sessions WHERE id=$1 AND user_id=$2", session_id, user["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Файл слишком большой (макс 10 МБ)")

    ext = os.path.splitext(file.filename or "img.png")[1] or ".png"
    filename = f"ai_design_{secrets.token_hex(8)}{ext}"
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    path = os.path.join(settings.UPLOAD_DIR, filename)
    with open(path, "wb") as f:
        f.write(content)

    await execute("UPDATE ai_design_sessions SET photo_path=$1, updated_at=NOW() WHERE id=$2", path, session_id)
    return {"success": True, "photo_url": f"/uploads/{filename}"}


# ---- Генерация сетки аватарок 3x3 ----

@router.post("/{tc}/session/{session_id}/generate-avatars")
@_generation_guard("avatars")
async def generate_avatars(tc: str, session_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    """Генерирует сетку 3x3 аватарок и разрезает на 9 частей."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    # Подготавливаем промт
    niche = session["niche"] or ""
    style = session["style"] or "минимализм"
    colors = _parse_json_field(session.get("colors")) or []
    color_str = f" Используй цвета: {', '.join(colors)}." if colors else ""

    # Проверяем лимит перегенераций (макс 2 перегенерации = 3 генерации всего)
    regen_count = session.get("regen_count") or 0
    if regen_count > 2:
        raise HTTPException(status_code=400, detail="Достигнут лимит перегенераций (макс 2)")

    # Фото используется при любом стиле
    photo_base64, photo_instruction = None, ""
    if session.get("photo_path") and os.path.exists(session["photo_path"]):
        with open(session["photo_path"], "rb") as f:
            photo_base64 = base64.b64encode(f.read()).decode()
        # Фото человека — только как элемент дизайна, но с сохранением внешности
        photo_instruction = (
            " На каждой аватарке используй приложенное фото как элемент дизайна."
            + IDENTITY_LOCK_HINT
        )

    prompt = (
        f"Создай квадратное изображение (соотношение сторон строго 1:1) с ровной сеткой 3x3 из 9 аватарок "
        f"для канала в тематике «{niche}» в {style} стиле.{color_str}{photo_instruction} "
        f"ВАЖНО: изображение должно быть строго квадратным (1:1). "
        f"Между аватарками не должно быть отступов, рамок, промежутков или границ. "
        f"Сетка ровно 3 колонки и 3 ряда, без зазоров. "
        f"Каждая аватарка — ровно 1/3 ширины и 1/3 высоты всего изображения. "
        f"Главный элемент каждой аватарки расположен строго по центру клетки. "
        f"На аватарках не должно быть никакого текста, надписей или букв — только графика и иллюстрации."
    )

    # Генерируем и сохраняем изображение. При ЛЮБОЙ ошибке генерации
    # — рефандим ИИ-токены сессии (regen_count не увеличиваем, чтобы
    # пользователь мог попробовать ещё раз бесплатно).
    try:
        await ai_tokens.mark_running(session['token_operation_id'],
            [f'ai-design:{session_id}:avatars', f'ai-design:{session_id}:descriptions'],
            activity=f'ai-design:{session_id}:avatars')
        image_result = await openrouter_image_gen(prompt, photo_base64)
        os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
        grid_filename = f"ai_grid_{secrets.token_hex(8)}.png"
        grid_path = os.path.join(settings.UPLOAD_DIR, grid_filename)
        await save_image_result(image_result, grid_path)
        avatar_urls = _split_grid(grid_path, settings.UPLOAD_DIR)
    except HTTPException as e:
        await _refund_session(user["id"], session_id,
                              f"Ошибка генерации аватарок: {e.detail}")
        raise
    except Exception as e:
        await _refund_session(user["id"], session_id,
                              f"Системная ошибка генерации аватарок: {e}")
        raise HTTPException(status_code=500, detail=f"Не удалось сгенерировать аватарки: {e}")

    await _save_generated(session_id, 'generated_grid_url', json_mod.dumps(avatar_urls), 'choose_avatar')
    return {"success": True, "grid_url": f"/uploads/{grid_filename}", "avatars": avatar_urls, "regen_count": regen_count + 1}


# ---- Генерация описаний ----

@router.post("/{tc}/session/{session_id}/generate-descriptions")
@_generation_guard("descriptions")
async def generate_descriptions(tc: str, session_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    """Генерирует 3 варианта описания канала."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    niche = session["niche"] or ""
    contact = session["contact_link"] or ""

    prompt = (
        f"Придумай 3 разных описания для канала в тематике «{niche}», "
        f"каждое до 400 символов. Обязательно укажи призыв подписаться и "
        f"канал для связи: {contact}\n\n"
        f"ВАЖНО: не используй markdown-разметку (###, **, __ и т.д.). Пиши простым текстом.\n\n"
        f"Ответь строго в формате JSON: [\"описание1\", \"описание2\", \"описание3\"]"
    )

    try:
        await ai_tokens.mark_running(session['token_operation_id'],
            [f'ai-design:{session_id}:avatars', f'ai-design:{session_id}:descriptions'],
            activity=f'ai-design:{session_id}:descriptions')
        content = await openrouter_chat(prompt, model="anthropic/claude-sonnet-4")
    except HTTPException as e:
        await _refund_session(user["id"], session_id, f"Ошибка генерации описаний: {e.detail}")
        raise
    except Exception as e:
        await _refund_session(user["id"], session_id, f"Системная ошибка генерации описаний: {e}")
        raise HTTPException(status_code=500, detail=f"Не удалось сгенерировать описания: {e}")

    content = (content or "").strip()
    if not content:
        await _refund_session(user["id"], session_id, "Пустой ответ ИИ при генерации описаний")
        raise HTTPException(status_code=500, detail="ИИ вернул пустой ответ. Попробуйте создать новую сессию — токены возвращены.")

    # Парсим JSON из ответа
    descriptions = []
    try:
        start = content.find("[")
        end = content.rfind("]") + 1
        if start >= 0 and end > start:
            descriptions = json_mod.loads(content[start:end])
    except Exception:
        descriptions = [d.strip() for d in content.split("\n\n") if d.strip()][:3]

    if not descriptions and not content.startswith(('[','{')):
        descriptions = [content[:400]]
    if not isinstance(descriptions, list) or not descriptions or any(not isinstance(d,str) or not d.strip() for d in descriptions):
        raise HTTPException(502, 'ИИ вернул некорректные описания')
    descriptions = [d.strip()[:400] for d in descriptions[:3]]

    await _save_generated(session_id, 'generated_descriptions', json_mod.dumps(descriptions, ensure_ascii=False), 'choose_description')
    return {"success": True, "descriptions": descriptions}


# ---- Выбор аватарки ----

@router.post("/{tc}/session/{session_id}/choose-avatar")
async def choose_avatar(tc: str, session_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Сохраняет выбранную аватарку."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    body = await request.json()
    index = body.get("index", 0)
    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")
    if session['status'] in ('failed','applied','completed'):
        raise HTTPException(409, 'Сессия уже завершена. Начните новую сессию.')

    avatars = _parse_json_field(session.get("generated_grid_url")) or []
    if index < 0 or index >= len(avatars):
        raise HTTPException(status_code=400, detail="Неверный индекс аватарки")

    await execute(
        "UPDATE ai_design_sessions SET chosen_avatar_index=$1, chosen_avatar_url=$2, updated_at=NOW() WHERE id=$3",
        index, avatars[index], session_id
    )
    return {"success": True, "chosen_avatar": avatars[index]}


# ---- Выбор описания ----

@router.post("/{tc}/session/{session_id}/choose-description")
async def choose_description(tc: str, session_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Сохраняет выбранное описание."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    body = await request.json()
    index = body.get("index", 0)
    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")
    if session['status'] in ('failed','applied','completed'):
        raise HTTPException(409, 'Сессия уже завершена. Начните новую сессию.')

    descriptions = _parse_json_field(session.get("generated_descriptions")) or []
    if index < 0 or index >= len(descriptions):
        raise HTTPException(status_code=400, detail="Неверный индекс описания")

    await execute(
        "UPDATE ai_design_sessions SET chosen_description_index=$1, chosen_description=$2, updated_at=NOW() WHERE id=$3",
        index, descriptions[index], session_id
    )
    return {"success": True, "chosen_description": descriptions[index]}


# ---- Применение оформления через MAX Bot API ----

@router.post("/{tc}/session/{session_id}/apply")
@_generation_guard("apply")
async def apply_to_channel(tc: str, session_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    """Устанавливает аватар канала через MAX Bot API PATCH /chats/{chatId}."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    if not session.get("chosen_avatar_url") or not session.get("chosen_description"):
        raise HTTPException(status_code=400, detail="Сначала выберите аватарку и описание")

    errors = await _apply_avatar_to_max(channel, session)

    status = "applied" if not errors else "partial"
    await execute("UPDATE ai_design_sessions SET status=$1, updated_at=NOW() WHERE id=$2", status, session_id)

    # Обновляем avatar_url канала в БД
    if not any("Аватар" in e for e in errors):
        await execute(
            "UPDATE channels SET avatar_url=$1 WHERE id=$2",
            f"{settings.APP_URL}{session['chosen_avatar_url']}", channel["id"]
        )

    # Достижение «ИИ Оформление» — за каждое успешное применение.
    if status == "applied":
        try:
            from ..services.achievements import track_event
            await track_event(int(channel["id"]), "ai_design", 1)
        except Exception as e:
            print(f"[Achievements] track ai_design skip: {e}")

    result = {"success": True, "status": status, "description_note": "Описание нужно установить вручную в настройках канала"}
    if errors:
        result["errors"] = errors
    return result


# ---- Получение сессии ----

@router.get("/{tc}/session/{session_id}")
async def get_session(tc: str, session_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    """Возвращает полные данные сессии оформления."""
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    session = await _get_session(session_id, user["id"], channel["id"])
    if not session:
        raise HTTPException(status_code=404, detail="Сессия не найдена")

    pin = await fetch_one("SELECT status FROM pin_posts WHERE id=$1 AND channel_id=$2", session['pin_post_id'], channel['id']) if session.get('pin_post_id') else None
    return {
        "success": True,
        "session": {
            "publication_status": pin['status'] if pin else None,
            "id": session["id"],
            "status": session["status"],
            "niche": session.get("niche"),
            "colors": session.get("colors"),
            "style": session.get("style"),
            "contact_link": session.get("contact_link"),
            "description": session.get("description"),
            "photo_path": session.get("photo_path"),
            "avatars": _parse_json_field(session.get("generated_grid_url")) or [],
            "chosen_avatar_index": session.get("chosen_avatar_index"),
            "chosen_avatar_url": session.get("chosen_avatar_url"),
            "descriptions": _parse_json_field(session.get("generated_descriptions")) or [],
            "chosen_description_index": session.get("chosen_description_index"),
            "chosen_description": session.get("chosen_description"),
            "tokens_spent": session.get("tokens_spent"),
            "regen_count": session.get("regen_count") or 0,
            "lm_ideas_regen_count": session.get("lm_ideas_regen_count") or 0,
            "lm_content_regen_count": session.get("lm_content_regen_count") or 0,
            "lm_ideas": _parse_json_field(session.get("lm_ideas")),
            "lm_chosen_idea_index": session.get("lm_chosen_idea_index"),
            "lm_chosen_idea": _parse_json_field(session.get("lm_chosen_idea")),
            "lm_content": session.get("lm_content"),
            "lm_post_text": session.get("lm_post_text"),
            "lm_banner_url": session.get("lm_banner_url"),
            "lead_magnet_id": session.get("lead_magnet_id"),
            "pin_post_id": session.get("pin_post_id"),
        }
    }


# ---- Вспомогательные функции ----

def _split_grid(grid_path: str, upload_dir: str) -> list:
    """Разрезает изображение сетки 3x3 на 9 отдельных аватарок. Обрезает до квадрата если нужно."""
    avatar_urls = []
    img = Image.open(grid_path)
    w, h = img.size
    # Обрезаем до квадрата по меньшей стороне (центрирование)
    if w != h:
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        img = img.crop((left, top, left + side, top + side))
        w, h = side, side
    cell_w, cell_h = w // 3, h // 3
    for row in range(3):
        for col in range(3):
            box = (col * cell_w, row * cell_h, (col + 1) * cell_w, (row + 1) * cell_h)
            cell = img.crop(box)
            cell_name = f"ai_avatar_{secrets.token_hex(6)}_{row}_{col}.png"
            cell_path = os.path.join(upload_dir, cell_name)
            cell.save(cell_path, "PNG")
            avatar_urls.append(f"/uploads/{cell_name}")
    return avatar_urls


async def _apply_avatar_to_max(channel, session) -> list:
    """Загружает аватар в MAX и устанавливает как иконку канала."""
    max_api = get_max_api()
    if not max_api:
        return ["MAX API не настроен"]

    chat_id = channel.get("max_chat_id") or str(channel["channel_id"])
    errors = []

    try:
        avatar_url = session["chosen_avatar_url"]
        avatar_filename = avatar_url.split("/")[-1]
        avatar_path = os.path.join(settings.UPLOAD_DIR, avatar_filename)

        if os.path.exists(avatar_path):
            upload_result = await max_api.upload_file(avatar_path, "photo")
            if upload_result.get("success"):
                upload_data = upload_result.get("data", {})
                photo_token = upload_data.get("token")
                photo_url_remote = upload_data.get("url")

                icon_payload = {}
                if photo_token:
                    icon_payload = {"token": photo_token}
                elif photo_url_remote:
                    icon_payload = {"url": photo_url_remote}
                else:
                    icon_payload = {"url": f"{settings.APP_URL}{avatar_url}"}

                patch_result = await max_api._request("PATCH", f"chats/{chat_id}", json={"icon": icon_payload})
                if not patch_result.get("success"):
                    errors.append(f"Аватар: {patch_result.get('error', 'ошибка')}")
            else:
                errors.append(f"Загрузка аватара: {upload_result.get('error', 'ошибка')}")
        else:
            errors.append("Аватар: файл не найден")
    except Exception as e:
        errors.append(f"Аватар: {str(e)}")

    return errors
