"""MAX bot webhook handler + long-polling fallback.

Handles bot_started, message_created, bot_added, bot_removed, user_added events, account linking.
Uses chat_id from events for all message sending (user_id param unreliable in MAX API).
"""
import asyncio
import json
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional, Dict

from fastapi import APIRouter, Request, HTTPException

from ..config import settings
from ..database import fetch_one, fetch_all, execute, execute_returning_id

router = APIRouter()

_poll_task: Optional[asyncio.Task] = None


def _generate_tracking_code() -> str:
    return secrets.token_hex(8)


async def _get_user_dialog_chat_id(max_user_id: str) -> Optional[str]:
    """Get the stored dialog chat_id for a MAX user from DB (survives restarts)."""
    row = await fetch_one("SELECT max_dialog_chat_id FROM users WHERE max_user_id = $1", str(max_user_id))
    return row.get("max_dialog_chat_id") if row else None


async def _save_dialog_chat_id(max_user_id: str, chat_id: str):
    """Persist user's dialog chat_id to DB for future messaging."""
    try:
        result = await execute("UPDATE users SET max_dialog_chat_id = $1 WHERE max_user_id = $2", chat_id, str(max_user_id))
        print(f"[MAX Bot] Saved dialog_chat_id={chat_id} for user={max_user_id}")
    except Exception as e:
        print(f"[MAX Bot] Failed to save dialog chat_id: {e}")


async def _send_to_chat(max_api, chat_id: str, text: str, attachments=None, buttons=None):
    """Send message using chat_id. Log errors."""
    if not max_api or not chat_id:
        print(f"[MAX Bot] Cannot send: max_api={bool(max_api)}, chat_id={chat_id}")
        return
    result = await max_api.send_message(str(chat_id), text, attachments=attachments, buttons=buttons)
    if not result.get("success"):
        print(f"[MAX Bot] send_message failed for chat_id={chat_id}: {result.get('error')}")
    return result


async def _send_to_user_by_id(max_api, max_user_id: str, text: str, attachments=None, buttons=None):
    """Send message to user using their stored dialog chat_id from DB."""
    if not max_api or not max_user_id:
        return
    dialog_chat_id = await _get_user_dialog_chat_id(max_user_id)
    if dialog_chat_id:
        return await _send_to_chat(max_api, dialog_chat_id, text, attachments, buttons)
    # Last resort fallback - probably won't work but try
    result = await max_api.send_direct_message(str(max_user_id), text, attachments=attachments, buttons=buttons)
    if not result.get("success"):
        print(f"[MAX Bot] send_direct_message fallback failed for user_id={max_user_id}: {result.get('error')}")
    return result


async def _find_or_create_max_user(max_user_id: str, name: str = "", dialog_chat_id: str = ""):
    """Find or create MAX user, store dialog_chat_id, return user+token."""
    from ..middleware.auth import find_or_create_max_user
    result = await find_or_create_max_user(max_user_id, name, dialog_chat_id=dialog_chat_id)
    return result


# ---- Welcome video attachment (cached MAX upload token) ----
_WELCOME_VIDEO_CACHE: Dict[str, str] = {"token": ""}


async def _build_welcome_video_attachment(max_api):
    """Upload welcome.mp4 once, then reuse the token. None if file missing."""
    import os
    path = "/app/uploads/welcome_intro.mp4"
    if not os.path.exists(path):
        return None
    if not _WELCOME_VIDEO_CACHE.get("token"):
        try:
            res = await max_api.upload_file(path, file_type="video")
            if res.get("success"):
                _WELCOME_VIDEO_CACHE["token"] = res.get("data", {}).get("token", "")
            else:
                print(f"[MAX Bot] welcome video upload failed: {res.get('error')}")
                return None
        except Exception as e:
            print(f"[MAX Bot] welcome video upload exception: {e}")
            return None
    token = _WELCOME_VIDEO_CACHE.get("token")
    if not token:
        return None
    return [{"type": "video", "payload": {"token": token}}]


# ---- Lead magnet delivery ----

async def handle_lead_magnet(max_api, chat_id: str, max_user_id: str, username: str, first_name: str, code: str):
    # Strip lm_ prefix if present (deep links use ?start=lm_CODE)
    lm_code = code[3:] if code.startswith("lm_") else code
    lm = await fetch_one("""
        SELECT lm.*, c.title as channel_title, c.max_chat_id
        FROM lead_magnets lm JOIN channels c ON c.id = lm.channel_id
        WHERE lm.code = $1
    """, lm_code)
    if not lm:
        await _send_to_chat(max_api, chat_id, "Лид-магнит не найден или был удалён.")
        return

    await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)

    # Check subscription if required
    if lm.get("subscribers_only") and lm.get("max_chat_id"):
        try:
            is_member = await max_api.is_user_member(str(lm["max_chat_id"]), str(max_user_id))
        except Exception as e:
            print(f"[MAX Bot] Subscription check error: {e}")
            is_member = False
        if not is_member:
            channel_title = lm.get("channel_title") or "канал"
            # Get channel link for button
            channel_link = None
            try:
                ch_info = await max_api.get_chat(str(lm["max_chat_id"]))
                if ch_info.get("success"):
                    channel_link = ch_info.get("data", {}).get("link")
            except:
                pass
            btns = []
            if channel_link:
                btns.append([{"type": "link", "text": f"Подписаться на {channel_title}", "url": channel_link}])
            btns.append([{"type": "callback", "text": "✅ Я подписался", "payload": f"lm_{lm_code}"}])
            await _send_to_chat(max_api, chat_id,
                f"📢 Чтобы получить материал, сначала подпишитесь на канал **{channel_title}**.",
                buttons=btns)
            return

    from ..services.messenger import html_to_max_markdown, sanitize_html_for_telegram
    text = html_to_max_markdown(sanitize_html_for_telegram(lm.get("message_text") or f'📎 Ваш материал: "{lm.get("title", "")}"'))

    # Send file if available
    file_path = lm.get("file_path")
    file_type = lm.get("file_type")
    file_data = lm.get("file_data")
    cached_token = lm.get("max_file_token")
    lm_attach_type = lm.get("attach_type") or file_type
    attachments = None
    file_token = None
    print(f"[MAX Bot] Lead magnet file_path={file_path}, file_type={file_type}, attach_type={lm_attach_type}, cached_token={bool(cached_token)}, has_file_data={file_data is not None and len(file_data) > 0 if file_data else False}")

    # Use cached token if available
    if cached_token:
        type_map = {"photo": "image", "video": "video"}
        att_type = type_map.get(lm_attach_type, "file")
        attachments = [{"type": att_type, "payload": {"token": cached_token}}]
    elif file_path or file_data:
        # Need to upload file
        upload_path = None
        tmp_path = None
        if file_path:
            from ..services.file_storage import ensure_file
            upload_path = ensure_file(file_path, file_data)
            print(f"[MAX Bot] After ensure_file: upload_path={upload_path}")
        if not upload_path and file_data:
            # file_path missing or ensure_file failed — create temp file
            import tempfile, os as _os
            # Preserve original extension from file_path if available
            ext = _os.path.splitext(file_path)[1] if file_path else ""
            if not ext:
                ext = ".jpg" if lm_attach_type == "photo" else ".mp4" if lm_attach_type == "video" else ".bin"
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
                raw = file_data if isinstance(file_data, (bytes, bytearray, memoryview)) else bytes(file_data)
                tmp.write(raw)
                tmp_path = tmp.name
                upload_path = tmp_path
            print(f"[MAX Bot] Created temp file: {tmp_path}")

        if upload_path:
            try:
                upload_result = await max_api.upload_file(upload_path, file_type or "document")
                print(f"[MAX Bot] Upload result: {upload_result}")
                if upload_result.get("success"):
                    token_data = upload_result.get("data", {})
                    from ..services.messenger import _extract_max_file_token
                    file_token = _extract_max_file_token(token_data)
                    print(f"[MAX Bot] file_token={file_token}")
                    if file_token:
                        type_map = {"photo": "image", "video": "video"}
                        att_type = type_map.get(lm_attach_type, "file")
                        attachments = [{"type": att_type, "payload": {"token": file_token}}]
                        # Cache token for future use
                        try:
                            await execute("UPDATE lead_magnets SET max_file_token = $1 WHERE id = $2", file_token, lm["id"])
                        except Exception as e:
                            print(f"[MAX Bot] Failed to cache token: {e}")
                else:
                    print(f"[MAX Bot] Upload failed: {upload_result.get('error')}")
            except Exception as e:
                import traceback
                print(f"[MAX Bot] Failed to upload lead magnet file: {e}\n{traceback.format_exc()}")
            finally:
                if tmp_path:
                    import os
                    os.unlink(tmp_path)

    if (file_path or file_data or cached_token) and not attachments:
        await _send_to_chat(max_api, chat_id,
            "⚠️ Не удалось подготовить файл. Нажмите кнопку получения материала ещё раз позже.")
        return

    # Build "back to channel" button if enabled
    back_buttons = None
    if lm.get("show_back_button", True) and lm.get("max_chat_id"):
        try:
            ch_info = await max_api.get_chat(str(lm["max_chat_id"]))
            ch_link = ch_info.get("data", {}).get("link") if ch_info.get("success") else None
            if ch_link:
                back_buttons = [[{"type": "link", "text": "↩️ Вернуться в канал", "url": ch_link}]]
        except Exception:
            pass

    if attachments:
        # Кэшированный max_file_token может стать невалидным (MAX инвалидирует
        # через N дней). Пытаемся отправить, при ошибке — сбрасываем токен
        # и заново загружаем файл.
        send_result = await _send_to_chat(max_api, chat_id, text, attachments=attachments, buttons=back_buttons)
        need_retry = False
        if isinstance(send_result, dict) and not send_result.get("success", True):
            err = str(send_result.get("error") or "").lower()
            if "attach" in err or "token" in err or "invalid" in err or "not found" in err:
                need_retry = True
        if need_retry and cached_token:
            print(f"[MAX Bot] LM #{lm['id']}: cached token invalid → retry with fresh upload")
            await execute("UPDATE lead_magnets SET max_file_token = NULL WHERE id = $1", lm["id"])
            # Заново заходим в блок upload без cached-ветки
            attachments2 = None
            if file_path or file_data:
                from ..services.file_storage import ensure_file
                upload_path = ensure_file(file_path, file_data)
                retry_tmp_path = None
                if not upload_path and file_data:
                    import tempfile, os as _os
                    ext = _os.path.splitext(file_path)[1] if file_path else ""
                    if not ext:
                        ext = ".jpg" if lm_attach_type == "photo" else ".mp4" if lm_attach_type == "video" else ".bin"
                    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
                        raw = file_data if isinstance(file_data, (bytes, bytearray, memoryview)) else bytes(file_data)
                        tmp.write(raw)
                        upload_path = tmp.name
                        retry_tmp_path = tmp.name
                if upload_path:
                    try:
                        u = await max_api.upload_file(upload_path, file_type or "document")
                        if u.get("success"):
                            from ..services.messenger import _extract_max_file_token
                            new_token = _extract_max_file_token(u.get("data", {}))
                            if new_token:
                                type_map = {"photo": "image", "video": "video"}
                                att_type = type_map.get(lm_attach_type, "file")
                                attachments2 = [{"type": att_type, "payload": {"token": new_token}}]
                                await execute("UPDATE lead_magnets SET max_file_token = $1 WHERE id = $2", new_token, lm["id"])
                    except Exception as e:
                        print(f"[MAX Bot] LM #{lm['id']} retry upload failed: {e}")
                    finally:
                        if retry_tmp_path:
                            import os
                            os.unlink(retry_tmp_path)
            if attachments2:
                send_result = await _send_to_chat(max_api, chat_id, text, attachments=attachments2, buttons=back_buttons)
            else:
                await _send_to_chat(max_api, chat_id, "⚠️ Не удалось прикрепить файл. Повторите получение позже.", buttons=back_buttons)
                return
    elif text:
        send_result = await _send_to_chat(max_api, chat_id, text, buttons=back_buttons)
    else:
        await _send_to_chat(max_api, chat_id, "Материал пока не загружен. Попробуйте позже.")
        return

    if not isinstance(send_result, dict) or not send_result.get("success"):
        return

    existing = await fetch_one("SELECT id FROM leads WHERE lead_magnet_id = $1 AND max_user_id = $2", lm["id"], max_user_id)
    if existing:
        lead_id = existing["id"]
    else:
        lead_id = await execute_returning_id(
            "INSERT INTO leads (lead_magnet_id, telegram_id, max_user_id, username, first_name, platform) VALUES ($1, NULL, $2, $3, $4, 'max') ON CONFLICT DO NOTHING RETURNING id",
            lm["id"], max_user_id, username, first_name,
        )
    # Repeated downloads must not erase sent steps or restart the funnel.
    if lead_id and not existing:
        from ..services.funnel_processor import schedule_funnel_for_lead
        await schedule_funnel_for_lead(lead_id, lm["id"], max_user_id=max_user_id, platform="max")




# ---- Giveaway participation ----

async def handle_giveaway(max_api, chat_id: str, max_user_id: str, username: str, first_name: str, code: str):
    gw = await fetch_one("""
        SELECT g.id, g.channel_id, g.title, g.status, g.deep_link_code, g.participant_count,
               c.title as channel_title
        FROM giveaways g JOIN channels c ON c.id = g.channel_id
        WHERE g.deep_link_code = $1
    """, code)
    if not gw:
        await _send_to_chat(max_api, chat_id, "Розыгрыш не найден.")
        return
    if gw.get("status") == "finished":
        await _send_to_chat(max_api, chat_id, "Этот розыгрыш уже завершён.")
        return
    if gw.get("status") == "draft":
        await _send_to_chat(max_api, chat_id, "Розыгрыш ещё не начался.")
        return

    existing = await fetch_one(
        "SELECT id, participant_number FROM giveaway_participants WHERE giveaway_id = $1 AND max_user_id = $2",
        gw["id"], str(max_user_id),
    )
    if existing:
        await _send_to_chat(max_api, chat_id, f"Вы уже участвуете! 🎟 Ваш номер: #{existing['participant_number']}")
        return

    count = await fetch_one("SELECT COUNT(*) as cnt FROM giveaway_participants WHERE giveaway_id = $1", gw["id"])
    num = (count["cnt"] if count else 0) + 1
    try:
        await execute(
            "INSERT INTO giveaway_participants (giveaway_id, max_user_id, username, first_name, participant_number, platform) VALUES ($1,$2,$3,$4,$5,'max') ON CONFLICT DO NOTHING",
            gw["id"], str(max_user_id), username or "", first_name or "", num,
        )
    except Exception as e:
        print(f"[MAX Bot] handle_giveaway INSERT failed: {e}")
        await _send_to_chat(max_api, chat_id, "⚠️ Не удалось зарегистрировать участие. Попробуйте ещё раз.")
        return

    # Update participants count
    try:
        await execute(
            "UPDATE giveaways SET participant_count = (SELECT COUNT(*) FROM giveaway_participants WHERE giveaway_id = $1) WHERE id = $1",
            gw["id"],
        )
    except Exception:
        pass

    await _send_to_chat(max_api, chat_id, f"🎉 Вы участвуете в розыгрыше «{gw.get('title', '')}»!\n\n🎟 Ваш номер: #{num}")


# ---- Extract chat_id from different event types ----

