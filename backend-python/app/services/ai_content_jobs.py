"""Durable content jobs: reserve once, commit each deliverable with its ledger.

The PostgreSQL session lock is also the worker fence. Pending items are replayed
only after the previous owner released its connection (including process death).
"""
import asyncio
import json
from uuid import uuid4

from fastapi import HTTPException
from ..database import fetch_one, fetch_all, execute, request_connection
from . import ai_tokens

_TASKS = set()


def spawn(job_id):
    # Do not inherit a connection owned by an HTTP handler / another worker.
    token = request_connection.set(None)
    try:
        task = asyncio.create_task(run(job_id))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    finally:
        request_connection.reset(token)


async def start(session_id, user_id, channel_id, kind, payload, items, request_key=None):
    key = f'content-job:{user_id}:{session_id}:{kind}:{request_key or uuid4()}'
    if len(key) > 300:
        raise HTTPException(400, 'Слишком длинный ключ запроса')
    payload = json.loads(json.dumps(payload,default=str))
    signature = ai_tokens.fingerprint({k:v for k,v in payload.items() if k not in ('history','photos')})
    async with ai_tokens.transaction() as conn:
        await conn.fetchval('SELECT id FROM ai_content_sessions WHERE id=$1 FOR UPDATE', session_id)
        previous = await conn.fetchrow('SELECT * FROM ai_content_jobs WHERE request_key=$1', key)
        if previous:
            if previous['request_fingerprint'] != signature:
                raise HTTPException(409, 'Параметры повторной генерации отличаются')
            job_id = previous['id']
        else:
            active = await conn.fetchrow("SELECT * FROM ai_content_jobs WHERE session_id=$1 AND status='pending'", session_id)
            if active:
                if active['kind'] != kind:
                    raise HTTPException(409, 'Дождитесь завершения текущей генерации')
                return active['id']
            locked = await conn.fetchval('SELECT pg_try_advisory_xact_lock(hashtextextended($1,0))',f'content-session:{session_id}')
            if not locked:
                raise HTTPException(409,'Дождитесь завершения текущей генерации')
            job_id = uuid4()
            await conn.execute('''INSERT INTO ai_content_jobs
                (id,session_id,user_id,channel_id,kind,payload,request_key,request_fingerprint)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8)''',
                job_id,session_id,user_id,channel_id,kind,json.dumps(payload,default=str),key,signature)
            for i, item in enumerate(items):
                op = await ai_tokens.charge(user_id,item['cost'],f'ai_content_{kind}',
                    f'Контент: {kind}, элемент {i+1}',key=f'content-item:{job_id}:{i}',conn=conn)
                await conn.execute('''INSERT INTO ai_content_job_items(job_id,ordinal,operation_id,payload)
                    VALUES($1,$2,$3,$4::jsonb)''',job_id,i,op,json.dumps(item,default=str))
            if kind == 'text':
                await conn.execute("UPDATE ai_content_sessions SET status='generating',updated_at=NOW() WHERE id=$1",session_id)
    return job_id


async def progress(session_id, user_id, kind, job_id=None):
    job = await fetch_one('''SELECT * FROM ai_content_jobs WHERE session_id=$1 AND user_id=$2 AND kind=$3
                            AND ($4::uuid IS NULL OR id=$4) ORDER BY created_at DESC,id DESC LIMIT 1''',session_id,user_id,kind,job_id)
    if not job:
        return {'success':True,'in_progress':False,'total':0,'generated':0,'failed':0,'tokens_charged':0,'results':[]}
    rows = await fetch_all('''SELECT i.*,o.charged FROM ai_content_job_items i JOIN ai_token_operations o
                            ON o.id=i.operation_id WHERE i.job_id=$1 ORDER BY ordinal''',job['id'])
    results = [json.loads(r['result']) if isinstance(r['result'],str) else r['result'] for r in rows if r['result']]
    return {'success':True,'in_progress':job['status']=='pending','total':len(rows),
            'generated':sum(r['status']=='succeeded' for r in rows),
            'failed':sum(r['status']=='failed' for r in rows),
            'tokens_charged':sum(r['charged'] for r in rows if r['status']=='succeeded'),
            'results':results,'job_id':str(job['id'])}


async def ensure_idle(session_id):
    if await fetch_one("SELECT id FROM ai_content_jobs WHERE session_id=$1 AND status='pending'",session_id):
        raise HTTPException(409,'Дождитесь завершения текущей генерации')


