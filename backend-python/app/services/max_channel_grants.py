"""Attribute an unclaimed MAX channel to the human granting bot admin rights."""
from ..database import execute, fetch_one


APPLY_GRANT = """
WITH candidate AS (
    SELECT min(id) AS id FROM users WHERE max_user_id = $2 HAVING count(*) <= 1
)
UPDATE channels AS c
SET user_id = candidate.id, owner_id = candidate.id,
    pending_owner_max_user_id = CASE WHEN candidate.id IS NULL THEN $2 END,
    max_bot_admin_state = TRUE, max_bot_event_ms = $3
FROM candidate
WHERE c.platform = 'max' AND c.max_chat_id = $1 AND c.max_connected = 1
  AND c.deleted_at IS NULL AND c.user_id IS NULL AND c.owner_id IS NULL
  AND c.pending_owner_max_user_id IS NULL
  AND (c.max_bot_event_ms IS NULL OR c.max_bot_event_ms < $3)
  AND (c.max_bot_admin_state IS FALSE OR
       (c.max_bot_admin_state IS NULL AND $4))
"""


async def handle_permissions(body, api):
    if not api or body.get("is_channel") is not True:
        return
    chat, bot, actor, ts = (body.get(k) for k in ("chat_id", "bot_id", "user_id", "timestamp"))
    if not all(type(v) is int and v for v in (chat, bot, actor, ts)) or actor == bot:
        return
    chat = str(chat)
    channel = await fetch_one("""
        SELECT max_bot_admin_state FROM channels
        WHERE platform='max' AND max_chat_id=$1 AND max_connected=1 AND deleted_at IS NULL
          AND user_id IS NULL AND owner_id IS NULL AND pending_owner_max_user_id IS NULL
    """, chat)
    if not channel:
        return
    membership = await api.get_membership(chat)
    me = membership.get("data") or {}
    if not membership.get("success") or me.get("user_id") != bot:
        return
    joined = me.get("join_time")
    if type(joined) is not int or ts < joined:
        return
    if body.get("is_admin") is False:
        await execute("""
            UPDATE channels SET max_bot_admin_state=FALSE, max_bot_event_ms=$2
            WHERE platform='max' AND max_chat_id=$1 AND max_connected=1 AND deleted_at IS NULL
              AND user_id IS NULL AND owner_id IS NULL AND pending_owner_max_user_id IS NULL
              AND (max_bot_event_ms IS NULL OR max_bot_event_ms < $2)
        """, chat, ts)
        return
    if body.get("is_admin") is not True or me.get("is_admin") is not True:
        return
    # For older rows, only accept a grant at connection time or after an observed
    # revocation. A later permissions edit alone does not identify the installer.
    initial = ts - joined <= 60_000
    if channel["max_bot_admin_state"] is None and not initial:
        return
    if not await api.is_human_admin(chat, actor):
        return
    await execute(APPLY_GRANT, chat, str(actor), ts, initial)