def _get_chat_id(body: dict) -> Optional[str]:
    """Extract chat_id from a MAX update body — try ALL known locations."""
    # Direct field
    chat_id = body.get("chat_id")
    if chat_id:
        return str(chat_id)
    # Nested chat object
    chat = body.get("chat", {})
    if chat.get("chat_id"):
        return str(chat["chat_id"])
    # Message recipient
    message = body.get("message", {})
    recipient = message.get("recipient", {})
    if recipient.get("chat_id"):
        return str(recipient["chat_id"])
    # Message-level chat_id
    if message.get("chat_id"):
        return str(message["chat_id"])
    # Sender — some events put it in sender
    sender = message.get("sender", {})
    # user_id as fallback for dialog chats (create dialog via API)
    user_id = body.get("user", {}).get("user_id")
    if user_id:
        # For bot_started, MAX should send chat_id but sometimes doesn't
        # Try to look up stored dialog chat_id
        pass  # Will be handled by caller
    return None


# ---- Bot command handlers ----

async def _handle_staff_invite(max_api, chat_id: str, max_user_id: str, first_name: str, invite_token: str):
    """Accept staff invite via MAX bot."""
    from datetime import datetime

    invite = await fetch_one(
        """SELECT si.*, c.title as channel_title, c.tracking_code
           FROM staff_invites si JOIN channels c ON c.id = si.channel_id
           WHERE si.token = $1""",
        invite_token,
    )
    if not invite:
        await _send_to_chat(max_api, chat_id, "Приглашение не найдено или ссылка некорректна.")
        return
    if invite.get("accepted"):
        await _send_to_chat(max_api, chat_id, "Это приглашение уже было принято.")
        return
    if invite.get("expires_at") and invite["expires_at"] < datetime.utcnow():
        await _send_to_chat(max_api, chat_id, "Приглашение истекло.")
        return

    # Find or create user
    user = await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "Ошибка создания пользователя.")
        return

    user_id = user["id"]

    if invite["invited_by"] == user_id:
        await _send_to_chat(max_api, chat_id, "Вы не можете принять собственное приглашение.")
        return

    # Check if already staff
    existing = await fetch_one(
        "SELECT id FROM channel_staff WHERE channel_id = $1 AND user_id = $2",
        invite["channel_id"], user_id,
    )
    if existing:
        await _send_to_chat(max_api, chat_id, f"Вы уже являетесь сотрудником канала «{invite['channel_title']}».")
        return

    # Add as staff
    await execute_returning_id(
        "INSERT INTO channel_staff (channel_id, user_id, role) VALUES ($1, $2, $3) RETURNING id",
        invite["channel_id"], user_id, invite["role"],
    )

    # Mark invite as accepted
    await execute(
        "UPDATE staff_invites SET accepted = true, accepted_by = $1, accepted_at = NOW() WHERE id = $2",
        user_id, invite["id"],
    )

    from ..routes.billing import STAFF_ROLES
    role_name = STAFF_ROLES.get(invite["role"], {}).get("name", invite["role"])

    await _send_to_chat(max_api, chat_id,
        f"Вы приняли приглашение!\n\n"
        f"Канал: **{invite['channel_title']}**\n"
        f"Роль: **{role_name}**\n\n"
        f"Теперь вы можете управлять каналом в личном кабинете.",
        buttons=[[{"type": "link", "text": "Открыть кабинет", "url": f"{settings.APP_URL}"}]])


async def handle_paid_chat_max(max_api, chat_id: str, max_user_id: str, tracking_code: str):
    """Show paid chat info in MAX bot."""
    from ..database import fetch_one, fetch_all

    channel = await fetch_one("SELECT * FROM channels WHERE tracking_code = $1", tracking_code)
    if not channel:
        await _send_to_chat(max_api, chat_id, "Канал не найден.")
        return

    notif = await fetch_one(
        "SELECT message_text, file_path, file_type, file_data FROM paid_chat_notifications WHERE channel_id = $1 AND event_type = 'before_subscribe' AND is_active = 1",
        channel["id"],
    )
    plans = await fetch_all(
        "SELECT id, plan_type, duration_days, price, currency, title, description FROM paid_chat_plans WHERE channel_id = $1 AND is_active = 1 ORDER BY sort_order, price",
        channel["id"],
    )

    lines = []
    channel_title = channel.get("title", "")
    if channel_title:
        lines.append(f"**{channel_title}**\n")
    if notif and notif.get("message_text"):
        lines.append(notif["message_text"])
        lines.append("")
    if plans:
        lines.append("**Тарифы:**")
        for p in plans:
            price_str = f"{int(p['price']) if p['price'] == int(p['price']) else p['price']} {p.get('currency', 'RUB')}"
            name = p.get("title") or (
                "Разовая оплата" if p["plan_type"] == "one_time"
                else f"Подписка на {p['duration_days']} дн."
            )
            lines.append(f"  {name} — **{price_str}**")
            if p.get("description"):
                lines.append(f"  _{p['description']}_")
    else:
        lines.append("Тарифы пока не настроены.")

    text = "\n".join(lines)

    # Show info with image if attached
    attachments = None
    if notif and notif.get("file_path"):
        from ..services.file_storage import ensure_file
        file_path = ensure_file(notif.get("file_path"), notif.get("file_data"))
        if file_path:
            upload_result = await max_api.upload_file(file_path, notif.get("file_type") or "photo")
            if upload_result.get("success"):
                from ..services.messenger import _extract_max_file_token
                file_token = _extract_max_file_token(upload_result.get("data", {}))
                if file_token:
                    attach_type = "image" if (notif.get("file_type") or "").startswith("image") else "file"
                    attachments = [{"type": attach_type, "payload": {"token": file_token}}]

    await _send_to_chat(max_api, chat_id, text, attachments=attachments)

    # Start payment data collection conversation
    if plans:
        # Auto-select if only one plan/chat
        chats = await fetch_all(
            "SELECT id, title FROM paid_chats WHERE channel_id = $1 AND is_active = 1 ORDER BY created_at", channel["id"]
        )
        selected_plan = plans[0] if len(plans) == 1 else None
        selected_chat = chats[0] if len(chats) == 1 else None

        _conversation_state[max_user_id] = {
            "action": "paid_chat_pay",
            "step": "phone" if (selected_plan and selected_chat) else ("select_plan" if len(plans) > 1 else "select_chat"),
            "tracking_code": tracking_code,
            "channel_id": channel["id"],
            "plans": plans,
            "chats": chats,
            "selected_plan": selected_plan,
            "selected_chat": selected_chat,
            "max_user_id": max_user_id,
            "phone": None,
            "email": None,
            "name": (await fetch_one("SELECT first_name FROM users WHERE max_user_id = $1", str(max_user_id)) or {}).get("first_name", ""),
            "privacy_policy_url": channel.get("privacy_policy_url", ""),
        }

        state = _conversation_state[max_user_id]
        if state["step"] == "select_plan":
            lines = ["Выберите тариф:\n"]
            for i, p in enumerate(plans, 1):
                price = f"{int(p['price']) if p['price'] == int(p['price']) else p['price']} RUB"
                name = p.get("title") or f"Тариф #{i}"
                lines.append(f"{i}. {name} — {price}")
            lines.append("\nВведите номер:")
            await _send_to_chat(max_api, chat_id, "\n".join(lines))
        elif state["step"] == "select_chat":
            lines = ["Выберите чат:\n"]
            for i, c in enumerate(chats, 1):
                lines.append(f"{i}. {c.get('title', c['id'])}")
            lines.append("\nВведите номер:")
            await _send_to_chat(max_api, chat_id, "\n".join(lines))
        else:
            policy = channel.get("privacy_policy_url", "")
            if policy:
                await _send_to_chat(max_api, chat_id,
                    f"Перед отправкой данных вы соглашаетесь с [политикой конфиденциальности]({policy}).\n\n📱 Введите ваш номер телефона для оплаты:")
            else:
                await _send_to_chat(max_api, chat_id, "📱 Введите ваш номер телефона для оплаты:")


def _build_channel_url_for_link(link: dict) -> Optional[str]:
    """Resolve the user-facing channel URL for a tracking_links row joined with channels."""
    join_link = link.get("join_link")
    max_chat_id = link.get("max_chat_id")
    channel_username = link.get("channel_username")
    if join_link:
        return join_link
    if max_chat_id:
        return max_chat_id if max_chat_id.startswith("http") else f"https://max.ru/chats/{max_chat_id}"
    if channel_username:
        return f"https://max.ru/chats/{channel_username}"
    return None


async def _handle_visit_link(max_api, chat_id: str, max_user_id: str, first_name: str, visit_token: str):
    """Handle bot deep link minted by the public /subscribe/{code} page.

    Stamps max_user_id onto the existing visit so the eventual chat_member event
    can be attributed back to it. Then sends the channel invite.
    """
    visit = await fetch_one(
        """SELECT v.*, c.username as channel_username, c.max_chat_id, c.join_link,
                  c.title as channel_title
             FROM visits v JOIN channels c ON c.id = v.channel_id
            WHERE v.visit_token = $1""",
        visit_token,
    )
    if not visit:
        await _send_to_chat(max_api, chat_id, "Ссылка не найдена или устарела.")
        return

    # The sender id comes from the verified MAX webhook, so it is valid
    # attribution evidence. Refuse token reuse by a different account.
    try:
        if visit.get("max_user_id") and str(visit["max_user_id"]) != str(max_user_id):
            await _send_to_chat(max_api, chat_id, "Эта ссылка уже привязана к другому пользователю.")
            return
        await execute(
            """UPDATE visits
                  SET max_user_id = $1,
                      identity_verified_at = COALESCE(identity_verified_at, NOW()),
                      identity_source = COALESCE(identity_source, 'max_webhook')
                WHERE id = $2""",
            str(max_user_id), visit["id"],
        )
        print(f"[track] visit {visit['id']} linked to user {max_user_id}")
    except Exception as e:
        print(f"[MAX Bot] visit link stamp failed: {e}")

    channel_url = _build_channel_url_for_link({
        "join_link": visit.get("join_link"),
        "max_chat_id": visit.get("max_chat_id"),
        "channel_username": visit.get("channel_username"),
    })
    title = visit.get("channel_title", "Канал")
    if channel_url:
        await _send_to_chat(
            max_api, chat_id,
            f"👉 **{title}**\n\nПодпишитесь на канал:",
            buttons=[[{"type": "link", "text": "Перейти в канал", "url": channel_url}]],
        )
    else:
        await _send_to_chat(max_api, chat_id, "Канал не найден.")


async def _handle_go_link(max_api, chat_id: str, max_user_id: str, first_name: str, short_code: str):
    """Handle seamless tracking link: record click+visit, redirect user to channel."""
    link = await fetch_one("""
        SELECT tl.*, c.tracking_code, c.channel_id as ch_channel_id, c.platform,
               c.username as channel_username, c.max_chat_id, c.join_link, c.title as channel_title
        FROM tracking_links tl JOIN channels c ON c.id = tl.channel_id
        WHERE tl.short_code = $1
    """, short_code)
    if not link:
        await _send_to_chat(max_api, chat_id, "Ссылка не найдена.")
        return

    # Record click
    await execute("UPDATE tracking_links SET clicks = clicks + 1 WHERE id = $1", link["id"])
    await execute("INSERT INTO clicks (link_id, ip_address, user_agent) VALUES ($1, $2, $3)",
                  link["id"], "max-bot", f"max-user:{max_user_id}")

    # Record visit
    visit_id = await execute_returning_id(
        """INSERT INTO visits (tracking_link_id, channel_id, max_user_id, platform,
            utm_source, utm_medium, utm_campaign, utm_content, utm_term,
            identity_verified_at, identity_source)
           VALUES ($1,$2,$3,'max',$4,$5,$6,$7,$8,NOW(),'max_webhook') RETURNING id""",
        link["id"], link["channel_id"], max_user_id,
        link.get("utm_source"), link.get("utm_medium"), link.get("utm_campaign"),
        link.get("utm_content"), link.get("utm_term"),
    )

    # Build channel URL
    join_link = link.get("join_link")
    max_chat_id = link.get("max_chat_id")
    channel_username = link.get("channel_username")

    if join_link:
        channel_url = join_link
    elif max_chat_id:
        channel_url = max_chat_id if max_chat_id.startswith("http") else f"https://max.ru/chats/{max_chat_id}"
    elif channel_username:
        channel_url = f"https://max.ru/chats/{channel_username}"
    else:
        channel_url = None

    if channel_url:
        await _send_to_chat(max_api, chat_id,
            f"👉 **{link.get('channel_title', 'Канал')}**\n\nПодпишитесь на канал:",
            buttons=[[{"type": "link", "text": "Перейти в канал", "url": channel_url}]])
    else:
        await _send_to_chat(max_api, chat_id, "Канал не найден.")

    print(f"[MAX Bot] go_link: code={short_code}, visit={visit_id}, user={max_user_id}")


