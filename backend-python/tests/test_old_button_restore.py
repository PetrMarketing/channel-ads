"""Recovery of historical keyboards; transport is isolated from customer MAX."""
import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.services import max_api, post_button_refresh as refresh


def cli():
    spec = importlib.util.spec_from_file_location('refresh_cli', Path(__file__).resolve().parents[1] / 'scripts/refresh_post_buttons.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_includes_plain_links_and_legacy_magnet():
    module = cli()
    assert module._wants('[{"text":"Site","url":"https://example.com"}]', 'all')
    assert not module._wants('[]', 'all')
    buttons = refresh.stored_buttons({'inline_buttons': '[]', 'lead_magnet_id': 7, 'lm_button_text': 'Download'})
    assert module._wants(buttons, 'lead_magnet')
    assert buttons[0]['text'] == 'Download'
    assert refresh.stored_buttons({'inline_buttons': '[{"type":"comments"}]', 'lead_magnet_id': 7}) == [{'type': 'comments'}]


@pytest.mark.parametrize('buttons', ['broken', '{"type":"comments"}'])
def test_invalid_stored_keyboard_is_not_silently_skipped(buttons):
    with pytest.raises(ValueError):
        refresh.stored_buttons({'inline_buttons': buttons})


def test_bulk_includes_published_pins_and_reports_failures(monkeypatch):
    module = cli()
    queries = []
    async def fetch(query, *args):
        queries.append(query)
        if 'content_posts' in query:
            return [{'id': 11, 'inline_buttons': '[{"text":"Site","url":"https://example.com"}]'}]
        return [{'id': 12, 'inline_buttons': None, 'lead_magnet_id': 7}]
    monkeypatch.setattr(module, 'fetch_all', fetch)
    monkeypatch.setattr(module, 'init_database', AsyncMock())
    monkeypatch.setattr(module, 'init_max_api', lambda: None)
    transport = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(module, 'refresh_post_buttons', transport)
    monkeypatch.setattr(module.asyncio, 'sleep', AsyncMock())
    monkeypatch.setattr('sys.argv', ['refresh', '--platform=max'])
    with pytest.raises(SystemExit) as error:
        asyncio.run(module.main())
    assert error.value.code == 1
    assert "IN ('published', 'pinned')" in queries[1]
    assert [call.args for call in transport.call_args_list] == [('content', 11), ('pin', 12)]
    assert all(call.kwargs == {'verify': True} for call in transport.call_args_list)


def test_dry_run_never_edits(monkeypatch):
    module = cli()
    monkeypatch.setattr(module, 'fetch_all', AsyncMock(return_value=[{'id': 11, 'inline_buttons': '[{"type":"callback","payload":"lm_x"}]'}]))
    monkeypatch.setattr(module, 'init_database', AsyncMock())
    monkeypatch.setattr(module, 'init_max_api', lambda: None)
    transport = AsyncMock()
    monkeypatch.setattr(module, 'refresh_post_buttons', transport)
    monkeypatch.setattr('sys.argv', ['refresh', '--platform=max', '--dry-run'])
    asyncio.run(module.main())
    transport.assert_not_awaited()


BUTTONS = [[{'type': 'callback', 'text': 'Download', 'payload': 'lm_x'}]]
SOURCE = json.dumps([BUTTONS[0][0]])


def test_restore_reads_back_preserves_text_and_single_album_token(monkeypatch):
    api = AsyncMock()
    body = {'text': 'Actual **published** text', 'attachments': [{'type': 'image', 'payload': {'token': 'file-token'}}]}
    writes = []
    async def request(method, path, **kwargs):
        if method == 'PUT':
            writes.append(kwargs['json'])
            body['attachments'] = kwargs['json']['attachments']
            return {'success': True}
        return {'success': True, 'data': {'body': body}}
    api._request.side_effect = request
    monkeypatch.setattr(max_api, 'get_max_api', lambda: api)
    async def scenario():
        for _ in range(2):
            await refresh._edit_max('test-mid', 'Old text from DB', SOURCE, file_type='photo', attachment_tokens='["file-token"]', verify=True)
    asyncio.run(scenario())
    assert len(writes) == 1  # Repeat/deploy sees restored keyboard and does not edit.
    assert 'text' not in writes[0]
    assert writes[0]['attachments'][0] == {'type': 'image', 'payload': {'token': 'file-token'}}
    api.edit_message.assert_not_awaited()


@pytest.mark.parametrize('case', ['missing_message', 'unknown_media', 'missing_button', 'rejected', 'readback_mismatch'])
def test_restore_never_reports_unverified_success(monkeypatch, case):
    api = AsyncMock()
    before = {'text': 'Text', 'attachments': [{'type': 'image', 'payload': {}}] if case == 'unknown_media' else []}
    api._request.side_effect = [
        {'success': case != 'missing_message', 'data': {'body': before}},
        {'success': case != 'rejected'},
        {'success': True, 'data': {'body': before}},
    ]
    monkeypatch.setattr(max_api, 'get_max_api', lambda: api)
    source = '[{"type":"unknown"}]' if case == 'missing_button' else SOURCE
    with pytest.raises(RuntimeError):
        asyncio.run(refresh._edit_max('test-mid', 'Text', source, verify=True))
    if case in ('missing_message', 'unknown_media', 'missing_button'):
        assert all(call.args[0] == 'GET' for call in api._request.call_args_list)


def test_missing_magnet_does_not_remove_other_buttons(monkeypatch):
    post = {'id': 1, 'channel_id': 2, 'ch_channel_id': 'test', 'max_chat_id': 'test',
            'tracking_code': 'test', 'platform': 'max', 'telegram_message_id': 'test-mid',
            'message_text': 'Text', 'inline_buttons': '[{"type":"lead_magnet","lead_magnet_id":7}]'}
    monkeypatch.setattr(refresh, 'fetch_one', AsyncMock(return_value=post))
    from app.routes import pins
    monkeypatch.setattr(pins, '_resolve_buttons', AsyncMock(return_value=None))
    edit = AsyncMock()
    monkeypatch.setattr(refresh, '_edit_max', edit)
    with pytest.raises(ValueError):
        asyncio.run(refresh._refresh_post_buttons_once('content', 1, verify=True))
    edit.assert_not_awaited()


def test_legacy_empty_urls_use_saved_intent_without_mutating_source():
    source = [{'type': 'url', 'text': 'Комментарии', 'url': ''}, {'type': 'url', 'text': 'ПОЛУЧИ', 'url': ''}]
    restored = refresh.stored_buttons({'inline_buttons': source, 'lead_magnet_id': 11})
    assert restored[0]['type'] == 'comments'
    assert restored[1]['type'] == 'lead_magnet' and restored[1]['lead_magnet_id'] == 11
    assert source[0]['type'] == 'url' and source[1]['type'] == 'url'
    assert refresh.stored_buttons({'inline_buttons': source})[1]['type'] == 'url'  # No guessing of unknown URLs.


def test_comment_preset_restored_on_normal_publication(monkeypatch):
    from app.routes import pins
    monkeypatch.setattr(pins, 'fetch_one', AsyncMock(return_value={'cnt': 4}))
    monkeypatch.setattr(pins, '_get_max_bot_link_id', AsyncMock(return_value='123_3'))
    result = asyncio.run(pins._resolve_buttons('[{"type":"url","text":"Комментарии","url":""}]', {'platform': 'max'}, post_id=19))
    button = json.loads(result)[0]
    assert button['url'].endswith('?startapp=comments_pin_19')
    assert button['text'] == 'Комментарии (4)'
