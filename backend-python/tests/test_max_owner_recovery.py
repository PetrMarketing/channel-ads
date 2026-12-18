"""Owner recovery without replaying bot events."""
import asyncio
import json
import os
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app import database
from app.services.max_api import MaxApi
from app.services.max_owner_recovery import recover_channels


def owner(uid):
    return {"user_id": uid, "is_owner": True, "is_bot": False}


@pytest.mark.parametrize("members,expected", [
    ([{"user_id": 7, "is_admin": True}, owner(42)], 42),
    ([owner(42), owner(8)], None),
    ([{**owner(42), "is_bot": True}], None),
    ([owner(None)], None),
    ([{"user_id": 7, "is_admin": True}], None),
])
def test_owner_only(members, expected):
    api = MaxApi("test")
    api._request = AsyncMock(return_value={"success": True, "data": {"members": members}})
    assert asyncio.run(api.get_channel_owner_id("-11")) == expected


@pytest.mark.skipif(not os.getenv("MAX_TEST_DSN"), reason="requires PostgreSQL")
def test_recovery_and_both_cabinets():
    asyncio.run(check_database(os.environ["MAX_TEST_DSN"]))


async def check_database(dsn):
    from app.routes import channels, admin
    conn = await asyncpg.connect(dsn)
    token = database.request_connection.set(conn)
    try:
        async with conn.transaction():
            await conn.execute("""
                SET LOCAL search_path=pg_temp;
                CREATE TEMP TABLE users(id int, max_user_id text, first_name text, username text, email text);
                CREATE TEMP TABLE channels(id int, max_chat_id text, title text, tracking_code text,
                    platform text DEFAULT 'max', max_connected int DEFAULT 1, deleted_at timestamp,
                    created_at timestamp DEFAULT now(), user_id int, owner_id int,
                    pending_owner_max_user_id text, max_bot_event_ms bigint);
                CREATE TEMP TABLE channel_billing(channel_id int, status text, expires_at timestamp,
                    created_at timestamp, max_users int, plan text);
                CREATE TEMP TABLE channel_staff(channel_id int, user_id int, role text, created_at timestamp);
                INSERT INTO users VALUES (1,'42','Ирина'),(2,'77','Олег'),(3,'77','Анна');
                INSERT INTO channels(id,max_chat_id,title,tracking_code)
                    SELECT i, (-i)::text, 'Канал '||i, 'code'||i FROM generate_series(1,10) i;
                UPDATE channels SET user_id=2, owner_id=2 WHERE id=3;
                UPDATE channels SET deleted_at=now() WHERE id=4;
                UPDATE channels SET max_connected=0 WHERE id=5;
                UPDATE channels SET platform='telegram' WHERE id=6;
                UPDATE channels SET max_bot_event_ms=extract(epoch from now())*1000 WHERE id=7;
            """)
            async def lookup(chat):
                if chat == '-8':
                    await conn.execute("UPDATE channels SET user_id=2,owner_id=2 WHERE id=8")
                if chat == '-9':
                    raise TimeoutError()
                return {'-2': 55, '-10': 77}.get(chat, 42)

            api = AsyncMock()
            api.get_channel_owner_id.side_effect = lookup
            assert await recover_channels(api) == 2
            assert [c.args[0] for c in api.get_channel_owner_id.await_args_list] == [
                '-1', '-2', '-8', '-9', '-10']
            assert await recover_channels(api) == 0
            assert await conn.fetchval("SELECT count(*) FROM channels WHERE owner_id=1") == 1
            assert await conn.fetchval("SELECT owner_id FROM channels WHERE id=8") == 2
            assert await conn.fetchval("SELECT pending_owner_max_user_id FROM channels WHERE id=2") == '55'
            cabinet = await channels.list_channels(user={"id": 1})
            assert [c['id'] for c in cabinet['channels']] == [1]
            panel = await admin.list_channels(1, 20, "", "", "", {})
            assert next(c for c in panel['channels'] if c['id']==1)['owner_name']=='Ирина'
            await conn.execute("INSERT INTO users VALUES (4,'55','Инна')")
            assert await recover_channels(api) == 1
            assert await conn.fetchval("SELECT user_id FROM channels WHERE id=2") == 4
            return json.dumps([panel, cabinet], default=str)
    finally:
        database.request_connection.reset(token)
        await conn.close()