async def _cmd_start(max_api, chat_id: str, max_user_id: str, first_name: str, payload: str = ""):
    """Handle /start command with optional payload."""
    if payload.startswith("lm_"):
        await handle_lead_magnet(max_api, chat_id, max_user_id, "", first_name, payload)
        return
    if payload.startswith("shoporder_"):
        order_num = payload.replace("shoporder_", "")
        order = await fetch_one(
            "SELECT o.*, c.tracking_code FROM shop_orders o JOIN channels c ON c.id = o.channel_id WHERE o.order_number = $1",
            order_num)
        if order:
            # Привязываем max_user_id клиента к заказу — чтобы дальше шли уведомления
            try:
                cur_uid = (order.get("user_identifier") or "")
                if not cur_uid or cur_uid.startswith("anon_"):
                    await execute(
                        "UPDATE shop_orders SET user_identifier = $1 WHERE id = $2",
                        str(max_user_id), order["id"])
                    print(f"[Shop] Linked client max_user_id={max_user_id} to order {order_num}")
            except Exception as e:
                print(f"[Shop] Link client to order error: {e}")
            items = await fetch_all("SELECT product_name, quantity, price FROM shop_order_items WHERE order_id = $1", order["id"])
            lines = [f"**Заказ {order_num}**\n"]
            for it in items:
                lines.append(f"  {it['product_name']} x{it['quantity']} - {float(it['price']) * it['quantity']:.0f} RUB")
            lines.append(f"\nИтого: **{float(order['total']):.0f} RUB**")

            shop_s = await fetch_one("SELECT manager_user_id, manager_contact_url FROM shop_settings WHERE channel_id = $1", order["channel_id"])
            mgr_link = (shop_s.get("manager_contact_url") or "") if shop_s else ""
            mgr_label = "Связаться с менеджером"
            # Fallback: contact link владельца канала
            if not mgr_link:
                try:
                    ch_row = await fetch_one(
                        """SELECT u.username, u.max_user_id, u.first_name
                           FROM channels c LEFT JOIN users u ON u.id = COALESCE(c.owner_id, c.user_id)
                           WHERE c.id = $1""", order["channel_id"])
                    if ch_row:
                        if ch_row.get("username"):
                            uname = ch_row["username"].lstrip("@")
                            mgr_link = f"https://max.ru/{uname}"
                        elif ch_row.get("max_user_id"):
                            mgr_link = f"https://max.ru/u/{ch_row['max_user_id']}"
                        if mgr_link and ch_row.get("first_name"):
                            mgr_label = f"Написать {ch_row['first_name']}"
                except Exception as e:
                    print(f"[Shop] Owner fallback link error: {e}")

            # Генерируем свежий payment_url если есть платёжная система и заказ не оплачен
            pay_url = None
            if order.get("payment_status") != "paid" and float(order.get("total") or 0) > 0:
                try:
                    from ..services.payment_gateway import get_active_provider, generate_order_id, init_payment
                    ps = await get_active_provider(order["channel_id"], "shop")
                    if ps:
                        creds = ps.get("credentials", {})
                        if isinstance(creds, str):
                            import json as _json
                            creds = _json.loads(creds)
                        new_payment_order_id = generate_order_id("shop", order["channel_id"])
                        await execute(
                            "UPDATE shop_orders SET payment_order_id = $1, payment_status = 'pending' WHERE id = $2",
                            new_payment_order_id, order["id"],
                        )
                        pay_url = await init_payment(
                            section="shop", provider=ps["provider"], creds=creds,
                            order_id=new_payment_order_id, amount=float(order["total"]),
                            description=f"Заказ {order_num}", app_url=settings.APP_URL.rstrip("/"),
                            phone=order.get("client_phone", ""), email=order.get("client_email", ""),
                        )
                except Exception as e:
                    print(f"[Shop] Payment init for order {order_num} failed: {e}")

            if pay_url:
                lines.append("\nОплатите заказ или свяжитесь с менеджером.")
            else:
                lines.append("\nСвяжитесь с менеджером для оплаты.")

            btns = []
            if pay_url:
                btns.append([{"type": "link", "text": f"💳 Оплатить {float(order['total']):.0f} ₽", "url": pay_url}])
            if mgr_link:
                btns.append([{"type": "link", "text": mgr_label, "url": mgr_link}])
            await _send_to_chat(max_api, chat_id, "\n".join(lines), buttons=btns if btns else None)
            # Notify manager
            if shop_s and shop_s.get("manager_user_id"):
                try:
                    from ..services.messenger import send_to_user
                    mgr_user = await fetch_one("SELECT max_user_id FROM users WHERE id = $1", shop_s["manager_user_id"])
                    if mgr_user and mgr_user.get("max_user_id"):
                        admin_text = f"**Новый заказ {order_num}**\n\nКлиент: {order.get('client_name', '')} {order.get('client_phone', '')}\n" + "\n".join(lines[1:])
                        await send_to_user(mgr_user["max_user_id"], "max", admin_text)
                except Exception as e:
                    print(f"[Shop] Manager notification error: {e}")
        else:
            await _send_to_chat(max_api, chat_id, "Заказ не найден.")
        return
    if payload.startswith("shop_"):
        tracking_code = payload.replace("shop_", "")
        app_url = settings.APP_URL
        await _send_to_chat(max_api, chat_id,
            f"🛍 Откройте каталог:",
            buttons=[[{"type": "link", "text": "🛍 Открыть каталог", "url": f"{app_url}/shop.html?code=shop_{tracking_code}"}]])
        return
    if payload.startswith("poll_"):
        poll_id = payload[5:]
        app_url = settings.APP_URL.rstrip("/")
        await _send_to_chat(max_api, chat_id,
            "📊 Открыть опрос:",
            buttons=[[{"type": "link", "text": "📊 Пройти опрос", "url": f"{app_url}/polls-app/poll_{poll_id}"}]])
        return
    if payload.startswith("gw_"):
        await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)
        await handle_giveaway(max_api, chat_id, max_user_id, "", first_name, payload)
        return
    if payload.startswith("paid_"):
        await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)
        await handle_paid_chat_max(max_api, chat_id, max_user_id, payload[5:])
        return
    if payload.startswith("invite_"):
        await _handle_staff_invite(max_api, chat_id, max_user_id, first_name, payload[7:])
        return
    if payload.startswith("go_"):
        await _handle_go_link(max_api, chat_id, max_user_id, first_name, payload[3:])
        return
    if payload.startswith("v_"):
        await _handle_visit_link(max_api, chat_id, max_user_id, first_name, payload[2:])
        return

    result = await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)
    token = result["token"]

    # Реферальная регистрация через deep link: start=auth_ref_CODE
    referrer_line = ""
    if payload == "open_cabinet":
        # Юзер тапнул «Приложение» в боте на URL без WebApp контекста.
        # Мы редиректнули его в чат с ботом через deep-link. Здесь
        # генерируем одноразовый JWT и шлём кнопку «Войти в кабинет».
        from ..middleware.auth import create_jwt
        u = await fetch_one(
            "SELECT id, first_name FROM users WHERE max_user_id = $1", max_user_id,
        )
        if not u:
            # Юзер не зареган — создаём и продолжаем
            from ..middleware.auth import find_or_create_max_user
            created = await find_or_create_max_user(max_user_id, first_name)
            uid = created["user"]["id"]
        else:
            uid = u["id"]
        jwt_token = create_jwt(uid)
        login_url = f"{settings.APP_URL.rstrip('/')}/login?token={jwt_token}"
        await _send_to_chat(
            max_api, chat_id,
            f"👋 Привет, {first_name or 'друг'}!\n\nНажмите кнопку ниже — откроется ваш личный кабинет.",
            buttons=[{"type": "link", "text": "Открыть кабинет →", "url": login_url}],
        )
        return

    if payload.startswith("auth_ref_"):
        ref_code = payload[9:]
        if ref_code:
            try:
                user = await fetch_one("SELECT id, referred_by FROM users WHERE max_user_id = $1", max_user_id)
                print(f"[Referral] Deep link: ref_code={ref_code}, user={user['id'] if user else None}, max_user_id={max_user_id}")
                if user:
                    ref_link = await fetch_one("SELECT id, user_id FROM referral_links WHERE code = $1", ref_code)
                    print(f"[Referral] ref_link={ref_link}, self_ref={ref_link['user_id'] == user['id'] if ref_link else 'N/A'}")
                    if ref_link and ref_link["user_id"] != user["id"]:
                        # Проверяем что пользователь ещё не привязан к кому-то
                        already_referred = user.get("referred_by") is not None
                        existing = await fetch_one(
                            "SELECT id FROM referral_signups WHERE referred_user_id = $1", user["id"]
                        )
                        print(f"[Referral] already_referred={already_referred}, existing_signup={existing is not None}")
                        if not existing and not already_referred:
                            await execute(
                                """INSERT INTO referral_signups (referral_link_id, referrer_user_id, referred_user_id)
                                   VALUES ($1, $2, $3)""",
                                ref_link["id"], ref_link["user_id"], user["id"],
                            )
                            await execute(
                                "UPDATE users SET referred_by = $1 WHERE id = $2",
                                ref_link["user_id"], user["id"],
                            )
                            print(f"[Referral] User {user['id']} registered via bot deep link ref code {ref_code}")
                            referrer = await fetch_one("SELECT first_name, username FROM users WHERE id = $1", ref_link["user_id"])
                            if referrer:
                                name = referrer.get("first_name") or referrer.get("username") or "пользователь"
                                referrer_line = f"🤝 Вас пригласил **{name}**\n\n"
                        elif not existing and already_referred:
                            print(f"[Referral] User {user['id']} already has referred_by={user['referred_by']}, skipping")
            except Exception as e:
                print(f"[Referral] Error registering via deep link: {e}")
                import traceback
                traceback.print_exc()

    login_url = f"{settings.APP_URL}/login?token={token}"

    welcome_text = (
        f"{referrer_line}👋 Добро пожаловать в сервисе MAX Маркетинг\n\n"
        f"📌 **Как подключить канал:**\n"
        f"1. Откройте ваш канал → Настройки → Подписчики\n"
        f"2. Добавьте ПКРеклама в подписчики канала\n"
        f"3. Затем, добавьте меня администратором канала\n"
        f"4. Канал появятся в личном кабинете автоматически\n\n"
        f"🔗 Личный кабинет: {login_url}"
    )
    welcome_buttons = [[{"type": "link", "text": "🔑 Открыть личный кабинет", "url": login_url}]]
    welcome_attachments = await _build_welcome_video_attachment(max_api)
    await _send_to_chat(
        max_api, chat_id, welcome_text,
        attachments=welcome_attachments,
        buttons=welcome_buttons,
    )

    # Если у пользователя ещё нет каналов — отправляем подробную инструкцию
    try:
        user_row = result.get("user") if isinstance(result, dict) else None
        user_id_for_check = user_row.get("id") if user_row else None
        if user_id_for_check:
            has_channel = await fetch_one(
                "SELECT id FROM channels WHERE user_id = $1 AND deleted_at IS NULL LIMIT 1",
                user_id_for_check,
            )
            if not has_channel:
                guide_url = f"{settings.APP_URL.rstrip('/')}/blog/kak-podklyuchit-bota-administratorom-v-max-kanale"
                # MAX не рендерит <a href> в тексте — даём чистую ссылку
                # отдельной строкой + кнопку «Открыть инструкцию».
                guide_text = (
                    "👀 Видим, вы ещё не подключили свой канал к сервису MAX Маркетинг.\n\n"
                    "Подключение займёт 1 минуту — мы подготовили подробную инструкцию "
                    "с шагами для телефона и компьютера.\n\n"
                    "📖 Как подключить бота администратором в MAX-канале:\n"
                    f"{guide_url}"
                )
                await _send_to_chat(
                    max_api, chat_id, guide_text,
                    buttons=[
                        [{"type": "link", "text": "📖 Открыть инструкцию", "url": guide_url}],
                        [{"type": "link", "text": "🔑 Личный кабинет", "url": login_url}],
                    ],
                )
    except Exception as e:
        print(f"[MAX Bot] no-channel guide error: {e}")


async def _cmd_channels(max_api, chat_id: str, max_user_id: str):
    """List user's channels."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "⚠️ Сначала напишите /start для регистрации.")
        return

    channels = await fetch_all(
        "SELECT id, title, tracking_code, is_active, platform FROM channels WHERE user_id = $1 ORDER BY created_at DESC",
        user["id"],
    )
    if not channels:
        await _send_to_chat(max_api, chat_id,
            "📭 У вас пока нет подключенных каналов.\n\n"
            f"Чтобы подключить канал:\n"
            f"Откройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
        return

    lines = ["📺 **Ваши каналы:**\n"]
    for ch in channels:
        status = "✅" if ch["is_active"] else "❌"
        platform_icon = "📱" if ch["platform"] == "max" else "✈️"
        lines.append(f"{status} {platform_icon} **{ch['title']}**")
        lines.append(f"   Код: `{ch['tracking_code']}`")
    await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_links(max_api, chat_id: str, max_user_id: str):
    """List user's tracking links."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "⚠️ Сначала напишите /start для регистрации.")
        return

    links = await fetch_all("""
        SELECT tl.name, tl.short_code, tl.clicks, tl.is_paused, c.title as channel_title
        FROM tracking_links tl JOIN channels c ON c.id = tl.channel_id
        WHERE c.user_id = $1 ORDER BY tl.created_at DESC LIMIT 20
    """, user["id"])

    if not links:
        await _send_to_chat(max_api, chat_id,
            "📭 У вас пока нет ссылок отслеживания.\n\nСоздайте их в личном кабинете.")
        return

    lines = ["🔗 **Ваши ссылки:**\n"]
    app_url = settings.APP_URL
    for lnk in links:
        status = "⏸" if lnk["is_paused"] else "▶️"
        lines.append(f"{status} **{lnk['name'] or lnk['short_code']}** ({lnk['channel_title']})")
        lines.append(f"   {app_url}/go/{lnk['short_code']} — {lnk['clicks']} кликов")
    await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_giveaways(max_api, chat_id: str, max_user_id: str):
    """List user's giveaways."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "⚠️ Сначала напишите /start для регистрации.")
        return

    giveaways = await fetch_all("""
        SELECT g.title, g.status, g.participant_count, c.title as channel_title
        FROM giveaways g JOIN channels c ON c.id = g.channel_id
        WHERE c.user_id = $1 ORDER BY g.created_at DESC LIMIT 10
    """, user["id"])

    if not giveaways:
        await _send_to_chat(max_api, chat_id,
            "📭 У вас пока нет розыгрышей.\n\nСоздайте их в личном кабинете.")
        return

    status_map = {"draft": "📝", "active": "🎉", "finished": "🏆"}
    lines = ["🎁 **Ваши розыгрыши:**\n"]
    for gw in giveaways:
        icon = status_map.get(gw["status"], "❓")
        lines.append(f"{icon} **{gw['title']}** ({gw['channel_title']})")
        lines.append(f"   Статус: {gw['status']} | Участников: {gw['participant_count'] or 0}")
    await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_pins(max_api, chat_id: str, max_user_id: str):
    """List user's pin posts and lead magnets."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "⚠️ Сначала напишите /start для регистрации.")
        return

    pins = await fetch_all("""
        SELECT pp.title, pp.status, c.title as channel_title
        FROM pin_posts pp JOIN channels c ON c.id = pp.channel_id
        WHERE c.user_id = $1 ORDER BY pp.created_at DESC LIMIT 10
    """, user["id"])

    lms = await fetch_all("""
        SELECT lm.title, lm.code, c.title as channel_title,
               (SELECT COUNT(*) FROM leads WHERE lead_magnet_id = lm.id) as lead_count
        FROM lead_magnets lm JOIN channels c ON c.id = lm.channel_id
        WHERE c.user_id = $1 ORDER BY lm.created_at DESC LIMIT 10
    """, user["id"])

    lines = []
    if lms:
        lines.append("🧲 **Лид-магниты:**\n")
        for lm in lms:
            lines.append(f"📎 **{lm['title']}** ({lm['channel_title']})")
            lines.append(f"   Код: `{lm['code']}` | Лидов: {lm['lead_count']}")

    if pins:
        if lines:
            lines.append("")
        lines.append("📌 **Закрепы:**\n")
        status_map = {"draft": "📝", "published": "✅", "unpinned": "❌"}
        for p in pins:
            icon = status_map.get(p["status"], "❓")
            lines.append(f"{icon} **{p['title']}** ({p['channel_title']})")

    if not lines:
        await _send_to_chat(max_api, chat_id,
            "📭 У вас пока нет закрепов и лид-магнитов.\n\nСоздайте их в личном кабинете.")
    else:
        await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_stats(max_api, chat_id: str, max_user_id: str):
    """Show user stats summary."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        await _send_to_chat(max_api, chat_id, "⚠️ Сначала напишите /start для регистрации.")
        return

    visits = await fetch_one(
        "SELECT COUNT(*) as count FROM visits v JOIN channels c ON c.id = v.channel_id WHERE c.user_id = $1", user["id"])
    subs = await fetch_one(
        "SELECT COUNT(*) as count FROM subscriptions s JOIN channels c ON c.id = s.channel_id WHERE c.user_id = $1", user["id"])
    leads = await fetch_one(
        "SELECT COUNT(*) as count FROM leads l JOIN lead_magnets lm ON lm.id = l.lead_magnet_id JOIN channels c ON c.id = lm.channel_id WHERE c.user_id = $1", user["id"])
    channels = await fetch_one(
        "SELECT COUNT(*) as count FROM channels WHERE user_id = $1 AND is_active = 1", user["id"])

    v = visits["count"] if visits else 0
    s = subs["count"] if subs else 0
    l = leads["count"] if leads else 0
    ch = channels["count"] if channels else 0
    conv = f"{(s/v*100):.1f}%" if v > 0 else "—"

    await _send_to_chat(max_api, chat_id,
        f"📊 **Статистика:**\n\n"
        f"📺 Каналов: {ch}\n"
        f"👁 Визитов: {v}\n"
        f"👤 Подписчиков: {s}\n"
        f"🧲 Лидов: {l}\n"
        f"📈 Конверсия: {conv}")


async def _cmd_check(max_api, chat_id: str, max_user_id: str, first_name: str):
    """Check and activate inactive MAX channels."""
    result = await _find_or_create_max_user(max_user_id, first_name)
    user = result["user"]
    inactive = await fetch_all(
        "SELECT id, max_chat_id, title FROM channels WHERE user_id = $1 AND platform = 'max' AND is_active = 0",
        user["id"],
    )
    if not inactive:
        await _send_to_chat(max_api, chat_id, "✅ Все ваши каналы уже активны.")
        return

    activated = 0
    for ch in inactive:
        if max_api and ch.get("max_chat_id"):
            try:
                membership = await max_api.get_membership(ch["max_chat_id"])
                if membership.get("success") and membership.get("data", {}).get("is_admin"):
                    await execute("UPDATE channels SET is_active = 1 WHERE id = $1", ch["id"])
                    activated += 1
            except Exception:
                pass
    if activated > 0:
        await _send_to_chat(max_api, chat_id,
            f"✅ Активировано каналов: {activated}\n\nОткройте личный кабинет для настройки.")
    else:
        await _send_to_chat(max_api, chat_id,
            "⚠️ Бот всё ещё не является администратором.\n\n"
            "Откройте канал → Настройки → Администраторы → сделайте бота администратором. Канал подключится автоматически.")


async def _cmd_login(max_api, chat_id: str, max_user_id: str, first_name: str):
    """Generate fresh login link for returning users."""
    result = await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)
    token = result["token"]
    login_url = f"{settings.APP_URL}/login?token={token}"
    await _send_to_chat(max_api, chat_id,
        f"🔑 **Вход в личный кабинет**\n\n"
        f"Нажмите кнопку ниже или перейдите по ссылке:\n{login_url}",
        buttons=[[{"type": "link", "text": "🔑 Открыть личный кабинет", "url": login_url}]],
    )


async def _cmd_help(max_api, chat_id: str):
    """Show help message."""
    app_url = settings.APP_URL
    await _send_to_chat(max_api, chat_id,
        f"❓ **Помощь**\n\n"
        f"Я — бот для отслеживания подписчиков каналов и автоматизации.\n\n"
        f"📋 **Команды:**\n"
        f"/start — главное меню + авторизация\n"
        f"/login — получить ссылку для входа\n"
        f"/channels — список подключенных каналов\n"
        f"/links — ссылки отслеживания\n"
        f"/newlink — создать новую ссылку\n"
        f"/giveaways — розыгрыши\n"
        f"/newgiveaway — создать розыгрыш\n"
        f"/pins — закрепы и лид-магниты\n"
        f"/newpin — создать закреп\n"
        f"/newleadmagnet — создать лид-магнит\n"
        f"/stats — статистика\n"
        f"/check — проверить статус каналов (при проблемах)\n"
        f"/help — эта справка\n\n"
        f"📌 **Как подключить канал:**\n"
        f"1. Напишите /start для авторизации\n"
        f"2. Добавьте бота администратором в канал\n"
        f"3. Канал появится автоматически\n\n"
        f"🌐 Личный кабинет: {app_url}")


# ---- Conversation state for multi-step flows ----
# In-memory state for active conversations (keyed by max_user_id)
_conversation_state: Dict[str, dict] = {}


async def _check_channel_billing(channel_id: int) -> bool:
    """Check if channel has an active subscription (billing)."""
    billing = await fetch_one(
        "SELECT id, status, expires_at FROM channel_billing WHERE channel_id = $1 AND status = 'active' AND expires_at > NOW()",
        channel_id,
    )
    return billing is not None


async def _send_subscription_required(max_api, chat_id: str, channel_title: str, max_user_id: str):
    """Send message that subscription is required."""
    result = await _find_or_create_max_user(max_user_id, "")
    token = result["token"]
    app_url = settings.APP_URL
    billing_url = f"{app_url}/login?token={token}&redirect=/billing"
    await _send_to_chat(max_api, chat_id,
        f"⚠️ **Подписка недействительна**\n\n"
        f"Для работы с каналом «{channel_title}» необходима активная подписка.\n\n"
        f"Продлите подписку, чтобы создавать ссылки, закрепы, лид-магниты и розыгрыши.",
        buttons=[[{"type": "link", "text": "💳 Перейти к тарифам", "url": billing_url}]],
    )


async def _get_user_channels(max_user_id: str):
    """Get user's channels for selection."""
    user = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", max_user_id)
    if not user:
        return []
    return await fetch_all(
        "SELECT id, title, tracking_code, platform FROM channels WHERE user_id = $1 AND is_active = 1 ORDER BY created_at DESC",
        user["id"],
    )


