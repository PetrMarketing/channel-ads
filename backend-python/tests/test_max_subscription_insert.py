"""Регрессия типов visit_id при записи подписок из вебхука MAX."""
import asyncio
import os
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app import database
from app.routes import max_webhook
from app.services import conversion_pixels, messenger


@pytest.mark.skipif(not os.getenv("MAX_TEST_DSN"), reason="Нужен тестовый PostgreSQL")
def test_subscription_insert(monkeypatch):
    """Проверяем обе ветки атрибуции на реальном PostgreSQL без внешних отправок."""
    monkeypatch.setattr(messenger, "notify_owner", AsyncMock())
    fire = AsyncMock()
    monkeypatch.setattr(conversion_pixels, "fire_server_goals_safe", fire)
    asyncio.run(check_subscription_insert(fire))


async def check_subscription_insert(fire):
    """Изолируем таблицы от рабочих данных и проверяем привязку конверсии."""
    conn = await asyncpg.connect(os.environ["MAX_TEST_DSN"])
    token = database.request_connection.set(conn)
    try:
        async with conn.transaction():
            # Как в 001_initial_schema.sql, subscriptions.visit_id имеет тип INTEGER.
            await conn.execute("""
                SET LOCAL search_path = pg_temp;
                CREATE TEMP TABLE paid_chats(id int, channel_id int, chat_id text, is_active int);
                CREATE TEMP TABLE channels(id int, platform text, max_chat_id text, title text);
                CREATE TEMP TABLE visits(id int PRIMARY KEY, channel_id int, max_user_id text,
                    visited_at timestamp, identity_verified_at timestamp, utm_source text, utm_campaign text);
                CREATE TEMP TABLE subscriptions(id serial PRIMARY KEY, channel_id int, telegram_id text,
                    max_user_id text, username text, first_name text, visit_id integer REFERENCES visits(id),
                    platform text, attribution_status text, attribution_verified_at timestamp,
                    attribution_reason text, UNIQUE(channel_id, max_user_id));
                CREATE TEMP TABLE pending_conversions(visit_id bigint, subscription_id bigint, subscribed_at timestamp);
                INSERT INTO channels VALUES (1, 'max', '-12', 'Тест');
                INSERT INTO visits VALUES (42, 1, '8', now(), now()), (43, 1, '9', now(), NULL);
                INSERT INTO pending_conversions(visit_id) VALUES (42);
            """)
            for event, uid in [('user_added', 8), ('chat_member_joined', 9), ('user_added', 8)]:
                await max_webhook.process_max_update({
                    'update_type': event, 'chat_id': -12, 'user': {'user_id': uid},
                })
            rows = await conn.fetch("""
                SELECT max_user_id, visit_id, attribution_status, attribution_verified_at IS NOT NULL,
                       attribution_reason FROM subscriptions ORDER BY max_user_id
            """)
            assert [tuple(row) for row in rows] == [
                ('8', 42, 'verified', True, 'verified_max_identity'),
                ('9', None, 'unattributed', False, 'no_verified_visit'),
            ]
            sub_id = await conn.fetchval("SELECT id FROM subscriptions WHERE visit_id=42")
            assert await conn.fetchval("SELECT subscription_id FROM pending_conversions") == sub_id
            fire.assert_awaited_once_with(sub_id)
    finally:
        database.request_connection.reset(token)
        await conn.close()
