from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import Config
from bot.database import Database, RequiredChannel
from bot.keyboards.builders import force_sub_kb

logger = logging.getLogger(__name__)

SUBSCRIBED_STATUSES = {"creator", "administrator", "member", "restricted"}


async def get_missing_channels(
    bot: Bot,
    db: Database,
    user_id: int,
) -> List[RequiredChannel]:
    """Return list of required channels that `user_id` has not joined yet."""
    channels = await db.list_required_channels()
    if not channels:
        return []

    missing: List[RequiredChannel] = []
    for ch in channels:
        chat_ref: Any = int(ch.channel_id) if ch.channel_id.lstrip("-").isdigit() else ch.channel_id
        try:
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=user_id)
            if member.status not in SUBSCRIBED_STATUSES:
                missing.append(ch)
        except TelegramAPIError as exc:
            # If bot lacks permissions in channel, log warning and don't lock out all users
            logger.warning("Force-sub check failed for %s: %s", ch.channel_id, exc)
    return missing


def build_force_sub_text() -> str:
    return (
        "📢 <b>MAJBURIY OBUNA</b>\n\n"
        "Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling "
        "va <b>«✅ Obunani tekshirish»</b> tugmasini bosing:"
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
            # Never block Telegram Stars payment completion messages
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
            # Allow verification button and in-game night/vote buttons so active games don't stall
            if cb_data.startswith(("sub:check", "night:", "vote:", "lynch:")):
                return await handler(event, data)
            is_private = event.message is not None and event.message.chat.type == "private"
            user_id = event.from_user.id

        if not is_private or user_id is None:
            return await handler(event, data)

        # Admins bypass force subscribe
        if user_id in config.admin_ids:
            return await handler(event, data)

        missing = await get_missing_channels(bot, db, user_id)
        if not missing:
            return await handler(event, data)

        kb = force_sub_kb(missing, pending_payload=pending_payload)
        if isinstance(event, Message):
            await event.answer(build_force_sub_text(), parse_mode="HTML", reply_markup=kb)
        elif isinstance(event, CallbackQuery):
            await event.answer("📢 Avval kanallarga obuna bo'ling!", show_alert=True)
            if event.message is not None:
                try:
                    await event.message.edit_text(
                        build_force_sub_text(),
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
                except TelegramAPIError:
                    pass
        return None