async def _cmd_newlink(max_api, chat_id: str, max_user_id: str):
    """Start creating a new tracking link."""
    channels = await _get_user_channels(max_user_id)
    if not channels:
        await _send_to_chat(max_api, chat_id,
            f"⚠️ У вас нет активных каналов.\n\nОткройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
        return

    if len(channels) == 1:
        has_billing = await _check_channel_billing(channels[0]["id"])
        if not has_billing:
            await _send_subscription_required(max_api, chat_id, channels[0]["title"], max_user_id)
            return
        _conversation_state[max_user_id] = {
            "action": "newlink",
            "step": "name",
            "channel_id": channels[0]["id"],
            "channel_title": channels[0]["title"],
        }
        await _send_to_chat(max_api, chat_id,
            f"🔗 Создание ссылки для канала «{channels[0]['title']}»\n\n"
            f"Введите название ссылки (например: \"Реклама в Telegram\"):")
    else:
        lines = ["🔗 **Создание ссылки**\n\nВыберите канал (введите номер):\n"]
        for i, ch in enumerate(channels, 1):
            lines.append(f"{i}. {ch['title']}")
        _conversation_state[max_user_id] = {
            "action": "newlink",
            "step": "select_channel",
            "channels": [{"id": c["id"], "title": c["title"]} for c in channels],
        }
        await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_newgiveaway(max_api, chat_id: str, max_user_id: str):
    """Start creating a new giveaway."""
    channels = await _get_user_channels(max_user_id)
    if not channels:
        await _send_to_chat(max_api, chat_id,
            f"⚠️ У вас нет активных каналов.\n\nОткройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
        return

    if len(channels) == 1:
        has_billing = await _check_channel_billing(channels[0]["id"])
        if not has_billing:
            await _send_subscription_required(max_api, chat_id, channels[0]["title"], max_user_id)
            return
        _conversation_state[max_user_id] = {
            "action": "newgiveaway",
            "step": "title",
            "channel_id": channels[0]["id"],
            "channel_title": channels[0]["title"],
        }
        await _send_to_chat(max_api, chat_id,
            f"🎁 Создание розыгрыша для канала «{channels[0]['title']}»\n\n"
            f"Введите название розыгрыша:")
    else:
        lines = ["🎁 **Создание розыгрыша**\n\nВыберите канал (введите номер):\n"]
        for i, ch in enumerate(channels, 1):
            lines.append(f"{i}. {ch['title']}")
        _conversation_state[max_user_id] = {
            "action": "newgiveaway",
            "step": "select_channel",
            "channels": [{"id": c["id"], "title": c["title"]} for c in channels],
        }
        await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_newpin(max_api, chat_id: str, max_user_id: str):
    """Start creating a new pin post / lead magnet."""
    channels = await _get_user_channels(max_user_id)
    if not channels:
        await _send_to_chat(max_api, chat_id,
            f"⚠️ У вас нет активных каналов.\n\nОткройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
        return

    if len(channels) == 1:
        has_billing = await _check_channel_billing(channels[0]["id"])
        if not has_billing:
            await _send_subscription_required(max_api, chat_id, channels[0]["title"], max_user_id)
            return
        _conversation_state[max_user_id] = {
            "action": "newpin",
            "step": "title",
            "channel_id": channels[0]["id"],
            "channel_title": channels[0]["title"],
        }
        await _send_to_chat(max_api, chat_id,
            f"📌 Создание закрепа для канала «{channels[0]['title']}»\n\n"
            f"Введите заголовок закрепа:")
    else:
        lines = ["📌 **Создание закрепа**\n\nВыберите канал (введите номер):\n"]
        for i, ch in enumerate(channels, 1):
            lines.append(f"{i}. {ch['title']}")
        _conversation_state[max_user_id] = {
            "action": "newpin",
            "step": "select_channel",
            "channels": [{"id": c["id"], "title": c["title"]} for c in channels],
        }
        await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _cmd_newleadmagnet(max_api, chat_id: str, max_user_id: str):
    """Start creating a new lead magnet."""
    channels = await _get_user_channels(max_user_id)
    if not channels:
        await _send_to_chat(max_api, chat_id,
            f"⚠️ У вас нет активных каналов.\n\nОткройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
        return

    if len(channels) == 1:
        has_billing = await _check_channel_billing(channels[0]["id"])
        if not has_billing:
            await _send_subscription_required(max_api, chat_id, channels[0]["title"], max_user_id)
            return
        _conversation_state[max_user_id] = {
            "action": "newleadmagnet",
            "step": "title",
            "channel_id": channels[0]["id"],
            "channel_title": channels[0]["title"],
        }
        await _send_to_chat(max_api, chat_id,
            f"🧲 Создание лид-магнита для канала «{channels[0]['title']}»\n\n"
            f"Введите название лид-магнита:")
    else:
        lines = ["🧲 **Создание лид-магнита**\n\nВыберите канал (введите номер):\n"]
        for i, ch in enumerate(channels, 1):
            lines.append(f"{i}. {ch['title']}")
        _conversation_state[max_user_id] = {
            "action": "newleadmagnet",
            "step": "select_channel",
            "channels": [{"id": c["id"], "title": c["title"]} for c in channels],
        }
        await _send_to_chat(max_api, chat_id, "\n".join(lines))


async def _handle_link_code(max_api, chat_id: str, max_user_id: str, code: str):
    """Handle a 6-digit code: link or unlink account."""
    # Check unlink first
    unlink_row = await fetch_one(
        "SELECT * FROM account_link_codes WHERE code = $1 AND target_platform = 'unlink_max' AND used = FALSE AND expires_at > NOW()",
        code,
    )
    if unlink_row:
        old_user_id = unlink_row["user_id"]

        # Remove MAX from old account
        await execute("UPDATE users SET max_user_id = NULL, max_dialog_chat_id = NULL WHERE id = $1", old_user_id)

        # Create new separate MAX account
        new_user_id = await execute_returning_id(
            "INSERT INTO users (max_user_id, max_dialog_chat_id, first_name) VALUES ($1, $2, $3) RETURNING id",
            str(max_user_id), chat_id, "",
        )

        # Move MAX channels to new account
        await execute(
            "UPDATE channels SET user_id = $1, owner_id = $1 WHERE user_id = $2 AND platform = 'max'",
            new_user_id, old_user_id,
        )

        await execute("UPDATE account_link_codes SET used = TRUE WHERE id = $1", unlink_row["id"])

        from ..middleware.auth import create_jwt
        _token = create_jwt(new_user_id)
        _url = f"{settings.APP_URL}/login?token={_token}"
        await _send_to_chat(max_api, chat_id,
            f"✅ MAX успешно отвязан.\n\nСоздан отдельный аккаунт для ваших MAX-каналов:",
            buttons=[[{"type": "link", "text": "🔑 Войти в кабинет", "url": _url}]])
        return

    # Link code
    row = await fetch_one(
        "SELECT * FROM account_link_codes WHERE code = $1 AND target_platform = 'max' AND used = FALSE AND expires_at > NOW()",
        code,
    )
    if not row:
        used = await fetch_one("SELECT * FROM account_link_codes WHERE code = $1 AND used = TRUE", code)
        if used:
            return
        await _send_to_chat(max_api, chat_id, "❌ Код не найден или истёк. Запросите новый код в личном кабинете.")
        return

    # Check if this max_user_id is already linked to another account
    existing = await fetch_one("SELECT * FROM users WHERE max_user_id = $1", str(max_user_id))
    if existing and existing["id"] != row["user_id"]:
        # Merge: transfer data from existing MAX user to target user, then delete old
        old_id = existing["id"]
        target_id = row["user_id"]
        await execute("UPDATE channels SET user_id = $1 WHERE user_id = $2", target_id, old_id)
        await execute("UPDATE channels SET owner_id = $1 WHERE owner_id = $2", target_id, old_id)
        old_dialog = existing.get("max_dialog_chat_id")
        await execute("UPDATE users SET max_user_id = NULL WHERE id = $1", old_id)
        await execute("DELETE FROM users WHERE id = $1", old_id)

    # Link the account
    await execute("UPDATE users SET max_user_id = $1, max_dialog_chat_id = COALESCE(max_dialog_chat_id, $2) WHERE id = $3",
                  str(max_user_id), chat_id, row["user_id"])
    await execute("UPDATE account_link_codes SET used = TRUE WHERE id = $1", row["id"])

    from ..middleware.auth import create_jwt
    _token = create_jwt(row["user_id"])
    _url = f"{settings.APP_URL}/login?token={_token}"
    await _send_to_chat(max_api, chat_id,
        "✅ MAX подключен! Теперь вы можете управлять MAX-каналами из личного кабинета.",
        buttons=[[{"type": "link", "text": "🔑 Перейти в кабинет", "url": _url}]])


async def _handle_conversation(max_api, chat_id: str, max_user_id: str, text: str) -> bool:
    """Handle multi-step conversation flow. Returns True if handled."""
    state = _conversation_state.get(max_user_id)
    if not state:
        return False

    action = state["action"]
    step = state["step"]
    # Cancel
    if text.lower() in ("/cancel", "отмена", "отменить"):
        del _conversation_state[max_user_id]
        await _send_to_chat(max_api, chat_id, "❌ Отменено.")
        return True

    # --- New Link flow ---
    if action == "newlink":
        if step == "select_channel":
            try:
                idx = int(text) - 1
                ch = state["channels"][idx]
                has_billing = await _check_channel_billing(ch["id"])
                if not has_billing:
                    del _conversation_state[max_user_id]
                    await _send_subscription_required(max_api, chat_id, ch["title"], max_user_id)
                    return True
                state["channel_id"] = ch["id"]
                state["channel_title"] = ch["title"]
                state["step"] = "name"
                await _send_to_chat(max_api, chat_id,
                    f"Канал: **{ch['title']}**\n\nВведите название ссылки:")
            except (ValueError, IndexError):
                await _send_to_chat(max_api, chat_id, "⚠️ Введите номер канала из списка.")
            return True

        if step == "name":
            state["link_name"] = text
            state["step"] = "link_type"
            await _send_to_chat(max_api, chat_id,
                f"Название: **{text}**\n\n"
                f"Выберите тип ссылки:\n"
                f"1. Лендинг (через страницу подписки + Яндекс Метрика)\n"
                f"2. Прямая (сразу переход в канал, только внутренний счётчик)")
            return True

        if step == "link_type":
            if text in ("1", "лендинг"):
                state["link_type"] = "landing"
            elif text in ("2", "прямая"):
                state["link_type"] = "direct"
            else:
                await _send_to_chat(max_api, chat_id, "⚠️ Введите 1 или 2.")
                return True
            state["step"] = "utm_source"
            link_type_label = "Лендинг" if state["link_type"] == "landing" else "Прямая"
            await _send_to_chat(max_api, chat_id,
                f"Тип: **{link_type_label}**\n\n"
                f"Введите UTM source (или `-` чтобы пропустить).\n"
                f"Примеры: telegram, vk, instagram")
            return True

        if step == "utm_source":
            state["utm_source"] = "" if text == "-" else text
            state["step"] = "confirm"
            name = state["link_name"]
            utm = state["utm_source"]
            link_type_label = "Лендинг" if state.get("link_type") == "landing" else "Прямая"
            await _send_to_chat(max_api, chat_id,
                f"📋 **Подтвердите создание ссылки:**\n\n"
                f"Канал: {state['channel_title']}\n"
                f"Название: {name}\n"
                f"Тип: {link_type_label}\n"
                f"UTM source: {utm or '—'}\n\n"
                f"Отправьте `да` для создания или `отмена` для отмены.")
            return True

        if step == "confirm":
            if text.lower() in ("да", "yes", "ок", "ok", "+"):
                short_code = secrets.token_hex(4)
                await execute(
                    """INSERT INTO tracking_links (channel_id, name, short_code, utm_source, link_type, clicks)
                       VALUES ($1, $2, $3, $4, $5, 0)""",
                    state["channel_id"], state["link_name"], short_code, state.get("utm_source", ""), state.get("link_type", "landing"),
                )
                app_url = settings.APP_URL
                del _conversation_state[max_user_id]

                # For direct links on MAX channels, show bot deep link (seamless in MAX app)
                link_url = f"{app_url}/go/{short_code}"
                ch = await fetch_one("SELECT platform FROM channels WHERE id = $1", state["channel_id"])
                if state.get("link_type") == "direct" and ch and ch.get("platform") == "max":
                    bot_username = settings.BOT_USERNAME or "PKAds_bot"
                    # Try MAX bot username
                    try:
                        from ..services.max_api import get_max_api as _get_max
                        _mapi = _get_max()
                        if _mapi:
                            me = await _mapi.get_me()
                            if me.get("success"):
                                bot_username = me["data"].get("username", bot_username)
                    except Exception:
                        pass
                    miniapp_link = f"https://max.ru/{bot_username}?startapp=go_{short_code}"
                    bot_link = f"https://max.ru/{bot_username}?start=go_{short_code}"
                    await _send_to_chat(max_api, chat_id,
                        f"✅ Ссылка создана!\n\n"
                        f"🔗 Бесшовная (ПК): `{miniapp_link}`\n"
                        f"🔗 Бесшовная (мобильное): `{bot_link}`\n"
                        f"🌐 Универсальная: `{app_url}/go/{short_code}`\n\n"
                        f"Для ПК используйте startapp-ссылку, для мобильного — start-ссылку.")
                else:
                    await _send_to_chat(max_api, chat_id,
                        f"✅ Ссылка создана!\n\n"
                        f"🔗 {link_url}\n\n"
                        f"Используйте эту ссылку для отслеживания подписчиков.")
            else:
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id, "❌ Создание ссылки отменено.")
            return True

    # --- New Giveaway flow ---
    if action == "newgiveaway":
        if step == "select_channel":
            try:
                idx = int(text) - 1
                ch = state["channels"][idx]
                has_billing = await _check_channel_billing(ch["id"])
                if not has_billing:
                    del _conversation_state[max_user_id]
                    await _send_subscription_required(max_api, chat_id, ch["title"], max_user_id)
                    return True
                state["channel_id"] = ch["id"]
                state["channel_title"] = ch["title"]
                state["step"] = "title"
                await _send_to_chat(max_api, chat_id,
                    f"Канал: **{ch['title']}**\n\nВведите название розыгрыша:")
            except (ValueError, IndexError):
                await _send_to_chat(max_api, chat_id, "⚠️ Введите номер канала из списка.")
            return True

        if step == "title":
            state["gw_title"] = text
            state["step"] = "prize"
            await _send_to_chat(max_api, chat_id,
                f"Название: **{text}**\n\nОпишите приз:")
            return True

        if step == "prize":
            state["prize"] = text
            state["step"] = "confirm"
            await _send_to_chat(max_api, chat_id,
                f"📋 **Подтвердите создание розыгрыша:**\n\n"
                f"Канал: {state['channel_title']}\n"
                f"Название: {state['gw_title']}\n"
                f"Приз: {text}\n\n"
                f"Отправьте `да` для создания или `отмена` для отмены.")
            return True

        if step == "confirm":
            if text.lower() in ("да", "yes", "ок", "ok", "+"):
                try:
                    deep_link_code = f"gw_{secrets.token_hex(4)}"
                    import json as _json
                    prizes_json = _json.dumps([state["prize"]], ensure_ascii=False)
                    conditions_json = _json.dumps({"subscribe": True})
                    await execute(
                        """INSERT INTO giveaways (channel_id, title, message_text, prizes, conditions, deep_link_code, status, participant_count, winner_count)
                           VALUES ($1, $2, $3, $4, $5, $6, 'draft', 0, 1)""",
                        state["channel_id"], state["gw_title"], state["gw_title"], prizes_json, conditions_json, deep_link_code,
                    )
                    del _conversation_state[max_user_id]
                    await _send_to_chat(max_api, chat_id,
                        f"✅ Розыгрыш создан в статусе «черновик»!\n\n"
                        f"Активируйте его в личном кабинете или отправьте /giveaways для просмотра.")
                except Exception as e:
                    del _conversation_state[max_user_id]
                    print(f"[MAX Bot] newgiveaway INSERT failed: {e}")
                    await _send_to_chat(max_api, chat_id, f"⚠️ Ошибка создания розыгрыша: {str(e)}")
            else:
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id, "❌ Создание розыгрыша отменено.")
            return True

    # --- New Pin flow ---
    if action == "newpin":
        if step == "select_channel":
            try:
                idx = int(text) - 1
                ch = state["channels"][idx]
                has_billing = await _check_channel_billing(ch["id"])
                if not has_billing:
                    del _conversation_state[max_user_id]
                    await _send_subscription_required(max_api, chat_id, ch["title"], max_user_id)
                    return True
                state["channel_id"] = ch["id"]
                state["channel_title"] = ch["title"]
                state["step"] = "title"
                await _send_to_chat(max_api, chat_id,
                    f"Канал: **{ch['title']}**\n\nВведите заголовок закрепа:")
            except (ValueError, IndexError):
                await _send_to_chat(max_api, chat_id, "⚠️ Введите номер канала из списка.")
            return True

        if step == "title":
            state["pin_title"] = text
            state["step"] = "text"
            await _send_to_chat(max_api, chat_id,
                f"Заголовок: **{text}**\n\nВведите текст закрепа (сообщение для поста):")
            return True

        if step == "text":
            state["pin_text"] = text
            state["step"] = "confirm"
            await _send_to_chat(max_api, chat_id,
                f"📋 **Подтвердите создание закрепа:**\n\n"
                f"Канал: {state['channel_title']}\n"
                f"Заголовок: {state['pin_title']}\n"
                f"Текст: {text[:100]}{'...' if len(text) > 100 else ''}\n\n"
                f"Отправьте `да` для создания или `отмена` для отмены.")
            return True

        if step == "confirm":
            if text.lower() in ("да", "yes", "ок", "ok", "+"):
                await execute(
                    """INSERT INTO pin_posts (channel_id, title, message_text, status)
                       VALUES ($1, $2, $3, 'draft')""",
                    state["channel_id"], state["pin_title"], state["pin_text"],
                )
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id,
                    f"✅ Закреп создан в статусе «черновик»!\n\n"
                    f"Опубликуйте его в личном кабинете или отправьте /pins для просмотра.")
            else:
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id, "❌ Создание закрепа отменено.")
            return True

    # --- New Lead Magnet flow ---
    if action == "newleadmagnet":
        if step == "select_channel":
            try:
                idx = int(text) - 1
                ch = state["channels"][idx]
                has_billing = await _check_channel_billing(ch["id"])
                if not has_billing:
                    del _conversation_state[max_user_id]
                    await _send_subscription_required(max_api, chat_id, ch["title"], max_user_id)
                    return True
                state["channel_id"] = ch["id"]
                state["channel_title"] = ch["title"]
                state["step"] = "title"
                await _send_to_chat(max_api, chat_id,
                    f"Канал: **{ch['title']}**\n\nВведите название лид-магнита:")
            except (ValueError, IndexError):
                await _send_to_chat(max_api, chat_id, "⚠️ Введите номер канала из списка.")
            return True

        if step == "title":
            state["lm_title"] = text
            state["step"] = "message"
            await _send_to_chat(max_api, chat_id,
                f"Название: **{text}**\n\nВведите текст сообщения для лид-магнита (что получит пользователь):")
            return True

        if step == "message":
            state["lm_message"] = text
            state["step"] = "confirm"
            await _send_to_chat(max_api, chat_id,
                f"📋 **Подтвердите создание лид-магнита:**\n\n"
                f"Канал: {state['channel_title']}\n"
                f"Название: {state['lm_title']}\n"
                f"Сообщение: {text[:100]}{'...' if len(text) > 100 else ''}\n\n"
                f"⚠️ Файл можно прикрепить в личном кабинете.\n\n"
                f"Отправьте `да` для создания или `отмена` для отмены.")
            return True

        if step == "confirm":
            if text.lower() in ("да", "yes", "ок", "ok", "+"):
                code = secrets.token_hex(6)
                await execute(
                    """INSERT INTO lead_magnets (channel_id, title, message_text, code)
                       VALUES ($1, $2, $3, $4)""",
                    state["channel_id"], state["lm_title"], state["lm_message"], code,
                )
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id,
                    f"✅ Лид-магнит создан!\n\n"
                    f"📎 Код: `{code}`\n\n"
                    f"⚠️ Прикрепите файл через личный кабинет для полной работы.")
            else:
                del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id, "❌ Создание лид-магнита отменено.")
            return True

    # --- Paid chat payment flow ---
    if action == "paid_chat_pay":
        if step == "select_plan":
            try:
                idx = int(text) - 1
                plans = state["plans"]
                if 0 <= idx < len(plans):
                    state["selected_plan"] = plans[idx]
                    chats = state["chats"]
                    if len(chats) == 1:
                        state["selected_chat"] = chats[0]
                        state["step"] = "phone"
                        await _send_to_chat(max_api, chat_id, "📱 Введите ваш номер телефона:")
                    elif len(chats) > 1:
                        state["step"] = "select_chat"
                        lines = ["Выберите чат:\n"]
                        for i, c in enumerate(chats, 1):
                            lines.append(f"{i}. {c.get('title', c['id'])}")
                        lines.append("\nВведите номер:")
                        await _send_to_chat(max_api, chat_id, "\n".join(lines))
                    else:
                        await _send_to_chat(max_api, chat_id, "⚠️ Нет доступных чатов.")
                        del _conversation_state[max_user_id]
                else:
                    await _send_to_chat(max_api, chat_id, f"Введите число от 1 до {len(plans)}")
            except ValueError:
                await _send_to_chat(max_api, chat_id, "Введите номер тарифа")
            return True

        if step == "select_chat":
            try:
                idx = int(text) - 1
                chats = state["chats"]
                if 0 <= idx < len(chats):
                    state["selected_chat"] = chats[idx]
                    state["step"] = "phone"
                    await _send_to_chat(max_api, chat_id, "📱 Введите ваш номер телефона:")
                else:
                    await _send_to_chat(max_api, chat_id, f"Введите число от 1 до {len(chats)}")
            except ValueError:
                await _send_to_chat(max_api, chat_id, "Введите номер чата")
            return True

        if step == "phone":
            phone = text.strip().replace(" ", "").replace("-", "")
            if len(phone) < 10:
                await _send_to_chat(max_api, chat_id, "Введите корректный номер телефона (например +79001234567):")
                return True
            state["phone"] = phone
            state["step"] = "email"
            await _send_to_chat(max_api, chat_id, "📧 Введите ваш email:")
            return True

        if step == "email":
            email = text.strip()
            if "@" not in email:
                await _send_to_chat(max_api, chat_id, "Введите корректный email:")
                return True
            state["email"] = email

            # All data collected — create payment directly via API
            plan = state["selected_plan"]
            chat_obj = state["selected_chat"]
            tc = state["tracking_code"]
            channel_id = state["channel_id"]

            price_str = f"{int(plan['price']) if plan['price'] == int(plan['price']) else plan['price']} RUB"
            plan_name = plan.get("title") or "Подписка"

            try:
                from .paid_chat_payments import _get_active_provider, _generate_order_id
                from .paid_chat_payments import _init_tinkoff_payment, _init_yoomoney_payment, _init_prodamus_payment, _init_robokassa_payment, _init_getcourse_payment
                import json as _json

                provider_row = await _get_active_provider(channel_id)
                if not provider_row:
                    await _send_to_chat(max_api, chat_id, "⚠️ Платёжная система не настроена. Обратитесь к владельцу канала.")
                    del _conversation_state[max_user_id]
                    return True

                provider = provider_row["provider"]
                creds = provider_row["credentials"]
                if isinstance(creds, str):
                    creds = _json.loads(creds)

                amount = float(plan["price"])
                order_id = _generate_order_id(channel_id)
                description = f"{plan_name} — {chat_obj.get('title') or 'чат'}"

                # Save payment record
                await execute_returning_id(
                    """INSERT INTO paid_chat_payments
                         (channel_id, plan_id, paid_chat_id, provider, order_id, amount, currency,
                          max_user_id, username, first_name, platform)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) RETURNING id""",
                    channel_id, plan["id"], chat_obj["id"], provider, order_id, amount,
                    plan.get("currency", "RUB"),
                    str(max_user_id), "", state.get("name", ""), "max",
                )

                # Init payment with provider
                customer_name = state.get("name", "")
                customer_phone = state.get("phone", "")
                customer_email = state.get("email", "")

                if provider == "tinkoff":
                    payment_url = await _init_tinkoff_payment(creds, order_id, amount, description, customer_phone, customer_email)
                elif provider == "yoomoney":
                    payment_url = await _init_yoomoney_payment(creds, order_id, amount, description, customer_phone, customer_email)
                elif provider == "prodamus":
                    payment_url = await _init_prodamus_payment(creds, order_id, amount, description, customer_name, customer_phone, customer_email)
                elif provider == "robokassa":
                    payment_url = await _init_robokassa_payment(creds, order_id, amount, description, customer_phone, customer_email)
                elif provider == "getcourse":
                    payment_url = await _init_getcourse_payment(creds, order_id, amount, description, customer_name, customer_phone, customer_email)
                else:
                    await _send_to_chat(max_api, chat_id, f"⚠️ Провайдер {provider} не поддерживается.")
                    del _conversation_state[max_user_id]
                    return True

                await _send_to_chat(max_api, chat_id,
                    f"✅ **Заказ создан!**\n\n"
                    f"📋 Тариф: {plan_name} — {price_str}\n"
                    f"📧 Email: {state['email']}\n\n"
                    f"Нажмите кнопку для перехода к оплате:",
                    buttons=[[{"type": "link", "text": f"💳 Оплатить {price_str}", "url": payment_url}]])

            except Exception as e:
                print(f"[MAX Bot] paid_chat_pay: payment creation failed: {e}")
                import traceback
                traceback.print_exc()
                await _send_to_chat(max_api, chat_id, f"⚠️ Ошибка создания платежа: {e}")

            del _conversation_state[max_user_id]
            return True

    # Unknown state — clean up
    del _conversation_state[max_user_id]
    return False


