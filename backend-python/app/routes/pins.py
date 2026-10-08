import os
import secrets

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request
from typing import Dict, Any, Optional

from ..middleware.auth import get_current_user
from ..config import settings
from ..database import fetch_one, fetch_all, execute, execute_returning_id

router = APIRouter()

# Columns to return in API responses (excludes file_data BYTEA)
_LM_COLS = "id, channel_id, code, title, message_text, file_path, file_type, telegram_file_id, attach_type, subscribers_only, created_at"


def _serialize_lm(row):
    """asyncpg Record → dict + file_url для превью в UI редактирования."""
    if row is None:
        return None
    import os as _os
    d = dict(row)
    fp = d.get("file_path")
    d["file_url"] = ("/uploads/" + _os.path.basename(fp)) if fp else None
    return d
_PIN_COLS = "id, channel_id, title, message_text, status, telegram_message_id, lead_magnet_id, inline_buttons, file_path, file_type, button_type, lm_button_text, attach_type, created_at, published_at"


async def _get_owned_channel(tc: str, uid: int):
    from ..middleware.auth import get_channel_for_user
    return await get_channel_for_user(tc, uid, "pins")


async def _save_upload(file: UploadFile) -> tuple:
    """Save uploaded file, return (path, type, data)."""
    from ..services.file_storage import save_upload
    return await save_upload(file)


# --- Lead magnets ---

