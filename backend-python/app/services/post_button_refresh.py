"""Перерисовка inline-кнопок уже опубликованного поста в канале —
используется для счётчиков опросов и комментариев."""
from typing import Optional

from ..database import fetch_all, fetch_one


async def refresh_post_buttons(post_type: str, post_id: int, *, verify: bool = False) -> bool:
    """Retry temporary API failures without reposting or duplicating comments."""
    import asyncio
    for attempt in range(3):
        try:
            if verify:
                await _refresh_post_buttons_once(post_type, post_id, verify=True)
            else:
                await _refresh_post_buttons_once(post_type, post_id)
            return True
        except Exception as exc:
            print(f"[post_button_refresh] {post_type}/{post_id} attempt {attempt + 1}: {exc}")
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
    return False


async def _refresh_post_buttons_once(post_type: str, post_id: int, *, verify: bool = False) -> None:
    """Заново рендерит inline-кнопки для одного поста в канале.
    Не трогает текст/файлы — только attachments с кнопками.

    ВАЖНО: MAX PUT /messages ЗАМЕНЯЕТ все attachments поста. Если передать
    только клавиатуру — картинка/видео пропадут. Поэтому при MAX-edit мы
    подтягиваем max_file_token/file_type и передаём его вместе с кнопками."""
    try:
        if post_type == "content":
            post = await fetch_one(
                """SELECT cp.id, cp.message_text, cp.inline_buttons,
                          cp.telegram_message_id, cp.channel_id,
                          cp.max_file_token, cp.file_type, cp.attachment_tokens,
                          c.platform, c.channel_id as ch_channel_id,
                          c.max_chat_id, c.tracking_code
                   FROM content_posts cp
                   JOIN channels c ON c.id = cp.channel_id
                   WHERE cp.id = $1 AND cp.status = 'published'
                     AND cp.telegram_message_id IS NOT NULL""",
                int(post_id),
            )
        elif post_type == "pin":
            post = await fetch_one(
                """SELECT pp.id, pp.message_text, pp.inline_buttons,
                          pp.telegram_message_id, pp.channel_id,
                          pp.max_file_token, pp.file_type, pp.lead_magnet_id, pp.lm_button_text,
                          c.platform, c.channel_id as ch_channel_id,
                          c.max_chat_id, c.tracking_code
                   FROM pin_posts pp
                   JOIN channels c ON c.id = pp.channel_id
                   WHERE pp.id = $1 AND pp.status IN ('published', 'pinned')
                     AND pp.telegram_message_id IS NOT NULL""",
                int(post_id),
            )
        else:
            raise ValueError("Unknown post type")
        if not post:
            raise ValueError("Published post not found")

        from ..routes.pins import _resolve_buttons
        channel = {
            "id": post["channel_id"],
            "platform": post["platform"],
            "channel_id": post["ch_channel_id"],
            "max_chat_id": post["max_chat_id"],
            "tracking_code": post["tracking_code"],
        }
        resolved = await _resolve_buttons(
            stored_buttons(post), channel,
            post_id=post["id"], post_type=post_type,
        )
        if verify:
            import json
            original = stored_buttons(post)
            original = json.loads(original) if isinstance(original, str) else original
            rebuilt = json.loads(resolved) if resolved else []
            if not original or len(rebuilt) != len(original):
                raise ValueError("Cannot restore every stored button; edit cancelled")
        if post["platform"] == "max":
            await _edit_max(
                post["telegram_message_id"], post["message_text"], resolved,
                max_file_token=post.get("max_file_token"),
                file_type=post.get("file_type"),
                attachment_tokens=post.get("attachment_tokens") if post_type == "content" else None,
                verify=verify,
            )
        else:
            await _edit_tg(channel, post["telegram_message_id"], resolved)
    except Exception:
        raise