_cached_bot_user_id: Optional[str] = None


async def _get_bot_user_id(max_api) -> str:
    """Возвращает user_id бота (для сравнения с sender у incoming events)."""
    global _cached_bot_user_id
    if _cached_bot_user_id:
        return _cached_bot_user_id
    if not max_api:
        return ""
    try:
        me = await max_api.get_me()
        if me.get("success"):
            _cached_bot_user_id = str(me.get("data", {}).get("user_id") or "")
    except Exception:
        pass
    return _cached_bot_user_id or ""


async def _attach_comments_to_channel_post(max_api, channel: dict, message: dict, chat_id: str):
    """Реагирует на новый пост в MAX-канале, опубликованный не через нашу
    систему (юзер сам публикует в MAX). Если у канала включён
    comment_settings.auto_attach — создаёт content_posts запись и редактирует
    сообщение, добавляя кнопку «Комментарии» рядом с оригинальным контентом.

    Идемпотентно: если для этого telegram_message_id уже есть пост в БД —
    ничего не делаем (наш собственный echo или повторный webhook)."""
    import json as _json
    body_msg = message.get("body", {}) or {}
    msg_id = str(body_msg.get("mid") or "")
    if not msg_id:
        return
    # Проверяем что не мы сами публиковали — иначе дублируем UI кнопки
    existing = await fetch_one(
        "SELECT id FROM content_posts WHERE channel_id = $1 AND telegram_message_id = $2",
        channel["id"], msg_id,
    )
    if existing:
        return
    # Проверяем настройку
    cs = channel.get("comment_settings") or {}
    if isinstance(cs, str):
        try:
            cs = _json.loads(cs)
        except Exception:
            cs = {}
    if not isinstance(cs, dict) or not cs.get("auto_attach"):
        return
    text = (body_msg.get("text") or "").strip()
    attachments_in = body_msg.get("attachments") or []
    # Из attachments вытаскиваем ВСЕ file_token'ы — чтобы edit_message
    # их вернул, иначе MAX PUT затрёт всё кроме одного (или всё).
    # Для медиа-группы (несколько фото) собираем массив.
    _type_reverse = {"image": "photo", "video": "video", "audio": "audio"}
    all_tokens = []           # для attachment_tokens (медиа-группа)
    file_type = None          # тип первого attachment — идёт в БД
    for att in attachments_in:
        if not isinstance(att, dict):
            continue
        att_type = att.get("type")
        payload = att.get("payload") or {}
        tok = payload.get("token") or payload.get("photo_token") or payload.get("file_id")
        if att_type in ("image", "video", "audio", "file") and tok:
            if file_type is None:
                file_type = _type_reverse.get(att_type, "document")
            all_tokens.append(tok)

    # max_file_token — только для одиночного вложения (совместимость)
    # attachment_tokens — массив для медиа-групп (post_button_refresh
    # заново соберёт их при edit-е кнопок).
    single_tok = all_tokens[0] if len(all_tokens) == 1 else None
    multi_toks = all_tokens if len(all_tokens) > 1 else None

    inline_buttons_json = _json.dumps([{"type": "comments", "text": "Комментарии"}], ensure_ascii=False)
    post_id = await execute_returning_id(
        """INSERT INTO content_posts (channel_id, title, message_text, status,
                                       telegram_message_id, inline_buttons,
                                       file_type, max_file_token, attachment_tokens,
                                       ai_generated, published_at)
           VALUES ($1, $2, $3, 'published', $4, $5::jsonb, $6, $7, $8, 0, NOW())
           RETURNING id""",
        channel["id"], (text[:80] or "Пост в канале"), text, msg_id,
        inline_buttons_json, file_type, single_tok, multi_toks,
    )
    from .pins import _resolve_buttons
    from ..services.messenger import build_max_inline_buttons
    resolved = await _resolve_buttons(inline_buttons_json, channel, post_id=post_id, post_type="content")
    max_buttons = build_max_inline_buttons(resolved)
    # Пересобираем attachments — ВСЕ файлы оригинала + клавиатура.
    # Тип для всех токенов — из первого attachment (гомогенная медиа-группа).
    edit_attachments = None
    if all_tokens:
        att_type_out = _type_reverse.get(file_type, "file") if file_type != "photo" else "image"
        # Точнее — маппим напрямую по типу первого attachment MAX
        if file_type == "photo":
            att_type_out = "image"
        elif file_type == "video":
            att_type_out = "video"
        elif file_type == "audio":
            att_type_out = "audio"
        else:
            att_type_out = "file"
        edit_attachments = [{"type": att_type_out, "payload": {"token": t}} for t in all_tokens[:10]]
    try:
        r = await max_api.edit_message(str(msg_id), text or "", attachments=edit_attachments, buttons=max_buttons)
        if not r.get("success"):
            print(f"[MAX Bot] auto_attach edit failed msg={msg_id}: {r.get('error')}")
        else:
            print(f"[MAX Bot] auto_attach OK msg={msg_id} attachments={len(edit_attachments or [])}")
    except Exception as e:
        print(f"[MAX Bot] auto_attach edit exception msg={msg_id}: {e}")