@router.get("/{tc}/lead-magnets")
async def list_lead_magnets(tc: str, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")
    magnets = await fetch_all(f"SELECT {_LM_COLS} FROM lead_magnets WHERE channel_id = $1 ORDER BY created_at DESC", channel["id"])
    return {"success": True, "leadMagnets": [_serialize_lm(m) for m in magnets]}


@router.post("/{tc}/lead-magnets")
async def create_lead_magnet(
    tc: str,
    title: str = Form(...),
    message_text: str = Form(""),
    attach_type: Optional[str] = Form(None),
    subscribers_only: Optional[str] = Form("false"),
    show_back_button: Optional[str] = Form("true"),
    file: Optional[UploadFile] = File(None),
    user: Dict[str, Any] = Depends(get_current_user),
):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    code = secrets.token_hex(6)
    file_path = None
    file_type = None
    file_data = None
    if file and file.filename:
        file_path, file_type, file_data = await _save_upload(file)

    subs_only = subscribers_only in ("true", "1", "on", True)
    back_btn = show_back_button in ("true", "1", "on", True)
    lm_id = await execute_returning_id(
        """INSERT INTO lead_magnets (channel_id, code, title, message_text, file_path, file_type, file_data, attach_type, subscribers_only, show_back_button)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) RETURNING id""",
        int(channel["id"]), code, title, message_text or "", file_path, file_type, file_data,
        attach_type or None, subs_only, back_btn,
    )
    magnet = _serialize_lm(await fetch_one(f"SELECT {_LM_COLS} FROM lead_magnets WHERE id = $1", lm_id))
    try:
        from ..services.achievements import track_event
        await track_event(int(channel["id"]), "lead_magnet", 1)
    except Exception as e:
        print(f"[Achievements] track lead_magnet skip: {e}")
    return {"success": True, "leadMagnet": magnet}


@router.put("/{tc}/lead-magnets/{lm_id}")
async def update_lead_magnet(
    tc: str,
    lm_id: int,
    title: str = Form(...),
    message_text: str = Form(""),
    attach_type: Optional[str] = Form(None),
    subscribers_only: Optional[str] = Form("false"),
    show_back_button: Optional[str] = Form("true"),
    file: Optional[UploadFile] = File(None),
    user: Dict[str, Any] = Depends(get_current_user),
):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    existing = await fetch_one("SELECT id FROM lead_magnets WHERE id = $1 AND channel_id = $2", lm_id, channel["id"])
    if not existing:
        raise HTTPException(status_code=404, detail="Лид-магнит не найден")

    subs_only = subscribers_only in ("true", "1", "on", True)
    back_btn = show_back_button in ("true", "1", "on", True)
    if file and file.filename:
        file_path, file_type, file_data = await _save_upload(file)
        await execute(
            "UPDATE lead_magnets SET title=$1, message_text=$2, file_path=$3, file_type=$4, file_data=$5, attach_type=$6, subscribers_only=$7, show_back_button=$8, telegram_file_id=NULL, max_file_token=NULL WHERE id=$9",
            title, message_text or "", file_path, file_type, file_data, attach_type or None, subs_only, back_btn, lm_id,
        )
    else:
        await execute(
            "UPDATE lead_magnets SET title=$1, message_text=$2, attach_type=$3, subscribers_only=$4, show_back_button=$5 WHERE id=$6",
            title, message_text or "", attach_type or None, subs_only, back_btn, lm_id,
        )

    magnet = _serialize_lm(await fetch_one(f"SELECT {_LM_COLS} FROM lead_magnets WHERE id = $1", lm_id))
    return {"success": True, "leadMagnet": magnet}


@router.delete("/{tc}/lead-magnets/{lm_id}")
async def delete_lead_magnet(tc: str, lm_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    existing = await fetch_one("SELECT id FROM lead_magnets WHERE id = $1 AND channel_id = $2", lm_id, channel["id"])
    if not existing:
        raise HTTPException(status_code=404, detail="Лид-магнит не найден")

    await execute("DELETE FROM lead_magnets WHERE id = $1 AND channel_id = $2", lm_id, channel["id"])
    return {"success": True}


# --- Pin posts ---

@router.get("/{tc}")
async def list_pins(tc: str, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")
    pins = await fetch_all(f"""
        SELECT {', '.join('pp.' + c.strip() for c in _PIN_COLS.split(','))}, lm.title as lm_title, lm.code as lm_code
        FROM pin_posts pp
        LEFT JOIN lead_magnets lm ON lm.id = pp.lead_magnet_id
        WHERE pp.channel_id = $1 ORDER BY pp.created_at DESC
    """, channel["id"])
    return {"success": True, "pins": pins}


@router.post("/{tc}")
async def create_pin_json(tc: str, request_body: dict, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    title = request_body.get("title", "")
    message_text = request_body.get("message_text", "")
    lead_magnet_id = request_body.get("lead_magnet_id")
    inline_buttons = request_body.get("inline_buttons")
    attach_type = request_body.get("attach_type") or None

    if not title:
        raise HTTPException(status_code=400, detail="Название обязательно")

    import json
    if lead_magnet_id is not None:
        try:
            lead_magnet_id = int(lead_magnet_id)
        except (ValueError, TypeError):
            lead_magnet_id = None

    pin_id = await execute_returning_id(
        """INSERT INTO pin_posts (channel_id, title, message_text, lead_magnet_id, inline_buttons, attach_type)
           VALUES ($1,$2,$3,$4,$5,$6) RETURNING id""",
        channel["id"], title, message_text, lead_magnet_id,
        json.dumps(inline_buttons) if inline_buttons else None, attach_type,
    )
    pin = await fetch_one(f"SELECT {_PIN_COLS} FROM pin_posts WHERE id = $1", pin_id)
    try:
        from ..services.achievements import track_event
        await track_event(int(channel["id"]), "pin_create", 1)
    except Exception as e:
        print(f"[Achievements] track pin_create skip: {e}")
    return {"success": True, "pin": pin}


@router.post("/{tc}/upload")
async def create_pin_upload(
    tc: str,
    title: str = Form(...),
    message_text: str = Form(""),
    lead_magnet_id: Optional[str] = Form(None),
    inline_buttons: Optional[str] = Form(None),
    attach_type: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user: Dict[str, Any] = Depends(get_current_user),
):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    if not title:
        raise HTTPException(status_code=400, detail="Название обязательно")

    import json
    lm_id = None
    if lead_magnet_id and lead_magnet_id.strip():
        try:
            lm_id = int(lead_magnet_id)
        except (ValueError, TypeError):
            lm_id = None

    parsed_buttons = None
    if inline_buttons and inline_buttons.strip():
        try:
            parsed_buttons = json.dumps(json.loads(inline_buttons))
        except Exception:
            parsed_buttons = None

    file_path = None
    file_type = None
    file_data = None
    if file and file.filename:
        file_path, file_type, file_data = await _save_upload(file)

    pin_id = await execute_returning_id(
        """INSERT INTO pin_posts (channel_id, title, message_text, lead_magnet_id, inline_buttons, file_path, file_type, file_data, attach_type)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id""",
        channel["id"], title, message_text, lm_id, parsed_buttons, file_path, file_type, file_data,
        attach_type or None,
    )
    pin = await fetch_one(f"SELECT {_PIN_COLS} FROM pin_posts WHERE id = $1", pin_id)
    try:
        from ..services.achievements import track_event
        await track_event(int(channel["id"]), "pin_create", 1)
    except Exception as e:
        print(f"[Achievements] track pin_create skip: {e}")
    return {"success": True, "pin": pin}


@router.put("/{tc}/{pin_id}")
async def update_pin(tc: str, pin_id: int, body: dict, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    import json
    fields = []
    params = []
    idx = 1
    for key in ("title", "message_text", "lead_magnet_id", "inline_buttons", "attach_type"):
        if key in body:
            fields.append(f"{key} = ${idx}")
            val = body[key]
            if key == "inline_buttons" and val:
                val = json.dumps(val)
            if key == "lead_magnet_id" and val is not None:
                try:
                    val = int(val)
                except (ValueError, TypeError):
                    val = None
            params.append(val)
            idx += 1
    # Handle file removal
    if body.get("remove_file"):
        fields.append(f"file_path = ${idx}")
        params.append(None)
        idx += 1
        fields.append(f"file_type = ${idx}")
        params.append(None)
        idx += 1
        fields.append(f"file_data = ${idx}")
        params.append(None)
        idx += 1
        fields.append(f"max_file_token = ${idx}")
        params.append(None)
        idx += 1

    if not fields:
        return {"success": True}
    params.extend([pin_id, channel["id"]])
    await execute(f"UPDATE pin_posts SET {', '.join(fields)} WHERE id = ${idx} AND channel_id = ${idx+1}", *params)
    pin = await fetch_one(f"SELECT {_PIN_COLS} FROM pin_posts WHERE id = $1", pin_id)
    return {"success": True, "pin": pin}


@router.post("/{tc}/{pin_id}/upload")
async def update_pin_upload(
    tc: str, pin_id: int,
    title: str = Form(...),
    message_text: str = Form(""),
    lead_magnet_id: Optional[str] = Form(None),
    inline_buttons: Optional[str] = Form(None),
    attach_type: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user: Dict[str, Any] = Depends(get_current_user),
):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    import json
    lm_id = None
    if lead_magnet_id and lead_magnet_id.strip():
        try:
            lm_id = int(lead_magnet_id)
        except (ValueError, TypeError):
            lm_id = None

    parsed_buttons = None
    if inline_buttons and inline_buttons.strip():
        try:
            parsed_buttons = json.dumps(json.loads(inline_buttons))
        except Exception:
            parsed_buttons = None

    file_path = None
    file_type = None
    file_data = None
    if file and file.filename:
        file_path, file_type, file_data = await _save_upload(file)

    update_fields = "title=$1, message_text=$2, lead_magnet_id=$3, inline_buttons=$4, attach_type=$5"
    params = [title, message_text, lm_id, parsed_buttons, attach_type or None]
    if file_path:
        # Reset cached file token so platform re-uploads the new file
        update_fields += ", file_path=$6, file_type=$7, file_data=$8, max_file_token=NULL"
        params.extend([file_path, file_type, file_data])
        params.extend([pin_id, channel["id"]])
        where_idx = 9
    else:
        params.extend([pin_id, channel["id"]])
        where_idx = 6

    await execute(
        f"UPDATE pin_posts SET {update_fields} WHERE id = ${where_idx} AND channel_id = ${where_idx+1}",
        *params,
    )
    pin = await fetch_one(f"SELECT {_PIN_COLS} FROM pin_posts WHERE id = $1", pin_id)
    return {"success": True, "pin": pin}


@router.delete("/{tc}/{pin_id}")
async def delete_pin(tc: str, pin_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")
    await execute("DELETE FROM pin_posts WHERE id = $1 AND channel_id = $2", pin_id, channel["id"])
    return {"success": True}


@router.post("/{tc}/send-preview")
async def send_preview(tc: str, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """Send a message preview to the user (owner) via bot."""
    content_type = request.headers.get("content-type", "")
    uploaded_file_path = None
    uploaded_file_type = None
    uploaded_attachment_paths: list = []  # до 10 файлов от FormData

    inline_buttons = None
    if "multipart/form-data" in content_type:
        form = await request.form()
        message_text = form.get("message_text", "")
        entity_type = form.get("entity_type", "")
        entity_id = form.get("entity_id")
        inline_buttons = form.get("inline_buttons") or None
        # `files` (множественное) — приоритет; fallback на `file` (легаси)
        files_list = form.getlist("files")[:10]
        if not files_list:
            single = form.get("file")
            if single:
                files_list = [single]
        from ..services.file_storage import save_upload
        for uf in files_list:
            if uf and hasattr(uf, 'filename') and uf.filename:
                fp, ft, _ = await save_upload(uf)
                if fp:
                    uploaded_attachment_paths.append(fp)
                    if uploaded_file_path is None:
                        uploaded_file_path, uploaded_file_type = fp, ft
    else:
        body = await request.json()
        message_text = body.get("message_text", "")
        entity_type = body.get("entity_type", "")
        entity_id = body.get("entity_id")
        inline_buttons = body.get("inline_buttons") or None

    if not message_text.strip():
        raise HTTPException(status_code=400, detail="Текст пустой")

    # Use uploaded file if provided, otherwise load from DB
    file_path = uploaded_file_path
    file_type = uploaded_file_type
    max_file_token = None
    attachment_paths = list(uploaded_attachment_paths)  # копия — будем мерджить из БД ниже

    if entity_id and entity_type == "pin":
        pin = await fetch_one("SELECT * FROM pin_posts WHERE id = $1", int(entity_id))
        if pin:
            message_text = pin.get("message_text") or message_text
            if not file_path:
                file_path = pin.get("file_path")
                file_type = pin.get("file_type")
                max_file_token = pin.get("max_file_token")
                from ..services.file_storage import ensure_file
                file_path = ensure_file(file_path, pin.get("file_data"))

    elif entity_id and entity_type == "lead_magnet":
        lm = await fetch_one("SELECT * FROM lead_magnets WHERE id = $1", int(entity_id))
        if lm:
            message_text = lm.get("message_text") or message_text
            if not file_path:
                file_path = lm.get("file_path")
                file_type = lm.get("file_type")
                max_file_token = lm.get("max_file_token")
                from ..services.file_storage import ensure_file
                file_path = ensure_file(file_path, lm.get("file_data"))

    elif entity_id and entity_type == "content":
        post = await fetch_one("SELECT * FROM content_posts WHERE id = $1", int(entity_id))
        if post:
            message_text = post.get("message_text") or message_text
            if not file_path:
                file_path = post.get("file_path")
                file_type = post.get("file_type")
                max_file_token = post.get("max_file_token")
                from ..services.file_storage import ensure_file
                file_path = ensure_file(file_path, post.get("file_data"))
                # Подтягиваем массив вложений (медиа-группа)
                if not attachment_paths and post.get("attachment_paths"):
                    import os as _os
                    attachment_paths = [p for p in post["attachment_paths"] if p and _os.path.exists(p)]

    elif entity_id and entity_type == "funnel_step":
        step = await fetch_one("SELECT * FROM funnel_steps WHERE id = $1", int(entity_id))
        if step:
            # Текст берём из клиента если явно передан (юзер редактирует),
            # иначе из БД — чтобы не отсылать пустоту.
            if not message_text.strip():
                message_text = step.get("message_text") or ""
            if not file_path:
                file_path = step.get("file_path")
                file_type = step.get("file_type")
                max_file_token = step.get("max_file_token")
                from ..services.file_storage import ensure_file
                file_path = ensure_file(file_path, step.get("file_data"))
            # Кнопки из БД если клиент их не прислал
            if not inline_buttons:
                inline_buttons = step.get("inline_buttons")

    elif entity_id and entity_type == "giveaway":
        gw = await fetch_one("SELECT * FROM giveaways WHERE id = $1", int(entity_id))
        if gw:
            message_text = gw.get("message_text") or message_text
            if not file_path and gw.get("image_path"):
                file_path = gw["image_path"]
                file_type = "photo"
                import os
                if not os.path.exists(file_path):
                    file_path = None

    # Send to user via bot
    from ..services.messenger import sanitize_html_for_telegram, html_to_max_markdown, build_max_inline_buttons, build_reply_markup

    _type_map = {"photo": "image", "video": "video", "audio": "audio", "voice": "audio"}
    max_attach_type = _type_map.get(file_type, "file")

    # Резолвим кнопки в готовые (deep-link для comments/lm/poll/etc)
    # используя канал этого пина/лид-магнита/шага если он есть.
    resolved_buttons = inline_buttons
    if inline_buttons and entity_id and entity_type in ("pin", "lead_magnet", "content", "funnel_step"):
        try:
            # Пытаемся достать канал для правильных deep-links
            _tbl_map = {"pin": "pin_posts", "lead_magnet": "lead_magnets",
                        "content": "content_posts", "funnel_step": "funnel_steps"}
            tbl = _tbl_map.get(entity_type)
            if tbl:
                ent_row = await fetch_one(f"SELECT channel_id FROM {tbl} WHERE id = $1", int(entity_id))
                if ent_row:
                    ch_row = await fetch_one("SELECT * FROM channels WHERE id = $1", ent_row["channel_id"])
                    if ch_row:
                        resolved_buttons = await _resolve_buttons(
                            inline_buttons, dict(ch_row),
                            post_id=int(entity_id), post_type=entity_type,
                        )
        except Exception as e:
            print(f"[send-preview] resolve buttons failed: {e}")

    # Try MAX first
    if user.get("max_user_id"):
        from ..services.max_api import get_max_api
        max_api = get_max_api()
        if max_api:
            max_text = html_to_max_markdown(message_text)
            attachments = None
            # Приоритет — медиа-группа (несколько файлов)
            if attachment_paths and len(attachment_paths) > 1:
                attachments = []
                from ..services.messenger import _extract_max_file_token
                for p in attachment_paths[:10]:
                    up = await max_api.upload_file(p, file_type or "file")
                    if up.get("success"):
                        tok = _extract_max_file_token(up.get("data", {}))
                        if tok:
                            attachments.append({"type": max_attach_type, "payload": {"token": tok}})
                if not attachments:
                    attachments = None
            elif max_file_token:
                attachments = [{"type": max_attach_type, "payload": {"token": max_file_token}}]
            elif file_path:
                upload_result = await max_api.upload_file(file_path, file_type or "file")
                if upload_result.get("success"):
                    from ..services.messenger import _extract_max_file_token
                    token = _extract_max_file_token(upload_result.get("data", {}))
                    if token:
                        attachments = [{"type": max_attach_type, "payload": {"token": token}}]
            max_buttons = build_max_inline_buttons(resolved_buttons) if resolved_buttons else None
            result = await max_api.send_direct_message(
                str(user["max_user_id"]), max_text,
                attachments=attachments, buttons=max_buttons,
            )
            if result.get("success"):
                return {"success": True, "platform": "max"}

    # Fallback to Telegram
    if user.get("telegram_id"):
        from ..services.messenger import send_telegram_message, send_telegram_photo, send_telegram_media_group
        tg_text = sanitize_html_for_telegram(message_text)
        reply_markup = build_reply_markup(resolved_buttons) if resolved_buttons else None
        try:
            kw = {"reply_markup": reply_markup} if reply_markup else {}
            # Медиа-группа из >1 фото (reply_markup игнорируется для sendMediaGroup — TG-ограничение)
            if attachment_paths and len(attachment_paths) > 1 and (file_type == "photo" or all(p.lower().endswith(('.png', '.jpg', '.jpeg', '.webp', '.gif')) for p in attachment_paths)):
                await send_telegram_media_group(user["telegram_id"], attachment_paths, caption=tg_text)
                # Кнопки шлём отдельным сообщением т.к. медиа-группа их не поддерживает
                if reply_markup:
                    await send_telegram_message(user["telegram_id"], "⤴ Кнопки к посту выше", reply_markup=reply_markup)
            elif file_path and file_type == "photo":
                await send_telegram_photo(user["telegram_id"], file_path, caption=tg_text, **kw)
            else:
                await send_telegram_message(user["telegram_id"], tg_text, **kw)
            return {"success": True, "platform": "telegram"}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Ошибка отправки: {e}")

    raise HTTPException(status_code=400, detail="Нет привязанного мессенджера для отправки")


@router.post("/{tc}/{pin_id}/publish")
async def publish_pin(tc: str, pin_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    pin = await fetch_one("SELECT * FROM pin_posts WHERE id = $1 AND channel_id = $2", pin_id, channel["id"])
    if not pin:
        raise HTTPException(status_code=404, detail="Пин не найден")

    message_text = pin.get("message_text") or ""
    if not message_text.strip():
        raise HTTPException(status_code=400, detail="Текст сообщения не может быть пустым")

    # Restore file from DB if missing on disk (Render ephemeral filesystem)
    from ..services.file_storage import ensure_file
    file_path = ensure_file(pin.get("file_path"), pin.get("file_data"))

    # Resolve lead_magnet buttons to deep links
    from ..services.post_button_refresh import stored_buttons
    inline_buttons = stored_buttons(pin)
    if inline_buttons:
        inline_buttons = await _resolve_buttons(inline_buttons, channel, post_id=pin_id, post_type="pin")

    from ..services.messenger import send_to_channel, sanitize_html_for_telegram, html_to_max_markdown
    import traceback

    existing_msg_id = pin.get("telegram_message_id")
    edited = False

    # If already published — try to edit existing message
    if existing_msg_id and pin.get("status") == "published":
        try:
            if channel.get("platform") == "max":
                from ..services.max_api import get_max_api
                from ..services.messenger import build_max_inline_buttons, _extract_max_file_token
                max_api = get_max_api()
                if max_api:
                    max_text = html_to_max_markdown(message_text)
                    attachments = None
                    max_file_token = pin.get("max_file_token")
                    _max_type_map = {"photo": "image", "video": "video", "audio": "audio", "voice": "audio"}

                    if max_file_token:
                        send_type = pin.get("file_type") or "file"
                        attachments = [{"type": _max_type_map.get(send_type, "file"), "payload": {"token": max_file_token}}]
                    elif file_path:
                        upload_result = await max_api.upload_file(file_path, pin.get("file_type") or "file")
                        if upload_result.get("success"):
                            token = _extract_max_file_token(upload_result.get("data", {}))
                            if token:
                                send_type = pin.get("file_type") or "file"
                                attachments = [{"type": _max_type_map.get(send_type, "file"), "payload": {"token": token}}]
                                await execute("UPDATE pin_posts SET max_file_token = $1 WHERE id = $2", token, pin_id)

                    # If file was removed, explicitly send empty attachments
                    has_file = pin.get("file_path") or pin.get("max_file_token")
                    if not has_file and attachments is None:
                        attachments = []
                    max_buttons = build_max_inline_buttons(inline_buttons)
                    result = await max_api.edit_message(existing_msg_id, max_text, attachments, max_buttons)
                    if result.get("success"):
                        edited = True
            else:
                # Telegram edit
                import aiohttp
                tg_text = sanitize_html_for_telegram(message_text)
                token = settings.TELEGRAM_BOT_TOKEN
                if token:
                    url = f"{settings.TELEGRAM_API_URL}/bot{token}/editMessageText"
                    payload = {
                        "chat_id": channel["channel_id"],
                        "message_id": int(existing_msg_id),
                        "text": tg_text,
                        "parse_mode": "HTML",
                    }
                    async with aiohttp.ClientSession() as session:
                        resp = await session.post(url, json=payload)
                        data = await resp.json()
                        if data.get("ok"):
                            edited = True
        except Exception as e:
            print(f"[Publish] Edit failed, will send new: {e}")
            traceback.print_exc()

    # If edit failed or new post — send new message
    msg_id = existing_msg_id
    if not edited:
        try:
            result = await send_to_channel(
                channel, message_text,
                file_path=file_path, file_type=pin.get("file_type"),
                telegram_file_id=pin.get("telegram_file_id"), inline_buttons=inline_buttons,
                attach_type=pin.get("attach_type"),
                max_file_token=pin.get("max_file_token"),
            )
        except Exception as e:
            traceback.print_exc()
            raise HTTPException(status_code=500, detail=f"Ошибка отправки: {e}")

        msg_id = None
        fresh_max_token = None
        if isinstance(result, dict):
            msg_id = result.get("message_id") or result.get("result", {}).get("message_id")
            if not msg_id:
                msg_data = result.get("message", {})
                msg_id = msg_data.get("body", {}).get("mid")
            fresh_max_token = result.get("max_file_token")

    msg_id_str = str(msg_id) if msg_id is not None else None

    # Сохраняем свежий max_file_token — без него refresh_post_buttons не сможет
    # собрать attachments при обновлении кнопок и картинка исчезнет.
    if not edited and fresh_max_token and not pin.get("max_file_token"):
        await execute(
            """UPDATE pin_posts SET status = 'published', published_at = NOW(),
               telegram_message_id = $1, max_file_token = $2 WHERE id = $3""",
            msg_id_str, fresh_max_token, pin_id,
        )
    else:
        await execute(
            "UPDATE pin_posts SET status = 'published', published_at = NOW(), telegram_message_id = $1 WHERE id = $2",
            msg_id_str, pin_id,
        )

    return {"success": True, "messageId": msg_id_str, "edited": edited}


_cached_tg_bot_username: str | None = None
_cached_max_bot_link_id: str | None = None


async def _get_tg_bot_username() -> str:
    global _cached_tg_bot_username
    if _cached_tg_bot_username is not None:
        return _cached_tg_bot_username
    import aiohttp
    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        return ""
    try:
        url = f"{settings.TELEGRAM_API_URL}/bot{token}/getMe"
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                data = await resp.json()
                _cached_tg_bot_username = data.get("result", {}).get("username", "")
    except Exception:
        return ""
    return _cached_tg_bot_username or ""


async def _get_max_bot_link_id() -> str:
    global _cached_max_bot_link_id
    if _cached_max_bot_link_id:
        return _cached_max_bot_link_id
    # A failed /me lookup must not poison the cache or produce id_bot links.
    _cached_max_bot_link_id = None
    from ..services.max_api import get_max_api
    max_api = get_max_api()
    if not max_api:
        raise HTTPException(status_code=503, detail="MAX бот недоступен. Повторите попытку позже.")
    try:
        me = await max_api.get_me()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Не удалось получить адрес MAX бота. Повторите попытку позже.") from exc
    data = me.get("data") if isinstance(me, dict) and me.get("success") else None
    if not isinstance(data, dict):
        raise HTTPException(status_code=503, detail="Не удалось получить адрес MAX бота. Повторите попытку позже.")
    import re
    username = data.get("username")
    match = re.fullmatch(r"id([0-9]+(?:_[0-9]+)?)_bot", username) if isinstance(username, str) else None
    if match:
        # Keep the full public ID, including a bot suffix such as _3.
        bot_link_id = match.group(1)
    else:
        user_id = data.get("user_id")
        bot_link_id = str(user_id) if isinstance(user_id, (int, str)) and not isinstance(user_id, bool) else ""
        if not re.fullmatch(r"[0-9]+", bot_link_id) or int(bot_link_id) <= 0:
            raise HTTPException(status_code=503, detail="MAX не вернул адрес бота. Повторите попытку позже.")
    _cached_max_bot_link_id = bot_link_id
    return bot_link_id


async def _resolve_buttons(inline_buttons_json, channel, post_id=None, post_type="pin"):
    """Convert lead_magnet/comments buttons to deep-link URL buttons."""
    import json as _json
    try:
        buttons = _json.loads(inline_buttons_json) if isinstance(inline_buttons_json, str) else inline_buttons_json
        if not isinstance(buttons, list):
            return inline_buttons_json
    except Exception:
        return inline_buttons_json

    resolved = []
    is_max = channel.get("platform") == "max"
    for btn in buttons:
        btn_type = btn.get("type", "url")
        # Historical UI saved the comments preset as a URL with an empty href.
        if post_id and btn_type in ("url", "link") and not btn.get("url") and str(btn.get("text", "")).strip().casefold() == "комментарии":
            btn_type = "comments"
        if btn_type == "lead_magnet" and btn.get("lead_magnet_id"):
            lm = await fetch_one("SELECT code FROM lead_magnets WHERE id = $1", int(btn["lead_magnet_id"]))
            if lm:
                if is_max:
                    bot_link_id = await _get_max_bot_link_id()
                    deep_url = f"https://max.ru/id{bot_link_id}_bot?start=lm_{lm['code']}"
                    resolved.append({
                        "text": btn.get("text", "Получить"),
                        "type": "link",
                        "url": deep_url,
                    })
                else:
                    bot_username = await _get_tg_bot_username()
                    deep_url = f"https://t.me/{bot_username}?start=lm_{lm['code']}" if bot_username else ""
                    if deep_url:
                        resolved.append({"text": btn.get("text", "Получить"), "type": "url", "url": deep_url})
        elif btn_type == "comments" and post_id:
            # Считаем комментарии для счётчика (N)
            cnt_row = await fetch_one(
                "SELECT COUNT(*)::int AS cnt FROM post_comments WHERE post_type = $1 AND post_id = $2",
                post_type, int(post_id),
            )
            cnt = cnt_row["cnt"] if cnt_row else 0
            base_text = btn.get("text") or "Комментарии"
            btn_text = f"{base_text} ({cnt})" if cnt > 0 else base_text
            if is_max:
                bot_link_id = await _get_max_bot_link_id()
                deep_url = f"https://max.ru/id{bot_link_id}_bot?startapp=comments_{post_type}_{post_id}"
                resolved.append({"text": btn_text, "type": "link", "url": deep_url})
            else:
                bot_username = await _get_tg_bot_username()
                deep_url = f"https://t.me/{bot_username}?start=comments_{post_type}_{post_id}" if bot_username else ""
                if deep_url:
                    resolved.append({"text": btn_text, "type": "url", "url": deep_url})
        elif btn_type == "stream" and btn.get("stream_id"):
            # Кнопка эфира — открывает миниапп со стримом
            stream = await fetch_one(
                "SELECT id, title, status FROM streams WHERE id = $1 AND channel_id = $2",
                int(btn["stream_id"]), channel["id"],
            )
            if stream:
                base_text = btn.get("text") or "Смотреть эфир"
                if stream.get("status") == "live":
                    base_text = f"🔴 {base_text} (live)"
                elif stream.get("status") == "finished":
                    base_text = f"📼 {base_text} (запись)"
                if is_max:
                    bot_link_id = await _get_max_bot_link_id()
                    deep_url = f"https://max.ru/id{bot_link_id}_bot?startapp=stream_{stream['id']}"
                    resolved.append({"text": base_text, "type": "link", "url": deep_url})
                else:
                    bot_username = await _get_tg_bot_username()
                    deep_url = f"https://t.me/{bot_username}?startapp=stream_{stream['id']}" if bot_username else ""
                    if deep_url:
                        resolved.append({"text": base_text, "type": "url", "url": deep_url})
        elif btn_type == "poll" and btn.get("poll_id"):
            # Одна кнопка «Пройти опрос (N голосов)» → открывает мини-апп
            poll = await fetch_one(
                "SELECT id FROM polls WHERE id = $1 AND channel_id = $2",
                int(btn["poll_id"]), channel["id"],
            )
            if poll:
                cnt_row = await fetch_one(
                    "SELECT COUNT(*)::int AS cnt FROM poll_votes WHERE poll_id = $1",
                    poll["id"],
                )
                votes_cnt = cnt_row["cnt"] if cnt_row else 0
                # Склонение
                if votes_cnt % 10 == 1 and votes_cnt % 100 != 11:
                    word = "голос"
                elif 2 <= votes_cnt % 10 <= 4 and not (12 <= votes_cnt % 100 <= 14):
                    word = "голоса"
                else:
                    word = "голосов"
                btn_text = btn.get("text") or "Пройти опрос"
                btn_text = f"{btn_text} ({votes_cnt} {word})"
                if is_max:
                    bot_link_id = await _get_max_bot_link_id()
                    deep_url = f"https://max.ru/id{bot_link_id}_bot?startapp=poll_{poll['id']}"
                    resolved.append({"text": btn_text, "type": "link", "url": deep_url})
                else:
                    bot_username = await _get_tg_bot_username()
                    deep_url = f"https://t.me/{bot_username}?startapp=poll_{poll['id']}" if bot_username else ""
                    if deep_url:
                        resolved.append({"text": btn_text, "type": "url", "url": deep_url})
        elif btn_type == "callback" and btn.get("payload"):
            resolved.append(btn)
        elif btn.get("url"):
            resolved.append(btn)

    return _json.dumps(resolved) if resolved else None


@router.post("/{tc}/{pin_id}/unpin")
async def unpin_post(tc: str, pin_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    pin = await fetch_one("SELECT * FROM pin_posts WHERE id = $1 AND channel_id = $2", pin_id, channel["id"])
    if not pin:
        raise HTTPException(status_code=404, detail="Пин не найден")

    if channel.get("platform") != "max":
        # Unpin in Telegram
        if pin.get("telegram_message_id"):
            import aiohttp
            token = settings.TELEGRAM_BOT_TOKEN
            if token:
                url = f"{settings.TELEGRAM_API_URL}/bot{token}/unpinChatMessage"
                async with aiohttp.ClientSession() as session:
                    await session.post(url, json={"chat_id": channel["channel_id"], "message_id": int(pin["telegram_message_id"])})
    # MAX doesn't have unpin API — just reset status

    await execute("UPDATE pin_posts SET status = 'draft' WHERE id = $1", pin_id)
    return {"success": True}


@router.get("/{tc}/{pin_id}/leads")
async def get_pin_leads(tc: str, pin_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    channel = await _get_owned_channel(tc, user["id"])
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    pin = await fetch_one("SELECT * FROM pin_posts WHERE id = $1 AND channel_id = $2", pin_id, channel["id"])
    if not pin or not pin.get("lead_magnet_id"):
        return {"success": True, "leads": []}

    leads = await fetch_all(
        "SELECT * FROM leads WHERE lead_magnet_id = $1 ORDER BY claimed_at DESC",
        pin["lead_magnet_id"],
    )
    return {"success": True, "leads": leads}