async def _edit_max(message_id, text, inline_buttons_json,
                    max_file_token: Optional[str] = None,
                    file_type: Optional[str] = None,
                    attachment_tokens=None, verify=False):
    from .max_api import get_max_api
    from .messenger import build_max_inline_buttons, html_to_max_markdown
    max_api = get_max_api()
    if not max_api:
        raise RuntimeError("MAX бот недоступен")
    max_buttons = build_max_inline_buttons(inline_buttons_json)
    max_text = html_to_max_markdown(text or "")
    # Собираем attachments с файлами чтобы не потерять их при PUT /messages —
    # MAX перезаписывает ВСЕ attachments. Для медиа-группы (несколько токенов)
    # передаём весь массив, иначе одиночный max_file_token.
    attachments = None
    _type_map = {"photo": "image", "video": "video", "audio": "audio", "voice": "audio"}
    att_type = _type_map.get(file_type or "file", "file")
    if isinstance(attachment_tokens, str):
        import json
        attachment_tokens = json.loads(attachment_tokens)
    tokens = [t for t in (attachment_tokens or []) if t]
    if tokens:
        attachments = [{"type": att_type, "payload": {"token": t}} for t in tokens[:10]]
    elif max_file_token:
        attachments = [{"type": att_type, "payload": {"token": max_file_token}}]
    if verify:
        # Read before changing: never delete unknown live media or overwrite text.
        live = await _read_max_body(max_api, message_id)
        keyboards = [a.get("payload", {}).get("buttons") for a in live.get("attachments", []) if a.get("type") == "inline_keyboard"]
        if keyboards == [max_buttons]:
            return  # Already restored; retry/deploy does not edit it again.
        media = [a for a in live.get("attachments", []) if a.get("type") != "inline_keyboard"]
        if sorted(a["type"] for a in media) != sorted(a["type"] for a in (attachments or [])):
            raise RuntimeError("Live media differs from stored tokens; edit cancelled")
        import json
        expected_count = len(json.loads(inline_buttons_json) if isinstance(inline_buttons_json, str) else inline_buttons_json)
        if not max_buttons or sum(len(row) for row in max_buttons) != expected_count:
            raise RuntimeError("Empty restored keyboard; edit cancelled")
        result = await max_api._request("PUT", f"messages?message_id={message_id}", json={
            "attachments": (attachments or []) + [{"type": "inline_keyboard", "payload": {"buttons": max_buttons}}],
        })
        if not result.get("success"):
            raise RuntimeError(f"MAX edit rejected: {result.get('error') or result.get('code')}")
        readback = await _read_max_body(max_api, message_id)
        actual = [a.get("payload", {}).get("buttons") for a in readback.get("attachments", []) if a.get("type") == "inline_keyboard"]
        if actual != [max_buttons] or readback.get("text") != live.get("text"):
            raise RuntimeError("MAX readback mismatch after button restore")
        if sorted(a["type"] for a in readback.get("attachments", []) if a.get("type") != "inline_keyboard") != sorted(a["type"] for a in media):
            raise RuntimeError("MAX media mismatch after button restore")
        return
    r = await max_api.edit_message(str(message_id), max_text, attachments=attachments, buttons=max_buttons)
    if not r.get("success"):
        raise RuntimeError(f"MAX edit rejected: {r.get('error') or r.get('code') or 'unknown error'}")
    print(f"[post_button_refresh] edit MAX msg {message_id}: {r.get('success', False)} (attachments={len(attachments or [])})")


async def _edit_tg(channel, message_id, inline_buttons_json):
    import aiohttp
    from ..config import settings
    from .messenger import build_reply_markup
    token = settings.TELEGRAM_BOT_TOKEN
    if not token or not channel.get("channel_id"):
        raise RuntimeError("Telegram bot or channel unavailable")
    reply_markup = build_reply_markup(inline_buttons_json) or {}
    url = f"{settings.TELEGRAM_API_URL}/bot{token}/editMessageReplyMarkup"
    payload = {
        "chat_id": channel["channel_id"],
        "message_id": int(message_id),
        "reply_markup": reply_markup,
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=payload) as resp:
            result = await resp.json()
            if not result.get("ok") and "message is not modified" not in result.get("description", "").lower():
                raise RuntimeError("Telegram keyboard update rejected")
    print(f"[post_button_refresh] edit TG msg {message_id}: done")


def stored_buttons(post):
    """Use legacy lead-magnet fields only when the inline keyboard is empty."""
    import json
    buttons = post.get("inline_buttons")
    parsed = json.loads(buttons) if isinstance(buttons, str) and buttons.strip() else buttons
    if parsed and not isinstance(parsed, list):
        raise ValueError("Stored keyboard is not a list")
    if parsed:
        restored = []
        for button in parsed:
            button = dict(button)
            if button.get("type", "url") in ("url", "link") and not button.get("url"):
                if str(button.get("text", "")).strip().casefold() == "комментарии":
                    button["type"] = "comments"
                elif post.get("lead_magnet_id"):
                    button.update(type="lead_magnet", lead_magnet_id=post["lead_magnet_id"])
            restored.append(button)
        return restored
    if post.get("lead_magnet_id"):
        return [{"type": "lead_magnet", "lead_magnet_id": post["lead_magnet_id"],
                 "text": post.get("lm_button_text") or "Получить бесплатно"}]
    return []


async def _read_max_body(api, message_id):
    result = await api._request("GET", f"messages/{message_id}")
    body = (result.get("data") or {}).get("body")
    if not result.get("success") or not isinstance(body, dict):
        raise RuntimeError("Cannot read MAX message for verification")
    return body