# ---- Process a single MAX update ----

async def process_max_update(body: dict, *, trusted: bool = True):
    update_type = body.get("update_type")
    from ..services.max_api import get_max_api
    max_api = get_max_api()

    print(f"[MAX Bot] Event: {update_type}, keys: {list(body.keys())}")

    try:
        # === bot_started ===
        if update_type == "bot_started":
            max_user = body.get("user")
            if not max_user or not max_user.get("user_id"):
                print(f"[MAX Bot] bot_started: no user in event")
                return

            max_user_id = str(max_user["user_id"])
            first_name = max_user.get("name") or max_user.get("first_name", "")
            payload = body.get("payload", "")
            chat_id = _get_chat_id(body)

            # Check if user already exists (returning user)
            existing_user = await fetch_one("SELECT id, max_dialog_chat_id FROM users WHERE max_user_id = $1", max_user_id)
            is_returning = existing_user is not None

            print(f"[MAX Bot] bot_started: user={max_user_id}, chat_id={chat_id}, payload={payload}, returning={is_returning}")

            if not chat_id:
                # Try to get dialog chat_id from DB (previous interaction)
                if existing_user and existing_user.get("max_dialog_chat_id"):
                    chat_id = existing_user["max_dialog_chat_id"]
                print(f"[MAX Bot] bot_started: no chat_id in event, DB fallback={chat_id}")

            if not chat_id and max_api:
                # Last resort: try sending via user_id to create dialog
                print(f"[MAX Bot] bot_started: attempting send via user_id={max_user_id}")
                result = await max_api.send_direct_message(
                    max_user_id,
                    f"👋 Привет{', ' + first_name if first_name else ''}! Загружаю..."
                )
                if result.get("success"):
                    # Extract chat_id from response
                    msg = result.get("data", {}).get("message", {})
                    resp_chat_id = msg.get("recipient", {}).get("chat_id")
                    if resp_chat_id:
                        chat_id = str(resp_chat_id)
                        print(f"[MAX Bot] bot_started: got chat_id from send response: {chat_id}")
                else:
                    print(f"[MAX Bot] bot_started: send_direct_message failed: {result.get('error')}")

            if not chat_id:
                print(f"[MAX Bot] bot_started: still no chat_id, cannot respond. body: {body}")
                # Still create/update user record
                await _find_or_create_max_user(max_user_id, first_name)
                return

            # Save dialog chat_id to DB (survives restarts)
            await _save_dialog_chat_id(max_user_id, chat_id)

            # Always send start message with fresh auth token (for both new and returning users)
            await _cmd_start(max_api, chat_id, max_user_id, first_name, payload)

        # === message_created ===
        if update_type == "message_created":
            message = body.get("message", {})
            text = (message.get("body", {}).get("text") or "").strip()
            sender = message.get("sender") or {}
            # Канальные посты могут приходить без sender (анонимно от имени
            # канала). Не выходим сразу — сначала пробуем ветку auto_attach.
            if not sender.get("user_id"):
                anon_chat_id = _get_chat_id(body)
                print(f"[MAX Bot] message_created: no sender, chat_id={anon_chat_id}, text={text[:50]}")
                if anon_chat_id:
                    ch_row = await fetch_one(
                        """SELECT id, title, tracking_code, platform, channel_id,
                                  max_chat_id, comment_settings
                           FROM channels
                           WHERE max_chat_id = $1 AND deleted_at IS NULL LIMIT 1""",
                        anon_chat_id,
                    )
                    if ch_row:
                        ch_dict = dict(ch_row)
                        import json as _json_a
                        cs = ch_dict.get("comment_settings") or {}
                        if isinstance(cs, str):
                            try: cs = _json_a.loads(cs)
                            except Exception: cs = {}
                        if isinstance(cs, dict) and cs.get("auto_attach"):
                            print(f"[auto_attach] anon channel={ch_dict.get('id')} → attaching")
                            try:
                                await _attach_comments_to_channel_post(max_api, ch_dict, message, anon_chat_id)
                            except Exception as e:
                                import traceback as _tb
                                print(f"[auto_attach] anon handler error: {e}")
                                _tb.print_exc()
                return

            max_user_id = str(sender["user_id"])
            username = sender.get("username") or ""
            first_name = sender.get("name") or sender.get("first_name", "")
            chat_id = _get_chat_id(body)

            attachments_debug = message.get("body", {}).get("attachments", [])
            print(f"[MAX Bot] message_created: user={max_user_id}, chat_id={chat_id}, text={text[:50]}, attachments={attachments_debug}")

            if not chat_id:
                print(f"[MAX Bot] message_created: no chat_id")
                return

            # Determine if this is a direct (dialog) chat or a group chat
            # In MAX, group chat_ids are typically negative; dialog chat_ids are positive
            # Also check: if chat_id exists in bot_chats or paid_chats — it's a group
            is_group = False
            if chat_id and chat_id.lstrip('-').isdigit() and int(chat_id) < 0:
                is_group = True
            if not is_group and chat_id:
                is_group_chat = await fetch_one(
                    "SELECT id FROM bot_chats WHERE chat_id = $1 UNION SELECT id FROM paid_chats WHERE chat_id = $1 LIMIT 1",
                    chat_id,
                )
                if is_group_chat:
                    is_group = True

            if is_group:
                # Автоприкрепление кнопки «Комментарии» — если этот чат
                # является нашим MAX-каналом и юзер сам публикует пост
                # (не наша система), редактируем сообщение с кнопкой.
                bot_uid = await _get_bot_user_id(max_api)
                if bot_uid and max_user_id == bot_uid:
                    print(f"[auto_attach] skip self-echo chat={chat_id} sender={max_user_id}")
                    return
                ch_row = await fetch_one(
                    """SELECT id, title, tracking_code, platform, channel_id,
                              max_chat_id, comment_settings
                       FROM channels
                       WHERE max_chat_id = $1 AND deleted_at IS NULL LIMIT 1""",
                    chat_id,
                )
                if not ch_row:
                    print(f"[auto_attach] chat={chat_id} — не найден в channels, skip")
                    return
                ch_dict = dict(ch_row)
                import json as _json_dbg
                cs = ch_dict.get("comment_settings") or {}
                if isinstance(cs, str):
                    try:
                        cs = _json_dbg.loads(cs)
                    except Exception:
                        cs = {}
                if not (isinstance(cs, dict) and cs.get("auto_attach")):
                    print(f"[auto_attach] channel={ch_dict.get('id')} '{ch_dict.get('title')}' auto_attach=off, skip")
                    return
                print(f"[auto_attach] channel={ch_dict.get('id')} '{ch_dict.get('title')}' → attaching comments button")
                try:
                    await _attach_comments_to_channel_post(max_api, ch_dict, message, chat_id)
                except Exception as e:
                    import traceback as _tb
                    print(f"[auto_attach] handler error: {e}")
                    _tb.print_exc()
                return

            # Save dialog chat_id to DB (only for personal chats)
            await _save_dialog_chat_id(max_user_id, chat_id)

            # Ensure user exists and dialog_chat_id is saved
            await _find_or_create_max_user(max_user_id, first_name, dialog_chat_id=chat_id)

            cmd = text.split()[0].lower() if text else ""
            args = text[len(cmd):].strip() if cmd else ""

            # Empty text — treat as /start for returning users
            if not text:
                await _cmd_start(max_api, chat_id, max_user_id, first_name, "")
                return

            # Check conversation state first (for multi-step flows)
            if not cmd.startswith("/"):
                try:
                    handled = await _handle_conversation(max_api, chat_id, max_user_id, text)
                except Exception as conv_err:
                    import traceback
                    print(f"[MAX Bot] Conversation error: {conv_err}\n{traceback.format_exc()}")
                    handled = False
                if handled:
                    return
                # Check if it's a 6-digit account link code
                if re.match(r'^\d{6}$', text):
                    await _handle_link_code(max_api, chat_id, max_user_id, text)
                    return

            # Cancel conversation on any new command
            if cmd.startswith("/") and max_user_id in _conversation_state:
                if cmd != "/cancel":
                    del _conversation_state[max_user_id]

            if cmd == "/start":
                payload = args
                if payload.startswith("lm_"):
                    await handle_lead_magnet(max_api, chat_id, max_user_id, username, first_name, payload)
                elif payload.startswith("shop_"):
                    tc = payload.replace("shop_", "")
                    app_url = settings.APP_URL
                    await _send_to_chat(max_api, chat_id, f"🛍 Каталог: {app_url}/shop.html?code=shop_{tc}")
                elif payload.startswith("gw_"):
                    await _find_or_create_max_user(max_user_id, first_name)
                    await handle_giveaway(max_api, chat_id, max_user_id, username, first_name, payload)
                elif payload.startswith("paid_"):
                    await _find_or_create_max_user(max_user_id, first_name)
                    try:
                        await handle_paid_chat_max(max_api, chat_id, max_user_id, payload[5:])
                    except Exception as e:
                        print(f"[MAX Bot] message_callback: handle_paid_chat_max FAILED: {e}")
                elif payload.startswith("go_"):
                    await _handle_go_link(max_api, chat_id, max_user_id, first_name, payload[3:])
                elif payload.startswith("v_"):
                    await _handle_visit_link(max_api, chat_id, max_user_id, first_name, payload[2:])
                elif payload.startswith("invite_"):
                    await _handle_staff_invite(max_api, chat_id, max_user_id, first_name, payload[7:])
                else:
                    await _cmd_start(max_api, chat_id, max_user_id, first_name, payload)
            elif cmd == "/login":
                await _cmd_login(max_api, chat_id, max_user_id, first_name)
            elif cmd == "/channels":
                await _cmd_channels(max_api, chat_id, max_user_id)
            elif cmd == "/links":
                await _cmd_links(max_api, chat_id, max_user_id)
            elif cmd == "/newlink":
                await _cmd_newlink(max_api, chat_id, max_user_id)
            elif cmd == "/giveaways":
                await _cmd_giveaways(max_api, chat_id, max_user_id)
            elif cmd == "/newgiveaway":
                await _cmd_newgiveaway(max_api, chat_id, max_user_id)
            elif cmd == "/pins":
                await _cmd_pins(max_api, chat_id, max_user_id)
            elif cmd == "/newpin":
                await _cmd_newpin(max_api, chat_id, max_user_id)
            elif cmd == "/newleadmagnet":
                await _cmd_newleadmagnet(max_api, chat_id, max_user_id)
            elif cmd == "/stats":
                await _cmd_stats(max_api, chat_id, max_user_id)
            elif cmd == "/check":
                await _cmd_check(max_api, chat_id, max_user_id, first_name)
            elif cmd == "/help":
                await _cmd_help(max_api, chat_id)
            elif cmd == "/cancel":
                if max_user_id in _conversation_state:
                    del _conversation_state[max_user_id]
                await _send_to_chat(max_api, chat_id, "❌ Отменено.")
            elif not cmd.startswith("/"):
                # Non-command, no active conversation — show welcome
                await _cmd_start(max_api, chat_id, max_user_id, first_name, "")

        # === message_callback (inline button clicks) ===
        if update_type == "message_callback":
            callback_id = body.get("callback", {}).get("callback_id") or body.get("callback_id", "")
            payload = body.get("callback", {}).get("payload") or body.get("payload", "")
            user_info = body.get("callback", {}).get("user") or body.get("user", {})
            max_user_id = str(user_info.get("user_id", ""))
            first_name = user_info.get("name") or user_info.get("first_name", "")
            event_chat_id = _get_chat_id(body)

            print(f"[MAX Bot] message_callback: user={max_user_id}, payload={payload}, callback_id={callback_id}, chat_id={event_chat_id}")

            if not max_user_id:
                print(f"[MAX Bot] message_callback: missing user_id")
                return

            # Голос за опрос — обрабатываем сразу, без открытия диалога
            if payload.startswith("poll_") and max_user_id:
                try:
                    parts = payload.split("_")
                    poll_id = int(parts[1]); option_id = int(parts[2])
                    from ..services.poll_voter import handle_poll_vote
                    notif = await handle_poll_vote(
                        poll_id, option_id,
                        voter_telegram_id=None,
                        voter_max_user_id=max_user_id,
                        voter_username="",
                        voter_first_name=first_name,
                    )
                    if callback_id and max_api:
                        try:
                            await max_api.answer_callback(callback_id, notification=notif)
                        except Exception as e:
                            print(f"[MAX Bot] poll answer_callback failed: {e}")
                except Exception as e:
                    print(f"[MAX Bot] poll vote error: {e}")
                return

            # Answer the callback to dismiss loading spinner
            if callback_id and max_api:
                try:
                    await max_api.answer_callback(callback_id)
                except Exception as e:
                    print(f"[MAX Bot] answer_callback failed: {e}")

            # Callback from channel post — respond via user's DM, not the channel
            # Get or create user's dialog chat_id for DM
            await _find_or_create_max_user(max_user_id, first_name)
            user_chat_id = await _get_user_dialog_chat_id(max_user_id)

            if not user_chat_id and max_api:
                # No stored dialog — create one via send_direct_message
                try:
                    result = await max_api.send_direct_message(max_user_id, "⏳ Загружаю...")
                    if result.get("success"):
                        msg = result.get("data", {}).get("message", {})
                        resp_chat_id = msg.get("recipient", {}).get("chat_id")
                        if resp_chat_id:
                            user_chat_id = str(resp_chat_id)
                            await _save_dialog_chat_id(max_user_id, user_chat_id)
                except Exception as e:
                    print(f"[MAX Bot] Failed to create dialog for callback user: {e}")

            if not user_chat_id:
                print(f"[MAX Bot] message_callback: cannot find/create dialog for user={max_user_id}")
                return

            print(f"[MAX Bot] message_callback: resolved user_chat_id={user_chat_id}, processing payload={payload}")

            if payload.startswith("lm_"):
                try:
                    await handle_lead_magnet(max_api, user_chat_id, max_user_id, "", first_name, payload)
                    print(f"[MAX Bot] message_callback: handle_lead_magnet completed for {payload}")
                except Exception as e:
                    import traceback
                    print(f"[MAX Bot] message_callback: handle_lead_magnet FAILED: {e}")
                    traceback.print_exc()
            elif payload.startswith("gw_"):
                try:
                    await handle_giveaway(max_api, user_chat_id, max_user_id, "", first_name, payload)
                except Exception as e:
                    import traceback
                    print(f"[MAX Bot] message_callback: handle_giveaway FAILED: {e}")
                    traceback.print_exc()
            elif payload.startswith("paid_"):
                try:
                    await handle_paid_chat_max(max_api, user_chat_id, max_user_id, payload[5:])
                except Exception as e:
                    print(f"[MAX Bot] message_callback: handle_paid_chat_max FAILED: {e}")
            elif payload.startswith("go_"):
                await _handle_go_link(max_api, user_chat_id, max_user_id, first_name, payload[3:])
            elif payload.startswith("v_"):
                await _handle_visit_link(max_api, user_chat_id, max_user_id, first_name, payload[2:])
            else:
                print(f"[MAX Bot] message_callback: unknown payload: {payload}")

        if update_type == "bot_admin_permissions_changed":
            from ..services.max_channel_grants import handle_permissions
            if trusted:
                await handle_permissions(body, max_api)
            return

        # === bot_added ===
        if update_type == "bot_added":
            raw_chat_id = body.get("chat_id") or body.get("chat", {}).get("chat_id")
            if not raw_chat_id:
                print(f"[MAX Bot] bot_added: no chat_id")
                return

            # Separate channels from chats
            is_channel = body.get("is_channel", False)
            if not is_channel:
                # Save chat to bot_chats — but only notify when bot is admin
                chat_title = body.get("chat", {}).get("title") or body.get("title") or "Чат"
                chat_link = body.get("chat", {}).get("link") or None
                chat_avatar = None
                is_admin = False
                if max_api:
                    try:
                        ci = await max_api.get_chat(str(raw_chat_id))
                        if ci.get("success") and ci.get("data"):
                            chat_title = ci["data"].get("title") or chat_title
                            chat_link = ci["data"].get("link") or chat_link
                            _icon = ci["data"].get("icon", {})
                            chat_avatar = _icon.get("url") if isinstance(_icon, dict) else None
                    except Exception:
                        pass
                    # Check admin status (with retry)
                    for attempt in range(3):
                        try:
                            if attempt > 0:
                                await asyncio.sleep(3)
                            membership = await max_api.get_membership(str(raw_chat_id))
                            is_admin = membership.get("success") and membership.get("data", {}).get("is_admin", False)
                            if is_admin:
                                break
                        except Exception:
                            pass

                bind_user_id = None
                inviter_id = body.get("inviter_id") or (body.get("user") or {}).get("user_id")
                if inviter_id:
                    inv_row = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", str(inviter_id))
                    if inv_row:
                        bind_user_id = inv_row["id"]
                try:
                    await execute(
                        """INSERT INTO bot_chats (chat_id, title, platform, user_id, is_admin, join_link, avatar_url)
                           VALUES ($1, $2, 'max', $3, $4, $5, $6)
                           ON CONFLICT(chat_id) DO UPDATE SET title = EXCLUDED.title, is_admin = EXCLUDED.is_admin,
                           join_link = COALESCE(EXCLUDED.join_link, bot_chats.join_link),
                           avatar_url = COALESCE(EXCLUDED.avatar_url, bot_chats.avatar_url),
                           user_id = COALESCE(bot_chats.user_id, EXCLUDED.user_id)""",
                        str(raw_chat_id), chat_title, bind_user_id, is_admin, chat_link, chat_avatar,
                    )
                    print(f"[MAX Bot] bot_added: saved chat '{chat_title}' ({raw_chat_id}), is_admin={is_admin}, inviter={inviter_id}, bind_user={bind_user_id}")
                    # Notify inviter
                    if inviter_id:
                        if is_admin:
                            msg = f"✅ Бот добавлен администратором в чат «{chat_title}».\n\nВы можете подключить его как платный чат в личном кабинете."
                        else:
                            msg = f"✅ Бот добавлен в чат «{chat_title}».\n\n⚠️ Бот пока не является администратором. Дайте боту права администратора для полного функционала."
                        if bind_user_id:
                            from ..middleware.auth import create_jwt
                            _token = create_jwt(bind_user_id)
                            _url = f"{settings.APP_URL}/login?token={_token}"
                            await _send_to_user_by_id(max_api, str(inviter_id), msg,
                                buttons=[[{"type": "link", "text": "🔑 Перейти в кабинет", "url": _url}]])
                        else:
                            await _send_to_user_by_id(max_api, str(inviter_id), msg)
                except Exception as e:
                    print(f"[MAX Bot] bot_added: save chat error: {e}")
                return

            chat_id_str = str(raw_chat_id)
            try:
                chat_id_int = int(raw_chat_id)
            except (ValueError, TypeError):
                print(f"[MAX Bot] Invalid chat_id: {raw_chat_id}")
                return

            print(f"[MAX Bot] bot_added: chat_id={chat_id_str}")

            chat_title = body.get("chat", {}).get("title") or body.get("title") or ""
            chat_link = body.get("chat", {}).get("link") or body.get("link") or None
            chat_owner_id = body.get("chat", {}).get("owner_id") or None

            # Fetch chat info from API for more complete data
            if max_api:
                try:
                    chat_info = await max_api.get_chat(chat_id_str)
                    if chat_info.get("success") and chat_info.get("data"):
                        chat_title = chat_info["data"].get("title") or chat_title
                        chat_link = chat_info["data"].get("link") or chat_link
                        chat_owner_id = chat_info["data"].get("owner_id") or chat_owner_id
                        _icon = chat_info["data"].get("icon", {})
                        chat_avatar = _icon.get("url") if isinstance(_icon, dict) else None
                        print(f"[MAX Bot] bot_added: title={chat_title}, owner={chat_owner_id}")
                except Exception as e:
                    print(f"[MAX Bot] getChat failed: {e}")

            if not chat_title:
                chat_title = "MAX Channel"

            # Check admin status (with retry — MAX delays granting admin rights after bot_added)
            is_admin = False
            if max_api:
                for attempt in range(5):
                    try:
                        await asyncio.sleep(3 if attempt == 0 else 5)
                        membership = await max_api.get_membership(chat_id_str)
                        is_admin = membership.get("success") and membership.get("data", {}).get("is_admin", False)
                        print(f"[MAX Bot] bot_added: admin check #{attempt+1}: is_admin={is_admin}")
                        if is_admin:
                            break
                    except Exception as e:
                        print(f"[MAX Bot] bot_added: membership check error: {e}")
            # MAX often delays admin rights — activate anyway, ChannelActivator will verify in 5 min
            if not is_admin:
                print(f"[MAX Bot] bot_added: admin not confirmed yet, activating optimistically (ChannelActivator will verify)")
                is_admin = True

            existing = await fetch_one(
                "SELECT id, is_active, trial_used, deleted_at FROM channels WHERE max_chat_id = $1",
                chat_id_str,
            )

            # The channel creator in /members/admins may be a different person.
            # When MAX omits both IDs, wait for bot_admin_permissions_changed.
            # Legacy events may still identify the inviter. Never override a known
            # owner just because they have not registered in the cabinet yet.
            inviter_id = body.get("inviter_id") or (body.get("user") or {}).get("user_id")
            owner_max_user_id = str(chat_owner_id) if chat_owner_id else None
            bind_user_id = None
            if chat_owner_id or inviter_id:
                candidate = str(chat_owner_id or inviter_id)
                owner_row = await fetch_one("SELECT id FROM users WHERE max_user_id = $1", candidate)
                if owner_row:
                    bind_user_id = owner_row["id"]
                    owner_max_user_id = candidate

            # ВНИМАНИЕ: раньше тут был method 3 (привязка к «последнему юзеру,
            # зашедшему за 10 минут»). Это вело к ситуации, когда канал чужого
            # пользователя присваивался кому-то незарелейтенному. Убран
            # 2026-05-20. Вместо этого — храним max_user_id владельца в
            # channels.pending_owner_max_user_id, а при первой авторизации
            # этого пользователя (find_or_create_max_user) автоматически
            # привязываем все его «сиротские» каналы.

            if not existing:
                tracking_code = _generate_tracking_code()
                active_status = 1 if is_admin else 0

                # Determine join_link: if chat_link looks like a URL, use it
                _join_link = chat_link if chat_link and ("http" in chat_link or "/" in chat_link) else None
                _avatar = locals().get("chat_avatar")
                # Если владельца ещё нет в users — запомним max_user_id,
                # чтобы привязать при первой авторизации
                pending_owner = None if bind_user_id else (owner_max_user_id or None)
                await execute("""
                    INSERT INTO channels (channel_id, title, username, max_chat_id, max_connected, tracking_code, platform, is_active, user_id, owner_id, join_link, avatar_url, pending_owner_max_user_id)
                    VALUES ($1, $2, $3, $4, 1, $5, 'max', $6, $7, $8, $9, $10, $11)
                """, chat_id_int, chat_title, chat_link, chat_id_str, tracking_code, active_status, bind_user_id, bind_user_id, _join_link, _avatar, pending_owner)
                print(f"[MAX Bot] bot_added: channel created, active={active_status}, user_id={bind_user_id}, owner_max={owner_max_user_id}, pending={pending_owner}")

                # Activate trial
                new_channel = await fetch_one("SELECT id FROM channels WHERE max_chat_id = $1", chat_id_str)
                if new_channel:
                    await execute("""
                        INSERT INTO channel_billing (channel_id, plan, status, started_at, expires_at)
                        VALUES ($1, 'trial', 'active', NOW(), NOW() + INTERVAL '2 days')
                        ON CONFLICT DO NOTHING
                    """, new_channel["id"])
                    await execute("UPDATE channels SET trial_used = TRUE WHERE id = $1", new_channel["id"])

                # Notify owner using DB-stored dialog chat_id (survives restarts!)
                print(f"[MAX Bot] bot_added: notify check: bind_user_id={bind_user_id}, owner_max={owner_max_user_id}")
                if bind_user_id and owner_max_user_id:
                    try:
                        if is_admin:
                            # Generate login token for cabinet link
                            from ..middleware.auth import create_jwt
                            _token = create_jwt(bind_user_id)
                            _cabinet_url = f"{settings.APP_URL}/login?token={_token}"
                            await _send_to_user_by_id(max_api, owner_max_user_id,
                                f"✅ Канал «{chat_title}» успешно подключен!\n\n"
                                f"🔗 Код отслеживания: `{tracking_code}`\n\n"
                                f"🎁 Активирован бесплатный пробный период на 2 дня!\n\n"
                                f"⚠️ <b>Важно: сделайте ПКРеклама администратором канала</b>\n"
                                f"Откройте канал → Настройки → Администраторы → выдайте все права.\n"
                                f"Без прав администратора не будут работать: автопостинг, рассылки, "
                                f"воронки, лид-магниты и аналитика подписчиков.",
                                buttons=[[{"type": "link", "text": "🔑 Перейти в кабинет", "url": _cabinet_url}]])
                        else:
                            await _send_to_user_by_id(max_api, owner_max_user_id,
                                f"⚠️ Бот добавлен в канал «{chat_title}», но не является администратором.\n\n"
                                f"Откройте канал → Настройки → Администраторы → сделайте бота администратором.\n"
                                f"Канал подключится автоматически.")
                    except Exception as e:
                        print(f"[MAX Bot] Notify owner failed: {e}")
                elif max_api:
                    # No known owner - post in the channel itself
                    try:
                        await max_api.send_message(chat_id_str,
                            f"✅ Бот подключен!\n\n🔗 Код: `{tracking_code}`\nДля настройки напишите /start боту в ЛС.")
                    except Exception:
                        pass
            else:
                # Channel exists - update but don't re-activate trial
                active_status = 1 if is_admin else existing.get("is_active", 0)
                _join_link = chat_link if chat_link and ("http" in chat_link or "/" in chat_link) else None
                await execute("""
                    UPDATE channels SET is_active = $1, max_connected = 1, title = $2,
                        username = COALESCE($3, username),
                        user_id = COALESCE(user_id, $4),
                        owner_id = CASE WHEN user_id IS NULL THEN COALESCE(owner_id, $4) ELSE owner_id END,
                        pending_owner_max_user_id = CASE
                            WHEN user_id IS NULL AND $4 IS NULL THEN COALESCE($7, pending_owner_max_user_id)
                            ELSE NULL END,
                        join_link = COALESCE($6, join_link),
                        deleted_at = NULL
                    WHERE id = $5
                """, active_status, chat_title, chat_link, bind_user_id, existing["id"], _join_link, owner_max_user_id)

                print(f"[MAX Bot] bot_added: existing channel updated, active={active_status}, bind_user={bind_user_id}, owner_max={owner_max_user_id}")

                # Notify owner about re-connection
                if bind_user_id and owner_max_user_id:
                    try:
                        if is_admin:
                            from ..middleware.auth import create_jwt
                            _token = create_jwt(bind_user_id)
                            _cabinet_url = f"{settings.APP_URL}/login?token={_token}"
                            await _send_to_user_by_id(max_api, owner_max_user_id,
                                f"✅ Канал «{chat_title}» снова подключен!",
                                buttons=[[{"type": "link", "text": "🔑 Перейти в кабинет", "url": _cabinet_url}]])
                            print(f"[MAX Bot] bot_added: re-connect notification sent")
                        else:
                            await _send_to_user_by_id(max_api, owner_max_user_id,
                                f"⚠️ Бот снова добавлен в «{chat_title}», но не является администратором.\n"
                                f"Сделайте бота админом — канал подключится автоматически.")
                    except Exception as e:
                        print(f"[MAX Bot] Notify owner failed (re-connect): {e}")
                else:
                    print(f"[MAX Bot] bot_added: cannot notify — no bind_user_id or owner_max_user_id")

            if trusted and type(body.get("timestamp")) is int:
                await execute("""
                    UPDATE channels SET max_bot_admin_state=FALSE, max_bot_event_ms=$2
                    WHERE platform='max' AND max_chat_id=$1 AND max_connected=1
                      AND user_id IS NULL AND owner_id IS NULL AND pending_owner_max_user_id IS NULL
                      AND (max_bot_event_ms IS NULL OR max_bot_event_ms < $2)
                """, chat_id_str, body["timestamp"])

        # === bot_removed ===
        if update_type == "bot_removed":
            removed_chat_id = str(body.get("chat_id") or body.get("chat", {}).get("chat_id") or "")
            if removed_chat_id:
                # Check if it's a channel
                channel = await fetch_one(
                    "SELECT id, title, user_id FROM channels WHERE max_chat_id = $1", removed_chat_id
                )
                if channel:
                    await execute(
                        "UPDATE channels SET is_active = 0, max_connected = 0 WHERE max_chat_id = $1",
                        removed_chat_id)
                    print(f"[MAX Bot] Channel deactivated: {removed_chat_id}")

                    if channel.get("user_id"):
                        owner = await fetch_one(
                            "SELECT max_user_id FROM users WHERE id = $1 AND max_user_id IS NOT NULL",
                            channel["user_id"])
                        if owner and max_api:
                            try:
                                await _send_to_user_by_id(max_api, owner["max_user_id"],
                                    f"⚠️ Бот удалён из канала «{channel.get('title', '')}».\n\n"
                                    f"Канал деактивирован. Чтобы снова подключить:\n"
                                    f"Откройте канал → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
                            except Exception as e:
                                print(f"[MAX Bot] Notify owner on channel remove failed: {e}")

                # Check if it's a chat (bot_chats)
                bot_chat = await fetch_one(
                    "SELECT id, title, user_id FROM bot_chats WHERE chat_id = $1", removed_chat_id
                )
                if bot_chat:
                    await execute("DELETE FROM bot_chats WHERE chat_id = $1", removed_chat_id)
                    print(f"[MAX Bot] Chat removed: {removed_chat_id} ({bot_chat.get('title')})")

                    # Deactivate paid chat if exists
                    await execute(
                        "UPDATE paid_chats SET is_active = 0 WHERE chat_id = $1", removed_chat_id)

                    if bot_chat.get("user_id") and max_api:
                        owner = await fetch_one(
                            "SELECT max_user_id FROM users WHERE id = $1 AND max_user_id IS NOT NULL",
                            bot_chat["user_id"])
                        if owner:
                            try:
                                await _send_to_user_by_id(max_api, owner["max_user_id"],
                                    f"⚠️ Бот удалён из чата «{bot_chat.get('title', '')}».\n\n"
                                    f"Чат деактивирован. Чтобы снова подключить:\n"
                                    f"Откройте чат → Настройки → Администраторы → добавьте бота @{settings.MAX_BOT_USERNAME}")
                            except Exception as e:
                                print(f"[MAX Bot] Notify owner on chat remove failed: {e}")

        # === user_added / chat_member_joined ===
        if update_type in ("user_added", "chat_member_joined"):
            max_chat_id = str(body.get("chat_id") or body.get("chat", {}).get("chat_id") or "")
            user_id = str(body.get("user", {}).get("user_id") or "")
            username = body.get("user", {}).get("username") or ""
            first_name = body.get("user", {}).get("name") or body.get("user", {}).get("first_name", "")
            print(f"[MAX Bot] user_added: chat_id={max_chat_id}, user_id={user_id}, name={first_name!r}")

            # Check if this is a paid chat — kick unauthorized users
            paid_chat = await fetch_one(
                "SELECT pc.id, pc.channel_id FROM paid_chats pc WHERE pc.chat_id = $1 AND pc.is_active = 1",
                max_chat_id,
            )
            if paid_chat and user_id:
                # Не кикаем самого бота
                bot_me = await max_api.get_me() if max_api else None
                bot_user_id = str(bot_me.get("data", {}).get("user_id") or "") if (bot_me and bot_me.get("success")) else ""
                if bot_user_id and str(user_id) == bot_user_id:
                    print(f"[MAX Bot] Self-add to paid chat {max_chat_id} — skipping kick")
                    return
                # Не кикаем владельца канала и админов чата
                chat_info = await max_api.get_chat(max_chat_id) if max_api else None
                if chat_info and chat_info.get("success"):
                    if str(chat_info.get("data", {}).get("owner_id") or "") == str(user_id):
                        print(f"[MAX Bot] Owner of chat {max_chat_id} joined — skipping kick")
                        return
                # Запрашиваем роль конкретного юзера в чате
                if max_api:
                    membership = await max_api._request("GET", f"chats/{max_chat_id}/members?user_ids={user_id}")
                    if membership.get("success"):
                        mlist = membership.get("data", {}).get("members") or []
                        if mlist:
                            m = mlist[0]
                            role = str(m.get("role") or "").lower()
                            if m.get("is_owner") or m.get("is_admin") or role in ("admin", "owner", "administrator"):
                                print(f"[MAX Bot] Admin user {user_id} joined paid chat {max_chat_id} — skipping kick")
                                return
                # Владелец канала из нашей БД
                ch_row = await fetch_one(
                    "SELECT c.id, u.max_user_id AS owner_max_user_id FROM channels c "
                    "LEFT JOIN users u ON u.id = c.user_id WHERE c.id = $1",
                    paid_chat["channel_id"],
                )
                if ch_row and str(ch_row.get("owner_max_user_id") or "") == str(user_id):
                    print(f"[MAX Bot] Service channel owner {user_id} — skipping kick from paid chat {max_chat_id}")
                    return
                # Check if user has active membership
                member = await fetch_one(
                    "SELECT id FROM paid_chat_members WHERE paid_chat_id = $1 AND max_user_id = $2 AND status = 'active'",
                    paid_chat["id"], user_id,
                )
                if not member:
                    # Not paid — kick
                    if max_api:
                        try:
                            resp = await max_api.remove_chat_member(max_chat_id, user_id)
                            if resp and resp.get("success"):
                                print(f"[MAX Bot] Kicked unpaid user {user_id} from paid chat {max_chat_id}")
                            else:
                                print(f"[MAX Bot] remove_chat_member FAILED for user {user_id} chat {max_chat_id}: {resp.get('error') if resp else 'no response'}")
                            # Notify user (best-effort)
                            try:
                                await _send_to_user_by_id(max_api, user_id,
                                    f"⚠️ Для доступа к этому чату необходима оплата.\n\nОплатите подписку, чтобы получить доступ.")
                            except Exception as ne:
                                print(f"[MAX Bot] Notify unpaid user failed: {ne}")
                        except Exception as e:
                            print(f"[MAX Bot] Exception kicking unpaid user: {e}")
                    return

            channel = await fetch_one(
                "SELECT id, platform FROM channels WHERE max_chat_id = $1",
                max_chat_id,
            )
            if not channel:
                print(f"[MAX Bot] user_added: NO channel for max_chat_id={max_chat_id} — skipping")
                return
            print(f"[MAX Bot] user_added: matched channel id={channel['id']}")
            if not user_id:
                print(f"[MAX Bot] user_added: missing user id for channel={channel['id']} — skipping")
                return

            # Last-touch attribution is allowed only among visits whose MAX
            # identity was verified. Unverified and already-converted visits
            # cannot receive a subscription.
            visit = None
            if user_id:
                visit = await fetch_one("""
                    SELECT v.id FROM visits v
                    WHERE v.channel_id = $1
                      AND v.max_user_id = $2
                      AND v.identity_verified_at IS NOT NULL
                      AND v.visited_at > NOW() - INTERVAL '7 days'
                      AND NOT EXISTS (
                          SELECT 1 FROM subscriptions s WHERE s.visit_id = v.id
                      )
                    ORDER BY v.visited_at DESC LIMIT 1
                """, channel["id"], user_id)

            sub_id = None
            try:
                sub_id = await execute_returning_id("""
                    INSERT INTO subscriptions
                        (channel_id, telegram_id, max_user_id, username, first_name,
                         visit_id, platform, attribution_status,
                         attribution_verified_at, attribution_reason)
                    VALUES ($1, NULL, $2, $3, $4, $5, 'max', $6,
                            CASE WHEN $5::integer IS NULL THEN NULL ELSE NOW() END,
                            CASE WHEN $5::integer IS NULL THEN 'no_verified_visit'
                                 ELSE 'verified_max_identity' END)
                    ON CONFLICT DO NOTHING
                    RETURNING id
                """, channel["id"], user_id, username, first_name,
                    visit["id"] if visit else None,
                    "verified" if visit else "unattributed")
                print(f"[MAX Bot] Subscription: user={username or user_id}, channel={channel['id']}, sub_id={sub_id}")
                if sub_id and visit:
                    print(f"[track] subscription {sub_id} linked to visit {visit['id']}")
                    await execute(
                        """UPDATE pending_conversions
                              SET subscription_id = $1, subscribed_at = COALESCE(subscribed_at, NOW())
                            WHERE visit_id = $2 AND subscription_id IS NULL""",
                        sub_id, visit["id"],
                    )
                    try:
                        from ..services.conversion_pixels import fire_server_goals_safe
                        await fire_server_goals_safe(sub_id)
                    except Exception as fire_err:
                        print(f"[track] server-fire dispatch failed: {fire_err}")
                if not sub_id:
                    print(f"[MAX Bot] Subscription duplicate ignored: user={user_id}, channel={channel['id']}")
            except Exception as e:
                print(f"[MAX Bot] Subscription error: {e}")

            # Notify owner
            try:
                from ..services.messenger import notify_owner
                source = "прямой"
                if visit:
                    v = await fetch_one("SELECT utm_source, utm_campaign FROM visits WHERE id = $1", visit["id"])
                    if v and v.get("utm_source"):
                        source = v["utm_source"] + (f" / {v['utm_campaign']}" if v.get("utm_campaign") else "")
                ch = await fetch_one("SELECT title FROM channels WHERE id = $1", channel["id"])
                await notify_owner(channel["id"],
                    f"🔔 Новый подписчик в «{ch.get('title', 'канале') if ch else 'канале'}»!\n"
                    f"👤 {first_name or ''}{' @' + username if username else ''}\n"
                    f"📊 Источник: {source}")
            except Exception:
                pass

    except Exception as e:
        import traceback
        print(f"[MAX Bot] Error processing {update_type}: {e}")
        traceback.print_exc()
        # Do NOT re-raise — return gracefully so MAX doesn't retry and cause duplicates


# ---- Webhook endpoint ----

@router.post("/")
async def max_webhook(request: Request):
    body = await request.json()
    update_type = body.get("update_type", "unknown")
    secret = settings.MAX_WEBHOOK_SECRET
    if secret and not secrets.compare_digest(request.headers.get("X-Max-Bot-Api-Secret", ""), secret):
        raise HTTPException(status_code=403)
    if update_type == "bot_admin_permissions_changed" and not secret:
        raise HTTPException(status_code=403)
    print(f"[MAX Bot] Webhook received: {update_type}, body: {body}")

    # Log raw webhook for debugging
    try:
        import json as _json
        await execute(
            "INSERT INTO webhook_logs (platform, event_type, raw_body) VALUES ('max', $1, $2::jsonb)",
            update_type, _json.dumps(body, ensure_ascii=False),
        )
    except Exception as log_err:
        print(f"[MAX Bot] Failed to log webhook: {log_err}")

    await process_max_update(body, trusted=bool(secret))
    return {"success": True}


@router.get("/debug-logs", include_in_schema=False)
async def debug_webhook_logs():
    """Endpoint удалён из публичного API.

    Раньше отдавал последние 20 webhook-событий MAX с PII (max_user_id,
    имена подписчиков) без авторизации. Это была критическая утечка.

    Для отладки используйте логи контейнера:
      docker-compose logs --tail=200 app | grep MAX
    или запрос напрямую к БД с админ-доступом:
      SELECT * FROM webhook_logs ORDER BY id DESC LIMIT 20;
    """
    raise HTTPException(status_code=404, detail="Not found")


# ---- Long polling fallback ----

async def _max_poll_loop():
    from ..services.max_api import get_max_api
    await asyncio.sleep(8)

    max_api = get_max_api()
    if not max_api:
        print("[MAX Bot] No token, polling disabled")
        return

    # Verify token works
    me = await max_api.get_me()
    if not me.get("success"):
        print(f"[MAX Bot] getMe failed: {me.get('error')} — polling aborted")
        return
    print(f"[MAX Bot] Bot: {me.get('data', {}).get('name', 'unknown')} (id={me.get('data', {}).get('user_id', '?')})")

    # Check if webhooks are active — if so, skip polling (webhook mode)
    try:
        subs_result = await max_api.get_subscriptions()
        if subs_result.get("success"):
            subscriptions = subs_result.get("data", {}).get("subscriptions", [])
            if subscriptions:
                print(f"[MAX Bot] Active webhooks found ({len(subscriptions)}), polling disabled — using webhook mode")
                for sub in subscriptions:
                    print(f"[MAX Bot]   webhook: {sub.get('url')}")
                return
            else:
                print("[MAX Bot] No webhooks found, starting polling")
    except Exception as e:
        print(f"[MAX Bot] Webhook check failed: {e}")

    # Restore marker from DB (survives restarts)
    marker = None
    try:
        row = await fetch_one("SELECT value FROM _kv WHERE key = 'max_poll_marker'")
        if row:
            marker = row["value"]
            print(f"[MAX Bot] Restored marker: {marker}")
    except Exception:
        # _kv table might not exist yet
        try:
            await execute("CREATE TABLE IF NOT EXISTS _kv (key TEXT PRIMARY KEY, value TEXT)")
        except Exception:
            pass
    print("[MAX Bot] Polling started")

    while True:
        try:
            result = await max_api.get_updates(marker=marker, timeout=30)
            if not result.get("success"):
                print(f"[MAX Bot] get_updates failed: {result.get('error')}")
                await asyncio.sleep(5)
                continue
            data = result.get("data", {})
            updates = data.get("updates", [])
            if updates:
                print(f"[MAX Bot] Got {len(updates)} updates")
            for upd in updates:
                try:
                    await process_max_update(upd)
                except Exception as ue:
                    import traceback
                    print(f"[MAX Bot] Update processing error: {ue}")
                    traceback.print_exc()
            new_marker = data.get("marker")
            if new_marker and new_marker != marker:
                marker = new_marker
                try:
                    await execute("INSERT INTO _kv (key, value) VALUES ('max_poll_marker', $1) ON CONFLICT(key) DO UPDATE SET value = $1", marker)
                except Exception:
                    pass
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[MAX Bot] Poll error: {e}")
            await asyncio.sleep(5)


def start_max_polling():
    global _poll_task
    if not settings.MAX_BOT_TOKEN:
        return
    _poll_task = asyncio.create_task(_max_poll_loop())


def stop_max_polling():
    global _poll_task
    if _poll_task:
        _poll_task.cancel()
        _poll_task = None
