"""Run real MAX update handling with simulated HTTP and database responses."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.routes import max_webhook as webhook
from app.services import max_api


@pytest.fixture
def bot(monkeypatch):
    api = max_api.MaxApi("test")
    api.get_chat = AsyncMock(return_value={"success": True, "data": {"title": "Test"}})
    api.get_membership = AsyncMock(return_value={"success": True, "data": {"is_admin": True}})
    api._request = AsyncMock(return_value={"success": True, "data": {"members": [
        {"is_admin": True, "user_id": 11},
        {"is_owner": True, "user_id": 22, "is_bot": True},
        {"is_owner": True, "user_id": 33, "is_bot": False},
    ]}})
    api.send_message = AsyncMock()
    monkeypatch.setattr(max_api, "_max_api_instance", api)
    monkeypatch.setattr(webhook.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(webhook, "fetch_one", AsyncMock(return_value=None))
    monkeypatch.setattr(webhook, "execute", AsyncMock())
    monkeypatch.setattr(webhook, "_send_to_user_by_id", AsyncMock())
    return api


def event(kind="bot_added", **fields):
    asyncio.run(webhook.process_max_update({
        "update_type": kind, "chat_id": -123, "is_channel": True, **fields,
    }))


@pytest.mark.parametrize("fields", [{}, {"user": None}])
def test_channel_without_actor(bot, fields):
    webhook.fetch_one.side_effect = [None, {"id": 7}, None]
    event(**fields)
    bot._request.assert_awaited_once_with("GET", "chats/-123/members/admins", timeout_seconds=5)
    assert webhook.fetch_one.await_args_list[1].args[1] == "33"
    args = webhook.execute.await_args.args
    assert "INSERT INTO channels" in args[0]
    assert args[7:9] == (7, 7)


def test_unregistered_owner_precedes_legacy_inviter(bot):
    bot.get_chat.return_value["data"]["owner_id"] = 44
    event(user={"user_id": 11})
    bot._request.assert_not_awaited()
    assert webhook.execute.await_args.args[-1] == "44"
    assert webhook.execute.await_args.args[7:9] == (None, None)


def test_reconnect_remembers_pending_owner(bot):
    webhook.fetch_one.side_effect = [{"id": 5}, None]
    event(user=None)
    args = webhook.execute.await_args.args
    assert "UPDATE channels" in args[0] and "pending_owner_max_user_id" in args[0]
    assert args[5] == 5 and args[-1] == "33"


def test_admin_lookup_failure_does_not_drop_channel(bot):
    bot._request.side_effect = TimeoutError()
    event(user=None)
    args = webhook.execute.await_args.args
    assert "INSERT INTO channels" in args[0]
    assert args[7:9] == (None, None) and args[-1] is None


@pytest.mark.parametrize("fields", [{}, {"user": None}])
def test_remove_channel_without_actor(bot, fields):
    webhook.fetch_one.side_effect = [{"id": 5, "user_id": 7}, {"max_user_id": "33"}, None]
    event("bot_removed", **fields)
    sql, chat = webhook.execute.await_args.args
    assert "is_active = 0, max_connected = 0" in sql and chat == "-123"
    assert webhook._send_to_user_by_id.await_args.args[1] == "33"


@pytest.mark.parametrize("user, expected", [(None, None), ({"user_id": 11}, 7)])
def test_group_chat_inviter(bot, user, expected):
    webhook.fetch_one.return_value = {"id": 7}
    event(is_channel=False, user=user)
    args = webhook.execute.await_args.args
    assert "INSERT INTO bot_chats" in args[0] and args[3] == expected
    bot._request.assert_not_awaited()
