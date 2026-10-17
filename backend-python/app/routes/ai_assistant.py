"""ИИ-Помощник: REST endpoints.

POST /api/ai-assistant/parse     — распознать запрос → план + смета токенов
POST /api/ai-assistant/{id}/confirm — подтвердить → выполнить шаги в фоне
GET  /api/ai-assistant/tasks     — история задач юзера
GET  /api/ai-assistant/{id}      — статус конкретной задачи
"""
import asyncio
import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from ..database import execute, execute_returning_id, fetch_all, fetch_one
from ..middleware.auth import get_current_user
from ..services import ai_assistant as svc
from ..services import ai_tokens


router = APIRouter()


@router.post("/parse")
@ai_tokens.recoverable_request
async def parse_query(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    query = (body.get("query") or "").strip()
    tc = (body.get("tracking_code") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="Пустой запрос")
    if len(query) > 2000:
        raise HTTPException(status_code=400, detail="Запрос слишком длинный (макс 2000 символов)")
    if not tc:
        raise HTTPException(status_code=400, detail="Сначала выберите канал в шапке")
    channel = await fetch_one(
        "SELECT id, title FROM channels WHERE tracking_code = $1 AND user_id = $2 AND deleted_at IS NULL",
        tc, user["id"],
    )
    if not channel:
        raise HTTPException(status_code=404, detail="Канал не найден")

    operation_id, cached = await ai_tokens.begin(user['id'],svc.PARSE_COST,'ai_assistant_parse',query[:200],
        request_key=request.headers.get('Idempotency-Key'), payload={'channel_id':channel['id'],'query':query})
    if cached is not None:
        return cached
    try:
        plan = await svc.parse_query_with_llm(query, {'user_id':user['id']})
        if not isinstance(plan,dict):
            raise ValueError('Invalid plan')
        steps = [s for s in (plan.get('steps') or []) if isinstance(s,dict)]
        if not steps:
            raise ValueError('Empty plan')
        ask = next((s for s in steps if s.get('tool')=='ask_user'),None)
        summary = str(plan.get('confirm_summary') or 'План готов')
        if ask:
            questions = (ask.get('args') or {}).get('questions') or []
            if not questions:
                raise ValueError('Empty clarification')
            stored_plan = {'steps':[],'questions':questions}
            status='awaiting_answers'
            result={'success':True,'status':status,'questions':questions,'summary':summary}
        else:
            steps = [{**s,'est_tokens':svc.estimate_step_cost(s.get('tool'),s.get('args'))} for s in steps]
            stored_plan={'steps':steps}
            status='parsed'
            result={'success':True,'summary':summary,'steps':steps,
                    'total_estimated_tokens':sum(s['est_tokens'] for s in steps)}
        async with ai_tokens.transaction() as conn:
            task_id=await conn.fetchval("""INSERT INTO ai_assistant_tasks
                (user_id,channel_id,raw_query,plan_json,confirm_summary,status,tokens_used)
                VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
                user['id'],channel['id'],query,json.dumps(stored_plan,ensure_ascii=False),summary,status,svc.PARSE_COST)
            result['task_id']=task_id
            result['tokens_remaining']=await conn.fetchval('SELECT ai_tokens FROM users WHERE id=$1',user['id'])
            await ai_tokens.succeed(operation_id,result,conn=conn)
        return result
    except Exception as exc:
        await ai_tokens.refund(user['id'],operation_id,'Ошибка распознавания запроса',action='ai_assistant_refund')
        raise HTTPException(503,'Не удалось распознать или сохранить запрос. Токены возвращены; уточните задачу и повторите.') from exc


@router.post("/{task_id}/answer")
async def submit_answers(task_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    async with ai_tokens.singleflight(f'ai-assistant-plan:{task_id}') as conn:
        async with conn.transaction():
            await conn.fetchval('SELECT id FROM ai_assistant_tasks WHERE id=$1 AND user_id=$2 FOR UPDATE',task_id,user['id'])
            return await _submit_answers(task_id,request,user)


async def _submit_answers(task_id: int, request: Request, user: Dict[str, Any]):
    """Юзер отвечает на уточняющие вопросы. Мы склеиваем ответы с оригинальным
    запросом и заново гоним через LLM. Токен за parse не списываем повторно —
    это часть той же изначальной задачи."""
    task = await fetch_one(
        "SELECT * FROM ai_assistant_tasks WHERE id = $1 AND user_id = $2",
        task_id, user["id"],
    )
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    if task["status"] != "awaiting_answers":
        raise HTTPException(status_code=400, detail=f"Задача в статусе {task['status']} — уточнения уже не нужны")

    body = await request.json()
    answers = body.get("answers") or {}
    if not isinstance(answers, dict) or not answers:
        raise HTTPException(status_code=400, detail="Нет ответов")

    # Собираем дополненный запрос: исходная фраза + перечисление уточнений
    extras = "; ".join(f"{k}={v}" for k, v in answers.items() if v)
    new_query = f"{task['raw_query']}\n\nУточнения: {extras}"

    try:
        plan = await svc.parse_query_with_llm(new_query, {"user_id": user["id"]})
    except Exception as e:
        raise HTTPException(502,'Не удалось получить уточнённый план. Ответы можно отправить повторно.') from e

    # Если модель снова просит уточнения — фиксируем повторно
    if not isinstance(plan,dict) or not isinstance(plan.get('steps'),list) or not plan['steps']:
        raise HTTPException(502,'ИИ вернул пустой план. Ответы можно отправить повторно.')
    plan_steps = [s for s in plan['steps'] if isinstance(s,dict)]
    ask_steps = [s for s in plan_steps if s.get("tool") == "ask_user"]
    if ask_steps:
        raw_args = ask_steps[0].get("args") if isinstance(ask_steps[0].get("args"), dict) else {}
        questions = raw_args.get("questions") or []
        await execute(
            "UPDATE ai_assistant_tasks SET raw_query = $1, plan_json = $2, confirm_summary = $3 WHERE id = $4",
            new_query,
            json.dumps({"steps": [], "questions": questions}, ensure_ascii=False),
            plan["confirm_summary"] or "Нужны ещё уточнения",
            task_id,
        )
        return {"success": True, "status": "awaiting_answers", "questions": questions}

    total_est = 0
    steps_with_cost = []
    for step in plan_steps:
        cost = svc.estimate_step_cost(step.get("tool"), step.get("args"))
        steps_with_cost.append({**step, "est_tokens": cost})
        total_est += cost

    await execute(
        """UPDATE ai_assistant_tasks
           SET raw_query = $1, plan_json = $2, confirm_summary = $3, status = 'parsed'
           WHERE id = $4""",
        new_query,
        json.dumps({"steps": steps_with_cost}, ensure_ascii=False),
        plan["confirm_summary"], task_id,
    )
    return {
        "success": True,
        "status": "parsed",
        "steps": steps_with_cost,
        "total_estimated_tokens": total_est,
        "summary": plan["confirm_summary"],
    }


@router.post("/{task_id}/confirm")
async def confirm_task(task_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    task = await fetch_one(
        "SELECT * FROM ai_assistant_tasks WHERE id = $1 AND user_id = $2",
        task_id, user["id"],
    )
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    if task["status"] != "parsed":
        raise HTTPException(status_code=400, detail=f"Задача уже в статусе {task['status']}")

    plan = task["plan_json"]
    if isinstance(plan, str):
        plan = json.loads(plan)
    steps = plan.get("steps") or []

    # Подставляем tracking_code канала задачи в каждый step, чтобы
    # execute_step не использовал fallback на «первый канал юзера»
    if task.get("channel_id"):
        ch_row = await fetch_one("SELECT tracking_code FROM channels WHERE id = $1", task["channel_id"])
        if ch_row:
            for s in steps:
                a = s.setdefault("args", {})
                if not a.get("channel_tracking_code"):
                    a["channel_tracking_code"] = ch_row["tracking_code"]

    # Lock state and reserve every step together. Retried confirms cannot charge twice.
    async with ai_tokens.transaction() as conn:
        locked=await conn.fetchrow('SELECT status FROM ai_assistant_tasks WHERE id=$1 AND user_id=$2 FOR UPDATE',task_id,user['id'])
        if not locked or locked['status']!='parsed':
            raise HTTPException(409,'Задача уже запущена или завершена')
        total_cost=0
        for index,step in enumerate(steps):
            cost=svc.estimate_step_cost(step.get('tool'),step.get('args'))
            image_cost=svc.IMAGE_GEN_COST if step.get('tool')=='create_post' and (step.get('args') or {}).get('with_image') else 0
            step['token_operation_id']=str(await ai_tokens.charge(user['id'],cost-image_cost,'ai_assistant_execute',
                f'Задача #{task_id}, шаг {index+1}',key=f'ai-assistant:{task_id}:{index}',conn=conn,payload=step))
            if image_cost:
                step['image_operation_id']=str(await ai_tokens.charge(user['id'],image_cost,'ai_assistant_image',
                    f'Задача #{task_id}, картинка {index+1}',key=f'ai-assistant-image:{task_id}:{index}',conn=conn))
            total_cost+=cost
        await conn.execute("""UPDATE ai_assistant_tasks SET status='executing',confirmed_at=NOW(),
            tokens_used=tokens_used+$1,plan_json=$2 WHERE id=$3""",total_cost,json.dumps({'steps':steps},ensure_ascii=False),task_id)
    asyncio.create_task(_run_task(task_id,user['id'],steps))
    return {'success':True,'task_id':task_id,'status':'executing'}


async def _run_task(task_id: int, user_id: int, steps: list = None) -> None:
    # A whole step's domain writes, saved result and settlement commit together.
    # Executor tools only create local rows; external sending is owned by other workers.
    try:
        async with ai_tokens.singleflight(f'ai-assistant:{task_id}') as conn:
            task=await fetch_one('SELECT * FROM ai_assistant_tasks WHERE id=$1 AND user_id=$2',task_id,user_id)
            if not task or task['status']!='executing':
                return
            plan=task['plan_json']
            if isinstance(plan,str):plan=json.loads(plan)
            steps=plan.get('steps') or []
            if any(not s.get('token_operation_id') for s in steps):
                # Legacy tasks cannot safely be replayed or refunded without a charge link.
                await execute("UPDATE ai_assistant_tasks SET status='failed',error_message=$1,finished_at=NOW() WHERE id=$2",
                    'Прерванная старая задача требует сверки в поддержке; автоматический повтор отключён.',task_id)
                return
            results=task['steps_results']
            if isinstance(results,str):results=json.loads(results)
            results=results or []
            for index,step in enumerate(steps):
                if index < len(results):
                    continue
                from uuid import UUID
                op=UUID(step['token_operation_id'])
                image_op=UUID(step['image_operation_id']) if step.get('image_operation_id') else None
                try:
                    async with conn.transaction():
                        r=await svc.execute_step(user_id,step)
                        if not isinstance(r,dict) or not r.get('ok'):
                            raise RuntimeError('Step failed')
                        r={'tool':step['tool'],**r}
                        await ai_tokens.succeed(op,r,conn=conn)
                        if image_op:
                            if r.get('image'):
                                await ai_tokens.succeed(image_op,conn=conn)
                            else:
                                await ai_tokens.refund(user_id,image_op,'Картинка не получена',action='ai_assistant_refund',conn=conn)
                                r['message']=(r.get('message') or '')+' Токены за картинку возвращены.'
                        await conn.execute('UPDATE ai_assistant_tasks SET steps_results=$1 WHERE id=$2',
                            json.dumps(results+[r],ensure_ascii=False),task_id)
                except Exception:
                    r={'tool':step.get('tool'),'ok':False,'error':'Не удалось выполнить шаг. Токены за него возвращены.'}
                    async with conn.transaction():
                        await ai_tokens.refund(user_id,op,'Ошибка шага помощника',action='ai_assistant_refund',conn=conn)
                        if image_op:
                            await ai_tokens.refund(user_id,image_op,'Ошибка шага помощника',action='ai_assistant_refund',conn=conn)
                        await conn.execute('UPDATE ai_assistant_tasks SET steps_results=$1 WHERE id=$2',
                            json.dumps(results+[r],ensure_ascii=False),task_id)
                results.append(r)
            ok_steps=sum(bool(r.get('ok')) for r in results)
            async with conn.transaction():
                # Report actual paid usage, after per-step refunds.
                ids=[s['token_operation_id'] for s in steps]+[s['image_operation_id'] for s in steps if s.get('image_operation_id')]
                net=await conn.fetchval('SELECT COALESCE(SUM(charged-refunded),0) FROM ai_token_operations WHERE id=ANY($1::uuid[])',
                    [UUID(i) for i in ids])
                await conn.execute("""UPDATE ai_assistant_tasks SET status=$1,steps_results=$2,tokens_used=$3,
                    finished_at=NOW() WHERE id=$4""",'done' if ok_steps else 'failed',json.dumps(results,ensure_ascii=False),
                    svc.PARSE_COST+net,task_id)
            sections={_section_label(r['link'].strip('/').split('/')[0]) for r in results if r.get('ok') and r.get('link')}
            try:
                await svc.notify_user_done(user_id,task['raw_query'][:120],sorted(sections))
            except Exception:
                pass  # Domain results remain committed; do not repeat task to retry notification.
    except HTTPException as exc:
        if exc.status_code!=409:
            raise


async def resume_pending_tasks():
    tasks=await fetch_all("SELECT id,user_id FROM ai_assistant_tasks WHERE status='executing'")
    for task in tasks:
        asyncio.create_task(_run_task(task['id'],task['user_id']))


def _section_label(path_part: str) -> str:
    return {
        "content": "Контент",
        "links": "Ссылки",
        "broadcasts": "Рассылки",
        "ai-content": "ИИ Контент",
    }.get(path_part, path_part)


@router.get("/tasks")
async def list_tasks(
    user: Dict[str, Any] = Depends(get_current_user),
    limit: int = 20,
    tracking_code: str = "",
):
    if not tracking_code:
        return {"success": True, "tasks": []}
    ch = await fetch_one(
        "SELECT id FROM channels WHERE tracking_code = $1 AND user_id = $2",
        tracking_code, user["id"],
    )
    if not ch:
        return {"success": True, "tasks": []}
    rows = await fetch_all(
        """SELECT id, raw_query, confirm_summary, status, tokens_used,
                  plan_json, steps_results,
                  created_at, confirmed_at, finished_at
           FROM ai_assistant_tasks WHERE user_id = $1 AND channel_id = $2
           ORDER BY created_at DESC LIMIT $3""",
        user["id"], ch["id"], min(limit, 100),
    )
    return {"success": True, "tasks": rows}


@router.get("/{task_id}")
async def get_task(task_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    task = await fetch_one(
        "SELECT * FROM ai_assistant_tasks WHERE id = $1 AND user_id = $2",
        task_id, user["id"],
    )
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"success": True, "task": task}
