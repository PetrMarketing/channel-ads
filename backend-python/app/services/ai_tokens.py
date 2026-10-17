"""Transactional token ledger. No inferred refunds or historical backfill.

Callers may pass their transaction connection to commit domain state and money
in one transaction. Stable operation keys make retries safe across processes.
"""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4, UUID
import json
import hashlib

from fastapi import HTTPException
from ..database import get_pool, request_connection


@asynccontextmanager
async def transaction(conn=None):
    if conn is not None:
        yield conn
        return
    current = request_connection.get()
    if current is not None:
        async with current.transaction():
            yield current
        return
    pool = await get_pool()
    async with pool.acquire() as connection:
        async with connection.transaction():
            yield connection


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


recovery_locks = ContextVar('ai_token_recovery_locks', default=())


@asynccontextmanager
async def singleflight(key):
    """Cross-process lock, with request helpers bound to the same connection.

    Never share the bound connection with parallel child tasks.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        locked = await conn.fetchval('SELECT pg_try_advisory_lock(hashtextextended($1,0))', key)
        if not locked:
            raise HTTPException(409, 'Генерация уже выполняется. Дождитесь результата.')
        token = request_connection.set(conn)
        recovery_token = recovery_locks.set((*recovery_locks.get(), key))
        try:
            yield conn
        finally:
            recovery_locks.reset(recovery_token)
            request_connection.reset(token)
            await conn.execute('SELECT pg_advisory_unlock(hashtextextended($1,0))', key)


async def charge(user_id, amount, action, description, *, key=None, conn=None, payload=None):
    if amount < 0:
        raise ValueError('Negative charge')
    key = key or f'{action}:{uuid4()}'
    async with transaction(conn) as db:
        await db.execute('SELECT pg_advisory_xact_lock(hashtextextended($1, 0))', key)
        existing = await db.fetchrow('SELECT * FROM ai_token_operations WHERE operation_key=$1', key)
        if existing:
            if (existing['user_id'] != user_id or existing['charged'] != amount or existing['action'] != action
                    or existing['request_fingerprint'] != (fingerprint(payload) if payload is not None else None)):
                raise HTTPException(409, 'Параметры повторной операции отличаются')
            if existing['status'] == 'refunded':
                raise HTTPException(409, 'Токены за эту операцию уже возвращены. Начните новую генерацию.')
            return existing['id']
        balance = await db.fetchval('SELECT ai_tokens FROM users WHERE id=$1 FOR UPDATE', user_id)
        if balance is None or balance < amount:
            raise HTTPException(402, f'Недостаточно ИИ токенов. Нужно {amount}, у вас {balance or 0}')
        operation_id = uuid4()
        await db.execute('''INSERT INTO ai_token_operations(id,user_id,operation_key,action,charged,request_fingerprint)
                            VALUES($1,$2,$3,$4,$5,$6)''', operation_id, user_id, key, action, amount, fingerprint(payload) if payload is not None else None)
        await db.execute('UPDATE users SET ai_tokens=ai_tokens-$1 WHERE id=$2', amount, user_id)
        await db.execute('''INSERT INTO ai_token_usage(user_id,tokens_used,action,description,operation_id)
                            VALUES($1,$2,$3,$4,$5)''', user_id, amount, action, description[:300], operation_id)
        return operation_id


async def refund(user_id, operation_id, reason, *, action='ai_refund', conn=None):
    if operation_id is None:
        # Legacy operations have no immutable charge linkage. Reconcile manually.
        return 0
    operation_id = UUID(str(operation_id))
    async with transaction(conn) as db:
        op = await db.fetchrow('SELECT * FROM ai_token_operations WHERE id=$1 FOR UPDATE', operation_id)
        if not op or op['user_id'] != user_id or op['status'] != 'reserved':
            return 0
        amount = op['charged'] - op['refunded']
        await db.execute('UPDATE users SET ai_tokens=ai_tokens+$1 WHERE id=$2', amount, user_id)
        await db.execute('''UPDATE ai_token_operations SET refunded=charged,status='refunded',updated_at=NOW()
                            WHERE id=$1''', operation_id)
        if amount:
            await db.execute('''INSERT INTO ai_token_usage(user_id,tokens_used,action,description,operation_id)
                                VALUES($1,$2,$3,$4,$5)''', user_id, -amount, action, reason[:300], operation_id)
        return amount


async def succeed(operation_id, result=None, *, conn=None):
    async with transaction(conn) as db:
        row = await db.fetchrow('''UPDATE ai_token_operations SET status='succeeded',result=COALESCE($2::jsonb,result),updated_at=NOW()
                                  WHERE id=$1 AND status='reserved' RETURNING id''',
                                operation_id, json.dumps(result) if result is not None else None)
        if not row:
            raise HTTPException(409, 'Операция уже завершена или токены возвращены')


async def begin(user_id, amount, action, description, *, request_key=None, payload=None):
    """Claim an HTTP generation or replay its saved result without another call."""
    key = f'{action}:{user_id}:{request_key or uuid4()}'
    if len(key) > 300:
        raise HTTPException(400, 'Слишком длинный ключ запроса')
    async with transaction() as conn:
        await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1,0))', key)
        existing = await conn.fetchrow('SELECT * FROM ai_token_operations WHERE operation_key=$1', key)
        if existing:
            if (existing['user_id'] != user_id or existing['action'] != action
                    or existing['request_fingerprint'] != (fingerprint(payload) if payload is not None else None)):
                raise HTTPException(409, 'Параметры повторного запроса отличаются')
            if existing['status'] == 'succeeded':
                result = existing['result']
                return existing['id'], json.loads(result) if isinstance(result,str) else result
            raise HTTPException(409, 'Запрос уже выполняется или завершился ошибкой. Обновите страницу перед новой генерацией.')
        operation_id = await charge(user_id, amount, action, description, key=key, conn=conn, payload=payload)
        await mark_running(operation_id, recovery_locks.get(), conn=conn)
        return operation_id, None


async def credit(user_id, amount, action, description, *, key, conn=None):
    """Grant a known entitlement exactly once, including its journal entry."""
    if amount <= 0:
        raise ValueError('Credit must be positive')
    async with transaction(conn) as db:
        await db.execute('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',key)
        old=await db.fetchrow('SELECT * FROM ai_token_operations WHERE operation_key=$1',key)
        if old:
            if old['user_id']!=user_id or old['credited']!=amount or old['action']!=action:
                raise HTTPException(409,'Параметры начисления отличаются')
            return False
        exists=await db.fetchval('SELECT id FROM users WHERE id=$1 FOR UPDATE',user_id)
        if exists is None:
            raise HTTPException(404,'Пользователь не найден')
        op=uuid4()
        await db.execute("""INSERT INTO ai_token_operations(id,user_id,operation_key,action,charged,credited,status)
            VALUES($1,$2,$3,$4,0,$5,'credited')""",op,user_id,key,action,amount)
        await db.execute('UPDATE users SET ai_tokens=COALESCE(ai_tokens,0)+$1 WHERE id=$2',amount,user_id)
        await db.execute('''INSERT INTO ai_token_usage(user_id,tokens_used,action,description,operation_id)
            VALUES($1,$2,$3,$4,$5)''',user_id,-amount,action,description[:300],op)
        return True


async def subscription_bonus(user_id, bonus_key, amount):
    async with transaction() as conn:
        claimed=await conn.fetchval('''INSERT INTO user_subscription_bonuses(user_id,bonus_key,tokens_granted)
            VALUES($1,$2,$3) ON CONFLICT(user_id,bonus_key) DO NOTHING RETURNING id''',user_id,bonus_key,amount)
        if not claimed:
            return False
        await credit(user_id,amount,'subscription_bonus',f'Бонус за подписку {bonus_key}',
                     key=f'subscription:{user_id}:{bonus_key}',conn=conn)
        return True


async def mark_running(operation_id, locks, *, activity=None, conn=None):
    if operation_id and locks:
        activity = activity or locks[-1]
        async with transaction(conn) as db:
            await db.execute("""UPDATE ai_token_operations SET recovery_locks=$2,
                recovery_pending=ARRAY(SELECT DISTINCT unnest(recovery_pending || ARRAY[$3]::text[]))
                WHERE id=$1 AND status='reserved'""", operation_id, list(locks), activity)


async def finish_running(operation_id, activity, *, conn=None):
    """A successful intermediate stage leaves the paid survey open, not interrupted."""
    if operation_id:
        async with transaction(conn) as db:
            await db.execute('UPDATE ai_token_operations SET recovery_pending=array_remove(recovery_pending,$2) WHERE id=$1',
                             operation_id, activity)


def recoverable_request(fn):
    """Hold a process-owned lock before begin commits a recoverable reservation."""
    @wraps(fn)
    async def guarded(*args, **kwargs):
        async with singleflight(f'ai-http:{uuid4()}'):
            return await fn(*args, **kwargs)
    return guarded


async def recover_interrupted():
    """Only marked provider calls with ALL process locks released may be refunded.

    No time-based inference. Domain results and settlement are committed together;
    durable jobs and unstarted surveys never receive these markers.
    """
    pool = await get_pool()
    candidates = await pool.fetch("SELECT id FROM ai_token_operations WHERE status='reserved' AND cardinality(recovery_pending)>0")
    recovered = 0
    async with pool.acquire() as conn:
        for candidate in candidates:
            held = []
            try:
                # Read locks before the transaction; recheck under row lock below.
                locks = await conn.fetchval('SELECT recovery_locks FROM ai_token_operations WHERE id=$1', candidate['id'])
                for key in locks or []:
                    if not await conn.fetchval('SELECT pg_try_advisory_lock(hashtextextended($1,0))', key):
                        break
                    held.append(key)
                else:
                    if not held:
                        continue
                    async with conn.transaction():
                        # Match normal handlers' domain -> operation lock order.
                        design = await conn.fetchrow('SELECT id FROM ai_design_sessions WHERE token_operation_id=$1 FOR UPDATE', candidate['id'])
                        landing = await conn.fetchrow('SELECT id FROM ai_landings WHERE token_operation_id=$1 FOR UPDATE', candidate['id'])
                        op = await conn.fetchrow('SELECT * FROM ai_token_operations WHERE id=$1 FOR UPDATE', candidate['id'])
                        if op['status'] != 'reserved' or not op['recovery_pending'] or list(op['recovery_locks'] or []) != held:
                            continue
                        await refund(op['user_id'], op['id'], 'Прерванная генерация: процесс больше не выполняется', conn=conn)
                        if design:
                            await conn.execute("UPDATE ai_design_sessions SET status='failed',updated_at=NOW() WHERE id=$1", design['id'])
                        if landing:
                            await conn.execute("UPDATE ai_landings SET status='failed',updated_at=NOW() WHERE id=$1", landing['id'])
                        recovered += 1
            finally:
                for key in reversed(held):
                    await conn.execute('SELECT pg_advisory_unlock(hashtextextended($1,0))', key)
    return recovered


async def recovery_loop():
    import asyncio
    import logging
    while True:
        await asyncio.sleep(30)
        try:
            await recover_interrupted()
        except Exception:
            logging.getLogger(__name__).exception('Token reservation recovery failed; retrying later')
