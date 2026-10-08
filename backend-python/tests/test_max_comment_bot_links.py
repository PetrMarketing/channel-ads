"""Behavioural regressions for MAX comment links after a transient /me failure."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.routes import pins
from app.services import max_api


class FakeMax:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    async def get_me(self):
        self.calls += 1
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


def install(monkeypatch, responses, cache=None):
    api = FakeMax(responses)
    monkeypatch.setattr(max_api, "get_max_api", lambda: api)
    monkeypatch.setattr(pins, "_cached_max_bot_link_id", cache)
    return api


@pytest.mark.parametrize("failure", [
    {"success": False, "error": "temporary failure"},
    {"success": False, "data": {"username": "id999_bot"}},
    {"success": True, "data": {}},
    {"success": True, "data": None},
    {"success": True, "data": {"user_id": None}},
    {"success": True, "data": {"user_id": False}},
    {"success": True, "data": {"user_id": -1}},
    None,
    TimeoutError("temporary failure"),
])
def test_failed_lookup_is_not_cached_and_recovery_is_retried(monkeypatch, failure):
    api = install(monkeypatch, [failure, {
        "success": True, "data": {"username": "id575307462228_3_bot", "user_id": 123},
    }])

    async def scenario():
        with pytest.raises(HTTPException) as error:
            await pins._get_max_bot_link_id()
        assert error.value.status_code == 503
        assert pins._cached_max_bot_link_id is None
        assert await pins._get_max_bot_link_id() == "575307462228_3"
        assert await pins._get_max_bot_link_id() == "575307462228_3"
        assert api.calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("data,expected", [
    ({"username": "id123_bot", "user_id": 456}, "123"),
    ({"username": "id123_3_bot", "user_id": 456}, "123_3"),
    ({"user_id": 456}, "456"),
    ({"username": None, "user_id": "456"}, "456"),
])
def test_valid_identity_and_legacy_empty_cache(monkeypatch, data, expected):
    api = install(monkeypatch, [{"success": True, "data": data}], cache="")
    assert asyncio.run(pins._get_max_bot_link_id()) == expected
    assert api.calls == 1


def test_missing_bot_prevents_link_creation(monkeypatch):
    monkeypatch.setattr(max_api, "get_max_api", lambda: None)
    monkeypatch.setattr(pins, "_cached_max_bot_link_id", None)
    with pytest.raises(HTTPException) as error:
        asyncio.run(pins._get_max_bot_link_id())
    assert error.value.status_code == 503
    assert pins._cached_max_bot_link_id is None


def test_comment_button_retries_after_failure_without_losing_post_or_count(monkeypatch):
    api = install(monkeypatch, [
        {"success": False},
        {"success": True, "data": {"username": "id123_3_bot"}},
    ])

    async def count(*args):
        return {"cnt": 10}

    monkeypatch.setattr(pins, "fetch_one", count)
    buttons = [{"type": "comments", "text": "Комментарии"},
               {"type": "link", "url": "https://max.ru/channel_ucpartner", "text": "Канал"}]

    async def scenario():
        with pytest.raises(HTTPException):
            await pins._resolve_buttons(buttons, {"platform": "max"}, 5012, "content")
        resolved = json.loads(await pins._resolve_buttons(buttons, {"platform": "max"}, 5012, "content"))
        assert resolved[0] == {"text": "Комментарии (10)", "type": "link",
                               "url": "https://max.ru/id123_3_bot?startapp=comments_content_5012"}
        assert resolved[1] == buttons[1]
        assert api.calls == 2

    asyncio.run(scenario())


def test_telegram_comment_link_does_not_call_max(monkeypatch):
    api = install(monkeypatch, [])
    monkeypatch.setattr(pins, "_cached_tg_bot_username", "existing_bot")

    async def count(*args):
        return {"cnt": 0}

    monkeypatch.setattr(pins, "fetch_one", count)
    resolved = asyncio.run(pins._resolve_buttons([{"type": "comments"}], {"platform": "telegram"}, 1353, "content"))
    assert json.loads(resolved)[0]["url"] == "https://t.me/existing_bot?start=comments_content_1353"
    assert api.calls == 0
