from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import Config
from bot.database import Database, RequiredChannel
from bot.keyboards.builders import force_sub_kb

logger = logging.getLogger(__name__)

SUBSCRIBED_STATUSES = {"creator", "administrator", "member", "restricted"}
SUB_CACHE_TTL_SECONDS = 120.0

# (user_id, channel_id) -> monotonic expiry timestamp
_sub_ok_cache: Dict[tuple[int, str], float] = {}


def invalidate_sub_cache(user_id: int) -> None:
    keys = [k for k in _sub_ok_cache if k[0] == user_id]
    for k in keys:
        _sub_ok_cache.pop(k, None)


async def _check_one_channel(
    bot: Bot,
    ch: RequiredChannel,
    user_id: int,
    *,
    force_refresh: bool = False,
) -> Optional[RequiredChannel]:
    now = time.monotonic()
    cache_key = (user_id, ch.channel_id)
    if not force_refresh:
        exp = _sub_ok_cache.get(cache_key)
        if exp is not None and exp > now:
            return None

    chat_ref: Any = int(ch.channel_id) if ch.channel_id.lstrip("-").isdigit() else ch.channel_id
    try:
        member = await bot.get_chat_member(chat_id=chat_ref, user_id=user_id)
        if member.status in SUBSCRIBED_STATUSES:
            if len(_sub_ok_cache) > 5000:
                _sub_ok_cache.clear()
            _sub_ok_cache[cache_key] = now + SUB_CACHE_TTL_SECONDS
            return None
        return ch
    except TelegramAPIError as exc:
        logger.warning("Force-sub check failed for %s: %s", ch.channel_id, exc)
        return None


async def get_missing_channels(
    bot: Bot,
    db: Database,
    user_id: int,
    *,
    force_refresh: bool = False,
) -> List[RequiredChannel]:
    """Return list of required channels that `user_id` has not joined yet (parallel + cached)."""
    channels = await db.list_required_channels()
    if not channels:
        return []

    results = await asyncio.gather(
        *(_check_one_channel(bot, ch, user_id, force_refresh=force_refresh) for ch in channels)
    )
    return [ch for ch in results if ch is not None]


def build_force_sub_text() -> str:
    return (
        "📢 <b>MAJBURIY OBUNA</b>\n\n"
        "Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling "
        "va <b>«✅ Obunani tekshirish»</b> tugmasini bosing."
    )


class ForceSubscribeMiddleware(BaseMiddleware):
    """Enforces channel subscription in private chat before using the bot."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        config: Config | None = data.get("config")
        db: Database | None = data.get("db")
        bot: Bot | None = data.get("bot")
        if config is None or db is None or bot is None:
            return await handler(event, data)

        user_id: int | None = None
        is_private = False
        pending_payload = ""

        if isinstance(event, Message):
            if event.successful_payment is not None:
                return await handler(event, data)
            is_private = event.chat.type == "private"
            if event.from_user is not None:
                user_id = event.from_user.id
            text = (event.text or "").strip()
            if text.startswith("/start ") and len(text.split(maxsplit=1)) == 2:
                pending_payload = text.split(maxsplit=1)[1].strip()
        elif isinstance(event, CallbackQuery):
            cb_data = event.data or ""
            if cb_data.startswith(("sub:check", "night:", "vote:", "lynch:")):
                return await handler(event, data)
            is_private = event.message is not None and event.message.chat.type == "private"
            user_id = event.from_user.id

        if not is_private or user_id is None:
            return await handler(event, data)

        if user_id in config.admin_ids:
            return await handler(event, data)

        missing = await get_missing_channels(bot, db, user_id)
        if not missing:
            return await handler(event, data)

        kb = force_sub_kb(missing, pending_payload=pending_payload)
        if isinstance(event, Message):
            await event.answer(build_force_sub_text(), parse_mode="HTML", reply_markup=kb)
        elif isinstance(event, CallbackQuery):
            logger.info("ForceSubscribe blocked callback user=%s data=%r missing=%d", user_id, event.data, len(missing))
            await event.answer("📢 Avval kanallarga obuna bo'ling!", show_alert=True)
            if event.message is not None and hasattr(event.message, "edit_text"):
                try:
                    await event.message.edit_text(
                        build_force_sub_text(),
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
                except TelegramAPIError:
                    pass
        return None
