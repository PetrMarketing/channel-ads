"""Repair existing MAX channel links independently of future bot events."""
import asyncio
import logging

from ..database import execute, fetch_all

log = logging.getLogger(__name__)

# Leave new connections time to receive the original admin grant. Older rows
# without event history are eligible immediately on the first startup scan.
ELIGIBLE = """
    platform = 'max' AND max_connected = 1 AND deleted_at IS NULL
    AND user_id IS NULL AND owner_id IS NULL AND max_chat_id IS NOT NULL
    AND (max_bot_event_ms IS NULL OR
         max_bot_event_ms < EXTRACT(EPOCH FROM NOW() - INTERVAL '5 minutes') * 1000)
"""

# Recheck the snapshot inside UPDATE. A grant, reconnect or manual assignment
# while MAX was responding must take precedence over this background scan.
BIND = f"""
    WITH candidate AS (
        SELECT min(id) AS uid FROM users WHERE max_user_id = $3 HAVING count(*) <= 1
    )
    UPDATE channels SET user_id = candidate.uid, owner_id = candidate.uid,
        pending_owner_max_user_id = CASE WHEN candidate.uid IS NULL THEN $3 END
    FROM candidate
    WHERE {ELIGIBLE} AND id = $1 AND max_chat_id = $2
      AND max_bot_event_ms IS NOT DISTINCT FROM $4::bigint
      AND (pending_owner_max_user_id IS NULL OR
           (pending_owner_max_user_id = $3 AND candidate.uid IS NOT NULL))
"""


async def recover_channels(api):
    rows = await fetch_all(f"""
        SELECT id, max_chat_id, pending_owner_max_user_id, max_bot_event_ms
        FROM channels WHERE {ELIGIBLE}
        AND (pending_owner_max_user_id IS NULL OR EXISTS (
            SELECT 1 FROM users WHERE max_user_id = channels.pending_owner_max_user_id
        )) ORDER BY id
    """)
    updated = 0
    for row in rows:
        try:
            chat = row["max_chat_id"]
            owner = row["pending_owner_max_user_id"]
            if not owner:
                await asyncio.sleep(0.15)
                owner = await api.get_channel_owner_id(chat)
            if owner:
                result = await execute(BIND, row["id"], chat, str(owner), row["max_bot_event_ms"])
                updated += int(result == "UPDATE 1")
        except Exception:
            log.exception("MAX owner lookup failed for channel %s", row["id"])
    if rows:
        log.info("MAX ownership scan: checked=%s updated=%s", len(rows), updated)
    return updated


async def recovery_loop():
    from .max_api import get_max_api
    while True:
        try:
            api = get_max_api()
            if api:
                await recover_channels(api)
        except Exception:
            log.exception("MAX channel ownership scan failed")
        await asyncio.sleep(300)
