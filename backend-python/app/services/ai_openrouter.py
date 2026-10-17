"""Сервис для работы с OpenRouter API — генерация текста и изображений."""
import os
import asyncio
import json
import aiohttp
from fastapi import HTTPException

from ..config import settings
from . import ai_gateway

# Опциональный HTTP/HTTPS/SOCKS5 прокси для OpenRouter — задаётся в .env
# как OPENROUTER_PROXY. Нужен когда Cloudflare банит IP сервера
# и все запросы к openrouter.ai возвращают 403 «security policy».
# Примеры значения:
#   http://user:pass@proxy.example.com:8080
#   socks5://proxy.example.com:1080
# Если пусто — работаем без прокси, как обычно.
OPENROUTER_PROXY = os.environ.get("OPENROUTER_PROXY", "").strip() or None

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Production модель (без "-preview" — та ушла в 403 на нашем ключе).
# Fallback'ы пробуем последовательно если основная упала.
IMAGE_MODEL = "google/gemini-3.1-flash-image"
IMAGE_FALLBACK_MODELS = [
    "google/gemini-3.1-flash-lite-image",
    "google/gemini-2.5-flash-image",
]
TEXT_MODEL = "openai/gpt-5.4-nano"


FALLBACK_TEXT_MODELS = ["openai/gpt-4o-mini", "openai/gpt-4o"]

# Блок «фиксация личности» для генерации картинок с фото-референсом.
# Без него image-модель воспринимает фото человека как стилевой ориентир
# и свободно перерисовывает лицо — жалобы вида «меняет внешность, хотя
# в промпте прошу не менять». Добавляется во ВСЕ места, где юзер грузит
# своё фото: картинка поста, картинка публикации, ИИ Оформление, баннер
# лид-магнита.
IDENTITY_LOCK_HINT = (
    "\n\nIDENTITY LOCK (highest priority rule): if a reference image contains a person, "
    "that person is real and specific. Reproduce them exactly — same face, same facial "
    "features and proportions, same eyes, nose and lips, same hairstyle and hair colour, "
    "same age, same skin tone, same body type. Do NOT beautify, slim down, rejuvenate, "
    "restyle or replace them; do NOT generate a different or merely 'similar looking' "
    "person. Background, scene, clothing and lighting follow the prompt, but the person's "
    "appearance must stay identical to the photo."
)


