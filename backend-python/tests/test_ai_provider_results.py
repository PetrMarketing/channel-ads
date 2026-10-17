import asyncio
import base64
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from fastapi import HTTPException
from app.services import ai_openrouter, ai_gateway


class ProviderResultTests(unittest.IsolatedAsyncioTestCase):
    def test_reasoning_and_refusal_are_not_deliverables(self):
        for message in ({'content':'','reasoning':'thinking'}, {'content':None,'reasoning_content':'thinking'}, {'refusal':'no'}):
            self.assertEqual(ai_openrouter._extract_text({'choices':[{'message':message}]}),'')
        self.assertEqual(ai_openrouter._extract_text({'choices':[{'message':{'content':'Готово'}}]}),'Готово')

    async def test_prose_and_corrupt_images_never_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            for value in ('ordinary prose '*30, 'data:image/png;base64,'+base64.b64encode(b'not an image').decode()):
                target=Path(tmp)/'bad.png'
                with self.assertRaises(HTTPException):
                    await ai_openrouter.save_image_result(value,str(target))
                self.assertFalse(target.exists())

    async def test_valid_image_is_verified_and_saved(self):
        from PIL import Image
        from io import BytesIO
        raw=BytesIO(); Image.new('RGB',(6,6),'red').save(raw,format='PNG')
        value='data:image/png;base64,'+base64.b64encode(raw.getvalue()).decode()
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'good.png'
            await ai_openrouter.save_image_result(value,str(target))
            self.assertEqual(target.read_bytes(),raw.getvalue())

    async def test_backup_timeout_is_bounded_and_human_readable(self):
        class BrokenReply:
            async def __aenter__(self): raise asyncio.TimeoutError()
            async def __aexit__(self,*args): pass
        class Session:
            def post(self,*args,**kwargs):
                self.timeout=kwargs['timeout'].total
                return BrokenReply()
        session=Session()
        with patch.dict('os.environ',{'API429_API_KEY':''}):
            with self.assertRaises(HTTPException) as error:
                async with ai_gateway.post(session,'backup',json={},headers={'Authorization':'Bearer test'}): pass
        self.assertEqual(error.exception.status_code,503)
        self.assertEqual(session.timeout,90)

    async def call_provider(self, fn, status, payload):
        import json
        from contextlib import asynccontextmanager
        calls=[]
        class Reply:
            async def text(self):
                return payload if isinstance(payload,str) else json.dumps(payload)
        reply=Reply();reply.status=status
        @asynccontextmanager
        async def gateway(*args,**kwargs):
            calls.append(kwargs['json'])
            yield reply
        with patch.object(ai_gateway,'post',gateway),patch.object(ai_openrouter.settings,'OPENROUTER_API_KEY','test-only'):
            try:
                result=await fn()
            except HTTPException as exc:
                return calls,exc
        return calls,result

    async def test_access_denial_never_retries_model_or_changes_image_prompt(self):
        for status in (401,403):
            for fn in (lambda:ai_openrouter.openrouter_chat('test'),
                       lambda:ai_openrouter.openrouter_chat_messages([{'role':'user','content':'test'}]),
                       lambda:ai_openrouter.openrouter_image_gen('test')):
                calls,error=await self.call_provider(fn,status,{'error':{'code':status,'message':'security policy'}})
                self.assertIsInstance(error,HTTPException)
                self.assertEqual(error.status_code,502)
                self.assertEqual(len(calls),1)
                self.assertNotIn('секрет',error.detail)

    async def test_malformed_json_and_shapes_are_controlled_errors_for_all_providers(self):
        for payload in ('<html>bad gateway</html>', [], {'choices':[]}, {'choices':['bad']},
                        {'choices':[{'message':'bad'}]}, {'choices':[{'message':{'content':[{'type':'text','text':123}]}}]}):
            for fn in (lambda:ai_openrouter.openrouter_chat('test'),
                       lambda:ai_openrouter.openrouter_chat_messages([{'role':'user','content':'test'}]),
                       lambda:ai_openrouter.openrouter_image_gen('test')):
                calls,error=await self.call_provider(fn,200,payload)
                self.assertIsInstance(error,HTTPException,(payload,error))
                self.assertEqual(error.status_code,502)

    def test_image_reference_handles_malformed_parts(self):
        for message in (None,[],{'images':{}},{'images':[{'image_url':None}]},
                        {'content':[{'type':'image_url','image_url':123}]}, {'images':[1,{}]}):
            self.assertIsNone(ai_openrouter.image_reference(message))
        self.assertEqual(ai_openrouter.image_reference({'images':[{'image_url':{'url':'https://example.invalid/result.png'}}]}),
                         'https://example.invalid/result.png')

    async def test_credit_and_rate_limit_http_errors_do_not_fan_out_models(self):
        for status, detail in ((402,'кредитов'), (429,'минуту')):
            for payload in ({'error':{'message':'provider error without code'}}, '<html>unavailable</html>'):
                for fn in (lambda:ai_openrouter.openrouter_chat('test'),
                           lambda:ai_openrouter.openrouter_chat_messages([{'role':'user','content':'test'}]),
                           lambda:ai_openrouter.openrouter_image_gen('test')):
                    calls,error=await self.call_provider(fn,status,payload)
                    self.assertIsInstance(error,HTTPException)
                    self.assertIn(detail,error.detail)
                    self.assertEqual(len(calls),1)

    async def test_credit_error_in_success_http_response_stops_fallback(self):
        for fn in (lambda:ai_openrouter.openrouter_chat('test'),
                   lambda:ai_openrouter.openrouter_chat_messages([{'role':'user','content':'test'}]),
                   lambda:ai_openrouter.openrouter_image_gen('test')):
            calls,error=await self.call_provider(fn,200,{'error':{'code':'402','message':'no credits'}})
            self.assertIsInstance(error,HTTPException)
            self.assertIn('кредитов',error.detail)
            self.assertEqual(len(calls),1)
