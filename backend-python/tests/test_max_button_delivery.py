"""Button delivery regressions: no real MAX calls, customers or messages."""
import asyncio
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.routes import pins, max_webhook, comments
from app.services import max_api, post_button_refresh, funnel_processor, file_storage
from app.middleware import auth


def run(coro):
    return asyncio.run(coro)


def signed(token, user, date=None):
    values = {'auth_date': str(int(time.time()) if date is None else date), 'user': json.dumps(user)}
    secret = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
    values['hash'] = hmac.new(secret, '\n'.join(f'{k}={v}' for k,v in sorted(values.items())).encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


def test_callback_survives_resolver(monkeypatch):
    buttons = [{'type':'callback','text':'Я подписался','payload':'lm_sample'}, {'type':'link','text':'Сайт','url':'https://itcakes.ru'}]
    assert json.loads(run(pins._resolve_buttons(buttons, {'platform':'max'}))) == buttons


@pytest.mark.parametrize('status,data,ok', [(200,{'success':False,'code':'attachment.invalid'},False),(200,{'success':True},True),(403,{'message':'denied'},False),(200,{'message':{'body':{}}},True)])
def test_api_business_errors(monkeypatch, status, data, ok):
    class Response:
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def json(self,**kwargs): return data
    response = Response(); response.status = status
    class Session:
        def __init__(self,**kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        def request(self,*args,**kwargs): return response
    monkeypatch.setattr(max_api.aiohttp,'ClientSession',Session)
    result = run(max_api.MaxApi('test-only')._request('PUT','messages'))
    assert result['success'] is ok
    if not ok: assert result['error']


def prepare_lm(monkeypatch, *, file=False, existing=False, subscribed=True):
    lm = {'id':700,'message_text':'Ваш материал','show_back_button':False,'max_chat_id':'test-channel','subscribers_only':True}
    if file: lm.update(file_path='/test/nonexistent',file_type='document')
    async def fetch(query,*args):
        return lm if 'FROM lead_magnets' in query else ({'id':99} if existing else None)
    monkeypatch.setattr(max_webhook,'fetch_one',fetch)
    monkeypatch.setattr(max_webhook,'_find_or_create_max_user',AsyncMock())
    insert=AsyncMock(return_value=99); monkeypatch.setattr(max_webhook,'execute_returning_id',insert)
    monkeypatch.setattr(max_webhook,'execute',AsyncMock())
    schedule=AsyncMock(); monkeypatch.setattr(funnel_processor,'schedule_funnel_for_lead',schedule)
    api=AsyncMock(); api.is_user_member.return_value=subscribed
    api.send_message.return_value={'success':True}; api.upload_file.return_value={'success':False,'error':'upload rejected'}
    api.get_chat.return_value={'success':True,'data':{'link':'https://max.ru/test-channel'}}
    monkeypatch.setattr(file_storage,'ensure_file',lambda *args:'/test/nonexistent')
    return api,insert,schedule


def test_upload_failure_never_records_delivery(monkeypatch):
    api,insert,schedule=prepare_lm(monkeypatch,file=True)
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','lm_sample'))
    insert.assert_not_awaited(); schedule.assert_not_awaited()
    assert 'Не удалось' in api.send_message.call_args.args[1]
    assert api.send_message.call_args.kwargs['attachments'] is None


def test_send_failure_never_records_delivery(monkeypatch):
    api,insert,schedule=prepare_lm(monkeypatch)
    api.send_message.return_value={'success':False,'error':'denied'}
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','sample'))
    insert.assert_not_awaited(); schedule.assert_not_awaited()


@pytest.mark.parametrize('existing',[False,True])
def test_text_delivery_funnel_only_on_first_success(monkeypatch,existing):
    api,insert,schedule=prepare_lm(monkeypatch,existing=existing)
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','sample'))
    assert api.send_message.await_count == 1
    assert schedule.await_count == (0 if existing else 1)


def test_subscription_retry_button(monkeypatch):
    api,insert,schedule=prepare_lm(monkeypatch,subscribed=False)
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','lm_sample'))
    buttons=api.send_message.call_args.kwargs['buttons']
    assert buttons[-1][0]['payload']=='lm_sample'
    insert.assert_not_awaited(); schedule.assert_not_awaited()


def test_refresh_retries_and_preserves_media(monkeypatch):
    api=AsyncMock(); api.edit_message.side_effect=[{'success':False,'error':'temporary'},{'success':True}]
    monkeypatch.setattr(max_api,'get_max_api',lambda:api)
    async def once(*args):
        await post_button_refresh._edit_max('test-mid','Text',json.dumps([{'type':'callback','text':'retry','payload':'lm_x'}]),max_file_token='test-file',file_type='photo')
    monkeypatch.setattr(post_button_refresh,'_refresh_post_buttons_once',once)
    monkeypatch.setattr(asyncio,'sleep',AsyncMock())
    assert run(post_button_refresh.refresh_post_buttons('content',1)) is True
    assert api.edit_message.await_count==2
    for call in api.edit_message.call_args_list:
        assert call.kwargs['attachments']==[{'type':'image','payload':{'token':'test-file'}}]
        assert call.kwargs['buttons'][0][0]['payload']=='lm_x'


@pytest.mark.parametrize('date,ok',[(None,True),(1,False),(int(time.time())+3600,False)])
def test_signed_identity_age(monkeypatch,date,ok):
    monkeypatch.setattr(auth.settings,'MAX_BOT_TOKEN','synthetic-test-secret')
    assert bool(auth.verify_max_webapp(signed('synthetic-test-secret',{'id':123,'first_name':'Test % User'},date))) is ok


class Request:
    def __init__(self,body): self.body=body
    async def json(self): return self.body


@pytest.mark.parametrize('body',[{'max_user_id':'123'}, {'initData':'hash=invalid'}])
def test_comment_rejects_forged_identity(body):
    with pytest.raises(HTTPException) as error:
        run(comments.public_add_comment('content',1,Request(dict(body,comment_text='test'))))
    assert error.value.status_code==401


def test_comment_rejects_foreign_parent(monkeypatch):
    async def fetch(query,*args):
        if 'FROM content_posts' in query: return {'channel_id':5}
        assert args==(99,'content',1,5)
        return None
    monkeypatch.setattr(comments,'fetch_one',fetch)
    with pytest.raises(HTTPException) as error:
        run(comments.public_add_comment('content',1,Request({'comment_text':'test','parent_id':99})))
    assert error.value.status_code==400


def test_successful_upload_delivers_file_before_recording_lead(monkeypatch):
    api,insert,schedule=prepare_lm(monkeypatch,file=True)
    api.upload_file.return_value={'success':True,'data':{'token':'uploaded-test-file'}}
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','sample'))
    assert api.send_message.call_args.kwargs['attachments']==[{'type':'file','payload':{'token':'uploaded-test-file'}}]
    insert.assert_awaited_once(); schedule.assert_awaited_once()


def test_missing_upload_token_is_not_delivery(monkeypatch):
    api,insert,schedule=prepare_lm(monkeypatch,file=True)
    api.upload_file.return_value={'success':True,'data':{}}
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','sample'))
    insert.assert_not_awaited(); schedule.assert_not_awaited()


def test_refresh_exhaustion_is_observable(monkeypatch):
    once=AsyncMock(side_effect=RuntimeError('denied'))
    monkeypatch.setattr(post_button_refresh,'_refresh_post_buttons_once',once)
    monkeypatch.setattr(asyncio,'sleep',AsyncMock())
    assert run(post_button_refresh.refresh_post_buttons('content',1)) is False
    assert once.await_count==3


def test_comment_uses_signed_identity_not_client_fields(monkeypatch):
    monkeypatch.setattr(auth.settings,'MAX_BOT_TOKEN','synthetic-test-secret')
    async def fetch(query,*args):
        if 'FROM content_posts' in query: return {'channel_id':5}
        return None
    monkeypatch.setattr(comments,'fetch_one',fetch)
    insert=AsyncMock(return_value=1);monkeypatch.setattr(comments,'execute_returning_id',insert)
    monkeypatch.setattr(post_button_refresh,'refresh_post_buttons',AsyncMock())
    from app.routes import ai_office
    monkeypatch.setattr(ai_office,'enqueue_comment_reply',AsyncMock())
    body={'comment_text':'test','user_name':'Forged','max_user_id':'987','user_avatar':'https://invalid.test', 'initData':signed('synthetic-test-secret',{'id':123,'first_name':'Verified % user'})}
    async def scenario():
        assert (await comments.public_add_comment('content',1,Request(body)))['success']
        await asyncio.sleep(0)
    run(scenario())
    assert insert.call_args.args[4:7]==('123','Verified % user',None)


def test_bulk_refresh_selects_lead_buttons_and_parses_whitespace():
    import importlib.util
    spec=importlib.util.spec_from_file_location('refresh_cli',Path(__file__).resolve().parents[1]/'scripts/refresh_post_buttons.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    assert module._wants('[{"type" : "lead_magnet", "lead_magnet_id": 1}]','all')
    assert module._wants('[{"type":"callback", "payload":"lm_x"}]','all')
    assert not module._wants('[{"type":"lead_magnet"}]','comments')
    assert not module._wants('invalid json','all')


@pytest.mark.parametrize('upload_ok',[True,False])
def test_expired_cached_file_retry_requires_actual_delivery(monkeypatch,upload_ok):
    api,insert,schedule=prepare_lm(monkeypatch,file=True)
    original_fetch=max_webhook.fetch_one
    async def fetch(query,*args):
        row=await original_fetch(query,*args)
        if row and 'FROM lead_magnets' in query: row['max_file_token']='expired-test-file'
        return row
    monkeypatch.setattr(max_webhook,'fetch_one',fetch)
    api.send_message.side_effect=[{'success':False,'error':'attachment.invalid'},{'success':True}]
    api.upload_file.return_value={'success':True,'data':{'token':'fresh-test-file'}} if upload_ok else {'success':False,'error':'upload denied'}
    run(max_webhook.handle_lead_magnet(api,'test-chat','test-user','','Test','sample'))
    assert insert.await_count==(1 if upload_ok else 0)
    assert schedule.await_count==(1 if upload_ok else 0)
    if upload_ok: assert api.send_message.call_args.kwargs['attachments'][0]['payload']['token']=='fresh-test-file'
    else: assert 'Не удалось прикрепить' in api.send_message.call_args.args[1]