async def openrouter_chat(prompt: str, model: str = None) -> str:
    """Генерация текста через OpenRouter chat completions.

    Пробуем по очереди: основная модель → gpt-4o-mini → gpt-4o.
    Полезно когда Claude/основная модель refuse'ит нейтральные промпты
    (safety guidelines Anthropic срабатывают на бизнес-темы вроде
    «алкоголь», «ставки»). Если все три вернули пусто — HTTPException
    с человеческим сообщением, без потери токенов у юзера
    (endpoint делает refund).
    """
    model = model or TEXT_MODEL
    api_key = settings.OPENROUTER_API_KEY
    if not api_key and not ai_gateway.primary_key():
        raise HTTPException(status_code=500, detail="OpenRouter API key not configured")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async def _call(m):
        payload = {
            "model": m,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.7,
            "max_tokens": 4096,
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
            async with ai_gateway.post(session, OPENROUTER_URL, json=payload, headers=headers, proxy=OPENROUTER_PROXY) as resp:
                status = resp.status
                result=await _read_provider_json(resp)
                return status,result

    # Строим последовательность моделей: основная + fallback'и (без дублей)
    chain = [model] + [m for m in FALLBACK_TEXT_MODELS if m != model]
    for m in chain:
        try:
            status,result=await _call(m)
        except (aiohttp.ClientError,asyncio.TimeoutError) as exc:
            raise HTTPException(503,'ИИ временно недоступен. Повторите позже.') from exc
        _check_access(status,result)
        text=_extract_text(result,m) if 200 <= status < 300 else ''
        if text:
            return text
        print(f'[OpenRouter] model={m} status={status} no final text')

    raise HTTPException(502, 'ИИ не вернул готовый текст. Повторите генерацию позже; при ошибке токены возвращаются.')


def _check_access(status, result):
    err = result.get('error') if isinstance(result,dict) else None
    code = str(err.get('code') or '') if isinstance(err,dict) else ''
    message = str(err.get('message') or '').lower() if isinstance(err,dict) else str(err or '').lower()
    if status == 402 or code == '402':
        raise HTTPException(502, 'На сервере временно нет кредитов для ИИ. Повторите позже.')
    if status == 429 or code == '429':
        raise HTTPException(503, 'Слишком много запросов к ИИ. Повторите через минуту.')
    if status in (401,403) or code in ('401','403') or 'security policy' in message or 'access denied' in message:
        raise HTTPException(502, 'Провайдер ИИ отклонил доступ. Обратитесь в поддержку; изменение фото или запроса не требуется.')


async def _read_provider_json(resp):
    try:
        result=json.loads(await resp.text())
    except (ValueError,TypeError):
        return {'error':{'code':502,'message':'Некорректный ответ провайдера ИИ'}}
    if not isinstance(result,dict):
        return {'error':{'code':502,'message':'Некорректный ответ провайдера ИИ'}}
    return result


def _extract_text(result: dict, model: str = '') -> str:
    """Only final text is a deliverable; malformed JSON and reasoning are not."""
    if not isinstance(result,dict):
        return ''
    _check_access(200,result)
    err=result.get('error')
    if err:
        code=str(err.get('code') or '') if isinstance(err,dict) else ''
        if code=='402':
            raise HTTPException(502,'На сервере временно нет кредитов для ИИ. Повторите позже.')
        if code=='429':
            raise HTTPException(503,'Слишком много запросов к ИИ. Повторите через минуту.')
        return ''
    choices=result.get('choices')
    if not isinstance(choices,list) or not choices or not isinstance(choices[0],dict):
        return ''
    msg=choices[0].get('message')
    if not isinstance(msg,dict) or msg.get('refusal'):
        return ''
    content=msg.get('content')
    if isinstance(content,list):
        content='\n'.join(p['text'] for p in content if isinstance(p,dict) and p.get('type')=='text' and isinstance(p.get('text'),str))
    return content.strip() if isinstance(content,str) else ''


async def openrouter_chat_messages(messages: list, model: str = None) -> str:
    """Chat completions с полной историей сообщений."""
    model = model or TEXT_MODEL
    api_key = settings.OPENROUTER_API_KEY
    if not api_key and not ai_gateway.primary_key():
        raise HTTPException(status_code=500, detail="OpenRouter API key not configured")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async def _call(m):
        payload = {"model": m, "messages": messages, "temperature": 0.4, "max_tokens": 4096}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
            async with ai_gateway.post(session, OPENROUTER_URL, json=payload, headers=headers, proxy=OPENROUTER_PROXY) as resp:
                return resp.status,await _read_provider_json(resp)

    chain = [model] + [m for m in FALLBACK_TEXT_MODELS if m != model]
    for m in chain:
        try:
            status,result=await _call(m)
        except (aiohttp.ClientError,asyncio.TimeoutError) as exc:
            raise HTTPException(503,'ИИ временно недоступен. Повторите позже.') from exc
        _check_access(status,result)
        text = _extract_text(result, m) if 200 <= status < 300 else ''
        if text:
            return text
        print(f"[OpenRouter/messages] {m} empty → trying next")
    raise HTTPException(
        status_code=502,
        detail="ИИ не смог сформулировать ответ. Попробуйте ещё раз или упростите вопрос.",
    )


def _shrink_b64_photo(b64: str, max_side: int = 1024, quality: int = 78) -> str:
    """Уменьшает фото-референс до max_side по большей стороне в JPEG q78,
    чтобы не съедать токены OpenRouter. base64-фото 5+ МБ легко даёт
    >40K tokens на input — это убивает кредитный лимит юзера."""
    try:
        import io as _io
        import base64 as _b64
        from PIL import Image as _Img
        raw = _b64.b64decode(b64)
        if len(raw) <= 250 * 1024:  # уже < 250КБ — не трогаем
            return b64
        img = _Img.open(_io.BytesIO(raw))
        if img.mode in ("RGBA", "LA", "P"):
            bg = _Img.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = bg
        w, h = img.size
        if max(w, h) > max_side:
            if w >= h:
                img = img.resize((max_side, int(h * max_side / w)), _Img.LANCZOS)
            else:
                img = img.resize((int(w * max_side / h), max_side), _Img.LANCZOS)
        buf = _io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return _b64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        print(f"[AI shrink] photo shrink failed, sending as-is: {e}")
        return b64


async def openrouter_image_gen(prompt: str, photo_base64=None) -> str:
    """Генерация изображения через OpenRouter. Возвращает data URL или http URL.
    photo_base64 может быть строкой (одно фото-референс) или списком строк
    (до нескольких референсов). Большие фото автоматически даунскейлятся."""
    api_key = settings.OPENROUTER_API_KEY
    if not api_key and not ai_gateway.primary_key():
        raise HTTPException(status_code=500, detail="OpenRouter API key not configured")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    # Нормализуем: список base64-строк (могут быть None) и сжимаем
    photos: list = []
    if photo_base64 is None:
        pass
    elif isinstance(photo_base64, list):
        photos = [_shrink_b64_photo(p) for p in photo_base64 if p]
    elif isinstance(photo_base64, str) and photo_base64:
        photos = [_shrink_b64_photo(photo_base64)]

    # Формируем сообщение: фото-референсы (если есть) + текст
    messages_content = []
    for p in photos:
        messages_content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{p}"}
        })
    messages_content.append({"type": "text", "text": prompt})

    payload = {
        "model": IMAGE_MODEL,
        "messages": [{"role": "user", "content": messages_content}],
        "modalities": ["image", "text"],
        # max_tokens — НЕ для размера картинки, а лимит вывода модели.
        # Без него OpenRouter резервирует context модели (60K+),
        # из-за чего 402 «not enough credits». 4096 хватает для image+text.
        "max_tokens": 4096,
    }
    timeout = aiohttp.ClientTimeout(total=180)

    async def _post(mdl):
        p = dict(payload)
        p["model"] = mdl
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with ai_gateway.post(session, OPENROUTER_URL, json=p, headers=headers, proxy=OPENROUTER_PROXY) as resp:
                return resp.status, await _read_provider_json(resp)

    try:
        img_status, result = await _post(IMAGE_MODEL)
        _check_access(img_status,result)
        # Если основная модель отдала 404 / 429 — сразу пробуем fallback
        # image-модели (у OpenRouter иногда preview-версии дизаблят).
        if img_status in (404, 429, 500, 502, 503) or (result.get("error") and not result.get("choices")):
            for fb in IMAGE_FALLBACK_MODELS:
                print(f"[AI Image] {IMAGE_MODEL} status={img_status} → trying {fb}")
                img_status, result = await _post(fb)
                _check_access(img_status,result)
                if img_status == 200 and not result.get("error"):
                    break
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"[AI Image] network error: {e}")
        raise HTTPException(status_code=503, detail="Сетевая ошибка при обращении к ИИ — попробуйте ещё раз")

    if not 200 <= img_status < 300 and not result.get('error'):
        raise HTTPException(502,'Провайдер ИИ не смог создать изображение. Повторите позже.')

    # Проверяем ошибку API
    if result.get("error"):
        err = result["error"]
        msg = str(err.get("message") or "") if isinstance(err, dict) else str(err)
        code = err.get("code") if isinstance(err, dict) else None
        print(f"[AI Image] API error code={code}")
        if code == 402 or "credits" in msg.lower() or "afford" in msg.lower():
            raise HTTPException(status_code=502, detail="На сервере временно нет кредитов для ИИ. Мы уже занимаемся, попробуйте через 10-15 минут.")
        if code == 429 or "rate" in msg.lower():
            raise HTTPException(status_code=503, detail="Слишком много запросов к ИИ — попробуйте через минуту.")
        ml = msg.lower()
        if code in (401, 403) or 'security policy' in ml or 'access denied' in ml:
            raise HTTPException(502, 'Провайдер ИИ отклонил доступ. Обратитесь в поддержку; изменение фото не требуется.')
        is_safety = ('safety' in ml or 'safety_filter' in ml or 'prohibited' in ml or 'harm' in ml)
        if is_safety:
            # Gemini safety-filter триггерится лицами / чувствительными
            # словами. Делаем ДВУХСТУПЕНЧАТЫЙ retry:
            # 1) если было фото — тот же промпт без фото
            # 2) нейтральный fallback-промпт вообще без ниши
            fallback_prompt = (
                "9 modern abstract icons in a colorful geometric flat style, "
                "arranged as a 3x3 grid. No text, no letters, no faces, no people. "
                "Each icon is centered in its cell, minimalist illustrations, "
                "vibrant gradient background. Perfect square 1:1 aspect ratio."
            )
            retry_stages = []
            if photos:
                # Стадия A: убираем фото, оставляем оригинальный текст
                retry_stages.append(("no-photo", [{"type": "text", "text": prompt}]))
            # Стадия B: полностью нейтральный промпт без ниши (последний шанс)
            retry_stages.append(("neutral-fallback", [{"type": "text", "text": fallback_prompt}]))

            recovered = False
            for stage_name, retry_content in retry_stages:
                print(f"[AI Image] safety block — retry stage: {stage_name}")
                retry_payload = dict(payload)
                retry_payload["messages"] = [{"role": "user", "content": retry_content}]
                try:
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with ai_gateway.post(session, OPENROUTER_URL, json=retry_payload, headers=headers, proxy=OPENROUTER_PROXY) as resp:
                            result = await _read_provider_json(resp)
                            _check_access(resp.status,result)
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    print(f"[AI Image] retry {stage_name} network error: {e}")
                    continue
                if 200 <= resp.status < 300 and not result.get("error"):
                    recovered = True
                    break
                err2 = result["error"]
                msg2 = err2.get("message", "") if isinstance(err2, dict) else str(err2)
                print(f"[AI Image] retry {stage_name} failed")

            if not recovered:
                # Все ретраи провалились — сообщаем юзеру честно
                if photos:
                    raise HTTPException(
                        status_code=422,
                        detail=("ИИ отклонил и фото, и нейтральный fallback (safety-фильтр). "
                                "Попробуйте другое фото — без лиц — и смените описание "
                                "канала на более общее."),
                    )
                raise HTTPException(
                    status_code=422,
                    detail=("ИИ отклонил запрос даже с нейтральным промптом. "
                            "Скорее всего временный сбой safety-фильтра — попробуйте "
                            "через 5-10 минут."),
                )
            # успех на одной из стадий — идём ниже извлекать картинку
        else:
            raise HTTPException(502,'Провайдер ИИ не смог создать изображение. Повторите позже.')

    choices=result.get('choices')
    message=choices[0].get('message') if isinstance(choices,list) and choices and isinstance(choices[0],dict) else None
    if not isinstance(message,dict):
        raise HTTPException(502,'ИИ не вернул изображение. Повторите генерацию позже.')

    reference = image_reference(message)
    if reference:
        return reference
    raise HTTPException(502, 'ИИ не вернул изображение. Повторите генерацию позже.')


