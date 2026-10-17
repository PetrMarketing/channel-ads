"""Real PostgreSQL regressions; only runs with explicit isolated test DSN.

AI_TOKEN_TEST_DSN=postgresql://postgres@127.0.0.1:55437/postgres \
python -m unittest discover -s tests -p test_ai_token_accounting.py -v
"""
import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
from fastapi import HTTPException
from app import database
from app.routes import ai_design_lm, ai_design, ai_landings, ai_assistant, ai_post, billing, payment_webhooks
from app.services import ai_tokens


@unittest.skipUnless(os.getenv('AI_TOKEN_TEST_DSN'), 'Requires explicit isolated PostgreSQL DSN')
class AccountingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.password_patch = patch.object(billing.settings, 'TINKOFF_PASSWORD', 'test-password')
        self.password_patch.start()
        self.addCleanup(self.password_patch.stop)
        self.admin = await asyncpg.connect(os.environ['AI_TOKEN_TEST_DSN'])
        self.schema = 'token_test_' + uuid4().hex
        await self.admin.execute(f'CREATE SCHEMA {self.schema}')
        self.old_pool = database.pool
        database.pool = await asyncpg.create_pool(os.environ['AI_TOKEN_TEST_DSN'], min_size=1, max_size=12,
            server_settings={'search_path': self.schema})
        await database.pool.execute('''
            CREATE TABLE users(id INTEGER PRIMARY KEY, ai_tokens INTEGER DEFAULT 0);
            CREATE TABLE channels(id INTEGER PRIMARY KEY,title TEXT DEFAULT 'test',tracking_code TEXT DEFAULT 'test',user_id INTEGER DEFAULT 1,deleted_at TIMESTAMP);
            INSERT INTO users VALUES(1,1000),(2,10);
            INSERT INTO channels VALUES(1);
            CREATE TABLE channel_billing(id SERIAL PRIMARY KEY,channel_id INTEGER UNIQUE,expires_at TIMESTAMP,plan TEXT,status TEXT,max_users INTEGER,billing_months INTEGER);
            CREATE TABLE ai_generations(id SERIAL PRIMARY KEY,user_id INTEGER,channel_id INTEGER,
                kind TEXT,prompt TEXT,result_text TEXT,result_file_path TEXT,tokens_charged INTEGER,metadata JSONB);

        ''')
        root = Path(__file__).resolve().parents[1]
        for file in ('034_ai_tokens.sql', '035_ai_design_sessions.sql', '038_ai_landings.sql', '089_ai_assistant_tasks.sql', '054_subscription_bonuses.sql', '059_season_rewards.sql', '060_season_rewards_place.sql', '046_ai_content.sql', '047_ai_content_phase2.sql', '118_ai_token_operations.sql'):
            await database.pool.execute((root / 'migrations' / file).read_text())
        await database.pool.execute('ALTER TABLE ai_design_sessions ADD COLUMN regen_count INTEGER DEFAULT 0')
        await database.pool.execute('ALTER TABLE ai_landings ADD COLUMN regen_count INTEGER DEFAULT 0')
        await database.pool.execute('ALTER TABLE ai_content_sessions ADD COLUMN last_image_palette JSONB')

    async def asyncTearDown(self):
        await database.pool.close()
        database.pool = self.old_pool
        await self.admin.execute(f'DROP SCHEMA {self.schema} CASCADE')
        await self.admin.close()

    async def balance(self, user=1):
        return await database.pool.fetchval('SELECT ai_tokens FROM users WHERE id=$1', user)

    async def assert_consistent(self, user=1, initial=1000):
        used = await database.pool.fetchval('SELECT COALESCE(SUM(tokens_used),0) FROM ai_token_usage WHERE user_id=$1', user)
        self.assertEqual(await self.balance(user), initial - used)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations WHERE refunded>charged'), 0)

    async def session(self):
        op = await ai_tokens.charge(1,150,'ai_design','test')
        sid = await database.pool.fetchval('''INSERT INTO ai_design_sessions(user_id,channel_id,tokens_spent,token_operation_id)
                                            VALUES(1,1,150,$1) RETURNING id''', op)
        return sid, op

    async def test_insufficient_balance_and_concurrent_charge(self):
        results = await asyncio.gather(*(ai_tokens.charge(2,10,'text','test') for _ in range(2)), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, HTTPException) and r.status_code == 402 for r in results),1)
        self.assertEqual(await self.balance(2),0)
        await self.assert_consistent(2,10)

    async def test_same_key_concurrent_retries_charge_once(self):
        ids = await asyncio.gather(*(ai_tokens.charge(1,150,'text','test',key='request:1') for _ in range(8)))
        self.assertEqual(len(set(ids)),1)
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_refund_is_linked_and_once_even_after_restart(self):
        sid, op = await self.session()
        await asyncio.gather(*(ai_design._refund_session(1,sid,'failure') for _ in range(8)))
        await ai_design._refund_session(1,sid,'retry after restart')
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT refunded FROM ai_token_operations WHERE id=$1',op),150)
        await self.assert_consistent()

    async def test_unknown_or_other_users_operation_cannot_refund(self):
        _,op = await self.session()
        self.assertEqual(await ai_tokens.refund(2,op,'wrong user'),0)
        self.assertEqual(await ai_tokens.refund(1,uuid4(),'unknown'),0)
        self.assertEqual(await ai_tokens.refund(1,None,'legacy'),0)
        self.assertEqual(await self.balance(),850)

    async def test_refunded_session_cannot_reopen(self):
        sid,_ = await self.session()
        await ai_design._refund_session(1,sid,'failure')
        req = AsyncMock()
        req.json.return_value = {'niche':'test'}
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})):
            with self.assertRaises(HTTPException) as error:
                await ai_design.save_survey('test',sid,req,{'id':1})
        self.assertEqual(error.exception.status_code,409)
        await ai_design._refund_session(1,sid,'retry')
        self.assertEqual(await self.balance(),1000)

    async def test_successful_half_cannot_reopen_refunded_session(self):
        sid,_ = await self.session()
        await ai_design._refund_session(1,sid,'avatar failed')
        await ai_design._save_generated(sid,'generated_descriptions','["ok"]','choose_description')
        row = await database.fetch_one('SELECT * FROM ai_design_sessions WHERE id=$1',sid)
        self.assertEqual(row['status'],'failed')
        self.assertIn('ok',row['generated_descriptions'])
        await ai_design._refund_session(1,sid,'again')
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_successful_result_costs_once_and_cannot_be_refunded(self):
        sid,op = await self.session()
        await ai_design._save_generated(sid,'generated_descriptions','["ok"]','choose_description')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'reserved')
        await ai_design._save_generated(sid,'generated_grid_url','["/uploads/test.png"]','choose_avatar')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'succeeded')
        self.assertEqual(await ai_tokens.refund(1,op,'after delivered'),0)
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_charge_and_domain_state_rollback_together(self):
        with self.assertRaises(RuntimeError):
            async with ai_tokens.transaction() as conn:
                await ai_tokens.charge(1,150,'text','test',conn=conn)
                raise RuntimeError('process interrupted before domain save')
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),0)
        await self.assert_consistent()

    async def purchase(self):
        await database.pool.execute('''INSERT INTO ai_token_purchases(user_id,tokens,amount,payment_provider,payment_order_id)
            VALUES(1,1000,2550,'tinkoff','ait_test')''')
        return {'Status':'CONFIRMED','Success':True,'OrderId':'ait_test','Amount':255000,'TerminalKey':'test-terminal'}

    async def test_concurrent_and_repeated_payment_callbacks_credit_once(self):
        payment = await self.purchase()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            await asyncio.gather(*(billing.fulfill_ai_tokens('ait_test',payment) for _ in range(8)))
            await billing.fulfill_ai_tokens('ait_test',payment)
        self.assertEqual(await self.balance(),2000)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_usage WHERE action='ai_token_purchase'"),1)
        await self.assert_consistent()

    async def test_payment_credit_rolls_back_on_journal_failure_then_retries(self):
        payment = await self.purchase()
        await database.pool.execute("ALTER TABLE ai_token_usage ADD CONSTRAINT injected_fault CHECK(action <> 'ai_token_purchase')")
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            with self.assertRaises(asyncpg.CheckViolationError):
                await billing.fulfill_ai_tokens('ait_test',payment)
            self.assertEqual(await self.balance(),1000)
            self.assertEqual(await database.pool.fetchval('SELECT payment_status FROM ai_token_purchases'),'pending')
            await database.pool.execute('ALTER TABLE ai_token_usage DROP CONSTRAINT injected_fault')
            await billing.fulfill_ai_tokens('ait_test',payment)
        self.assertEqual(await self.balance(),2000)
        await self.assert_consistent()

    async def test_wrong_amount_and_terminal_cannot_credit(self):
        payment = await self.purchase()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            for bad in ({'Amount':1},{'TerminalKey':'other'},{'Success':False},{'Status':'AUTHORIZED'}):
                with self.assertRaises(HTTPException):
                    await billing.fulfill_ai_tokens('ait_test',payment | bad)
        self.assertEqual(await self.balance(),1000)

    async def test_unverified_dispatch_and_alternate_callbacks_cannot_credit(self):
        with self.assertRaises(HTTPException):
            await payment_webhooks._fulfill('ait_test','ai_tokens',{})
        for fn,body in (
            (payment_webhooks.webhook_yoomoney,{'event':'payment.succeeded','object':{'metadata':{'order_id':'ait_test'}}}),
            (payment_webhooks.webhook_prodamus,{'order_id':'ait_test','payment_status':'success'}),
            (payment_webhooks.webhook_robokassa,{'Shp_order_id':'ait_test'}),
        ):
            req=AsyncMock(); req.json.return_value=body
            with self.assertRaises(HTTPException):
                await fn(req)
        self.assertFalse(any(r.path == '/ai-tokens/fulfill' for r in billing.router.routes))
        self.assertEqual(await self.balance(),1000)


    async def post_text(self, provider, key='post-test'):
        request = AsyncMock(); request.headers = {'Idempotency-Key':key}
        with patch.object(ai_post,'_get_owned_channel',AsyncMock(return_value={'id':1,'title':'test'})), \
             patch.object(ai_post,'skill_cost',AsyncMock(return_value=10)), \
             patch.object(ai_post,'track_skill',AsyncMock()), \
             patch.object(ai_post,'track_event',AsyncMock()), \
             patch.object(ai_post,'openrouter_chat',provider):
            return await ai_post.generate_post_text('test',request,prompt='test',description='',
                use_channel_style='false',file=None,user={'id':1})

    async def test_post_success_is_persisted_and_repeated_request_replayed(self):
        provider = AsyncMock(return_value='Готовый текст')
        first = await self.post_text(provider)
        second = await self.post_text(provider)
        self.assertEqual(first,second)
        self.assertEqual(provider.await_count,1)
        self.assertEqual(await self.balance(),990)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_generations'),1)
        await self.assert_consistent()

    async def test_post_empty_refused_and_timeout_return_exact_charge(self):
        for index, outcome in enumerate(('',HTTPException(502,'access denied'),asyncio.TimeoutError())):
            provider = AsyncMock(return_value=outcome) if isinstance(outcome,str) else AsyncMock(side_effect=outcome)
            with self.assertRaises(HTTPException):
                await self.post_text(provider,key=f'failure-{index}')
            self.assertEqual(await self.balance(),1000)
            await self.assert_consistent()
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_operations WHERE status='refunded'"),3)

    async def test_post_history_save_failure_refunds_instead_of_hiding_error(self):
        await database.pool.execute("ALTER TABLE ai_generations ADD CONSTRAINT fail_save CHECK(kind <> 'text')")
        with self.assertRaises(HTTPException) as error:
            await self.post_text(AsyncMock(return_value='Готовый текст'))
        self.assertEqual(error.exception.status_code,503)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_generations'),0)
        await self.assert_consistent()

    async def test_avatar_first_does_not_complete_missing_description(self):
        sid,op = await self.session()
        await ai_design._save_generated(sid,'generated_grid_url','["/uploads/test.png"]','choose_avatar')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'reserved')
        await ai_design._refund_session(1,sid,'description timed out')
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_design_singleflight_rejects_duplicate_provider_call(self):
        sid,_ = await self.session()
        started=asyncio.Event(); finish=asyncio.Event()
        @ai_design._generation_guard('test')
        async def slow(tc,session_id,user):
            started.set(); await finish.wait()
            await ai_design._refund_session(user['id'],session_id,'simulated failure')
            return 'done'
        task=asyncio.create_task(slow('test',sid,{'id':1}))
        await started.wait()
        try:
            with self.assertRaises(HTTPException) as error:
                await slow('test',sid,{'id':1})
            self.assertEqual(error.exception.status_code,409)
        finally:
            finish.set(); await task
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()


    def request(self, key='request-test', body=None):
        req = AsyncMock()
        req.headers = {'Idempotency-Key':key}
        req.json.return_value = body or {}
        return req

    async def landing(self, key='landing-test'):
        with patch.object(ai_landings,'_get_owned_channel',AsyncMock(return_value={'id':1,'title':'test'})), \
             patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=500)):
            return await ai_landings.create_landing('test',self.request(key),{'id':1})

    async def landing_generate(self, lid, provider, edit=False):
        with patch.object(ai_landings,'_get_owned_channel',AsyncMock(return_value={'id':1,'title':'test'})), \
             patch.object(ai_landings,'openrouter_chat',provider), \
             patch('app.services.channel_levels.track_skill',AsyncMock()), \
             patch('app.services.achievements.track_event',AsyncMock()):
            if edit:
                return await ai_landings.edit_landing('test',lid,self.request(body={'edit_request':'new'}),{'id':1})
            return await ai_landings.generate_landing('test',lid,{'id':1})

    async def test_begin_rejects_changed_payload_and_replays_same_payload(self):
        op,_ = await ai_tokens.begin(1,10,'text','test',request_key='same',payload={'prompt':'one'})
        await ai_tokens.succeed(op,{'text':'result'})
        _,replay = await ai_tokens.begin(1,10,'text','test',request_key='same',payload={'prompt':'one'})
        self.assertEqual(replay,{'text':'result'})
        with self.assertRaises(HTTPException) as error:
            await ai_tokens.begin(1,10,'text','test',request_key='same',payload={'prompt':'two'})
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(await self.balance(),990)
        await self.assert_consistent()

    async def test_session_creation_concurrent_and_replayed_after_delivery(self):
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1,'title':'test'})):
            results = await asyncio.gather(*(ai_design.create_session('test',self.request(),{'id':1}) for _ in range(6)))
            self.assertTrue(all(r==results[0] for r in results))
            sid=results[0]['session_id']
            await ai_design._save_generated(sid,'generated_descriptions','["ok"]','choose_description')
            await ai_design._save_generated(sid,'generated_grid_url','["/ok.png"]','choose_avatar')
            self.assertEqual(await ai_design.create_session('test',self.request(),{'id':1}),results[0])
        self.assertEqual(await self.balance(),850)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_design_sessions'),1)
        await self.assert_consistent()

    async def test_delivered_design_regeneration_failure_keeps_session_and_payment(self):
        sid,op=await self.session()
        await ai_design._save_generated(sid,'generated_descriptions','["ok"]','choose_description')
        await ai_design._save_generated(sid,'generated_grid_url','["/ok.png"]','choose_avatar')
        self.assertEqual(await ai_design._refund_session(1,sid,'regeneration failed'),0)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'choose_avatar')
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_design_save_failure_rolls_back_and_refunds(self):
        sid,op=await self.session()
        await database.pool.execute("ALTER TABLE ai_design_sessions ADD CONSTRAINT fail_descriptions CHECK(generated_descriptions = '[]'::jsonb)")
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})), \
             patch.object(ai_design,'openrouter_chat',AsyncMock(return_value='["one","two","three"]')):
            with self.assertRaises(HTTPException) as error:
                await ai_design.generate_descriptions('test',sid,{'id':1})
        self.assertEqual(error.exception.status_code,503)
        self.assertIn('Токены возвращены',error.exception.detail)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_design_invalid_description_array_is_refunded(self):
        sid,op=await self.session()
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})), \
             patch.object(ai_design,'openrouter_chat',AsyncMock(return_value='[1,{},null]')):
            with self.assertRaises(HTTPException):
                await ai_design.generate_descriptions('test',sid,{'id':1})
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_landing_concurrent_creation_charge_and_delivery_once(self):
        with patch.object(ai_landings,'_get_owned_channel',AsyncMock(return_value={'id':1,'title':'test'})), \
             patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=500)):
            results=await asyncio.gather(*(ai_landings.create_landing('test',self.request('landing-test'),{'id':1}) for _ in range(6)))
        self.assertTrue(all(r==results[0] for r in results))
        lid=results[0]['landing_id']
        await self.landing_generate(lid,AsyncMock(return_value='<html><body>result</body></html>'))
        self.assertEqual(await self.landing(),results[0])
        self.assertEqual(await self.balance(),500)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_landings'),1)
        op=await database.pool.fetchval('SELECT token_operation_id FROM ai_landings WHERE id=$1',lid)
        self.assertEqual(await ai_tokens.refund(1,op,'after success'),0)
        await self.assert_consistent()

    async def test_landing_invalid_empty_refused_timeout_and_repeated_failure(self):
        for i,outcome in enumerate(('', '```html\n```', '<html>truncated', HTTPException(502,'refused'), asyncio.TimeoutError())):
            lid=(await self.landing(f'landing-{i}'))['landing_id']
            provider=AsyncMock(return_value=outcome) if isinstance(outcome,str) else AsyncMock(side_effect=outcome)
            with self.assertRaises(HTTPException) as error:
                await self.landing_generate(lid,provider)
            self.assertIn('Токены возвращены',error.exception.detail)
            with self.assertRaises(HTTPException) as repeated:
                await self.landing_generate(lid,provider)
            self.assertEqual(repeated.exception.status_code,409)
            self.assertEqual(provider.await_count,1)
            self.assertEqual(await self.balance(),1000)
            await self.assert_consistent()

    async def test_landing_save_failure_refunds_and_preserves_ledger(self):
        lid=(await self.landing())['landing_id']
        await database.pool.execute("ALTER TABLE ai_landings ADD CONSTRAINT fail_html CHECK(html_content IS NULL)")
        with self.assertRaises(HTTPException):
            await self.landing_generate(lid,AsyncMock(return_value='<html>result</html>'))
        self.assertEqual(await self.balance(),1000)
        self.assertIsNone(await database.pool.fetchval('SELECT html_content FROM ai_landings WHERE id=$1',lid))
        await self.assert_consistent()

    async def test_landing_edit_failure_preserves_paid_result(self):
        lid=(await self.landing())['landing_id']
        await self.landing_generate(lid,AsyncMock(return_value='<html>result</html>'))
        with self.assertRaises(HTTPException):
            await self.landing_generate(lid,AsyncMock(side_effect=asyncio.TimeoutError()),edit=True)
        self.assertEqual(await database.pool.fetchval('SELECT html_content FROM ai_landings WHERE id=$1',lid),'<html>result</html>')
        self.assertEqual(await self.balance(),500)
        await self.assert_consistent()

    async def test_landing_parallel_generation_rejects_second_provider_call(self):
        lid=(await self.landing())['landing_id']
        started=asyncio.Event();finish=asyncio.Event()
        async def provider(*args,**kwargs):
            started.set();await finish.wait();return '<html>result</html>'
        mock=AsyncMock(side_effect=provider)
        task=asyncio.create_task(self.landing_generate(lid,mock))
        await started.wait()
        try:
            with self.assertRaises(HTTPException) as error:
                await self.landing_generate(lid,mock)
            self.assertEqual(error.exception.status_code,409)
        finally:
            finish.set();await task
        self.assertEqual(mock.await_count,1)
        self.assertEqual(await self.balance(),500)
        await self.assert_consistent()


    async def assistant_task(self, steps, user_id=1):
        return await database.pool.fetchval("""INSERT INTO ai_assistant_tasks(user_id,channel_id,raw_query,plan_json,confirm_summary)
            VALUES($1,1,'test',$2,'test') RETURNING id""",user_id,__import__('json').dumps({'steps':steps}))

    async def assistant_confirm(self, tid, user_id=1):
        # Keep the persisted task queued for explicit worker/restart tests.
        with patch.object(ai_assistant,'_run_task',AsyncMock()):
            return await ai_assistant.confirm_task(tid,{'id':user_id})

    async def test_assistant_parse_saved_and_replayed_once(self):
        req=self.request(body={'query':'test','tracking_code':'test'})
        provider=AsyncMock(return_value={'steps':[{'tool':'create_post','args':{'message_text':'hello'}}],'confirm_summary':'ready'})
        with patch.object(ai_assistant.svc,'parse_query_with_llm',provider):
            first=await ai_assistant.parse_query(req,{'id':1})
            second=await ai_assistant.parse_query(req,{'id':1})
        self.assertEqual(first,second)
        self.assertEqual(provider.await_count,1)
        self.assertEqual(await self.balance(),1000-ai_assistant.svc.PARSE_COST)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_assistant_tasks'),1)
        await self.assert_consistent()

    async def test_assistant_parse_failure_or_save_failure_refunds(self):
        req=self.request(body={'query':'test','tracking_code':'test'})
        for i,provider in enumerate((AsyncMock(side_effect=asyncio.TimeoutError()),AsyncMock(return_value={'steps':[]}),
            AsyncMock(return_value={'steps':[{'tool':'create_post','args':{}}]}))):
            req.headers={'Idempotency-Key':f'parse-{i}'}
            if i==2:
                await database.pool.execute("ALTER TABLE ai_assistant_tasks ADD CONSTRAINT fail_save CHECK(raw_query<>'test')")
            with patch.object(ai_assistant.svc,'parse_query_with_llm',provider):
                with self.assertRaises(HTTPException):await ai_assistant.parse_query(req,{'id':1})
            self.assertEqual(await self.balance(),1000)
            await self.assert_consistent()

    async def test_assistant_concurrent_confirmation_reserves_once(self):
        step={'tool':'create_post','args':{'message_text':'hello','with_image':True}}
        tid=await self.assistant_task([step])
        with patch.object(ai_assistant,'_run_task',AsyncMock()):
            results=await asyncio.gather(*(ai_assistant.confirm_task(tid,{'id':1}) for _ in range(6)),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        self.assertEqual(await self.balance(),1000-ai_assistant.svc.estimate_step_cost(step['tool'],step['args']))
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),2)
        await self.assert_consistent()

    async def test_assistant_insufficient_balance_rolls_back_all_reservations(self):
        tid=await self.assistant_task([{'tool':'create_post','args':{'message_text':'hi','with_image':True}}],user_id=2)
        with self.assertRaises(HTTPException) as error:await self.assistant_confirm(tid,user_id=2)
        self.assertEqual(error.exception.status_code,402)
        self.assertEqual(await self.balance(2),10)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),0)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_assistant_tasks WHERE id=$1',tid),'parsed')
        await self.assert_consistent(2,10)

    async def test_assistant_partial_image_failure_refunds_only_image_once(self):
        tid=await self.assistant_task([{'tool':'create_post','args':{'message_text':'hello','with_image':True}}])
        await self.assistant_confirm(tid)
        provider=AsyncMock(return_value={'ok':True,'image':False,'post_id':42})
        with patch.object(ai_assistant.svc,'execute_step',provider),patch.object(ai_assistant.svc,'notify_user_done',AsyncMock()):
            await ai_assistant._run_task(tid,1)
            await ai_assistant._run_task(tid,1)
        self.assertEqual(provider.await_count,1)
        self.assertEqual(await self.balance(),999)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_operations WHERE status='refunded'"),1)
        await self.assert_consistent()

    async def test_assistant_step_error_rolls_back_domain_and_refunds(self):
        tid=await self.assistant_task([{'tool':'create_post','args':{'message_text':'hello','with_image':True}}])
        await self.assistant_confirm(tid)
        await database.pool.execute('CREATE TABLE test_outputs(id SERIAL PRIMARY KEY, text TEXT)')
        async def failing(*args):
            await database.execute("INSERT INTO test_outputs(text) VALUES('must rollback')")
            raise RuntimeError('failed after domain write')
        with patch.object(ai_assistant.svc,'execute_step',AsyncMock(side_effect=failing)),patch.object(ai_assistant.svc,'notify_user_done',AsyncMock()):
            await ai_assistant._run_task(tid,1)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM test_outputs'),0)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_assistant_tasks WHERE id=$1',tid),'failed')
        await self.assert_consistent()

    async def test_assistant_restart_reuses_saved_first_step_and_rolls_back_interrupted_step(self):
        steps=[{'tool':'create_post','args':{'message_text':f'post{i}'}} for i in range(2)]
        tid=await self.assistant_task(steps)
        await self.assistant_confirm(tid)
        await database.pool.execute('CREATE TABLE test_outputs(id SERIAL PRIMARY KEY, text TEXT)')
        async def interrupted(user_id,step):
            text=step['args']['message_text']
            await database.execute('INSERT INTO test_outputs(text) VALUES($1)',text)
            if text=='post1':raise asyncio.CancelledError()
            return {'ok':True,'message':text}
        with patch.object(ai_assistant.svc,'execute_step',AsyncMock(side_effect=interrupted)):
            with self.assertRaises(asyncio.CancelledError):await ai_assistant._run_task(tid,1)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM test_outputs'),1)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_assistant_tasks WHERE id=$1',tid),'executing')
        async def resumed(user_id,step):
            text=step['args']['message_text']
            await database.execute('INSERT INTO test_outputs(text) VALUES($1)',text)
            return {'ok':True,'message':text}
        mock=AsyncMock(side_effect=resumed)
        notified=asyncio.Event()
        async def notify(*args):notified.set()
        with patch.object(ai_assistant.svc,'execute_step',mock),patch.object(ai_assistant.svc,'notify_user_done',AsyncMock(side_effect=notify)):
            await ai_assistant.resume_pending_tasks()
            await asyncio.wait_for(notified.wait(),5)
            await ai_assistant._run_task(tid,1)
        self.assertEqual(mock.await_count,1)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM test_outputs'),2)
        self.assertEqual(await self.balance(),998)
        await self.assert_consistent()

    async def test_purchase_nonfinite_invalid_amount_cannot_credit(self):
        payment=await self.purchase()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            for amount in ('NaN','Infinity','-Infinity',None,{},-1,255000.5):
                with self.assertRaises(HTTPException):
                    await billing.fulfill_ai_tokens('ait_test',payment|{'Amount':amount})
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_subscription_bonus_concurrency_and_failed_journal_retry(self):
        results=await asyncio.gather(*(ai_tokens.subscription_bonus(1,'test-bonus',150) for _ in range(8)))
        self.assertEqual(sum(results),1)
        self.assertEqual(await self.balance(),1150)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM user_subscription_bonuses'),1)
        await database.pool.execute("ALTER TABLE ai_token_usage ADD CONSTRAINT fail_bonus CHECK(description<>'Бонус за подписку retry')")
        with self.assertRaises(asyncpg.CheckViolationError):await ai_tokens.subscription_bonus(1,'retry',150)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM user_subscription_bonuses WHERE bonus_key='retry'"),0)
        self.assertEqual(await self.balance(),1150)
        await database.pool.execute('ALTER TABLE ai_token_usage DROP CONSTRAINT fail_bonus')
        self.assertTrue(await ai_tokens.subscription_bonus(1,'retry',150))
        self.assertEqual(await self.balance(),1300)
        await self.assert_consistent()

    async def test_historical_bonus_is_not_credited_again(self):
        await database.pool.execute("INSERT INTO user_subscription_bonuses(user_id,bonus_key,tokens_granted) VALUES(1,'old',150)")
        self.assertFalse(await ai_tokens.subscription_bonus(1,'old',150))
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),0)

    async def test_season_award_race_and_journal_failure_are_atomic(self):
        from app.services import season_rotator
        results=await asyncio.gather(*(season_rotator._award_one_place('test_2026',1,1,1,100,'test') for _ in range(6)))
        self.assertEqual(sum(results),1)
        self.assertEqual(await self.balance(),2000)
        before=await database.pool.fetchval('SELECT expires_at FROM channel_billing WHERE channel_id=1')
        await database.pool.execute("ALTER TABLE ai_token_usage ADD CONSTRAINT fail_season CHECK(description<>'Награда сезона next_2026, место 1')")
        with self.assertRaises(asyncpg.CheckViolationError):await season_rotator._award_one_place('next_2026',1,1,1,100,'test')
        self.assertEqual(await self.balance(),2000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM season_rewards'),1)
        self.assertEqual(await database.pool.fetchval('SELECT expires_at FROM channel_billing WHERE channel_id=1'),before)
        await database.pool.execute('ALTER TABLE ai_token_usage DROP CONSTRAINT fail_season')
        self.assertTrue(await season_rotator._award_one_place('next_2026',1,1,1,100,'test'))
        self.assertEqual(await self.balance(),3000)
        self.assertEqual(await database.pool.fetchval('SELECT expires_at FROM channel_billing WHERE channel_id=1'),before+__import__('datetime').timedelta(days=60))
        await self.assert_consistent()

    async def test_signed_tinkoff_handler_repeats_once_and_rejects_tampering(self):
        import hashlib
        payment=await self.purchase()
        def signed(body):
            values=body|{'Password':'test-password'}
            body=body.copy()
            body['Token']=hashlib.sha256(''.join('true' if values[k] is True else 'false' if values[k] is False else str(values[k]) for k in sorted(values)).encode()).hexdigest()
            return body
        body=signed(payment)
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'),patch.object(billing.settings,'TINKOFF_PASSWORD','test-password'):
            req=self.request(body=body)
            await asyncio.gather(*(payment_webhooks.webhook_tinkoff(req) for _ in range(8)))
            self.assertEqual(await self.balance(),2000)
            for changed in (body|{'Amount':1},body|{'Token':''},signed(payment|{'TerminalKey':'other'})):
                with self.assertRaises(HTTPException):await payment_webhooks.webhook_tinkoff(self.request(body=changed))
        self.assertEqual(await self.balance(),2000)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_usage WHERE action='ai_token_purchase'"),1)
        await self.assert_consistent()

    async def test_payment_other_product_dispatch_unchanged(self):
        for section,handler in (('shop','_fulfill_shop'),('services','_fulfill_service')):
            mocked=AsyncMock()
            with patch.object(payment_webhooks,handler,mocked):
                await payment_webhooks._fulfill('test-order',section,{'Status':'CONFIRMED'})
            mocked.assert_awaited_once_with('test-order',{'Status':'CONFIRMED'})

    async def test_assistant_parallel_workers_do_not_repeat_step(self):
        tid=await self.assistant_task([{'tool':'create_post','args':{'message_text':'hello'}}])
        await self.assistant_confirm(tid)
        started=asyncio.Event();finish=asyncio.Event()
        async def slow(*args):
            started.set();await finish.wait();return {'ok':True,'message':'ready'}
        provider=AsyncMock(side_effect=slow)
        with patch.object(ai_assistant.svc,'execute_step',provider),patch.object(ai_assistant.svc,'notify_user_done',AsyncMock()):
            worker=asyncio.create_task(ai_assistant._run_task(tid,1))
            await asyncio.wait_for(started.wait(),5)
            try:
                await ai_assistant._run_task(tid,1)
            finally:
                finish.set();await worker
        self.assertEqual(provider.await_count,1)
        self.assertEqual(await self.balance(),999)
        await self.assert_consistent()

    async def test_assistant_legacy_interrupted_task_never_repeats_external_work(self):
        tid=await self.assistant_task([{'tool':'create_post','args':{'message_text':'legacy'}}])
        await database.pool.execute("UPDATE ai_assistant_tasks SET status='executing' WHERE id=$1",tid)
        provider=AsyncMock()
        with patch.object(ai_assistant.svc,'execute_step',provider):await ai_assistant._run_task(tid,1)
        self.assertEqual(provider.await_count,0)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_assistant_tasks WHERE id=$1',tid),'failed')
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_terminal_design_cannot_apply_external_avatar(self):
        sid,op=await self.session()
        external=AsyncMock()
        with patch.object(ai_design,'_apply_avatar_to_max',external):
            await ai_design._refund_session(1,sid,'failed')
            with self.assertRaises(HTTPException):await ai_design.apply_to_channel('test',sid,{'id':1})
            await database.pool.execute("UPDATE ai_design_sessions SET status='applied' WHERE id=$1",sid)
            with self.assertRaises(HTTPException):await ai_design.apply_to_channel('test',sid,{'id':1})
        external.assert_not_awaited()
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def content_session(self):
        return await database.pool.fetchval("""INSERT INTO ai_content_sessions(user_id,channel_id,topic,style_text,
            posts_count,goal_sales,goal_warmup,goal_activity) VALUES(1,1,'тема','стиль',15,100,0,0) RETURNING id""")

    async def content_job(self, sid, costs=(7,8), key='test'):
        from app.services import ai_content_jobs
        return await ai_content_jobs.start(sid,1,1,'text',{'session':{'topic':'тема','style_text':'стиль'}},
            [{'cost':c,'sort_order':i} for i,c in enumerate(costs)],key)

    async def test_content_reserve_entire_batch_atomically(self):
        from app.services import ai_content_jobs
        sid = await self.content_session()
        with self.assertRaises(HTTPException) as error:
            await self.content_job(sid,(600,600))
        self.assertEqual(error.exception.status_code,402)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_content_jobs'),0)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),0)
        # A different request key still reuses the session's active job.
        jobs = await asyncio.gather(*(self.content_job(sid,key=str(i)) for i in range(5)))
        self.assertEqual(len(set(jobs)),1)
        self.assertEqual(await self.balance(),985)
        await self.assert_consistent()

    async def test_content_worker_success_partial_failure_replay_preserves_old_posts(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        sid = await self.content_session()
        await database.pool.execute("INSERT INTO ai_content_session_posts(session_id,sort_order,title) VALUES($1,99,'paid old result')",sid)
        job = await self.content_job(sid)
        response = '{"title":"ok","message_text":"Полезный пост","rubric":"r"}'
        provider = AsyncMock(side_effect=[response,TimeoutError('provider')])
        with patch.object(ai_content,'openrouter_chat',provider), patch('app.services.channel_levels.track_skill',AsyncMock()), patch('app.services.achievements.track_event',AsyncMock()):
            await asyncio.gather(ai_content_jobs.run(job),ai_content_jobs.run(job))
            await ai_content_jobs.run(job)
        self.assertEqual(provider.await_count,2)
        state = await ai_content_jobs.progress(sid,1,'text')
        self.assertEqual((state['generated'],state['failed'],state['tokens_charged'],state['in_progress']),(1,1,7,False))
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_content_session_posts WHERE session_id=$1',sid),2)
        self.assertEqual(await self.balance(),993)
        self.assertEqual(await self.content_job(sid),job)
        await self.assert_consistent()

    async def test_content_result_save_failure_rolls_back_and_refunds(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        sid = await self.content_session()
        job = await self.content_job(sid,(10,))
        await database.pool.execute("ALTER TABLE ai_content_job_items ADD CONSTRAINT injected_fault CHECK(status<>'succeeded')")
        with patch.object(ai_content,'openrouter_chat',AsyncMock(return_value='{"title":"ok","message_text":"text"}')):
            await ai_content_jobs.run(job)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_content_session_posts'),0)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual((await ai_content_jobs.progress(sid,1,'text'))['failed'],1)
        await self.assert_consistent()

    async def test_content_worker_restart_replays_only_uncommitted_item(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        sid = await self.content_session()
        job = await self.content_job(sid)
        original = ai_content_jobs._save_item
        calls = 0
        async def interrupt(conn,row,result):
            nonlocal calls
            calls += 1
            await original(conn,row,result)
            if calls == 2:
                raise asyncio.CancelledError()
        provider = AsyncMock(return_value='{"title":"ok","message_text":"text"}')
        with patch.object(ai_content,'openrouter_chat',provider), patch('app.services.channel_levels.track_skill',AsyncMock()), patch('app.services.achievements.track_event',AsyncMock()):
            with patch.object(ai_content_jobs,'_save_item',interrupt):
                with self.assertRaises(asyncio.CancelledError):
                    await ai_content_jobs.run(job)
            state = await ai_content_jobs.progress(sid,1,'text')
            self.assertEqual((state['generated'],state['in_progress']),(1,True))
            self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_content_session_posts'),1)
            # In-memory state has no bearing on recovery.
            with patch.object(ai_content_jobs,'spawn') as spawn:
                await ai_content_jobs.resume_pending_tasks()
                spawn.assert_called_once_with(job)
            await ai_content_jobs.run(job)
        self.assertEqual(provider.await_count,3)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_content_session_posts'),2)
        self.assertEqual(await self.balance(),985)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_operations WHERE status='reserved'"),0)
        await self.assert_consistent()

    async def test_content_image_batch_and_single_share_fence_and_balance(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        sid = await self.content_session()
        pid = await database.pool.fetchval("INSERT INTO ai_content_session_posts(session_id,sort_order,message_text) VALUES($1,0,'text') RETURNING id",sid)
        payload = {'format':'1:1','palette':[],'default_mode':'text','photos':[]}
        job = await ai_content_jobs.start(sid,1,1,'images',payload,[{'post_id':pid,'cost':10}],'img')
        req = AsyncMock()
        req.headers = {'Idempotency-Key':'single'}
        req.json.return_value = {'prompt':'p'}
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=10)):
            with self.assertRaises(HTTPException) as error:
                await ai_content.generate_image_for_post('test',sid,pid,req,{'id':1})
            self.assertEqual(error.exception.status_code,409)
        with patch.object(ai_content,'_build_image_prompt',AsyncMock(return_value='prompt')), patch.object(ai_content,'openrouter_image_gen',AsyncMock(return_value='image')), patch.object(ai_content,'save_image_result',AsyncMock()), patch('app.services.channel_levels.track_skill',AsyncMock()), patch('app.services.achievements.track_event',AsyncMock()):
            await ai_content_jobs.run(job)
            await ai_content_jobs.run(job)
        self.assertTrue(await database.pool.fetchval('SELECT generated_image_url FROM ai_content_session_posts WHERE id=$1',pid))
        self.assertEqual(await self.balance(),990)
        self.assertEqual((await ai_content_jobs.progress(sid,1,'images'))['generated'],1)
        await self.assert_consistent()

    async def test_content_prompt_save_error_refund_and_retry(self):
        from app.routes import ai_content
        sid = await self.content_session()
        pid = await database.pool.fetchval("INSERT INTO ai_content_session_posts(session_id,sort_order,message_text) VALUES($1,0,'text') RETURNING id",sid)
        req = AsyncMock()
        req.headers = {'Idempotency-Key':'prompt'}
        req.json.return_value = {'mode':'text'}
        await database.pool.execute("ALTER TABLE ai_content_session_posts ADD CONSTRAINT injected_fault CHECK(generated_image_prompt IS NULL)")
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_content,'_build_image_prompt',AsyncMock(return_value='prompt')) as provider:
            with self.assertRaises(HTTPException) as error:
                await ai_content.generate_image_prompt('test',sid,pid,req,{'id':1})
            self.assertEqual(error.exception.status_code,502)
            self.assertEqual(await self.balance(),1000)
            with self.assertRaises(HTTPException):
                await ai_content.generate_image_prompt('test',sid,pid,req,{'id':1})
            self.assertEqual(provider.await_count,1)
            await database.pool.execute('ALTER TABLE ai_content_session_posts DROP CONSTRAINT injected_fault')
            req.headers = {'Idempotency-Key':'new'}
            first = await ai_content.generate_image_prompt('test',sid,pid,req,{'id':1})
            second = await ai_content.generate_image_prompt('test',sid,pid,req,{'id':1})
            self.assertEqual(first,second)
            self.assertEqual(provider.await_count,2)
        self.assertEqual(await self.balance(),999)
        await self.assert_consistent()

    async def test_admin_adjust_retries_concurrency_sign_and_audit_rollback(self):
        from app.routes import admin
        await database.pool.execute('''CREATE TABLE admin_action_log(id SERIAL,admin_id INTEGER,admin_username TEXT,
            action TEXT,target_type TEXT,target_id INTEGER,payload JSONB)''')
        req = AsyncMock()
        req.headers = {'Idempotency-Key':'adjust'}
        req.json.return_value = {'tokens':100,'reason':'test'}
        actor = {'id':1,'username':'test-admin'}
        results = await asyncio.gather(*(admin.add_tokens(1,req,actor) for _ in range(5)))
        self.assertTrue(all(r==results[0] for r in results))
        self.assertEqual(await self.balance(),1100)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM admin_action_log'),1)
        self.assertEqual(await database.pool.fetchval("SELECT tokens_used FROM ai_token_usage WHERE action='admin_adjust'"),-100)
        req.headers = {'Idempotency-Key':'deduct'}
        req.json.return_value = {'tokens':-30}
        await admin.add_tokens(1,req,actor)
        self.assertEqual(await self.balance(),1070)
        req.headers = {'Idempotency-Key':'excess'}
        req.json.return_value = {'tokens':-2000}
        with self.assertRaises(HTTPException) as error:
            await admin.add_tokens(1,req,actor)
        self.assertEqual(error.exception.status_code,402)
        await database.pool.execute("ALTER TABLE admin_action_log ADD CONSTRAINT injected_fault CHECK(action<>'tokens_adjust') NOT VALID")
        req.headers = {'Idempotency-Key':'fail'}
        req.json.return_value = {'tokens':500}
        with self.assertRaises(asyncpg.CheckViolationError):
            await admin.add_tokens(1,req,actor)
        self.assertEqual(await self.balance(),1070)
        await self.assert_consistent()

    async def test_replay_retains_original_price_after_skill_level_change(self):
        op,_ = await ai_tokens.begin(1,10,'dynamic','test',request_key='price',payload={'prompt':'p'})
        await ai_tokens.succeed(op,{'success':True})
        _,result = await ai_tokens.begin(1,9,'dynamic','test',request_key='price',payload={'prompt':'p'})
        self.assertEqual(result,{'success':True})
        self.assertEqual(await self.balance(),990)
        await self.assert_consistent()

    async def test_content_endpoint_exact_package_price_and_history_replay(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        await database.pool.execute('CREATE TABLE content_posts(id SERIAL,title TEXT,channel_id INTEGER,status TEXT,created_at TIMESTAMP)')
        sid = await self.content_session()
        await database.pool.execute("UPDATE ai_content_sessions SET posts_count=30,start_date='2026-10-18' WHERE id=$1",sid)
        req = AsyncMock()
        req.headers = {'Idempotency-Key':'package'}
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=10)), patch.object(ai_content_jobs,'spawn'):
            state = await ai_content.generate_posts('test',sid,req,{'id':1})
        self.assertEqual(state['total'],30)
        self.assertEqual(await self.balance(),750)  # advertised 250; old ceil-per-item billed 270
        from uuid import UUID
        job = UUID(state['job_id'])
        captured = []
        async def provider(prompt, **kwargs):
            captured.append(prompt)
            return '{"title":"test","message_text":"text"}'
        with patch.object(ai_content,'openrouter_chat',provider), patch('app.services.channel_levels.track_skill',AsyncMock()), patch('app.services.achievements.track_event',AsyncMock()):
            await ai_content_jobs.run(job)
        self.assertIn('18 октября 2026',captured[0])
        await database.pool.execute("UPDATE ai_content_sessions SET last_image_palette='[\"#fff\"]' WHERE id=$1",sid)
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=9)), patch.object(ai_content_jobs,'spawn'):
            replay = await ai_content.generate_posts('test',sid,req,{'id':1})
        self.assertEqual(replay['job_id'],state['job_id'])
        self.assertEqual((replay['generated'],replay['tokens_charged']),(30,250))
        self.assertEqual(await self.balance(),750)
        await self.assert_consistent()

    async def test_content_empty_reply_and_image_timeout_refund_exactly_once(self):
        from app.services import ai_content_jobs
        from app.routes import ai_content
        sid = await self.content_session()
        job = await self.content_job(sid,(10,))
        with patch.object(ai_content,'openrouter_chat',AsyncMock(return_value='')):
            await ai_content_jobs.run(job)
            await ai_content_jobs.run(job)
        self.assertEqual(await self.balance(),1000)
        pid = await database.pool.fetchval("INSERT INTO ai_content_session_posts(session_id,sort_order,message_text) VALUES($1,0,'paid text') RETURNING id",sid)
        job = await ai_content_jobs.start(sid,1,1,'images',{'format':'1:1','palette':[],'default_mode':'text','photos':[]},[{'post_id':pid,'cost':10}],'img-failure')
        with patch.object(ai_content,'_build_image_prompt',AsyncMock(return_value='prompt')), patch.object(ai_content,'openrouter_image_gen',AsyncMock(side_effect=TimeoutError())):
            await ai_content_jobs.run(job)
            await ai_content_jobs.run(job)
        self.assertIsNone(await database.pool.fetchval('SELECT generated_image_url FROM ai_content_session_posts WHERE id=$1',pid))
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM ai_token_operations WHERE status='refunded'"),2)
        await self.assert_consistent()


    async def subscription_payment(self):
        await database.pool.execute("""
            ALTER TABLE channel_billing ADD COLUMN notified_7d BOOLEAN DEFAULT FALSE,
                ADD COLUMN notified_1d BOOLEAN DEFAULT FALSE, ADD COLUMN notified_expired BOOLEAN DEFAULT FALSE;
            CREATE TABLE billing_payments(id SERIAL PRIMARY KEY,channel_billing_id INTEGER,channel_id INTEGER,
                payment_id TEXT,provider_payment_id TEXT,amount NUMERIC,months INTEGER,status TEXT DEFAULT 'pending',
                gateway_response JSONB,promo_code TEXT,promo_bonus_tokens INTEGER);
            CREATE TABLE billing_promocodes(id SERIAL PRIMARY KEY,code TEXT,used_count INTEGER DEFAULT 0,updated_at TIMESTAMP);
            INSERT INTO channel_billing(channel_id,expires_at,billing_months) VALUES(1,'2030-01-01',1);
            INSERT INTO billing_promocodes(code) VALUES('PROMO');
            INSERT INTO billing_payments(channel_billing_id,channel_id,payment_id,provider_payment_id,amount,months,promo_code,promo_bonus_tokens)
                VALUES(1,1,'sub_test','provider_test',100,1,'PROMO',75);
        """)
        return {'OrderId':'sub_test','TerminalKey':'test-terminal','Status':'CONFIRMED','Success':True,'Amount':10000}

    async def subscription_callback(self, body):
        req = AsyncMock()
        req.json.return_value = body | {'Token':billing.generate_tinkoff_token(body)}
        return await billing.tinkoff_webhook(req)

    async def test_subscription_promo_race_and_repeat_commit_once(self):
        from app.routes import referrals
        body = await self.subscription_payment()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'), patch.object(referrals,'process_referral_commission',AsyncMock()):
            await asyncio.gather(*(self.subscription_callback(body) for _ in range(8)))
            await self.subscription_callback(body)
            await self.subscription_callback(body | {'Status':'CANCELED'})
        self.assertEqual(await self.balance(),1075)
        self.assertEqual(await database.pool.fetchval('SELECT used_count FROM billing_promocodes'),1)
        self.assertEqual(await database.pool.fetchval('SELECT expires_at::text FROM channel_billing'),'2030-01-31 00:00:00')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM billing_payments'),'paid')
        await self.assert_consistent()

    async def test_subscription_promo_failure_rolls_back_paid_and_extension(self):
        from app.routes import referrals
        body = await self.subscription_payment()
        await database.pool.execute("ALTER TABLE ai_token_usage ADD CONSTRAINT injected_fault CHECK(action <> 'promo_bonus')")
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'), patch.object(referrals,'process_referral_commission',AsyncMock()):
            with self.assertRaises(asyncpg.CheckViolationError):
                await self.subscription_callback(body)
            self.assertEqual(await self.balance(),1000)
            self.assertEqual(await database.pool.fetchval('SELECT used_count FROM billing_promocodes'),0)
            self.assertEqual(await database.pool.fetchval('SELECT status FROM billing_payments'),'pending')
            self.assertEqual(await database.pool.fetchval('SELECT expires_at::text FROM channel_billing'),'2030-01-01 00:00:00')
            await database.pool.execute('ALTER TABLE ai_token_usage DROP CONSTRAINT injected_fault')
            await self.subscription_callback(body)
        self.assertEqual(await self.balance(),1075)
        await self.assert_consistent()

    async def test_subscription_promo_consume_failure_rolls_back_credit(self):
        from app.routes import referrals
        body = await self.subscription_payment()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'), patch.object(referrals,'process_referral_commission',AsyncMock()), patch.object(billing,'consume_promo',AsyncMock(side_effect=RuntimeError('consume failed'))):
            with self.assertRaises(RuntimeError):
                await self.subscription_callback(body)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM billing_payments'),'pending')
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_token_operations'),0)

    async def test_subscription_rejects_wrong_amount_terminal_and_signature(self):
        body = await self.subscription_payment()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            for delta in ({'Amount':1},{'Amount':'NaN'},{'Success':False},{'TerminalKey':'other'}):
                with self.assertRaises(HTTPException):
                    await self.subscription_callback(body | delta)
            req=AsyncMock(); req.json.return_value=body | {'Token':'invalid'}
            with self.assertRaises(HTTPException):
                await billing.tinkoff_webhook(req)
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM billing_payments'),'pending')

    async def test_recovery_skips_active_calls_regardless_of_age(self):
        async with ai_tokens.singleflight('active-provider'):
            op,_ = await ai_tokens.begin(1,10,'text','test',request_key='active')
            await database.pool.execute("UPDATE ai_token_operations SET created_at=NOW()-INTERVAL '90 days' WHERE id=$1",op)
            self.assertEqual(await ai_tokens.recover_interrupted(),0)
            self.assertEqual(await self.balance(),990)
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_recovery_does_not_refund_open_surveys_or_legacy_charges(self):
        sid,op = await self.session()
        landing_op=await ai_tokens.charge(1,500,'ai_landing','survey')
        await database.pool.execute("INSERT INTO ai_landings(user_id,channel_id,slug,token_operation_id) VALUES(1,1,'survey',$1)",landing_op)
        await database.pool.execute("UPDATE ai_token_operations SET created_at=NOW()-INTERVAL '90 days'")
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await self.balance(),350)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'survey')
        await self.assert_consistent()

    async def test_post_process_cancellation_recovery_and_safe_retry(self):
        request=AsyncMock(); request.headers={'Idempotency-Key':'interrupted-post'}
        with patch.object(ai_post,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_post,'skill_cost',AsyncMock(return_value=10)), patch.object(ai_post,'openrouter_chat',AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await ai_post.generate_post_text('test',request,prompt='test',description='',use_channel_style='false',file=None,user={'id':1})
        self.assertEqual(await self.balance(),990)
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        provider=AsyncMock(return_value='no new provider call')
        with patch.object(ai_post,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_post,'skill_cost',AsyncMock(return_value=10)), patch.object(ai_post,'openrouter_chat',provider):
            with self.assertRaises(HTTPException):
                await ai_post.generate_post_text('test',request,prompt='test',description='',use_channel_style='false',file=None,user={'id':1})
        provider.assert_not_awaited()
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_parse_process_cancellation_recovers_only_its_reservation(self):
        request=AsyncMock(); request.headers={'Idempotency-Key':'interrupted-parse'}
        request.json.return_value={'query':'test','tracking_code':'test'}
        with patch.object(ai_assistant.svc,'parse_query_with_llm',AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await ai_assistant.parse_query(request,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM ai_assistant_tasks'),0)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_design_recovery_respects_both_parallel_locks_and_keeps_partial(self):
        sid,op=await self.session()
        keys=[f'ai-design:{sid}:avatars',f'ai-design:{sid}:descriptions']
        await ai_tokens.mark_running(op,keys,activity=keys[0])
        await ai_design._save_generated(sid,'generated_descriptions','["preserved"]','choose_description')
        async with ai_tokens.singleflight(keys[1]):
            self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'failed')
        self.assertIn('preserved',await database.pool.fetchval('SELECT generated_descriptions FROM ai_design_sessions WHERE id=$1',sid))
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_completed_result_never_refunded_by_restart(self):
        async with ai_tokens.singleflight('successful-provider'):
            op,_=await ai_tokens.begin(1,10,'text','test',request_key='success')
            await ai_tokens.succeed(op,{'text':'saved'})
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        _,result=await ai_tokens.begin(1,10,'text','test',request_key='success')
        self.assertEqual(result,{'text':'saved'})
        self.assertEqual(await self.balance(),990)
        await self.assert_consistent()

    async def lm_session(self):
        await database.pool.execute("""
            CREATE TABLE lead_magnets(id SERIAL PRIMARY KEY,channel_id INTEGER,code TEXT,title TEXT,message_text TEXT,subscribers_only BOOLEAN,show_back_button BOOLEAN);
            CREATE TABLE pin_posts(id SERIAL PRIMARY KEY,channel_id INTEGER,title TEXT,message_text TEXT,lead_magnet_id INTEGER,inline_buttons JSONB,file_path TEXT,file_type TEXT,file_data BYTEA,attach_type TEXT,status TEXT DEFAULT 'draft');
        """)
        root=Path(__file__).resolve().parents[1]
        for name in ('036_ai_design_leadmagnet.sql','078_lm_regen_counts.sql'):
            await database.pool.execute((root/'migrations'/name).read_text())
        sid,op=await self.session()
        await ai_tokens.succeed(op)
        await database.pool.execute("UPDATE ai_design_sessions SET status='applied',lm_content='gift',lm_post_text='post' WHERE id=$1",sid)
        return sid,op

    async def test_lm_applied_to_completed_replays_install_and_cannot_refund(self):
        sid,op=await self.lm_session()
        publisher=AsyncMock()
        with patch.object(ai_design_lm,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design_lm,'_publish_pin',publisher):
            result=await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
            replay=await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
            self.assertEqual(result,replay)
            publisher.assert_awaited_once()
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM lead_magnets'),1)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM pin_posts'),1)
        self.assertEqual(await ai_design._refund_session(1,sid,'late error'),0)
        self.assertEqual(await self.balance(),850)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'completed')
        await self.assert_consistent()

    async def test_lm_refunded_session_rejected_before_provider_or_install(self):
        sid,op=await self.lm_session()
        await database.pool.execute("UPDATE ai_token_operations SET status='reserved' WHERE id=$1",op)
        await database.pool.execute("UPDATE ai_design_sessions SET status='generating' WHERE id=$1",sid)
        await ai_design._refund_session(1,sid,'failure')
        request=AsyncMock();request.json.return_value={}
        provider=AsyncMock()
        with patch.object(ai_design_lm,'openrouter_chat',provider):
            with self.assertRaises(HTTPException):
                await ai_design_lm.generate_lm_ideas('test',sid,request,{'id':1})
            with self.assertRaises(HTTPException):
                await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
        provider.assert_not_awaited()
        self.assertEqual(await self.balance(),1000)
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM lead_magnets'),0)

    async def test_lm_install_domain_failure_is_atomic_and_retriable(self):
        sid,op=await self.lm_session()
        await database.pool.execute("ALTER TABLE pin_posts ADD CONSTRAINT injected_fault CHECK(title='never')")
        with patch.object(ai_design_lm,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design_lm,'_publish_pin',AsyncMock()) as publish:
            with self.assertRaises(asyncpg.CheckViolationError):
                await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
            publish.assert_not_awaited()
            self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM lead_magnets'),0)
            self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'applied')
            await database.pool.execute('ALTER TABLE pin_posts DROP CONSTRAINT injected_fault')
            await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_lm_parallel_regeneration_respects_limit_and_keeps_paid_result(self):
        sid,op=await self.lm_session()
        await database.pool.execute('UPDATE ai_design_sessions SET lm_ideas_regen_count=2 WHERE id=$1',sid)
        request=AsyncMock();request.json.return_value={}
        started=asyncio.Event();release=asyncio.Event()
        async def provider(*args,**kwargs):
            started.set();await release.wait()
            return '[{"title":"Gift","description":"Useful"}]'
        with patch.object(ai_design_lm,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design_lm,'openrouter_chat',provider):
            first=asyncio.create_task(ai_design_lm.generate_lm_ideas('test',sid,request,{'id':1}))
            await started.wait()
            with self.assertRaises(HTTPException) as error:
                await ai_design_lm.generate_lm_ideas('test',sid,request,{'id':1})
            self.assertEqual(error.exception.status_code,409)
            release.set();await first
            with self.assertRaises(HTTPException):
                await ai_design_lm.generate_lm_ideas('test',sid,request,{'id':1})
        self.assertEqual(await database.pool.fetchval('SELECT lm_ideas_regen_count FROM ai_design_sessions WHERE id=$1',sid),3)
        self.assertEqual(await ai_design._refund_session(1,sid,'LM error'),0)
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()


    async def test_design_successful_half_remains_open_after_restart(self):
        sid,op=await self.session()
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design,'openrouter_chat',AsyncMock(return_value='["description"]')):
            await ai_design.generate_descriptions('test',sid,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'reserved')
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_design_actual_interrupted_provider_recovers_once(self):
        sid,op=await self.session()
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design,'openrouter_chat',AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await ai_design.generate_descriptions('test',sid,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_landing_successful_spec_waits_for_user_without_refund(self):
        op=await ai_tokens.charge(1,500,'ai_landing','test')
        lid=await database.pool.fetchval("INSERT INTO ai_landings(user_id,channel_id,slug,token_operation_id) VALUES(1,1,'test',$1) RETURNING id",op)
        with patch.object(ai_landings,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_landings,'openrouter_chat',AsyncMock(return_value='Saved spec')):
            await ai_landings.generate_spec('test',lid,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await database.pool.fetchval('SELECT technical_spec FROM ai_landings WHERE id=$1',lid),'Saved spec')
        self.assertEqual(await self.balance(),500)
        await self.assert_consistent()

    async def test_landing_interrupted_html_refunds_but_retains_saved_spec(self):
        op=await ai_tokens.charge(1,500,'ai_landing','test')
        lid=await database.pool.fetchval("INSERT INTO ai_landings(user_id,channel_id,slug,technical_spec,token_operation_id) VALUES(1,1,'test','Saved spec',$1) RETURNING id",op)
        with patch.object(ai_landings,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_landings,'openrouter_chat',AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await ai_landings.generate_landing('test',lid,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await database.pool.fetchval('SELECT technical_spec FROM ai_landings WHERE id=$1',lid),'Saved spec')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_landings WHERE id=$1',lid),'failed')
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_content_single_prompt_and_image_cancellation_recover(self):
        from app.routes import ai_content
        sid=await self.content_session()
        pid=await database.pool.fetchval("INSERT INTO ai_content_session_posts(session_id,sort_order,message_text) VALUES($1,0,'saved text') RETURNING id",sid)
        req=AsyncMock();req.headers={'Idempotency-Key':'interrupted-prompt'};req.json.return_value={'mode':'text'}
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_content,'_build_image_prompt',AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await ai_content.generate_image_prompt('test',sid,pid,req,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        req.headers={'Idempotency-Key':'interrupted-image'};req.json.return_value={'prompt':'image'}
        with patch.object(ai_content,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_content,'openrouter_image_gen',AsyncMock(side_effect=asyncio.CancelledError())), patch('app.services.channel_levels.skill_cost',AsyncMock(return_value=10)):
            with self.assertRaises(asyncio.CancelledError):
                await ai_content.generate_image_for_post('test',sid,pid,req,{'id':1})
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        self.assertEqual(await database.pool.fetchval('SELECT message_text FROM ai_content_session_posts WHERE id=$1',pid),'saved text')
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_process_death_releases_lock_and_restart_refunds_once(self):
        import sys
        code = """
import asyncio, os, asyncpg
from app import database
from app.services import ai_tokens
async def main():
    database.pool=await asyncpg.create_pool(os.environ['AI_TOKEN_TEST_DSN'],min_size=1,max_size=2,
        server_settings={'search_path':os.environ['TOKEN_TEST_SCHEMA']})
    async with ai_tokens.singleflight('killed-http-process'):
        await ai_tokens.begin(1,10,'text','test',request_key='killed-process')
        print('RESERVED',flush=True)
        await asyncio.Event().wait()
asyncio.run(main())
"""
        child = await asyncio.create_subprocess_exec(sys.executable,'-c',code,
            env={**os.environ,'TOKEN_TEST_SCHEMA':self.schema}, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            self.assertEqual(await asyncio.wait_for(child.stdout.readline(),10),b'RESERVED\n')
            self.assertEqual(await ai_tokens.recover_interrupted(),0)
            self.assertEqual(await self.balance(),990)
            child.kill()
            await asyncio.wait_for(child.communicate(),10)
            restored=0
            for _ in range(20):
                restored += await ai_tokens.recover_interrupted()
                if restored:
                    break
                await asyncio.sleep(.05)
            self.assertEqual(restored,1)
            self.assertEqual(await ai_tokens.recover_interrupted(),0)
            self.assertEqual(await self.balance(),1000)
            await self.assert_consistent()
        finally:
            if child.returncode is None:
                child.kill()
                await child.communicate()

    async def test_subscription_order_and_provider_id_callbacks_cannot_double_credit(self):
        from app.routes import referrals
        body=await self.subscription_payment()
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'), patch.object(referrals,'process_referral_commission',AsyncMock()):
            await asyncio.gather(self.subscription_callback(body),self.subscription_callback(body | {'OrderId':'provider_test'}))
        self.assertEqual(await self.balance(),1075)
        self.assertEqual(await database.pool.fetchval('SELECT used_count FROM billing_promocodes'),1)
        await self.assert_consistent()

    async def test_subscription_multichannel_payment_extends_each_and_grants_one_promo(self):
        from app.routes import referrals
        body=await self.subscription_payment()
        await database.pool.execute("""
            INSERT INTO channels(id) VALUES(2);
            INSERT INTO channel_billing(channel_id,expires_at,billing_months) VALUES(2,'2030-01-01',1);
            INSERT INTO billing_payments(channel_billing_id,channel_id,payment_id,amount,months,promo_bonus_tokens)
                VALUES(2,2,'sub_test',100,1,0);
        """)
        body['Amount']=20000
        with patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'), patch.object(referrals,'process_referral_commission',AsyncMock()):
            await self.subscription_callback(body | {'OrderId':'provider_test'})
            await asyncio.gather(*(self.subscription_callback(body) for _ in range(5)))
        self.assertEqual(await self.balance(),1075)
        self.assertEqual(await database.pool.fetchval('SELECT used_count FROM billing_promocodes'),1)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM channel_billing WHERE expires_at='2030-01-31'"),2)
        self.assertEqual(await database.pool.fetchval("SELECT count(*) FROM billing_payments WHERE status='paid'"),2)
        await self.assert_consistent()


    async def test_subscription_missing_secret_cannot_grant_tokens(self):
        body=await self.subscription_payment()
        with patch.object(billing.settings,'TINKOFF_PASSWORD',''), patch.object(billing.settings,'TINKOFF_TERMINAL_KEY','test-terminal'):
            with self.assertRaises(HTTPException) as error:
                await self.subscription_callback(body)
        self.assertEqual(error.exception.status_code,503)
        self.assertEqual(await self.balance(),1000)


    async def test_lm_publication_failure_keeps_objects_and_replay_never_resends(self):
        sid,op=await self.lm_session()
        with patch.object(ai_design_lm,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design_lm,'_publish_pin',AsyncMock(side_effect=RuntimeError('connection lost'))) as publish:
            with self.assertRaises(RuntimeError):
                await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
            replay=await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
            publish.assert_awaited_once()
        self.assertEqual(replay['publication_status'],'draft')
        self.assertIn('не подтверждена',replay['publication_note'])
        self.assertEqual(await database.pool.fetchval('SELECT count(*) FROM lead_magnets'),1)
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_migration_reapply_preserves_paid_results_and_balances(self):
        sid,op=await self.session()
        await ai_design._save_generated(sid,'generated_descriptions','["saved description"]','choose_description')
        await ai_design._save_generated(sid,'generated_grid_url','["/uploads/saved.png"]','choose_avatar')
        migration=(Path(__file__).resolve().parents[1]/'migrations/118_ai_token_operations.sql').read_text()
        await database.pool.execute(migration)
        await database.pool.execute(migration)
        self.assertEqual(await self.balance(),850)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'succeeded')
        self.assertIn('saved description',await database.pool.fetchval('SELECT generated_descriptions FROM ai_design_sessions WHERE id=$1',sid))
        self.assertEqual(await ai_tokens.recover_interrupted(),0)
        await self.assert_consistent()

    async def test_concurrent_restart_scanners_refund_once(self):
        async with ai_tokens.singleflight('interrupted-concurrent'):
            await ai_tokens.begin(1,10,'text','test',request_key='concurrent-recovery')
        results=await asyncio.gather(*(ai_tokens.recover_interrupted() for _ in range(8)))
        self.assertEqual(sum(results),1)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_recovery_journal_failure_rolls_back_and_retries(self):
        sid,op=await self.session()
        await database.pool.execute("UPDATE ai_design_sessions SET status='generating' WHERE id=$1",sid)
        await ai_tokens.mark_running(op,[f'ai-design:{sid}:avatars',f'ai-design:{sid}:descriptions'])
        await database.pool.execute("ALTER TABLE ai_token_usage ADD CONSTRAINT injected_fault CHECK(action <> 'ai_refund')")
        with self.assertRaises(asyncpg.CheckViolationError):
            await ai_tokens.recover_interrupted()
        self.assertEqual(await self.balance(),850)
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_design_sessions WHERE id=$1',sid),'generating')
        self.assertEqual(await database.pool.fetchval('SELECT status FROM ai_token_operations WHERE id=$1',op),'reserved')
        await database.pool.execute('ALTER TABLE ai_token_usage DROP CONSTRAINT injected_fault')
        self.assertEqual(await ai_tokens.recover_interrupted(),1)
        self.assertEqual(await self.balance(),1000)
        await self.assert_consistent()

    async def test_design_reload_retains_lm_result_and_unconfirmed_publication(self):
        sid,op=await self.lm_session()
        with patch.object(ai_design_lm,'_get_owned_channel',AsyncMock(return_value={'id':1})), patch.object(ai_design_lm,'_publish_pin',AsyncMock()):
            installed=await ai_design_lm.install_lead_magnet('test',sid,{'id':1})
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})):
            data=await ai_design.get_session('test',sid,{'id':1})
        self.assertEqual(data['session']['status'],'completed')
        self.assertEqual(data['session']['lead_magnet_id'],installed['lead_magnet_id'])
        self.assertEqual(data['session']['publication_status'],'draft')
        self.assertTrue(data['session']['lm_content'])
        await database.pool.execute("UPDATE pin_posts SET status='published' WHERE id=$1",installed['pin_id'])
        with patch.object(ai_design,'_get_owned_channel',AsyncMock(return_value={'id':1})):
            data=await ai_design.get_session('test',sid,{'id':1})
        self.assertEqual(data['session']['publication_status'],'published')
        self.assertEqual(await self.balance(),850)
        await self.assert_consistent()

    async def test_historical_reconciliation_is_readonly_and_flags_ambiguous_admin_grants(self):
        import importlib.util
        import json
        import tempfile
        from types import SimpleNamespace
        module_path=Path(__file__).resolve().parents[1]/'scripts/reconcile_ai_tokens.py'
        spec=importlib.util.spec_from_file_location('token_reconciliation',module_path)
        reconciliation=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reconciliation)
        await database.pool.execute("INSERT INTO ai_token_usage(user_id,action,tokens_used) VALUES(1,'admin_adjust',100)")
        before=await self.balance()
        async with database.pool.acquire() as conn:
            async with conn.transaction(isolation='repeatable_read',readonly=True):
                await conn.execute("SET LOCAL statement_timeout='20s'")
                statement=reconciliation.SQL[reconciliation.SQL.index('WITH usage AS'):].rsplit('COMMIT;',1)[0]
                report=await conn.fetchval(statement)
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)/'readonly.json'
            args=['reconcile','--docker-container','isolated-test','--db-user','postgres','--db-name','postgres','--output',str(output)]
            with patch('sys.argv',args),patch.object(reconciliation.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=report)) as cli:
                reconciliation.main()
            sent_sql=cli.call_args.kwargs['input']
            self.assertIn('READ ONLY',sent_sql)
            self.assertNotIn('UPDATE ',sent_sql.upper())
            data=json.loads(output.read_text())
            ambiguous=[a for a in data['accounts'] if a['legacy_admin_count']]
            self.assertEqual(len(ambiguous),1)
            self.assertEqual(ambiguous[0]['restoration_proposal']['status'],'manual_review')
            self.assertIn('ambiguous',ambiguous[0]['restoration_proposal']['reason'])
            self.assertEqual(data['balance_updates_executed'],0)
            self.assertEqual(ambiguous[0]['restoration_proposal']['automatic_change'],0)
        self.assertEqual(await self.balance(),before)
