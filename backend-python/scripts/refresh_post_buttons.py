"""Bulk-refresh inline-кнопок во всех опубликованных постах:
обновляет счётчики «Комментарии (N)» и «Пройти опрос (N голосов)»
без затрагивания самих комментариев / голосов / медиа.

Запуск:
    docker-compose exec app python3 -m backend-python.scripts.refresh_post_buttons
ИЛИ из контейнера:
    python3 /app/backend-python/scripts/refresh_post_buttons.py
ИЛИ с фильтром (только comments или только polls):
    python3 /app/backend-python/scripts/refresh_post_buttons.py --type=comments
"""
import asyncio
import argparse
import json
import sys
import os

# Делаем backend-python корнем пакета app
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.database import init_database, fetch_all  # noqa: E402
from app.services.max_api import init_max_api  # noqa: E402
from app.services.post_button_refresh import refresh_post_buttons, stored_buttons  # noqa: E402


async def main():
    parser = argparse.ArgumentParser(description="Refresh existing post keyboards, preserving media")
    parser.add_argument("--type", choices=["comments", "poll", "lead_magnet", "all"], default="all")
    parser.add_argument("--platform", choices=["max", "telegram"])
    parser.add_argument("--dry-run", action="store_true", help="List targets without editing messages")
    args = parser.parse_args()
    filter_type = args.type

    await init_database()
    init_max_api()  # без него edit_message молча провалится

    # Кандидаты — все опубликованные посты с inline_buttons
    posts = await fetch_all("""
        SELECT cp.id, cp.inline_buttons FROM content_posts cp
        JOIN channels c ON c.id = cp.channel_id
        WHERE cp.status = 'published'
          AND cp.telegram_message_id IS NOT NULL
          AND cp.inline_buttons IS NOT NULL
          AND ($1::text IS NULL OR c.platform = $1)
    """, args.platform)
    pins = await fetch_all("""
        SELECT pp.id, pp.inline_buttons, pp.lead_magnet_id, pp.lm_button_text FROM pin_posts pp
        JOIN channels c ON c.id = pp.channel_id
        WHERE pp.status IN ('published', 'pinned')
          AND pp.telegram_message_id IS NOT NULL
          AND (pp.inline_buttons IS NOT NULL OR pp.lead_magnet_id IS NOT NULL)
          AND ($1::text IS NULL OR c.platform = $1)
    """, args.platform)

    targets = []
    for p in posts:
        try:
            ib = stored_buttons(p)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid stored buttons in post {p['id']}") from None
        if _wants(ib, filter_type):
            targets.append(("content", p["id"]))
    for p in pins:
        try:
            ib = stored_buttons(p)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid stored buttons in post {p['id']}") from None
        if _wants(ib, filter_type):
            targets.append(("pin", p["id"]))

    print(f"Refreshing {len(targets)} posts (filter={filter_type or 'all'})")
    if args.dry_run:
        for post_type, post_id in targets:
            print(f"{post_type}/{post_id}")
        return
    success = failed = 0
    for post_type, post_id in targets:
        try:
            if await refresh_post_buttons(post_type, post_id, verify=True):
                success += 1
            else:
                failed += 1
        except Exception as e:
            print(f"[{post_type}/{post_id}] failed: {e}")
            failed += 1
        await asyncio.sleep(0.6)  # rate-limit для MAX API

    print(f"Done. success={success} failed={failed}")
    if failed:
        raise SystemExit(1)


def _wants(inline_buttons: str, filter_type: str | None) -> bool:
    try:
        buttons = json.loads(inline_buttons) if isinstance(inline_buttons, str) else inline_buttons
    except (TypeError, ValueError):
        return False
    if not isinstance(buttons, list):
        return False
    if not filter_type or filter_type == "all":
        return bool(buttons)
    wanted = {filter_type}
    return any(isinstance(b, dict) and b.get("type") in wanted for b in buttons)


if __name__ == "__main__":
    asyncio.run(main())
