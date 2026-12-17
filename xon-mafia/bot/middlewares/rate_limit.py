from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.config import Config

logger = logging.getLogger(__name__)


class RateLimitMiddleware(BaseMiddleware):
    """Lightweight per-user anti-flood protection for commands and inline buttons."""

    def __init__(self, msg_interval: float = 0.8, cb_interval: float = 0.5) -> None:
        self.msg_interval = msg_interval
        self.cb_interval = cb_interval
        self._last_seen: Dict[tuple[int, str], float] = {}

    def check_allowed(self, user_id: int, kind: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        interval = self.cb_interval if kind == "cb" else self.msg_interval
        key = (user_id, kind)
        prev = self._last_seen.get(key)
        if prev is not None and (ts - prev) < interval:
            return False
        self._last_seen[key] = ts
        # Periodically prune stale entries so memory stays bounded
        if len(self._last_seen) > 4000:
            cutoff = ts - 60.0
            self._last_seen = {k: v for k, v in self._last_seen.items() if v >= cutoff}
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        config: Config | None = data.get("config")
        admin_ids = config.admin_ids if config else set()

        if isinstance(event, Message):
            if event.successful_payment is not None or event.from_user is None:
                return await handler(event, data)
            # Only rate-limit commands & private inputs; allow normal group chat so silence handler runs
            text = (event.text or "").strip()
            if event.chat.type != "private" and not text.startswith("/"):
                return await handler(event, data)
            if event.from_user.id in admin_ids:
                return await handler(event, data)
            if not self.check_allowed(event.from_user.id, "msg"):
                return None

        elif isinstance(event, CallbackQuery):
            if event.from_user.id in admin_ids:
                return await handler(event, data)
            # Never throttle urgent in-game action clicks or inline whispers
            if (event.data or "").startswith(("night:", "vote:", "lynch:", "wsp:")):
                return await handler(event, data)
            if not self.check_allowed(event.from_user.id, "cb"):
                logger.info("RateLimit blocked callback user=%s data=%r", event.from_user.id, event.data)
                await event.answer("⏳ Biroz kuting...", show_alert=False)
                return None

        return await handler(event, data)