async def run(job_id):
    from ..routes import ai_content as api
    try:
        job = await fetch_one('SELECT * FROM ai_content_jobs WHERE id=$1',job_id)
        if not job or job['status'] != 'pending':
            return
        async with ai_tokens.singleflight(f'content-session:{job["session_id"]}') as conn:
            job = await fetch_one('SELECT * FROM ai_content_jobs WHERE id=$1',job_id)
            if job['status'] != 'pending':
                return
            payload = json.loads(job['payload'])
            rows = await fetch_all('SELECT * FROM ai_content_job_items WHERE job_id=$1 ORDER BY ordinal',job_id)
            prior = list(payload.get('history',[]))
            for row in rows:
                data = json.loads(row['payload'])
                if row['status'] == 'succeeded':
                    if job['kind']=='text':
                        prior.append(json.loads(row['result']))
                    continue
                if row['status'] != 'pending':
                    continue
                try:
                    if job['kind'] == 'text':
                        s = dict(payload['session'])
                        from datetime import date
                        if s.get('start_date'):
                            s['start_date'] = date.fromisoformat(s['start_date'])
                        i, n = row['ordinal'], len(rows)
                        per_day = max(1,(n+29)//30)
                        day, slot = min(29,i//per_day), i%per_day
                        prompt = api._build_system_prompt()+'\n\n'+api._build_user_prompt_single(s,i,n,prior,day,slot,per_day)
                        parsed = api._parse_one_post(await api.openrouter_chat(prompt,model='anthropic/claude-sonnet-4'))
                        if not parsed or not (parsed.get('message_text') or '').strip():
                            raise ValueError('Пустой ответ модели')
                        start_date = s.get('start_date')
                        scheduled = api._compute_scheduled_at(start_date,day,slot,s.get('first_post_time') or '10:00',s.get('second_post_time'))
                        async with conn.transaction():
                            post_id = await conn.fetchval('''INSERT INTO ai_content_session_posts
                                (session_id,sort_order,title,message_text,cta,goal_type,rubric,scheduled_at)
                                VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id''',job['session_id'],data['sort_order'],
                                (parsed.get('title') or '')[:300],parsed['message_text'],(parsed.get('cta') or '')[:300],
                                (parsed.get('goal_type') or '')[:20],(parsed.get('rubric') or '')[:100],scheduled)
                            result = {**parsed,'post_id':post_id}
                            await ai_tokens.succeed(row['operation_id'],result,conn=conn)
                            await _save_item(conn,row,result)
                            await conn.execute('UPDATE ai_content_sessions SET tokens_charged=tokens_charged+$1 WHERE id=$2',data['cost'],job['session_id'])
                        prior.append(result)
                    else:
                        p = await fetch_one('SELECT * FROM ai_content_session_posts WHERE id=$1 AND session_id=$2',data['post_id'],job['session_id'])
                        if not p:
                            raise ValueError('Пост удалён до генерации')
                        mode = payload['default_mode']
                        photos = payload['photos']
                        if mode == 'auto':
                            mode = await api._decide_image_mode(p.get('message_text') or '',bool(photos),False)
                        if mode not in ('text','photo') or (mode=='photo' and not photos):
                            mode = 'text'
                        ref = await api._pick_best_photo(p.get('message_text') or '',photos) if mode=='photo' else None
                        prompt = await api._build_image_prompt(p.get('message_text') or '',mode,payload['palette'],
                                                              ref.get('description') if ref else None,payload['format'])
                        if not prompt:
                            raise ValueError('Пустой промпт')
                        # Helper commits image row and settlement together. It never starts child tasks.
                        async with conn.transaction():
                            url = await api._do_image_generation_for_post(job['user_id'],job['channel_id'],job['session_id'],dict(p),
                                prompt,mode,payload['format'],payload['palette'],ref['id'] if ref else None,
                                operation_id=row['operation_id'])
                            result = {'post_id':p['id'],'image_url':url,'mode':mode}
                            await _save_item(conn,row,result)
                    try:
                        from .channel_levels import track_skill
                        await track_skill(job['channel_id'],'text' if job['kind']=='text' else 'image',1)
                        from .achievements import track_event
                        await track_event(job['channel_id'],'ai_text' if job['kind']=='text' else 'ai_image',1)
                    except Exception:
                        pass  # Optional counters cannot change a committed deliverable.
                except Exception:
                    async with conn.transaction():
                        await ai_tokens.refund(job['user_id'],row['operation_id'],'Ошибка генерации контента',conn=conn)
                        await conn.execute("UPDATE ai_content_job_items SET status='failed',result=$3::jsonb WHERE job_id=$1 AND ordinal=$2",
                                           job_id,row['ordinal'],json.dumps({'post_id':data.get('post_id'),'error':'Не удалось создать результат. Токены возвращены.'}))
            async with conn.transaction():
                await conn.execute("UPDATE ai_content_jobs SET status='completed',updated_at=NOW() WHERE id=$1",job_id)
                if job['kind']=='text':
                    await conn.execute("""UPDATE ai_content_sessions SET status=CASE WHEN EXISTS
                        (SELECT 1 FROM ai_content_session_posts WHERE session_id=$1) THEN 'generated' ELSE 'draft' END,
                        updated_at=NOW() WHERE id=$1""",job['session_id'])
                elif payload.get('palette'):
                    await conn.execute('UPDATE ai_content_sessions SET last_image_palette=$1 WHERE id=$2',json.dumps(payload['palette']),job['session_id'])
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
    except Exception:
        # The persisted pending item remains recoverable; never infer a refund here.
        import logging
        logging.getLogger(__name__).exception('Content worker interrupted')


async def _save_item(conn, row, result):
    await conn.execute("UPDATE ai_content_job_items SET status='succeeded',result=$3::jsonb WHERE job_id=$1 AND ordinal=$2",
                       row['job_id'],row['ordinal'],json.dumps(result))


async def resume_pending_tasks():
    for row in await fetch_all("SELECT id FROM ai_content_jobs WHERE status='pending'"):
        spawn(row['id'])
