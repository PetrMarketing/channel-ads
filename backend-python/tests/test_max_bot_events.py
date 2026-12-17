"""Run real MAX update handling with simulated HTTP and database responses."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.routes import max_webhook as webhook
from app.services import max_api, max_channel_grants as grants


@pytest.fixture
def bot(monkeypatch):
    api = max_api.MaxApi("test")
    api.get_chat = AsyncMock(return_value={"success": True, "data": {"title": "Test"}})
    api.get_membership = AsyncMock(return_value={"success": True, "data": {"is_admin": True}})
    api._request = AsyncMock(return_value={"success": True, "data": {"members": [
        {"is_admin": True, "user_id": 11, "is_bot": False},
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
    event(timestamp=1000, **fields)
    bot._request.assert_not_awaited()
    args = webhook.execute.await_args_list[0].args
    assert "INSERT INTO channels" in args[0]
    assert args[7:9] == (None, None)
    assert webhook.execute.await_args.args[1:] == ("-123", 1000)


def test_unregistered_owner_precedes_legacy_inviter(bot):
    bot.get_chat.return_value["data"]["owner_id"] = 44
    event(user={"user_id": 11})
    bot._request.assert_not_awaited()
    assert webhook.execute.await_args.args[-1] == "44"
    assert webhook.execute.await_args.args[7:9] == (None, None)


def test_reconnect_remembers_pending_owner(bot):
    bot.get_chat.return_value["data"]["owner_id"] = 33
    webhook.fetch_one.side_effect = [{"id": 5}, None]
    event(user=None)
    args = webhook.execute.await_args.args
    assert "UPDATE channels" in args[0] and "pending_owner_max_user_id" in args[0]
    assert args[5] == 5 and args[-1] == "33"


def test_admin_lookup_failure_does_not_drop_channel(bot):
    bot.get_chat.side_effect = TimeoutError()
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


@pytest.fixture
def grant(bot, monkeypatch):
    bot.get_membership.return_value["data"].update(user_id=99, join_time=1000)
    monkeypatch.setattr(grants, "fetch_one", AsyncMock(return_value={"max_bot_admin_state": None}))
    monkeypatch.setattr(grants, "execute", AsyncMock())
    return dict(timestamp=19000, user_id=11, bot_id=99, is_admin=True)


def test_existing_orphan_uses_grantor_instead_of_creator(grant):
    event("bot_admin_permissions_changed", **grant)
    grants.execute.assert_awaited_once_with(grants.APPLY_GRANT, "-123", "11", 19000, True)


@pytest.mark.parametrize("changes", [
    {"is_channel": False}, {"bot_id": 88}, {"user_id": 22}, {"user_id": 55},
    {"timestamp": 999}, {"timestamp": 999999}, {"user_id": None}, {"is_admin": None},
])
def test_unrelated_or_ambiguous_permissions_do_not_bind(grant, changes):
    event("bot_admin_permissions_changed", **(grant | changes))
    grants.execute.assert_not_awaited()


def test_regrant_after_observed_revocation(grant):
    event("bot_admin_permissions_changed", **(grant | {"is_admin": False}))
    assert "max_bot_admin_state=FALSE" in grants.execute.await_args.args[0]
    grants.fetch_one.return_value = {"max_bot_admin_state": False}
    event("bot_admin_permissions_changed", **(grant | {"timestamp": 999999}))
    grants.execute.assert_awaited_with(grants.APPLY_GRANT, "-123", "11", 999999, False)


def test_unsigned_webhook_cannot_claim_channel(grant, monkeypatch):
    monkeypatch.setattr(webhook.settings, "MAX_WEBHOOK_SECRET", "")
    request = AsyncMock()
    request.json.return_value = dict(grant, update_type="bot_admin_permissions_changed")
    with pytest.raises(webhook.HTTPException) as exc:
        asyncio.run(webhook.max_webhook(request))
    assert exc.value.status_code == 403
    grants.execute.assert_not_awaited()


def test_untrusted_add_cannot_arm_legacy_channel(bot):
    asyncio.run(webhook.process_max_update({
        "update_type": "bot_added", "chat_id": -123, "is_channel": True, "timestamp": 1000,
    }, trusted=False))
    assert all("max_bot_admin_state" not in call.args[0] for call in webhook.execute.await_args_list)


@pytest.mark.parametrize("secret", ["wrong", "expected"])
def test_webhook_grant_requires_matching_secret(grant, monkeypatch, secret):
    monkeypatch.setattr(webhook.settings, "MAX_WEBHOOK_SECRET", "expected")
    request = AsyncMock()
    request.headers = {"X-Max-Bot-Api-Secret": secret}
    request.json.return_value = dict(grant, update_type="bot_admin_permissions_changed",
                                     chat_id=-123, is_channel=True)
    if secret == "wrong":
        with pytest.raises(webhook.HTTPException) as exc:
            asyncio.run(webhook.max_webhook(request))
        assert exc.value.status_code == 403
        grants.execute.assert_not_awaited()
    else:
        asyncio.run(webhook.max_webhook(request))
        grants.execute.assert_awaited_once_with(grants.APPLY_GRANT, "-123", "11", 19000, True)