def image_reference(message):
    """A prose response is not an image, even when the provider returns HTTP 200."""
    import base64
    if not isinstance(message,dict):
        return None
    def url(item):
        ref=item.get('image_url') if isinstance(item,dict) else None
        return ref.get('url') if isinstance(ref,dict) else ref if isinstance(ref,str) else None
    images=message.get('images')
    candidates=[url(x) for x in images] if isinstance(images,list) else []
    content=message.get('content')
    if isinstance(content,list):
        candidates += [url(x) for x in content if isinstance(x,dict) and x.get('type')=='image_url']
    elif isinstance(content,str):
        candidates.append(content.strip())
    for value in candidates:
        if not isinstance(value,str):
            continue
        if value.startswith(('data:image/','https://')):
            return value
        try:
            decoded=base64.b64decode(value,validate=True)
            if decoded.startswith((b'\x89PNG\r\n\x1a\n',b'\xff\xd8\xff',b'GIF87a',b'GIF89a')):
                return value
        except (ValueError,UnicodeError):
            pass
    return None


async def save_image_result(image_result: str, filepath: str):
    """Сохраняет результат генерации (data URL, http URL или base64) в файл."""
    import base64

    try:
        if image_result.startswith('data:image/') and ';base64,' in image_result:
            raw=base64.b64decode(image_result.split(';base64,',1)[1],validate=True)
        elif image_result.startswith('https://'):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.get(image_result) as resp:
                    resp.raise_for_status()
                    raw=await resp.read()
        else:
            raw=base64.b64decode(image_result,validate=True)
        from PIL import Image
        from io import BytesIO
        with Image.open(BytesIO(raw)) as img:
            img.verify()
    except Exception as exc:
        raise HTTPException(status_code=502,detail='ИИ не вернул корректное изображение. Можно повторить этап.') from exc
    with open(filepath,'wb') as f:
        f.write(raw)
