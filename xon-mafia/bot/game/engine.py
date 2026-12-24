from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from html import escape
from typing import Any, Dict, List, Optional, Set, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import BufferedInputFile

from bot.config import Config
from bot.database import VALID_GAME_MODES, Database
from bot.models.extras import League, get_league_for_rating
from bot.utils.victory_card import render_victory_card_png
from bot.game.combat import (
    CombatOutcome,
    calculate_attack_damage,
    calculate_hero_strike_damage,
    resolve_attack,
    resolve_hero_strike,
)
from bot.game.state import GamePhase, GameState, PlayerState
from bot.keyboards.builders import (
    back_to_group_kb,
    commissar_mode_kb,
    go_to_bot_kb,
    judge_veto_kb,
    lobby_kb,
    lynch_kb,
    night_shield_only_kb,
    night_targets_kb,
    play_again_kb,
    vote_targets_kb,
)
from bot.models.roles import ACTIONABLE_STEAL_ROLES, Faction, RoleId, distribute_roles, get_role

logger = logging.getLogger(__name__)
LAST_WILL_DURATION = 45

NIGHT_EVENTS: Dict[str, Tuple[str, str]] = {
    "fog": (
        "🌫️ <b>QALIN TUMAN TUSHDI!</b>",
        "Bu kecha shaharni qalin tuman qopladi — Komissar tekshiruvi, Jurnalist va Kuzatuvchi hech narsa ko'ra olmaydi!",
    ),
    "blackout": (
        "⚡ <b>SHAHARDA CHIROQ O'CHDI!</b>",
        "Ertaga kunduzgi ovoz berish <b>yashirin</b> o'tadi — kim kimga ovoz bergani guruhda ko'rinmaydi!",
    ),
    "full_moon": (
        "🌕 <b>TO'LIN OY KECHASI!</b>",
        "Bu kecha 👑 Buyuk Xon geroy zarbasi va himoyasi <b>+15%</b> kuchayadi!",
    ),
    "airdrop": (
        "🎁 <b>SIRLI TUSHUM!</b>",
        "Zulmatda shahar osmonidan maxfiy yuk tushdi — tasodifiy tirik o'yinchilardan biri bepul <b>🛡️ Himoya</b> oldi!",
    ),
}


def format_game_duration(seconds: float) -> str:
    """Format elapsed seconds as compact Uzbek duration (e.g. '1 daq. 57 son.')."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} soat {minutes} daq. {secs} son."
    if minutes > 0:
        return f"{minutes} daq. {secs} son."
    return f"{secs} son."


class GameManager:
    def __init__(self, bot: Optional[Bot], db: Database, config: Config) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self.games: Dict[int, GameState] = {}
        self._chat_locks: Dict[int, asyncio.Lock] = {}
        self._bg_tasks: Set[asyncio.Task] = set()
        self._lobby_edit_tasks: Dict[int, asyncio.Task] = {}
        self._post_game_last_wills: Dict[int, Tuple[int, str, float]] = {}  # uid -> (chat_id, mention_html, deadline)
        self.bot_username: Optional[str] = None

    def _spawn_task(self, coro) -> asyncio.Task:
        """Create a tracked background task so Python GC never collects it mid-flight."""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.warning("Background task error: %s", exc)

        task.add_done_callback(_done)
        return task

    def _cancel_lobby_edit(self, chat_id: int) -> None:
        task = self._lobby_edit_tasks.pop(chat_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _cleanup_chat_resources(self, chat_id: int) -> None:
        """Release per-chat debounce tasks and idle locks to keep RAM flat 24/7."""
        self._cancel_lobby_edit(chat_id)
        lock = self._chat_locks.get(chat_id)
        if lock is not None and not lock.locked():
            self._chat_locks.pop(chat_id, None)

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    async def init_bot_info(self) -> None:
        if self.bot is not None:
            me = await self.bot.get_me()
            self.bot_username = me.username

    def get_game(self, chat_id: int) -> Optional[GameState]:
        return self.games.get(chat_id)

    def has_active_game(self, chat_id: int) -> bool:
        game = self.games.get(chat_id)
        if game is None:
            return False
        if game.phase == GamePhase.FINISHED:
            return False
        if game.task is not None and game.task.done():
            return False
        return True

    def find_player_active_game(self, user_id: int) -> Optional[GameState]:
        for game in self.games.values():
            if game.phase != GamePhase.FINISHED and user_id in game.players:
                return game
        return None

    # ---------------- SAFE TELEGRAM HELPERS ----------------

    async def _send_group(self, chat_id: int, text: str, reply_markup=None):
        if self.bot is None:
            return None
        try:
            return await self.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except TelegramRetryAfter as exc:
            wait_s = min(float(exc.retry_after) + 0.5, 5.0)
            logger.warning("FloodWait on group %s, retrying in %.1fs", chat_id, wait_s)
            await asyncio.sleep(wait_s)
            try:
                return await self.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            except TelegramAPIError as retry_exc:
                logger.warning("Failed to send group message to %s after retry: %s", chat_id, retry_exc)
                return None
        except TelegramAPIError as exc:
            logger.warning("Failed to send group message to %s: %s", chat_id, exc)
            return None

    async def _send_group_phase_media(
        self,
        chat_id: int,
        phase: str,
        text: str,
        reply_markup=None,
    ):
        """Send Night/Day phase banner with configured photo/GIF/video if set, falling back to text."""
        if self.bot is None:
            return await self._send_group(chat_id, text, reply_markup=reply_markup)

        media = await self.db.get_phase_media(phase, chat_id=chat_id)
        if media is None:
            return await self._send_group(chat_id, text, reply_markup=reply_markup)

        media_type, file_id = media
        caption = text
        overflow_text: Optional[str] = None
        if len(text) > 1024:
            split_idx = text.find("\n\n👥 ")
            if 0 < split_idx <= 1024:
                caption = text[:split_idx]
                overflow_text = text[split_idx + 2:]
            else:
                caption = text[:1020] + "..."

        async def _send_once():
            if media_type == "photo":
                return await self.bot.send_photo(
                    chat_id=chat_id,
                    photo=file_id,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=None if overflow_text else reply_markup,
                )
            if media_type == "animation":
                return await self.bot.send_animation(
                    chat_id=chat_id,
                    animation=file_id,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=None if overflow_text else reply_markup,
                )
            return await self.bot.send_video(
                chat_id=chat_id,
                video=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=None if overflow_text else reply_markup,
            )

        sent = None
        try:
            sent = await _send_once()
        except TelegramRetryAfter as exc:
            wait_s = min(float(exc.retry_after) + 0.5, 5.0)
            logger.warning("FloodWait on phase media (%s) in %s, retrying in %.1fs", phase, chat_id, wait_s)
            await asyncio.sleep(wait_s)
            try:
                sent = await _send_once()
            except TelegramAPIError as retry_exc:
                logger.warning("Phase media failed after retry (%s, %s): %s", phase, chat_id, retry_exc)
                return await self._send_group(chat_id, text, reply_markup=reply_markup)
        except TelegramAPIError as exc:
            logger.warning("Phase media fallback to text (%s, %s): %s", phase, chat_id, exc)
            return await self._send_group(chat_id, text, reply_markup=reply_markup)

        if overflow_text:
            await self._send_group(chat_id, overflow_text, reply_markup=reply_markup)
        return sent

    async def _send_dm(self, user_id: int, text: str, reply_markup=None) -> bool:
        if self.bot is None:
            return True
        try:
            await self.bot.send_message(
                chat_id=user_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            return True
        except TelegramRetryAfter as exc:
            wait_s = min(float(exc.retry_after) + 0.5, 5.0)
            logger.warning("FloodWait on DM %s, retrying in %.1fs", user_id, wait_s)
            await asyncio.sleep(wait_s)
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return True
            except TelegramAPIError as retry_exc:
                logger.warning("Failed to DM user %s after retry: %s", user_id, retry_exc)
                return False
        except TelegramAPIError as exc:
            logger.warning("Failed to DM user %s: %s", user_id, exc)
            return False

    async def _clear_reply_markup(self, chat_id: int, message_id: Optional[int]) -> None:
        if self.bot is None or message_id is None:
            return
        try:
            await self.bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=None,
            )
        except TelegramAPIError:
            pass

    async def _pin_message(self, chat_id: int, message_id: Optional[int]) -> None:
        if self.bot is None or message_id is None:
            return
        try:
            await self.bot.pin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
                disable_notification=True,
            )
        except TelegramAPIError:
            pass

    async def _unpin_message(self, chat_id: int, message_id: Optional[int]) -> None:
        if self.bot is None or message_id is None:
            return
        try:
            await self.bot.unpin_chat_message(
                chat_id=chat_id,
                message_id=message_id,
            )
        except TelegramAPIError:
            pass

    async def _delete_message(self, chat_id: int, message_id: Optional[int]) -> bool:
        if self.bot is None or message_id is None:
            return False
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True
        except TelegramAPIError:
            return False

    async def repost_lobby_message(self, chat_id: int) -> Tuple[bool, str]:
        """When /game is invoked during an active game: repost & re-pin lobby list (deleting/unpinning old)."""
        async with self._chat_lock(chat_id):
            game = self.games.get(chat_id)
            if game is None or game.phase == GamePhase.FINISHED:
                return False, "❌ Bu guruhda faol o'yin yo'q."

            if game.phase == GamePhase.LOBBY:
                old_mid = game.lobby_message_id
                await self._unpin_message(chat_id, old_mid)
                deleted = await self._delete_message(chat_id, old_mid)
                if not deleted:
                    await self._clear_reply_markup(chat_id, old_mid)

                msg = await self._send_group(
                    chat_id,
                    self.format_lobby_text(game),
                    reply_markup=lobby_kb(chat_id, self.bot_username),
                )
                if msg is not None:
                    game.lobby_message_id = msg.message_id
                    game.last_group_message_id = msg.message_id
                    await self._pin_message(chat_id, msg.message_id)
                    await self._persist_active_games()
                return True, "🔄 O'yinchilar ro'yxati qayta chiqarildi."

            await self._send_group(
                chat_id,
                self.format_alive_list(game, include_roles=True),
            )
            return True, "👥 O'yindagi o'yinchilar ro'yxati."

    async def _edit_lobby_message(self, game: GameState) -> None:
        if self.bot is None or game.lobby_message_id is None:
            return
        text = self.format_lobby_text(game)
        try:
            await self.bot.edit_message_text(
                chat_id=game.chat_id,
                message_id=game.lobby_message_id,
                text=text,
                parse_mode="HTML",
                reply_markup=lobby_kb(game.chat_id, self.bot_username),
            )
        except TelegramAPIError:
            pass

    def _schedule_lobby_edit(self, game: GameState, delay: float = 1.2) -> None:
        """Debounce rapid lobby joins/leaves into a single Telegram edit_message_text call."""
        if self.bot is None or game.lobby_message_id is None:
            return
        existing = self._lobby_edit_tasks.get(game.chat_id)
        if existing is not None and not existing.done():
            return

        async def _debounced() -> None:
            try:
                await asyncio.sleep(delay)
                if game.phase == GamePhase.LOBBY and self.games.get(game.chat_id) is game:
                    await self._edit_lobby_message(game)
            except asyncio.CancelledError:
                pass
            finally:
                if self._lobby_edit_tasks.get(game.chat_id) is asyncio.current_task():
                    self._lobby_edit_tasks.pop(game.chat_id, None)

        self._lobby_edit_tasks[game.chat_id] = self._spawn_task(_debounced())

    # ---------------- LOBBY MANAGEMENT ----------------

    def format_lobby_text(self, game: GameState) -> str:
        if game.players:
            players_block = "\n".join(
                f"    {idx}. {p.mention_html}"
                for idx, p in enumerate(game.players.values(), start=1)
            )
        else:
            players_block = "    <i>Hali hech kim qo'shilmadi</i>"

        mode_banners = {
            "fast": "⚡ <b>Tezkor rejim</b>\n",
            "mega": "🔥 <b>MEGA REJIM (Tinch aholisiz · Hammaga maxsus rol!)</b>\n",
            "zombie": "🧟 <b>ZOMBI REJIMI</b>\n",
            "para": "💞 <b>PARALAR JANGI</b>\n",
            "clan": "⚔️ <b>KLANLAR JANGI (🔴 Qizil vs 🔵 Ko'k)</b>\n",
        }
        mode_line = mode_banners.get(game.mode, "")
        event_line = "🔥 <b>2X EVENT FAOL!</b> (2 barobar Coin mukofoti)\n" if game.double_event else ""

        return (
            f"{mode_line}{event_line}"
            "🎭 <b>Ro'yxatdan o'tish davom etmoqda!</b>\n\n"
            "<b>Ro'yhatdan o'tganlar:</b>\n"
            f"{players_block}\n\n"
            f"👥 Jami: {len(game.players)} ta"
        )

    def _phase_durations(self, game: GameState) -> Tuple[int, int, int, int]:
        """Return (night, day, vote, lynch) durations based on group overrides & mode."""
        if game.mode == "fast":
            base_n = min(25, self.config.night_duration)
            base_d = min(25, self.config.day_duration)
            base_v = min(30, self.config.vote_duration)
            base_l = min(20, self.config.lynch_duration)
        else:
            base_n = self.config.night_duration
            base_d = self.config.day_duration
            base_v = self.config.vote_duration
            base_l = self.config.lynch_duration
        return (
            game.night_time if game.night_time > 0 else base_n,
            game.day_time if game.day_time > 0 else base_d,
            game.vote_time if game.vote_time > 0 else base_v,
            base_l,
        )

    async def _persist_active_games(self) -> None:
        try:
            await self.db.set_active_game_chats(list(self.games.keys()))
        except Exception:
            pass

    async def recover_interrupted_games(self) -> List[int]:
        """Notify groups whose active game was interrupted by a server restart."""
        chats = await self.db.pop_interrupted_game_chats()
        for cid in chats:
            await self._send_group(
                cid,
                "🔄 <b>Bot qayta ishga tushdi</b>\n"
                "<i>Avvalgi o'yin server yangilanishi sababli to'xtatildi. Yangi o'yin: <code>/game</code></i>",
            )
        return chats

    async def create_lobby(
        self,
        chat_id: int,
        creator_id: int,
        creator_name: str,
        creator_username: Optional[str] = None,
        *,
        mode_override: Optional[str] = None,
        chat_username: Optional[str] = None,
    ) -> Tuple[bool, str]:
        async with self._chat_lock(chat_id):
            if await self.db.is_maintenance():
                return False, "🛠️ Botda texnik ishlar ketmoqda. Birozdan so'ng urinib ko'ring."
            if self.has_active_game(chat_id):
                return False, "⚠️ Bu guruhda allaqachon o'yin davom etmoqda!"

            # Clean up any leftover finished entry
            self.games.pop(chat_id, None)
            gs = await self.db.get_group_settings(chat_id)
            chosen_mode = mode_override if mode_override in VALID_GAME_MODES else gs.mode

            disabled_role_ids = set()
            for r_val in gs.disabled_roles:
                try:
                    disabled_role_ids.add(RoleId(r_val))
                except ValueError:
                    pass

            double_ev = await self.db.is_double_event()
            game = GameState(
                chat_id=chat_id,
                creator_id=creator_id,
                chat_username=chat_username,
                phase=GamePhase.LOBBY,
                mode=chosen_mode,
                night_silence=gs.night_silence,
                dead_silence=gs.dead_silence,
                spectator_silence=gs.spectator_silence,
                min_players=gs.min_players,
                disabled_roles=disabled_role_ids,
                lobby_time=gs.lobby_time,
                night_time=gs.night_time,
                day_time=gs.day_time,
                vote_time=gs.vote_time,
                allow_items=gs.allow_items,
                allow_heroes=gs.allow_heroes,
                random_events=gs.random_events,
                double_event=double_ev,
            )
            self.games[chat_id] = game
            await self._persist_active_games()

            msg = await self._send_group(
                chat_id,
                self.format_lobby_text(game),
                reply_markup=lobby_kb(chat_id, self.bot_username),
            )
            if msg is not None:
                game.lobby_message_id = msg.message_id
                game.last_group_message_id = msg.message_id
                await self._pin_message(chat_id, msg.message_id)

            game.task = asyncio.create_task(self._run_game_loop(game))
            return True, "Lobby yaratildi!"

    async def join_lobby(
        self,
        chat_id: int,
        user_id: int,
        full_name: str,
        username: Optional[str] = None,
        *,
        silent_edit: bool = False,
    ) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Hozir bu guruhda ochiq ro'yxatdan o'tish yo'q."
        if user_id in game.players:
            return True, "✅ Siz allaqachon o'yinga qo'shilgansiz."
        other_game = self.find_player_active_game(user_id)
        if other_game is not None and other_game.chat_id != chat_id:
            return False, "⚠️ Siz boshqa guruhda faol o'yinda qatnashyapsiz!"
        if len(game.players) >= self.config.max_players:
            return False, "⚠️ O'yin to'lib bo'ldi."

        profile = await self.db.ensure_user(user_id, full_name, username)
        if profile.is_banned:
            return False, "🚫 Siz admin tomonidan bloklangansiz va o'yinlarga qo'shila olmaysiz."
        active_hero, items, _ = await asyncio.gather(
            self.db.get_active_hero(user_id),
            self.db.get_user_items(user_id),
            self.db.record_group_member(chat_id, user_id, full_name, username),
        )

        player = PlayerState(
            user_id=user_id,
            full_name=full_name,
            username=username,
            hero=(active_hero.hero if (active_hero and game.allow_heroes) else None),
            hero_level=(active_hero.level if (active_hero and game.allow_heroes) else 0),
            is_vip=profile.is_vip,
            vip_badge=profile.vip_badge,
            last_words=profile.last_words,
            items=(dict(items) if game.allow_items else {}),
        )
        game.players[user_id] = player

        if not silent_edit and self.bot is not None:
            self._schedule_lobby_edit(game)

        return True, "✅ <b>O'yinga qo'shildingiz!</b>\nGuruhga qaytib o'yin boshlanishini kuting."

    async def leave_lobby(self, chat_id: int, user_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Faqat ro'yxatdan o'tish vaqtida chiqish mumkin."
        if user_id not in game.players:
            return False, "Siz ro'yxatda yo'qsiz."
        del game.players[user_id]
        self._schedule_lobby_edit(game)
        return True, "🚪 O'yindan chiqdingiz."

    async def extend_lobby(self, chat_id: int, seconds: int = 30) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Hozir ro'yxatdan o'tish jarayoni yo'q."
        game.lobby_extra_seconds += seconds
        return True, f"⏱️ Vaqt +{seconds} soniyaga uzaytirildi."

    async def force_start(self, chat_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Boshlash uchun ochiq o'yin yo'q."
        min_req = max(self.config.min_players, game.min_players)
        if len(game.players) < min_req:
            return (
                False,
                f"⚠️ Boshlash uchun kamida <b>{min_req}</b> ta o'yinchi kerak "
                f"(hozir: {len(game.players)}).",
            )
        game.start_now_event.set()
        return True, "▶️ O'yin boshlanmoqda..."

    async def stop_game(self, chat_id: int) -> Tuple[bool, str]:
        game = self.games.pop(chat_id, None)
        if game is None:
            return False, "❌ Bu guruhda faol o'yin yo'q."
        game.phase = GamePhase.FINISHED
        game.last_will_deadlines.clear()
        self._cleanup_chat_resources(chat_id)
        await self._clear_reply_markup(chat_id, game.lobby_message_id)
        await self._unpin_message(chat_id, game.lobby_message_id)
        await self._clear_reply_markup(chat_id, game.lynch_message_id)
        if game.task and not game.task.done():
            game.task.cancel()
        await self._persist_active_games()
        return True, "🛑 O'yin to'xtatildi."

    async def kick_player_from_game(
        self,
        chat_id: int,
        target_ref: str | int,
    ) -> Tuple[bool, str]:
        """Kick a player from lobby or active game by 1-based roster index or user_id (/tep)."""
        game = self.games.get(chat_id)
        if game is None or game.phase == GamePhase.FINISHED:
            return False, "❌ Bu guruhda faol o'yin yo'q."

        player_list = list(game.players.values())
        target_player: Optional[PlayerState] = None

        if isinstance(target_ref, int):
            if target_ref in game.players:
                target_player = game.players[target_ref]
            elif 1 <= target_ref <= len(player_list):
                target_player = player_list[target_ref - 1]
        else:
            clean = str(target_ref).strip().lstrip("@")
            if clean.isdigit():
                num = int(clean)
                if num in game.players:
                    target_player = game.players[num]
                elif 1 <= num <= len(player_list):
                    target_player = player_list[num - 1]
            else:
                low = clean.lower()
                for p in player_list:
                    if (p.username and p.username.lower() == low) or p.full_name.lower() == low:
                        target_player = p
                        break

        if target_player is None:
            return False, "❌ O'yinchi topilmadi. Raqamini <code>/players</code> dan ko'ring (masalan: <code>/tep 2</code>)."

        if game.phase == GamePhase.LOBBY:
            game.players.pop(target_player.user_id, None)
            self._schedule_lobby_edit(game)
            return True, f"👢 {target_player.mention_html} ro'yxatdan chiqarildi."

        if not target_player.alive:
            return False, "⚠️ Bu o'yinchi allaqachon o'yindan chiqqan."

        target_player.alive = False
        target_player.hp = 0
        kick_msg = (
            f"👢 <b>ADMIN CHETLATISH</b>\n"
            f"{target_player.mention_html} ({target_player.role.label}) "
            "admin tomonidan o'yindan chetlatildi."
        )
        linked = self._apply_para_linked_deaths(game)
        if linked:
            kick_msg += "\n\n" + "\n".join(linked)
        await self._send_group(chat_id, kick_msg)
        await self._promote_sergeant_if_needed(game)

        winner = game.check_winner()
        if winner is not None:
            await self._finish_game(game, winner)
        return True, f"👢 {target_player.full_name} o'yindan chetlatildi."

    # ---------------- PLAYER INPUT HANDLERS ----------------

    def get_hero_strike_targets(self, chat_id: int, user_id: int) -> List[PlayerState]:
        """Return eligible 2nd targets for a damage-role player's Hero % strike."""
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.NIGHT:
            return []
        player = game.players.get(user_id)
        if (
            player is None
            or not player.alive
            or player.hero is None
            or player.hero_level <= 0
            or (game.mode == "zombie" and player.is_zombie)
        ):
            return []
        eff_role = get_role(player.effective_role_id)
        if not eff_role.can_deal_damage:
            return []

        primary_tid = game.night.primary_targets.get(user_id)
        targets: List[PlayerState] = []
        for t in game.alive_players():
            if t.user_id == user_id or t.user_id == primary_tid:
                continue
            if game.mode == "para" and t.user_id == player.partner_id:
                continue
            if game.mode == "clan" and t.team == player.team:
                continue
            if (
                player.effective_role_id in (RoleId.DON, RoleId.MAFIA)
                and game.mode in ("classic", "fast", "mega")
                and t.role.faction == Faction.MAFIA
            ):
                continue
            if (
                player.effective_role_id in (RoleId.DON, RoleId.MAFIA)
                and game.mode == "zombie"
                and (not t.is_zombie)
                and t.role.faction == Faction.MAFIA
            ):
                continue
            targets.append(t)
        return targets

    def _finish_primary_damage_action(self, game: GameState, user_id: int, target_id: int) -> None:
        game.night.primary_targets[user_id] = target_id
        if self.get_hero_strike_targets(game.chat_id, user_id):
            game.night.hero_prompted.add(user_id)
        else:
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)

    def submit_night_action(
        self,
        chat_id: int,
        user_id: int,
        action: str,
        target_id: int,
    ) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.NIGHT:
            return False, "⏳ Hozir tun fazasi emas."
        player = game.players.get(user_id)
        if player is None or not player.alive:
            return False, "❌ Siz bu o'yinda tirik emassiz."

        if action == "shield":
            if player.role.can_deal_damage or player.hero is None:
                return False, "❌ Sizning rolingizda himoya rejimi mavjud emas."
            player.hero_shield_active = True
            if player.role_id in (RoleId.CIVILIAN, RoleId.SERGEANT, RoleId.JUDGE, RoleId.MAYOR):
                game.night.acted_users.add(user_id)
                self._check_night_complete(game)
            pct = player.hero.defense_pct(player.hero_level, active=True)
            return True, f"🛡️ Geroy himoyasi yoqildi ({pct}%)."

        if action == "skip":
            was_hero_prompt = user_id in game.night.hero_prompted
            game.night.hero_prompted.discard(user_id)
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            if was_hero_prompt:
                return True, "⏭️ Geroy qo'shimcha zarbasi o'tkazib yuborildi."
            return True, "⏭️ Bu kecha harakat o'tkazib yuborildi."

        # Angel (Farishta) targets a DEAD player to resurrect (once per game)
        if action == "angel" and player.effective_role_id == RoleId.ANGEL:
            if player.angel_revive_used:
                return False, "❌ Tiriltirish qobiliyatidan allaqachon foydalangansiz."
            dead_target = game.players.get(target_id)
            if dead_target is None or dead_target.alive:
                return False, "❌ Tiriltirish uchun halok bo'lgan o'yinchini tanlang."
            game.night.angel_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"👼 Tiriltiriladi: <b>{dead_target.full_name}</b>"

        target = game.players.get(target_id)
        if target is None or not target.alive:
            return False, "❌ Tanlangan o'yinchi topilmadi yoki tirik emas."

        if action == "hero":
            eligible_ids = {t.user_id for t in self.get_hero_strike_targets(chat_id, user_id)}
            if target_id not in eligible_ids:
                return False, "❌ Geroy zarbasi uchun boshqa tirik o'yinchini tanlang."
            game.night.hero_strikes[user_id] = target_id
            game.night.hero_prompted.discard(user_id)
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            _, hero_pct = calculate_hero_strike_damage(player)
            return True, f"👑 Geroy zarbasi: <b>{target.full_name}</b> ({hero_pct}% zarar)"

        if action == "zombie" and game.mode == "zombie" and player.is_zombie:
            if target.is_zombie:
                return False, "❌ Zombini emas, tirik insonni tanlang."
            game.night.zombie_votes[user_id] = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🧟 Zombi nishoni tanlandi: <b>{target.full_name}</b>"

        if game.mode == "zombie" and player.is_zombie:
            return False, "❌ Zombi faqat tishlash harakatini bajara oladi."

        eff_role = player.effective_role_id

        if action == "mafia" and eff_role in (RoleId.DON, RoleId.MAFIA):
            if target_id == user_id:
                return False, "❌ O'zingizga hujum qila olmaysiz."
            if game.mode == "para" and target_id == player.partner_id:
                return False, "❌ O'z juftingizga hujum qila olmaysiz."
            if game.mode == "clan" and target.team == player.team:
                return False, "❌ O'z klaningiz a'zosiga hujum qila olmaysiz."
            if game.mode in ("classic", "fast", "mega") and target.role.faction == Faction.MAFIA:
                return False, "❌ O'z mafiya sherigingizga hujum qila olmaysiz."
            if game.mode == "zombie" and (not target.is_zombie) and target.role.faction == Faction.MAFIA:
                return False, "❌ O'z mafiya sherigingizga hujum qila olmaysiz."
            game.night.mafia_votes[user_id] = target_id
            self._finish_primary_damage_action(game, user_id, target_id)
            has_alive_don = bool(game.alive_by_role(RoleId.DON))
            if self.bot is not None:
                try:
                    asyncio.get_running_loop().create_task(
                        self._notify_mafia_family_vote(game, player, target, has_alive_don=has_alive_don)
                    )
                except RuntimeError:
                    pass
            if eff_role == RoleId.DON:
                return True, f"🤵🏼‍♂️ Don qarori (asosiy): <b>{target.full_name}</b>"
            if has_alive_don:
                return True, f"🤝 Tavsiya (ovoz) yuborildi: <b>{target.full_name}</b> <i>(yakuniy qaror Donda)</i>"
            return True, f"🔫 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "maniac" and eff_role == RoleId.MANIAC:
            if target_id == user_id:
                return False, "❌ O'zingizga hujum qila olmaysiz."
            game.night.maniac_target = target_id
            self._finish_primary_damage_action(game, user_id, target_id)
            return True, f"🔪 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "sniper" and eff_role == RoleId.SNIPER:
            if player.ammo <= 0 and player.stolen_role_id != RoleId.SNIPER:
                return False, "❌ O'qlaringiz tugagan."
            if target_id == user_id:
                return False, "❌ O'zingizga ota olmaysiz."
            game.night.sniper_target = target_id
            self._finish_primary_damage_action(game, user_id, target_id)
            return True, f"🎯 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "doctor" and eff_role == RoleId.DOCTOR:
            alive_count = len(game.alive_players())
            if player.last_night_target == target_id and alive_count > 1:
                return False, "❌ Bir o'yinchini 2 tun ketma-ket davolay olmaysiz!"
            game.night.doctor_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"👨🏼‍⚕️ Davolanadi: <b>{target.full_name}</b>"

        if action in ("commissar", "comm_check") and eff_role == RoleId.COMMISSAR:
            if target_id == user_id:
                return False, "❌ O'zingizni tekshira olmaysiz."
            game.night.commissar_mode = "check"
            game.night.commissar_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔍 Tekshiriladi: <b>{target.full_name}</b>"

        if action == "comm_shoot" and eff_role == RoleId.COMMISSAR:
            if target_id == user_id:
                return False, "❌ O'zingizga ota olmaysiz."
            game.night.commissar_mode = "shoot"
            game.night.commissar_target = target_id
            self._finish_primary_damage_action(game, user_id, target_id)
            return True, f"🔫 O'q uziladi: <b>{target.full_name}</b>"

        if action == "lover" and eff_role == RoleId.LOVER:
            if target_id == user_id:
                return False, "❌ O'zingizni chalg'ita olmaysiz."
            other_alive = [t for t in game.alive_players() if t.user_id != user_id]
            if player.last_night_target == target_id and len(other_alive) > 1:
                return False, "❌ Bir o'yinchini 2 tun ketma-ket chalg'ita olmaysiz!"
            game.night.lover_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"💃🏼 Chalg'itiladi: <b>{target.full_name}</b>"

        if action == "lawyer" and eff_role == RoleId.LAWYER:
            game.night.lawyer_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"👨🏼‍⚖️ Himoya qilinadi: <b>{target.full_name}</b>"

        if action == "bodyguard" and eff_role == RoleId.BODYGUARD:
            if target_id == user_id:
                return False, "❌ O'zingizni emas, boshqa o'yinchini qo'riqlang."
            other_alive = [t for t in game.alive_players() if t.user_id != user_id]
            if player.last_night_target == target_id and len(other_alive) > 1:
                return False, "❌ Bir o'yinchini 2 tun ketma-ket qo'riqlay olmaysiz!"
            game.night.bodyguard_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🛡️ Qo'riqlanadi: <b>{target.full_name}</b>"

        if action == "wizard" and eff_role == RoleId.WIZARD:
            if target_id == user_id:
                return False, "❌ O'zingizni sehrlay olmaysiz."
            game.night.wizard_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🧙🏼‍♂️ Sehrlanadi: <b>{target.full_name}</b>"

        if action == "dublyor" and eff_role == RoleId.DUBLYOR:
            if target_id == user_id:
                return False, "❌ O'zingizdan boshqa o'yinchini tanlang."
            other_alive = [t for t in game.alive_players() if t.user_id != user_id]
            if player.last_night_target == target_id and len(other_alive) > 1:
                return False, "❌ Bir o'yinchini 2 tun ketma-ket tanlay olmaysiz!"
            game.night.dublyor_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🎭 Ish o'g'irlanadi: <b>{target.full_name}</b>"

        if action == "watcher" and eff_role == RoleId.WATCHER:
            if target_id == user_id:
                return False, "❌ O'zingizni emas, boshqa o'yinchini kuzating."
            other_alive = [t for t in game.alive_players() if t.user_id != user_id]
            if player.last_night_target == target_id and len(other_alive) > 1:
                return False, "❌ Bir o'yinchini 2 tun ketma-ket kuzata olmaysiz!"
            game.night.watcher_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔎 Kuzatiladi: <b>{target.full_name}</b>"

        if action == "journ1" and eff_role == RoleId.JOURNALIST:
            if target_id == user_id:
                return False, "❌ O'zingizdan boshqa o'yinchini tanlang."
            game.night.journalist_first = target_id
            return True, f"📰 1-o'yinchi: <b>{target.full_name}</b>. Endi 2-o'yinchini tanlang."

        if action == "journ2" and eff_role == RoleId.JOURNALIST:
            if target_id == user_id or target_id == game.night.journalist_first:
                return False, "❌ Boshqa 2-o'yinchini tanlang."
            if game.night.journalist_first is None:
                return False, "❌ Avval 1-o'yinchini tanlang."
            first_p = game.players.get(game.night.journalist_first)
            game.night.journalist_second = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            first_name = first_p.full_name if first_p else "?"
            return True, f"📰 Solishtiriladi: <b>{first_name}</b> va <b>{target.full_name}</b>"

        return False, "❌ Bu harakat sizning rolingizga mos emas."

    async def _notify_mafia_family_vote(
        self,
        game: GameState,
        actor: PlayerState,
        target: PlayerState,
        *,
        has_alive_don: bool,
    ) -> None:
        teammates = [p for p in game.alive_by_faction(Faction.MAFIA) if p.user_id != actor.user_id]
        if not teammates:
            return
        if actor.effective_role_id == RoleId.DON:
            note = (
                f"🤵🏼‍♂️ <b>Don qarori:</b> {escape(actor.full_name)} yakuniy nishonni tanladi — "
                f"🎯 <b>{escape(target.full_name)}</b>"
            )
        elif has_alive_don:
            note = (
                f"🤝 <b>Mafiya tavsiyasi:</b> {escape(actor.full_name)} ovoz berdi — "
                f"🎯 <b>{escape(target.full_name)}</b> <i>(yakuniy qarorni Don beradi)</i>"
            )
        else:
            note = (
                f"🔫 <b>Mafiya ovozi:</b> {escape(actor.full_name)} — "
                f"🎯 <b>{escape(target.full_name)}</b>"
            )
        await asyncio.gather(*(self._send_dm(tm.user_id, note) for tm in teammates))

    async def relay_mafia_chat(self, user_id: int, text: str) -> bool:
        """Relay a private DM from an alive Mafia member to all other alive Mafia teammates during Night."""
        game = self.find_player_active_game(user_id)
        if game is None or game.phase != GamePhase.NIGHT:
            return False
        sender = game.players.get(user_id)
        if sender is None or not sender.alive or sender.role.faction != Faction.MAFIA:
            return False

        teammates = [
            p for p in game.alive_by_faction(Faction.MAFIA) if p.user_id != user_id
        ]
        if not teammates:
            return False

        safe_text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        payload = f"💬 <b>Mafiya chati · {sender.role.emoji} {sender.full_name}:</b>\n{safe_text}"
        await asyncio.gather(*(self._send_dm(mate.user_id, payload) for mate in teammates))
        return True

    async def relay_mode_chat(self, user_id: int, text: str) -> Tuple[bool, str]:
        """Relay private DM chat for Para (all phases), Zombie (night), Clan (night), or Mafia (night)."""
        game = self.find_player_active_game(user_id)
        if game is None or game.phase in (GamePhase.LOBBY, GamePhase.FINISHED):
            return False, ""
        sender = game.players.get(user_id)
        if sender is None or not sender.alive:
            return False, ""

        safe_text = escape(text)

        # 1. Para mode: private couple chat works during ANY active phase
        if game.mode == "para" and sender.partner_id is not None:
            partner = game.players.get(sender.partner_id)
            if partner and partner.alive:
                await self._send_dm(
                    partner.user_id,
                    f"💞 <b>Para chati · {escape(sender.full_name)}:</b>\n{safe_text}",
                )
                return True, "💞 Juftingizga yuborildi."
            return False, ""

        if game.phase != GamePhase.NIGHT:
            return False, ""

        # 2. Zombie mode: night chat between zombies
        if game.mode == "zombie" and sender.is_zombie:
            mates = [p for p in game.alive_players() if p.is_zombie and p.user_id != user_id]
            if not mates:
                return False, ""
            payload = f"🧟 <b>Zombi chati · {escape(sender.full_name)}:</b>\n{safe_text}"
            await asyncio.gather(*(self._send_dm(m.user_id, payload) for m in mates))
            return True, "🧟 Zombi sheriklaringizga yuborildi."

        # 3. Clan mode: night chat between same-team clan members
        if game.mode == "clan" and sender.team in ("red", "blue"):
            mates = [p for p in game.alive_players() if p.team == sender.team and p.user_id != user_id]
            if not mates:
                return False, ""
            t_label = "🔴 Qizil klan" if sender.team == "red" else "🔵 Ko'k klan"
            payload = f"💬 <b>{t_label} · {escape(sender.full_name)}:</b>\n{safe_text}"
            await asyncio.gather(*(self._send_dm(m.user_id, payload) for m in mates))
            return True, "⚔️ Klan sheriklaringizga yuborildi."

        # 4. Classic / Fast / non-zombie Mafia secret chat
        relayed = await self.relay_mafia_chat(user_id, text)
        return (True, "📨 Mafiya sheriklaringizga yuborildi.") if relayed else (False, "")

    def _check_night_complete(self, game: GameState) -> None:
        expected = game.expected_night_actors()
        if expected and expected.issubset(game.night.acted_users):
            game.phase_done_event.set()

    def submit_day_vote(
        self,
        chat_id: int,
        voter_id: int,
        target_id: int,
        *,
        day_number: Optional[int] = None,
    ) -> Tuple[bool, str, Optional[str]]:
        """Record a day vote. Returns (ok, dm_feedback, group_announcement_or_None)."""
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.VOTING:
            return False, "⏳ Hozir ovoz berish fazasi emas.", None
        if day_number is not None and day_number != game.day_number:
            return False, "⏳ Bu eski ovoz berish xabari.", None
        voter = game.players.get(voter_id)
        if voter is None or not voter.alive:
            return False, "❌ Faqat tirik o'yinchilar ovoz bera oladi.", None
        if voter_id in game.day_votes:
            return False, "✅ Siz allaqachon ovoz bergansiz.", None

        if target_id == 0:
            game.day_votes[voter_id] = 0
            dm_msg = "⏭️ Ovoz berishni o'tkazib yubordingiz."
            group_msg = f"⏭️ {voter.mention_html} ovoz bermadi."
        else:
            target = game.players.get(target_id)
            if target is None or not target.alive:
                return False, "❌ Tanlangan o'yinchi tirik emas.", None
            if target_id == voter_id:
                return False, "❌ O'zingizga ovoz bera olmaysiz.", None
            game.day_votes[voter_id] = target_id
            dm_msg = f"🗳️ <b>{target.full_name}</b> ga ovoz berdingiz."
            group_msg = f"🗳️ {voter.mention_html} ➜ {target.mention_html}"

        alive_ids = {p.user_id for p in game.alive_players()}
        if alive_ids and alive_ids.issubset(game.day_votes.keys()):
            game.phase_done_event.set()
        return True, dm_msg, group_msg

    async def handle_day_vote(
        self,
        chat_id: int,
        voter_id: int,
        target_id: int,
        *,
        day_number: Optional[int] = None,
    ) -> Tuple[bool, str]:
        ok, dm_msg, group_msg = self.submit_day_vote(
            chat_id,
            voter_id,
            target_id,
            day_number=day_number,
        )
        game = self.games.get(chat_id)
        is_blackout = game is not None and game.current_night_event == "blackout"
        if ok and group_msg and not is_blackout:
            await self._send_group(chat_id, group_msg)
        return ok, dm_msg

    def submit_lynch_vote(
        self,
        chat_id: int,
        voter_id: int,
        hang: bool,
        *,
        day_number: Optional[int] = None,
    ) -> Tuple[bool, str, int, int]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LYNCH:
            return False, "⏳ Hozir tasdiqlash fazasi emas.", 0, 0
        if day_number is not None and day_number != game.day_number:
            return False, "⏳ Bu eski tasdiqlash xabari.", 0, 0
        voter = game.players.get(voter_id)
        if voter is None or not voter.alive:
            return False, "❌ Faqat tirik o'yinchilar ovoz bera oladi.", 0, 0
        if voter_id == game.lynch_candidate_id:
            return False, "❌ O'zingiz uchun ovoz bera olmaysiz.", 0, 0

        game.lynch_votes[voter_id] = hang
        yes_c = sum(
            2 if (game.players.get(uid) and game.players[uid].role_id == RoleId.MAYOR) else 1
            for uid, v in game.lynch_votes.items()
            if v
        )
        no_c = sum(
            2 if (game.players.get(uid) and game.players[uid].role_id == RoleId.MAYOR) else 1
            for uid, v in game.lynch_votes.items()
            if not v
        )

        eligible = {
            p.user_id for p in game.alive_players() if p.user_id != game.lynch_candidate_id
        }
        if eligible and eligible.issubset(game.lynch_votes.keys()):
            game.phase_done_event.set()

        label = "👍 Osilsin" if hang else "👎 Qolsin"
        return True, f"Ovozingiz: {label}", yes_c, no_c

    def submit_judge_veto(
        self,
        chat_id: int,
        user_id: int,
        *,
        day_number: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Allow an alive Judge (Sudya) to veto a daytime lynch once per game."""
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LYNCH:
            return False, "⏳ Hozir osish hukmi bosqichi emas."
        if day_number is not None and day_number != game.day_number:
            return False, "⏳ Bu eski xabar."
        judge = game.players.get(user_id)
        if judge is None or not judge.alive or judge.role_id != RoleId.JUDGE:
            return False, "❌ Faqat tirik Sudya veto qo'ya oladi."
        if judge.judge_veto_used:
            return False, "❌ Siz veto huquqingizdan allaqachon foydalangansiz."
        if user_id == game.lynch_candidate_id:
            return False, "❌ O'zingizning hukmingizga veto qo'ya olmaysiz."
        judge.judge_veto_used = True
        game.judge_vetoed_today = True
        game.phase_done_event.set()
        return True, "⚖️ Veto qo'yildi! Osilish hukmi bekor qilindi."

    async def open_last_will(
        self,
        game: GameState,
        dead_players: List[PlayerState],
        *,
        allow_after_finish: bool = False,
    ) -> None:
        """Ask newly dead players in DM for their last words (or publish pre-saved /lastwords)."""
        if not dead_players:
            return
        game_over = game.phase == GamePhase.FINISHED or game.check_winner() is not None
        if game_over and not allow_after_finish:
            return
        deadline = time.monotonic() + LAST_WILL_DURATION
        prompt = (
            "🪦 <b>Siz halok bo'ldingiz!</b>\n\n"
            "🗣️ <b>Oxirgi so'zlaringizni aytishingiz mumkin.</b>\n"
            f"<i>{LAST_WILL_DURATION} soniya ichida shu yerga yozsangiz, xabaringiz guruhda e'lon qilinadi.</i>"
        )
        tasks = []
        for p in dead_players:
            if p.last_words:
                tasks.append(
                    self._send_group(
                        game.chat_id,
                        f"🪦 <b>Oxirgi so'z</b> — {p.mention_html}\n"
                        f"<i>«{escape(p.last_words)}»</i>",
                    )
                )
            else:
                if game_over:
                    self._post_game_last_wills[p.user_id] = (game.chat_id, p.mention_html, deadline)
                else:
                    game.last_will_deadlines[p.user_id] = deadline
                tasks.append(self._send_dm(p.user_id, prompt))
        if tasks:
            await asyncio.gather(*tasks)

    async def submit_last_will(self, user_id: int, text: str) -> Tuple[bool, str]:
        """Publish a dead player's last will to the group if within the 45-second window."""
        now = time.monotonic()
        clean = " ".join((text or "").strip().split())[:200]
        if not clean:
            return False, ""
        for game in self.games.values():
            if game.phase == GamePhase.FINISHED:
                continue
            deadline = game.last_will_deadlines.get(user_id)
            if deadline is None:
                continue
            game.last_will_deadlines.pop(user_id, None)
            if now > deadline:
                return True, "⏳ Oxirgi so'z uchun 45 soniya muddat tugagan."
            player = game.players.get(user_id)
            if player is None:
                return False, ""
            await self._send_group(
                game.chat_id,
                f"🪦 <b>Oxirgi so'z</b> — {player.mention_html}\n"
                f"<i>«{escape(clean)}»</i>",
            )
            return True, "✅ Oxirgi so'zingiz guruhda e'lon qilindi."

        # Check post-game last-will window (for players eliminated on the final turn)
        pg = self._post_game_last_wills.pop(user_id, None)
        if pg is not None:
            pg_chat_id, pg_mention, pg_deadline = pg
            if now > pg_deadline:
                return True, "⏳ Oxirgi so'z uchun 45 soniya muddat tugagan."
            await self._send_group(
                pg_chat_id,
                f"🪦 <b>Oxirgi so'z</b> — {pg_mention}\n"
                f"<i>«{escape(clean)}»</i>",
            )
            return True, "✅ Oxirgi so'zingiz guruhda e'lon qilindi."
        return False, ""

    # ---------------- CORE GAME LOOP ----------------

    @staticmethod
    async def _wait_event(event: asyncio.Event, duration: int) -> None:
        try:
            await asyncio.wait_for(event.wait(), timeout=duration)
        except asyncio.TimeoutError:
            pass

    async def _run_lobby_countdown(self, game: GameState) -> bool:
        lobby_total = game.lobby_time if game.lobby_time > 0 else self.config.lobby_duration
        remaining = lobby_total
        warned_30 = False
        warned_10 = False

        while remaining > 0:
            if game.lobby_extra_seconds > 0:
                remaining += game.lobby_extra_seconds
                game.lobby_extra_seconds = 0

            if remaining <= 30 and not warned_30 and lobby_total > 35:
                warned_30 = True
                await self._send_group(
                    game.chat_id,
                    f"⏳ <b>30 soniya</b> qoldi · O'yinchilar: <b>{len(game.players)}</b>",
                )
            elif remaining <= 10 and not warned_10 and lobby_total > 15:
                warned_10 = True
                await self._send_group(
                    game.chat_id,
                    "⏳ <b>10 soniya</b> qoldi!",
                )

            step = min(2, remaining)
            try:
                await asyncio.wait_for(game.start_now_event.wait(), timeout=step)
                break
            except asyncio.TimeoutError:
                remaining -= step

        self._cancel_lobby_edit(game.chat_id)
        await self._clear_reply_markup(game.chat_id, game.lobby_message_id)

        min_req = max(self.config.min_players, game.min_players)
        if len(game.players) < min_req:
            await self._unpin_message(game.chat_id, game.lobby_message_id)
            await self._send_group(
                game.chat_id,
                f"❌ Yetarli o'yinchi yig'ilmadi ({len(game.players)}/{min_req}). O'yin bekor qilindi.",
            )
            game.phase = GamePhase.FINISHED
            self.games.pop(game.chat_id, None)
            self._cleanup_chat_resources(game.chat_id)
            await self._persist_active_games()
            return False
        return True

    async def assign_roles(self, game: GameState) -> None:
        """Assign roles to all lobby players, applying Role Shop purchases, active_role boost, and Mega Mode."""
        boost_ids = set()
        for p in game.players.values():
            if p.has_item("active_role"):
                boost_ids.add(p.user_id)

        player_ids = list(game.players.keys())
        raw_queued = await self.db.get_queued_roles_for_users(player_ids)
        forced_roles: Dict[int, RoleId] = {}
        for uid, rval in raw_queued.items():
            try:
                forced_roles[uid] = RoleId(rval)
            except ValueError:
                pass

        assignments = distribute_roles(
            player_ids,
            active_role_boost_ids=boost_ids,
            disabled_roles=game.disabled_roles,
            mega_mode=(game.mode == "mega"),
            forced_roles=forced_roles or None,
        )

        for uid, role_id in assignments.items():
            p = game.players[uid]
            role = get_role(role_id)
            p.role_id = role_id
            p.hp = role.base_hp
            p.max_hp = role.base_hp
            p.ammo = role.initial_ammo
            p.is_zombie = False
            p.partner_id = None
            p.team = None
            p.stolen_role_id = None
            p.angel_revive_used = False
            p.judge_veto_used = False
            p.last_night_target = None
            if uid in forced_roles and forced_roles[uid] == role_id:
                await self.db.clear_queued_role(uid)
            elif uid in boost_ids and role.is_special and game.mode != "mega":
                p.use_item_local("active_role")
                await self.db.consume_item(uid, "active_role")

        # -------- ZOMBIE MODE SETUP --------
        if game.mode == "zombie":
            # Ensure Maniac (Qotil) exists in 5+ player zombie games alongside Don
            if len(game.players) >= 5 and not any(p.role_id == RoleId.MANIAC for p in game.players.values()):
                candidates_for_maniac = [
                    p for p in game.players.values()
                    if p.role_id in (RoleId.CIVILIAN, RoleId.MAFIA)
                ]
                if candidates_for_maniac:
                    chosen_m = random.choice(candidates_for_maniac)
                    chosen_m.role_id = RoleId.MANIAC
                    chosen_m.hp = get_role(RoleId.MANIAC).base_hp
                    chosen_m.max_hp = chosen_m.hp
            # Pick 2 initial Zombies from non-immune players (Don & Maniac cannot be Zombies!)
            eligible = [
                p for p in game.players.values()
                if p.role_id not in (RoleId.DON, RoleId.MANIAC)
            ]
            random.shuffle(eligible)
            for zp in eligible[:2]:
                zp.is_zombie = True

        # -------- PARA MODE SETUP --------
        elif game.mode == "para":
            player_ids = list(game.players.keys())
            db_pairs = await self.db.get_pairs_for_users(player_ids)
            paired: set[int] = set()
            for u1, u2 in db_pairs:
                if u1 in game.players and u2 in game.players and u1 not in paired and u2 not in paired:
                    game.players[u1].partner_id = u2
                    game.players[u2].partner_id = u1
                    paired.add(u1)
                    paired.add(u2)
            unpaired = [uid for uid in player_ids if uid not in paired]
            random.shuffle(unpaired)
            for idx in range(0, len(unpaired) - 1, 2):
                a, b = unpaired[idx], unpaired[idx + 1]
                game.players[a].partner_id = b
                game.players[b].partner_id = a

        # -------- CLAN MODE SETUP (RED vs BLUE) --------
        elif game.mode == "clan":
            # Balance damage & peaceful roles evenly between Red and Blue teams
            dmg_players = [p for p in game.players.values() if p.role.can_deal_damage]
            other_players = [p for p in game.players.values() if not p.role.can_deal_damage]
            random.shuffle(dmg_players)
            random.shuffle(other_players)
            ordered = dmg_players + other_players
            for idx, pl in enumerate(ordered):
                pl.team = "red" if idx % 2 == 0 else "blue"

    async def _send_role_briefings(self, game: GameState) -> None:
        mafia_team = [
            p for p in game.players.values()
            if p.role.faction == Faction.MAFIA and not p.is_zombie
        ]
        mafia_names = ", ".join(f"{p.full_name} ({p.role.label})" for p in mafia_team)
        zombie_team = [p for p in game.players.values() if p.is_zombie]
        zombie_names = ", ".join(p.full_name for p in zombie_team)
        red_names = ", ".join(p.full_name for p in game.players.values() if p.team == "red")
        blue_names = ", ".join(p.full_name for p in game.players.values() if p.team == "blue")
        commissars_list = [p for p in game.players.values() if p.role_id == RoleId.COMMISSAR and not p.is_zombie]
        sergeants_list = [p for p in game.players.values() if p.role_id == RoleId.SERGEANT and not p.is_zombie]

        tasks = []
        for p in game.players.values():
            role = p.role
            hero_info = ""
            if p.hero is not None:
                if role.can_deal_damage:
                    _, hero_pct = calculate_hero_strike_damage(p)
                    hero_info = f"\n👑 Geroy: <b>{p.hero.label}</b> (Lv.{p.hero_level} · ⚔️ 2-nishonga {hero_pct}% zarba)"
                else:
                    def_pct = p.hero.defense_pct(p.hero_level, active=True)
                    hero_info = f"\n👑 Geroy: <b>{p.hero.label}</b> (Lv.{p.hero_level} · 🛡️ {def_pct}% himoya)"

            if game.mode == "zombie" and p.is_zombie:
                text = (
                    "🌑 <b>SHAXSIY ISH · MAXFIY</b>\n\n"
                    "▪ Rolingiz: <tg-spoiler><b>🧟 ZOMBI</b></tg-spoiler>\n"
                    "▪ Jamoa: <i>🧟 Zombilar to'dasi</i>\n\n"
                    "Har kecha tirik insonni tishlab zombiga aylantiring.\n"
                    "🤵🏼‍♂️ Don va 🔪 Manyak zombi bo'la olmaydi — ular tishlanganda halok bo'ladi."
                    "\n\n"
                    f"🤝 Safdoshlar: <b>{escape(zombie_names)}</b>\n"
                    "<i>Tunda bot lichkasida zombi sheriklaringiz bilan shivirlashing.</i>"
                )
            else:
                team_info = ""
                if game.mode in ("classic", "fast", "mega") and role.faction == Faction.MAFIA and len(mafia_team) > 1:
                    team_info = f"\n\n🤝 <b>Oila a'zolari:</b> {escape(mafia_names)}"
                elif game.mode in ("classic", "fast", "mega") and p.role_id == RoleId.SERGEANT and commissars_list:
                    c_names = ", ".join(escape(c.full_name) for c in commissars_list)
                    team_info = f"\n\n🕵🏼‍♂️ <b>Komissaringiz:</b> {c_names}"
                elif game.mode in ("classic", "fast", "mega") and p.role_id == RoleId.COMMISSAR and sergeants_list:
                    s_names = ", ".join(escape(s.full_name) for s in sergeants_list)
                    team_info = f"\n\n👮‍♂️ <b>Serjantingiz:</b> {s_names}"
                elif game.mode == "zombie":
                    team_info = "\n\n🧟 <b>Zombi rejimi:</b> <i>Barcha rollar birlashib zombilarni yo'q qiling.</i>"
                elif game.mode == "para":
                    if p.partner_id is not None and p.partner_id in game.players:
                        partner = game.players[p.partner_id]
                        team_info = (
                            f"\n\n💞 <b>Juftingiz:</b> {escape(partner.full_name)} ({partner.role.label})\n"
                            "<i>Bot lichkasida yozsangiz juftingizga yetib boradi.\n"
                            "⚠️ Biringiz halok bo'lsangiz, ikkinchingiz ham avtomatik ketasiz.</i>"
                        )
                    else:
                        team_info = "\n\n💔 <i>O'yinchilar soni toq — bu o'yinda yolg'izsiz.</i>"
                elif game.mode == "clan":
                    if p.team == "red":
                        team_info = (
                            f"\n\n🔴 <b>Qizil klan</b>\n"
                            f"🤝 A'zolar: {escape(red_names)}\n"
                            "<i>Tunda lichkada klan chati ishlaydi.</i>"
                        )
                    else:
                        team_info = (
                            f"\n\n🔵 <b>Ko'k klan</b>\n"
                            f"🤝 A'zolar: {escape(blue_names)}\n"
                            "<i>Tunda lichkada klan chati ishlaydi.</i>"
                        )
                if game.mode == "mega":
                    team_info += "\n\n🔥 <b>Mega rejim:</b> <i>Bu o'yinda oddiy tinch aholi yo'q — hammada maxsus rol!</i>"

                text = (
                    "🌑 <b>SHAXSIY ISH · MAXFIY</b>\n\n"
                    f"▪ Rolingiz: <tg-spoiler><b>{role.label}</b></tg-spoiler>\n"
                    f"▪ Jamoa: <i>{role.faction_label}</i>\n\n"
                    f"{role.description}"
                    f"{hero_info}"
                    f"{team_info}"
                )
            tasks.append(self._send_dm(p.user_id, text))
        if tasks:
            await asyncio.gather(*tasks)

    async def _send_night_prompts(self, game: GameState) -> None:
        alive = game.alive_players()
        tasks = []
        for p in alive:
            p.hero_shield_active = False
            p.blocked_this_night = False

            show_shield = (not p.role.can_deal_damage) and (p.hero is not None)
            shield_pct = p.hero.defense_pct(p.hero_level, active=True) if show_shield and p.hero else 0

            if game.mode == "zombie" and p.is_zombie:
                z_targets = [t for t in alive if not t.is_zombie]
                if z_targets:
                    tasks.append(
                        self._send_dm(
                            p.user_id,
                            f"🧟 <b>{game.day_number}-TUN · INFEKSIYA</b>\n\n"
                            "<i>Zulmatda kimni o'z safingizga tortasiz?</i>",
                            reply_markup=night_targets_kb(game.chat_id, "zombie", z_targets),
                        )
                    )
                continue

            eff_role = p.effective_role_id
            dub_note = (
                f"🎭 <b>Dublyor ({get_role(p.stolen_role_id).label} · 1 tun)</b>\n"
                if (p.role_id == RoleId.DUBLYOR and p.stolen_role_id is not None)
                else ""
            )

            if eff_role in (RoleId.DON, RoleId.MAFIA):
                if game.mode == "para":
                    targets = [t for t in alive if t.user_id != p.user_id and t.user_id != p.partner_id]
                elif game.mode == "clan":
                    targets = [t for t in alive if t.team != p.team]
                elif game.mode == "zombie":
                    targets = [t for t in alive if t.user_id != p.user_id and (t.is_zombie or t.role.faction != Faction.MAFIA)]
                else:
                    targets = [t for t in alive if t.role.faction != Faction.MAFIA]
                has_don = bool(game.alive_by_role(RoleId.DON))
                if eff_role == RoleId.DON:
                    mafia_prompt = (
                        f"{dub_note}🤵🏼‍♂️ <b>{game.day_number}-TUN · DON QARORI (Asosiy)</b>\n\n"
                        "<i>Mafiya oilasida yakuniy zarbani siz tanlaysiz. Bu kecha kim yo'q qilinadi?</i>"
                    )
                elif has_don:
                    mafia_prompt = (
                        f"{dub_note}🤵🏼 <b>{game.day_number}-TUN · TAVSIYA (OVOZ)</b>\n\n"
                        "<i>Kimni o'ldirishni tavsiya qilasiz?\n"
                        "💡 Yakuniy qarorni <b>🤵🏼‍♂️ Don</b> qabul qiladi.</i>"
                    )
                else:
                    mafia_prompt = (
                        f"{dub_note}🌑 <b>{game.day_number}-TUN · BUYRUQ</b>\n\n"
                        "<i>Shahar jim. Kimning nomi qora ro'yxatga tushadi?</i>"
                    )
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        mafia_prompt,
                        reply_markup=night_targets_kb(game.chat_id, "mafia", targets),
                    )
                )
            elif eff_role == RoleId.MANIAC:
                if game.mode == "para":
                    targets = [t for t in alive if t.user_id != p.user_id and t.user_id != p.partner_id]
                elif game.mode == "clan":
                    targets = [t for t in alive if t.team != p.team]
                else:
                    targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🔪 <b>{game.day_number}-TUN · OV BOSHLANDI</b>\n\n"
                        "<i>Zulmat seniki. Bu kecha kimning iziga tushasan?</i>",
                        reply_markup=night_targets_kb(game.chat_id, "maniac", targets),
                    )
                )
            elif eff_role == RoleId.SNIPER and (p.ammo > 0 or p.stolen_role_id == RoleId.SNIPER):
                targets = [t for t in alive if t.user_id != p.user_id]
                ammo_lbl = 1 if p.stolen_role_id == RoleId.SNIPER else p.ammo
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🎯 <b>{game.day_number}-TUN · NISHON</b>  ·  O'q: <b>{ammo_lbl}</b>\n\n"
                        "<i>Bir dona aniq zarba. Kimga o'q uzasiz?</i>",
                        reply_markup=night_targets_kb(game.chat_id, "sniper", targets, allow_skip=True),
                    )
                )
            elif eff_role == RoleId.DOCTOR:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🩺 <b>{game.day_number}-TUN · QUTQARUV</b>\n\n"
                        "<i>Bu kecha kimning hayotini saqlab qolasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "doctor",
                            alive,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.COMMISSAR:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🕵️ <b>{game.day_number}-TUN · TERGOV</b>\n\n"
                        "<i>Shubhalini tekshirasizmi yoki o'q bilan hukm chiqarasizmi?</i>",
                        reply_markup=commissar_mode_kb(game.chat_id),
                    )
                )
            elif eff_role == RoleId.LOVER:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}💃🏼 <b>{game.day_number}-TUN · CHALG'ITISH</b>\n\n"
                        "<i>Bu kecha kimning rejalarini buzasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "lover",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.LAWYER:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}👨🏼‍💼 <b>{game.day_number}-TUN · HIMOYA</b>\n\n"
                        "<i>Kimni Komissar tekshiruvidan yashirasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "lawyer",
                            alive,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.BODYGUARD:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🛡️ <b>{game.day_number}-TUN · SOQCHILIK</b>\n\n"
                        "<i>Kimning hayotini o'z tanangiz bilan to'sasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "bodyguard",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.WIZARD:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🧙🏼‍♂️ <b>{game.day_number}-TUN · SEHR</b>\n\n"
                        "<i>Kimning qalqonini zulmatda yo'q qilasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "wizard",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.DUBLYOR:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🎭 <b>{game.day_number}-TUN · QIYOFADOSH</b>\n\n"
                        "<i>Kimning ishini o'g'irlab, keyingi tun o'rnidan harakat qilasiz?</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "dublyor",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.WATCHER:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}🔎 <b>{game.day_number}-TUN · KUZATUV</b>\n\n"
                        "<i>Kimning uyini kuzatasiz? Unga tunda kimlar kelganini ko'rasiz.</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "watcher",
                            targets,
                            allow_skip=True,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif eff_role == RoleId.ANGEL and not p.angel_revive_used:
                dead_list = [d for d in game.players.values() if not d.alive]
                if dead_list:
                    tasks.append(
                        self._send_dm(
                            p.user_id,
                            f"👼 <b>{game.day_number}-TUN · TIRILTIRISH</b>\n\n"
                            "<i>O'yinda 1 marta halok bo'lgan o'yinchini hayotga qaytara olasiz. "
                            "Kimni tiriltirasiz?</i>",
                            reply_markup=night_targets_kb(
                                game.chat_id,
                                "angel",
                                dead_list,
                                allow_skip=True,
                                show_hero_shield=show_shield,
                                hero_shield_pct=shield_pct,
                            ),
                        )
                    )
                elif show_shield and p.hero is not None:
                    tasks.append(
                        self._send_dm(
                            p.user_id,
                            f"🌑 <b>{game.day_number}-TUN · QALQON</b>\n\n"
                            f"<i>{p.hero.label} (Lv.{p.hero_level}) hushyor. Tungi himoyani yoqasizmi?</i>",
                            reply_markup=night_shield_only_kb(game.chat_id, shield_pct),
                        )
                    )
                else:
                    tasks.append(
                        self._send_dm(
                            p.user_id,
                            f"🌑 <b>{game.day_number}-TUN</b>\n\n"
                            "<i>Bu kecha sizda tungi harakat yo'q. Shaharda tong otishini kuting.</i>",
                            reply_markup=back_to_group_kb(game.group_url()),
                        )
                    )
            elif eff_role == RoleId.JOURNALIST:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"{dub_note}📰 <b>{game.day_number}-TUN · SURISHTIRUV</b>\n\n"
                        "<i>Solishtirish uchun <b>1-o'yinchini</b> tanlang.</i>",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "journ1",
                            targets,
                            allow_skip=True,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif show_shield and p.hero is not None:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌑 <b>{game.day_number}-TUN · QALQON</b>\n\n"
                        f"<i>{p.hero.label} (Lv.{p.hero_level}) hushyor. Tungi himoyani yoqasizmi?</i>",
                        reply_markup=night_shield_only_kb(game.chat_id, shield_pct),
                    )
                )
            else:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌑 <b>{game.day_number}-TUN</b>\n\n"
                        "<i>Bu kecha sizda tungi harakat yo'q. Shaharda tong otishini kuting.</i>",
                        reply_markup=back_to_group_kb(game.group_url()),
                    )
                )
        if tasks:
            await asyncio.gather(*tasks)

    def _select_mafia_strike(self, game: GameState) -> Tuple[Optional[PlayerState], Optional[PlayerState]]:
        """Choose the Mafia striker and target for the night."""
        active_votes: Dict[int, int] = {}
        for uid, tid in game.night.mafia_votes.items():
            p = game.players.get(uid)
            if p and p.alive and not p.blocked_this_night and not (game.mode == "zombie" and p.is_zombie):
                active_votes[uid] = tid

        if not active_votes:
            return None, None

        don = next(
            (p for p in game.alive_by_role(RoleId.DON) if p.user_id in active_votes),
            None,
        )
        if don is not None:
            target = game.players.get(active_votes[don.user_id])
            return (don, target) if target and target.alive else (None, None)

        target_counts = Counter(active_votes.values())
        top_target_id, _ = target_counts.most_common(1)[0]
        target = game.players.get(top_target_id)
        if target is None or not target.alive:
            return None, None

        voters = [game.players[uid] for uid in active_votes]
        striker = max(voters, key=lambda pl: calculate_attack_damage(pl)[0])
        return striker, target

    def _format_combat_report(
        self,
        outcome: CombatOutcome,
        attacker_label: str,
        defender: PlayerState,
    ) -> str:
        if outcome.saved_by_doctor:
            return (
                f"🩺 <b>QUTQARILDI:</b> <b>{defender.mention_html}</b>\n"
                f"<i>{attacker_label} hujum qildi, ammo <b>Doktor</b> hayotini saqlab qoldi.</i>"
            )

        if outcome.saved_by_shield_item:
            return (
                f"🛡️ <b>OMON QOLDI:</b> <b>{defender.mention_html}</b>\n"
                f"<i>{attacker_label} zarba berdi, ammo <b>Himoya buyumi</b> hujumni qaytardi.</i>"
            )

        if outcome.used_medkit and not outcome.killed:
            return (
                f"💊 <b>OMON QOLDI:</b> <b>{defender.mention_html}</b>\n"
                f"<i>{attacker_label} hujum qildi, ammo <b>Dorixona</b> uni o'limdan qutqarib qoldi.</i>"
            )

        # Secondary Hero-only percentage strike on 2nd target (no HP bar)
        if outcome.is_hero_strike:
            hero_tag = (
                f"{outcome.attacker_hero_name} (Lv.{outcome.attacker_hero_level} · {outcome.hero_damage_bonus_pct}%)"
                if outcome.attacker_hero_name
                else attacker_label
            )
            if outcome.killed:
                return (
                    f"👑 <b>GEROY QURBONI:</b> <b>{defender.mention_html}</b> ({defender.role.label})\n"
                    f"<i><b>{hero_tag}</b> qo'shimcha zarbasi bilan uni yo'q qildi.</i>"
                )
            if outcome.saved_by_hero_defense and outcome.defender_hero_name:
                return (
                    f"🛡️ <b>GEROY ZARBASI QAYTARILDI:</b> <b>{defender.mention_html}</b>\n"
                    f"<i><b>{hero_tag}</b> hujum qildi, ammo <b>{outcome.defender_hero_name}</b> "
                    f"(Lv.{outcome.defender_hero_level}) qalqoni uni saqlab qoldi.</i>"
                )
            return (
                f"👑 <b>GEROY ZARBASI QAYTARILDI:</b> <b>{defender.mention_html}</b>\n"
                f"<i><b>{hero_tag}</b> qo'shimcha zarbasi nishonga tegmadi — omon qoldi.</i>"
            )

        # Primary character attack (1-shot kill unless blocked by Hero shield)
        if outcome.saved_by_hero_defense and outcome.defender_hero_name:
            return (
                f"🛡️ <b>OMON QOLDI:</b> <b>{defender.mention_html}</b>\n"
                f"<i>{attacker_label} hujum qildi, ammo <b>{outcome.defender_hero_name}</b> "
                f"(Lv.{outcome.defender_hero_level}, {outcome.defense_pct}%) qalqoni zarbani to'sdi.</i>"
            )

        if outcome.killed:
            return (
                f"🔪 <b>QURBON:</b> <b>{defender.mention_html}</b> ({defender.role.label})\n"
                f"<i>{attacker_label} qorong'ida iz qoldirmay ishni yakunladi.</i>"
            )

        return f"🛡️ <b>{defender.mention_html}</b> hujumdan omon qoldi."

    def _apply_para_linked_deaths(self, game: GameState) -> List[str]:
        """In Para mode, whenever one partner dies, the other automatically dies too."""
        if game.mode != "para":
            return []
        notes: List[str] = []
        changed = True
        while changed:
            changed = False
            for p in list(game.players.values()):
                if not p.alive and p.partner_id is not None:
                    partner = game.players.get(p.partner_id)
                    if partner is not None and partner.alive:
                        partner.alive = False
                        partner.hp = 0
                        changed = True
                        notes.append(
                            f"💔 {partner.mention_html} ({partner.role.label}) "
                            f"jufti {p.mention_html} halok bo'lgani uchun avtomatik vafot etdi!"
                        )
        return notes

    async def _promote_sergeant_if_needed(self, game: GameState) -> None:
        """If no Commissar is alive and an alive Sergeant exists, promote Sergeant -> Commissar."""
        if game.mode == "zombie":
            return
        if game.alive_by_role(RoleId.COMMISSAR):
            return
        sergeants = game.alive_by_role(RoleId.SERGEANT)
        if not sergeants:
            return
        promoted = sergeants[0]
        promoted.role_id = RoleId.COMMISSAR
        await self._send_dm(
            promoted.user_id,
            "🕵🏼‍♂️ <b>LAVOZIM KO'TARILDI!</b>\n\n"
            "Komissar halok bo'ldi — endi siz yangi <b>🕵🏼‍♂️ Komissarsiz</b>!\n"
            "Keyingi tundanoq tekshirish yoki otish huquqiga egasiz.",
        )
        await self._send_group(
            game.chat_id,
            "👮‍♂️ <b>SHAHAR YANGILIGI:</b>\n"
            "<i>Serjant halok bo'lgan Komissarning o'rnini egalladi!</i>",
        )

    async def roll_night_event(
        self,
        game: GameState,
        *,
        force_event: Optional[str] = None,
    ) -> Optional[str]:
        """Possibly trigger a Random Night Event (Night 2+, 35% chance) and return group banner text."""
        game.current_night_event = None
        if force_event is not None:
            if force_event not in NIGHT_EVENTS:
                return None
            chosen = force_event
        else:
            if not game.random_events or game.day_number < 2:
                return None
            if random.random() >= 0.35:
                return None
            chosen = random.choice(list(NIGHT_EVENTS.keys()))

        game.current_night_event = chosen
        title, desc = NIGHT_EVENTS[chosen]
        if chosen == "airdrop":
            alive = game.alive_players()
            if alive:
                lucky = random.choice(alive)
                lucky.items["shield"] = lucky.items.get("shield", 0) + 1
                await self._send_dm(
                    lucky.user_id,
                    "🎁 <b>SIRLI TUSHUM!</b>\n\n"
                    "Omadingiz kuldi! Ushbu o'yin uchun bepul <b>🛡️ Himoya</b> oldingiz "
                    "(hujum bo'lsa avtomatik ishlaydi).",
                )
        return f"{title}\n<i>{desc}</i>"

    async def resolve_night(self, game: GameState) -> List[str]:
        """Resolve all submitted night actions and return separate morning event messages."""
        reports: List[str] = []
        visitors_by_target: Dict[int, List[PlayerState]] = {}

        def _record_visit(visitor: PlayerState, target_uid: Optional[int]) -> None:
            if target_uid is None or visitor.user_id == target_uid:
                return
            lst = visitors_by_target.setdefault(target_uid, [])
            if all(v.user_id != visitor.user_id for v in lst):
                lst.append(visitor)

        # Track Dublyors who entered this night acting on a previously stolen role (expires after 1 night)
        dublyors_acting_tonight = [
            p for p in game.players.values()
            if p.role_id == RoleId.DUBLYOR and p.stolen_role_id is not None
        ]
        pending_dublyor_steals: List[Tuple[PlayerState, RoleId]] = []

        # 1. Lover blocks target
        for p in game.players.values():
            p.cursed_this_night = False

        lovers = game.alive_by_role(RoleId.LOVER)
        if lovers and game.night.lover_target is not None:
            blocked_target = game.players.get(game.night.lover_target)
            if blocked_target and blocked_target.alive:
                lovers[0].last_night_target = blocked_target.user_id
                _record_visit(lovers[0], blocked_target.user_id)
                blocked_target.blocked_this_night = True
                await self._send_dm(
                    blocked_target.user_id,
                    "💃🏼 Bu kecha sizni Mashuqa chalg'itdi — harakatingiz amalga oshmadi.",
                )

        # 1a. Dublyor steals target's job (blocks target tonight, performs target's role for 1 night tomorrow)
        dublyors = game.alive_by_role(RoleId.DUBLYOR)
        if dublyors and not dublyors[0].blocked_this_night and game.night.dublyor_target is not None:
            dub = dublyors[0]
            t_target = game.players.get(game.night.dublyor_target)
            if t_target and t_target.alive:
                dub.last_night_target = t_target.user_id
                _record_visit(dub, t_target.user_id)
                t_target.blocked_this_night = True
                await self._send_dm(
                    t_target.user_id,
                    "🎭 Bu kecha <b>Dublyor</b> sizning ishingizni o'g'irladi — harakatingiz amalga oshmadi!",
                )
                if t_target.role_id in ACTIONABLE_STEAL_ROLES:
                    pending_dublyor_steals.append((dub, t_target.role_id))
                    await self._send_dm(
                        dub.user_id,
                        f"🎭 <b>Dublyor!</b> Siz {t_target.full_name} ning ishini (<b>{t_target.role.label}</b>) o'g'irladingiz!\n"
                        "Keyingi tunda <b>1 tun</b> uning o'rnidan shu rol ishini bajarasiz!",
                    )
                else:
                    await self._send_dm(
                        dub.user_id,
                        f"🎭 <b>Dublyor!</b> {t_target.full_name} ning roli: <b>{t_target.role.label}</b> "
                        "(tungi harakati yo'q — keyingi tunda boshqasini tanlashingiz mumkin).",
                    )

        # 1b. Wizard curses target (disables hero shield & fools Commissar into seeing Mafia)
        wizards = game.alive_by_role(RoleId.WIZARD)
        wizard_cursed_id: Optional[int] = None
        if wizards and not wizards[0].blocked_this_night and game.night.wizard_target is not None:
            w_target = game.players.get(game.night.wizard_target)
            if w_target and w_target.alive:
                _record_visit(wizards[0], w_target.user_id)
                w_target.cursed_this_night = True
                wizard_cursed_id = w_target.user_id

        # 1c. Bodyguard protects target (intercepts incoming attacks onto himself)
        bodyguards = game.alive_by_role(RoleId.BODYGUARD)
        active_bodyguard: Optional[PlayerState] = None
        guarded_id: Optional[int] = None
        if bodyguards and not bodyguards[0].blocked_this_night and game.night.bodyguard_target is not None:
            bg_target = game.players.get(game.night.bodyguard_target)
            if bg_target and bg_target.alive and bg_target.user_id != bodyguards[0].user_id:
                active_bodyguard = bodyguards[0]
                active_bodyguard.last_night_target = bg_target.user_id
                _record_visit(active_bodyguard, bg_target.user_id)
                guarded_id = bg_target.user_id

        # 2. Lawyer protects from Commissar
        lawyer_protected_id: Optional[int] = None
        lawyers = game.alive_by_role(RoleId.LAWYER)
        if lawyers and not lawyers[0].blocked_this_night and game.night.lawyer_target is not None:
            lawyer_protected_id = game.night.lawyer_target
            _record_visit(lawyers[0], lawyer_protected_id)

        # 2b. Journalist compares two players' factions (blocked by Fog event)
        is_fog = game.current_night_event == "fog"
        event_bonus_pct = 15 if game.current_night_event == "full_moon" else 0
        journalists = game.alive_by_role(RoleId.JOURNALIST)
        if (
            journalists
            and not journalists[0].blocked_this_night
            and game.night.journalist_first is not None
            and game.night.journalist_second is not None
        ):
            journ = journalists[0]
            if is_fog:
                await self._send_dm(
                    journ.user_id,
                    "🌫️ <b>Qalin tuman!</b> Bu kecha surishtiruv natijasi ko'rinmadi.",
                )
            else:
                p1 = game.players.get(game.night.journalist_first)
                p2 = game.players.get(game.night.journalist_second)
                if p1 and p2 and p1.alive and p2.alive and p1.user_id != p2.user_id:
                    def _perceived_faction(pl: PlayerState) -> Faction:
                        if pl.user_id == lawyer_protected_id:
                            return Faction.PEACEFUL
                        if pl.user_id == wizard_cursed_id:
                            return Faction.MAFIA
                        return pl.role.faction

                    same = _perceived_faction(p1) == _perceived_faction(p2)
                    verdict = "✅ <b>BIR JAMOADA!</b>" if same else "⚡ <b>HAR XIL JAMOADA!</b>"
                    await self._send_dm(
                        journ.user_id,
                        f"📰 <b>Jurnalist tekshiruvi:</b>\n{p1.full_name} va {p2.full_name} — {verdict}",
                    )

        # 3. Doctor heals
        doctor_healed_id: Optional[int] = None
        doctors = [d for d in game.alive_by_role(RoleId.DOCTOR) if not d.blocked_this_night]
        if doctors and game.night.doctor_target is not None:
            doc_target = game.players.get(game.night.doctor_target)
            if doc_target and doc_target.alive:
                doctor_healed_id = doc_target.user_id
                doctors[0].last_night_target = doc_target.user_id
                _record_visit(doctors[0], doc_target.user_id)

        # 4. Commissar — Investigate OR Shoot
        commissar_shoot_pair: Optional[Tuple[PlayerState, PlayerState]] = None
        commissars = [c for c in game.alive_by_role(RoleId.COMMISSAR) if not c.blocked_this_night]
        if commissars and game.night.commissar_target is not None:
            comm = next((c for c in commissars if c.user_id in game.night.acted_users), commissars[0])
            target = game.players.get(game.night.commissar_target)
            if target and target.alive:
                _record_visit(comm, target.user_id)
                if game.night.commissar_mode == "shoot":
                    commissar_shoot_pair = (comm, target)
                elif is_fog:
                    await self._send_dm(
                        comm.user_id,
                        "🌫️ <b>Qalin tuman!</b> Bu kecha tekshiruv natijasi ko'rinmadi.",
                    )
                else:
                    used_fake_docs = False
                    if target.user_id != lawyer_protected_id and target.role.faction != Faction.PEACEFUL:
                        if target.has_item("fake_docs"):
                            target.use_item_local("fake_docs")
                            await self.db.consume_item(target.user_id, "fake_docs")
                            used_fake_docs = True

                    if target.user_id == lawyer_protected_id or used_fake_docs:
                        verdict = "👨🏼 Tinch aholi"
                    elif target.user_id == wizard_cursed_id:
                        verdict = "🤵🏼‍♂️ Mafiya (sehrlangan!)"
                    elif target.role.faction == Faction.MAFIA:
                        verdict = f"🤵🏼‍♂️ Mafiya ({target.role.label})"
                    elif target.role_id == RoleId.MANIAC:
                        verdict = "🔪 Manyak"
                    else:
                        verdict = "👨🏼 Tinch aholi"

                    check_msg = f"🔍 <b>Tekshiruv natijasi:</b>\n{target.full_name} — <b>{verdict}</b>"
                    await self._send_dm(comm.user_id, check_msg)
                    # Sergeant also receives Commissar's check result!
                    for sgt in game.alive_by_role(RoleId.SERGEANT):
                        if sgt.user_id != comm.user_id:
                            await self._send_dm(
                                sgt.user_id,
                                f"👮‍♂️ <b>Komissar hisoboti:</b>\n{target.full_name} — <b>{verdict}</b>",
                            )

        # 5. Collect attacks: Mafia, Maniac, Sniper, Commissar (if shooting)
        attack_queue: List[Tuple[PlayerState, PlayerState, str]] = []

        mafia_striker, mafia_target = self._select_mafia_strike(game)
        if mafia_striker and mafia_target:
            _record_visit(mafia_striker, mafia_target.user_id)
            attack_queue.append((mafia_striker, mafia_target, "🤵🏼‍♂️ Mafiya"))

        maniacs = [m for m in game.alive_by_role(RoleId.MANIAC) if not m.blocked_this_night]
        if maniacs and game.night.maniac_target is not None:
            maniac_actor = next((m for m in maniacs if m.user_id in game.night.acted_users), maniacs[0])
            m_target = game.players.get(game.night.maniac_target)
            if m_target and m_target.alive:
                _record_visit(maniac_actor, m_target.user_id)
                attack_queue.append((maniac_actor, m_target, "🔪 Manyak"))

        snipers = [
            s for s in game.alive_by_role(RoleId.SNIPER)
            if not s.blocked_this_night and (s.ammo > 0 or s.stolen_role_id == RoleId.SNIPER)
        ]
        if snipers and game.night.sniper_target is not None:
            sniper_actor = next((s for s in snipers if s.user_id in game.night.acted_users), snipers[0])
            s_target = game.players.get(game.night.sniper_target)
            if s_target and s_target.alive:
                if sniper_actor.stolen_role_id != RoleId.SNIPER:
                    sniper_actor.ammo -= 1
                _record_visit(sniper_actor, s_target.user_id)
                attack_queue.append((sniper_actor, s_target, "🎯 Snayper"))

        if commissar_shoot_pair is not None:
            attack_queue.append((commissar_shoot_pair[0], commissar_shoot_pair[1], "🕵🏼‍♂️ Komissar"))

        attacked_ids = set()
        for attacker, defender, label in attack_queue:
            if not defender.alive:
                continue

            actual_defender = defender
            intercept_note = ""
            if (
                guarded_id is not None
                and defender.user_id == guarded_id
                and active_bodyguard is not None
                and active_bodyguard.alive
            ):
                actual_defender = active_bodyguard
                intercept_note = (
                    f"🛡️ <b>Qorovul</b> {active_bodyguard.mention_html} "
                    f"{defender.mention_html} ni o'z tanasi bilan himoya qildi!\n"
                )

            attacked_ids.add(actual_defender.user_id)
            outcome = resolve_attack(
                attacker,
                actual_defender,
                is_healed_by_doctor=(actual_defender.user_id == doctor_healed_id),
                event_bonus_pct=event_bonus_pct,
            )
            if outcome.consumed_super_shield:
                await self.db.consume_item(actual_defender.user_id, "super_shield")
            elif outcome.saved_by_shield_item and "shield" in actual_defender.used_items:
                await self.db.consume_item(actual_defender.user_id, "shield")
            if outcome.used_medkit:
                await self.db.consume_item(actual_defender.user_id, "medkit")

            reports.append(intercept_note + self._format_combat_report(outcome, label, actual_defender))

        # 5b. Secondary Hero-only percentage strikes (2nd target chosen by Hero-owning damage roles)
        for attacker_uid, target_uid in game.night.hero_strikes.items():
            h_attacker = game.players.get(attacker_uid)
            h_defender = game.players.get(target_uid)
            if (
                h_attacker is None
                or not h_attacker.alive
                or h_attacker.blocked_this_night
                or h_attacker.hero is None
                or h_defender is None
                or not h_defender.alive
            ):
                continue

            actual_def = h_defender
            bg_note = ""
            if (
                guarded_id is not None
                and h_defender.user_id == guarded_id
                and active_bodyguard is not None
                and active_bodyguard.alive
                and active_bodyguard.user_id != h_attacker.user_id
            ):
                actual_def = active_bodyguard
                bg_note = f"🛡️ <b>Qorovul</b> {h_defender.mention_html} ni geroy zarbasidan to'sib qoldi!\n"

            _record_visit(h_attacker, h_defender.user_id)
            attacked_ids.add(actual_def.user_id)
            h_outcome = resolve_hero_strike(
                h_attacker,
                actual_def,
                is_healed_by_doctor=(actual_def.user_id == doctor_healed_id),
                event_bonus_pct=event_bonus_pct,
            )
            if h_outcome.consumed_super_shield:
                await self.db.consume_item(actual_def.user_id, "super_shield")
            elif h_outcome.saved_by_shield_item and "shield" in actual_def.used_items:
                await self.db.consume_item(actual_def.user_id, "shield")
            if h_outcome.used_medkit:
                await self.db.consume_item(actual_def.user_id, "medkit")

            reports.append(bg_note + self._format_combat_report(h_outcome, h_attacker.hero.label, actual_def))

        # 6. Zombie mode: Zombies bite target (infect non-immune; kill Don/Maniac instead of infecting)
        if game.mode == "zombie" and game.night.zombie_votes:
            active_z_votes = {
                uid: tid
                for uid, tid in game.night.zombie_votes.items()
                if uid in game.players
                and game.players[uid].alive
                and game.players[uid].is_zombie
                and not game.players[uid].blocked_this_night
            }
            if active_z_votes:
                top_tid, _ = Counter(active_z_votes.values()).most_common(1)[0]
                z_target = game.players.get(top_tid)
                if z_target and z_target.alive and not z_target.is_zombie:
                    attacked_ids.add(z_target.user_id)
                    if z_target.user_id == doctor_healed_id:
                        reports.append(
                            f"👨🏼‍⚕️ {z_target.mention_html} ga 🧟 Zombilar hujum qildi, "
                            "ammo <b>Doktor</b> uni qutqarib qoldi!"
                        )
                    elif z_target.role_id in (RoleId.DON, RoleId.MANIAC):
                        # Don and Maniac (Qotil) CANNOT become zombies!
                        z_striker = game.players[next(iter(active_z_votes.keys()))]
                        virtual_zombie = PlayerState(
                            user_id=z_striker.user_id,
                            full_name=z_striker.full_name,
                            role_id=RoleId.MANIAC,
                        )
                        outcome = resolve_attack(
                            virtual_zombie,
                            z_target,
                            is_healed_by_doctor=False,
                        )
                        if outcome.consumed_super_shield:
                            await self.db.consume_item(z_target.user_id, "super_shield")
                        elif outcome.saved_by_shield_item and "shield" in z_target.used_items:
                            await self.db.consume_item(z_target.user_id, "shield")
                        if outcome.used_medkit:
                            await self.db.consume_item(z_target.user_id, "medkit")
                        if outcome.killed:
                            reports.append(
                                f"💀 {z_target.mention_html} ({z_target.role.label}) "
                                "zombi bo'lishga qarshilik qildi va 🧟 Zombilar qo'lidan halok bo'ldi!"
                            )
                        else:
                            reports.append(
                                f"🛡️ {z_target.mention_html} 🧟 Zombi hujumidan omon qoldi (zombi bo'lmadi)!"
                            )
                    else:
                        if z_target.super_shield_charges > 0:
                            z_target.super_shield_charges -= 1
                            await self.db.consume_item(z_target.user_id, "super_shield")
                            reports.append(
                                f"🛡️ {z_target.mention_html} ni <b>Super Himoya</b> zombi tishlashidan saqlab qoldi!"
                            )
                        elif z_target.has_item("shield"):
                            z_target.use_item_local("shield")
                            await self.db.consume_item(z_target.user_id, "shield")
                            reports.append(
                                f"🛡️ {z_target.mention_html} ni <b>Himoya buyumi</b> zombi tishlashidan saqlab qoldi!"
                            )
                        else:
                            z_target.is_zombie = True
                            await self._send_dm(
                                z_target.user_id,
                                "🧟 <b>Siz ZOMBIGA aylandingiz!</b>\n"
                                "Endi har kecha tirik insonlarni tishlab zombiga aylantiring!",
                            )
                            reports.append(
                                f"🧟 {z_target.mention_html} zombi tomonidan tishlandi va <b>ZOMBI</b>ga aylandi!"
                            )

        # 6b. Angel (Farishta) resurrection (once per game)
        angels = [a for a in game.alive_by_role(RoleId.ANGEL) if not a.blocked_this_night and not a.angel_revive_used]
        if angels and game.night.angel_target is not None:
            revived = game.players.get(game.night.angel_target)
            if revived is not None and not revived.alive:
                angels[0].angel_revive_used = True
                revived.alive = True
                revived.hp = revived.max_hp
                await self._send_dm(
                    revived.user_id,
                    "👼 <b>MOG'JIZA!</b>\n\n"
                    "<b>Farishta</b> sizni hayotga qaytardi! Endi yana o'yindasiz.",
                )
                reports.append(
                    f"👼 <b>TIRILISH:</b> <b>{revived.mention_html}</b>\n"
                    "<i>Farishta uni zulmatdan qutqarib, hayotga qaytardi!</i>"
                )

        # 6c. Watcher (Kuzatuvchi) report: who visited the watched player tonight (blocked by Fog)
        watchers = [w for w in game.alive_by_role(RoleId.WATCHER) if not w.blocked_this_night]
        if watchers and game.night.watcher_target is not None:
            watcher = watchers[0]
            watched = game.players.get(game.night.watcher_target)
            if watched is not None:
                watcher.last_night_target = watched.user_id
                if is_fog:
                    w_report = (
                        f"🌫️ <b>Qalin tuman!</b> ({escape(watched.full_name)})\n"
                        "<i>Tumanda kim kelganini ko'rib bo'lmadi.</i>"
                    )
                else:
                    visitors = [
                        v for v in visitors_by_target.get(watched.user_id, [])
                        if v.user_id != watcher.user_id
                    ]
                    if visitors:
                        v_names = ", ".join(f"<b>{escape(v.full_name)}</b>" for v in visitors)
                        w_report = (
                            f"🔎 <b>Kuzatuv natijasi ({escape(watched.full_name)}):</b>\n"
                            f"Bu kecha uning oldiga kelganlar: {v_names}"
                        )
                    else:
                        w_report = (
                            f"🔎 <b>Kuzatuv natijasi ({escape(watched.full_name)}):</b>\n"
                            "<i>Bu kecha uning oldiga hech kim kelmadi.</i>"
                        )
                await self._send_dm(watcher.user_id, w_report)

        # Para mode: linked partner deaths after night kills
        reports.extend(self._apply_para_linked_deaths(game))

        # Promote Sergeant to Commissar if Commissar died tonight
        await self._promote_sergeant_if_needed(game)

        # Expire Dublyor stolen role after performing it for 1 night, then apply tonight's new steals for tomorrow
        for dp in dublyors_acting_tonight:
            dp.stolen_role_id = None
        for dub, stolen_rid in pending_dublyor_steals:
            dub.stolen_role_id = stolen_rid

        if not reports:
            reports.append(
                "🕊️ <b>TUN TINCH O'TDI</b>\n"
                "<i>Tongda hech kim yo'qolmadi. Soyalar jim qoldi.</i>"
            )

        game.night.clear()
        return reports

    async def _run_day_voting(self, game: GameState) -> Optional[str]:
        """Run voting + lynch confirmation with phase-isolated events."""
        game.day_votes.clear()
        vote_event = game.begin_phase(GamePhase.VOTING)

        alive = game.alive_players()
        _, _, vote_dur, lynch_dur = self._phase_durations(game)
        blackout_note = (
            "\n⚡ <i>Chiroq o'chgan — ovozlar yashirin hisoblanadi!</i>"
            if game.current_night_event == "blackout"
            else ""
        )
        await self._send_group(
            game.chat_id,
            "🗳️ <b>OVOZ BERISH BOSHLANDI</b>\n\n"
            f"<i>Shubhalini bot lichkasida belgilang. Har bir ovoz hal qiluvchi.</i>{blackout_note}\n\n"
            f"⏳ <b>Vaqt: {vote_dur}s</b>",
            reply_markup=go_to_bot_kb(self.bot_username, text="🗳️ Ovoz berish"),
        )

        await asyncio.gather(
            *(
                self._send_dm(
                    p.user_id,
                    f"🗳️ <b>{game.day_number}-kun · Ovoz berish</b>\nKimni osishga nomzod qilasiz?",
                    reply_markup=vote_targets_kb(
                        game.chat_id,
                        [t for t in alive if t.user_id != p.user_id],
                        day_number=game.day_number,
                    ),
                )
                for p in alive
            )
        )

        await self._wait_event(vote_event, vote_dur)

        # AFK tracker: eliminate players who didn't vote for 2 consecutive days
        for p in list(game.alive_players()):
            if p.user_id in game.day_votes:
                p.afk_strikes = 0
            else:
                p.afk_strikes += 1
                if p.afk_strikes >= 2:
                    p.alive = False
                    p.hp = 0
                    await self._send_group(
                        game.chat_id,
                        f"💤 {p.mention_html} ({p.role.label}) faol bo'lmagani uchun o'yindan chiqarildi.",
                    )
                    for ln in self._apply_para_linked_deaths(game):
                        await self._send_group(game.chat_id, ln)

        counts: Counter = Counter()
        for voter_uid, tid in game.day_votes.items():
            if tid != 0:
                voter_p = game.players.get(voter_uid)
                weight = 2 if (voter_p is not None and voter_p.role_id == RoleId.MAYOR) else 1
                counts[tid] += weight
        if not counts:
            await self._send_group(game.chat_id, "🤷 Hech kim ovoz bermadi. Bugun hech kim osilmadi.")
            return None

        top = counts.most_common(2)
        if len(top) >= 2 and top[0][1] == top[1][1]:
            await self._send_group(
                game.chat_id,
                "⚖️ Ovozlar teng keldi. Bugun hech kim osilmadi.",
            )
            return None

        candidate_id, vote_num = top[0]
        candidate = game.players.get(candidate_id)
        if candidate is None or not candidate.alive:
            return None

        # Lynch confirmation in group with brand-new phase event
        game.lynch_candidate_id = candidate_id
        game.lynch_votes.clear()
        game.lynch_message_id = None
        game.judge_vetoed_today = False
        lynch_event = game.begin_phase(GamePhase.LYNCH)

        lynch_msg = await self._send_group(
            game.chat_id,
            "⚖️ <b>SHAHAR HUKMI</b>\n\n"
            f"👤 Nomzod: <b>{candidate.mention_html}</b>  ·  <b>{vote_num} ovoz</b>\n"
            "<i>Shahar uning taqdirini hal qilmoqda. Osilsinmi?</i>\n\n"
            f"⏳ <b>Vaqt: {lynch_dur}s</b>",
            reply_markup=lynch_kb(game.chat_id, 0, 0, day_number=game.day_number),
        )
        if lynch_msg is not None:
            game.lynch_message_id = lynch_msg.message_id

        # Prompt alive Judge (Sudya) privately with once-per-game Veto button
        judges = [
            j for j in game.alive_by_role(RoleId.JUDGE)
            if not j.judge_veto_used and j.user_id != candidate_id
        ]
        for j in judges:
            await self._send_dm(
                j.user_id,
                "⚖️ <b>SUDYA VETO HUQUQI</b>\n\n"
                f"Shahar <b>{escape(candidate.full_name)}</b> ni osish bo'yicha ovoz bermoqda.\n"
                "O'yinda 1 marta bu hukmni bekor qila olasiz!",
                reply_markup=judge_veto_kb(game.chat_id, day_number=game.day_number),
            )

        await self._wait_event(lynch_event, lynch_dur)
        await self._clear_reply_markup(game.chat_id, game.lynch_message_id)

        if game.judge_vetoed_today:
            veto_msg = (
                "⚖️ <b>SUDYA VETO QO'YDI!</b>\n"
                f"<i>Sudya o'z vakolatidan foydalanib, {candidate.mention_html} ning "
                "osilish hukmini bekor qildi!</i>"
            )
            await self._send_group(game.chat_id, veto_msg)
            return None

        yes_voters = [uid for uid, hang in game.lynch_votes.items() if hang]
        yes_weight = sum(
            2 if (game.players.get(uid) and game.players[uid].role_id == RoleId.MAYOR) else 1
            for uid in yes_voters
        )
        no_count = sum(
            2 if (game.players.get(uid) and game.players[uid].role_id == RoleId.MAYOR) else 1
            for uid, hang in game.lynch_votes.items()
            if not hang
        )

        if yes_weight > no_count:
            candidate.alive = False
            candidate.hp = 0
            msg = (
                f"🪢 {candidate.mention_html} <b>osildi!</b>\n"
                f"🎭 Roli: <b>{candidate.role.label}</b> · <i>{candidate.role.faction_label}</i>"
            )

            # Suicide (Joker) exits the game when lynched, and shares victory at the end!
            if candidate.role_id == RoleId.SUICIDE:
                game.suicide_winner_id = candidate.user_id
                msg += (
                    "\n\n🃏 <b>Suidsid o'z maqsadiga erishdi!</b> "
                    "O'yindan chiqdi va o'yin oxirida g'oliblar orasida bo'ladi."
                )

            if candidate.role_id == RoleId.KAMIKAZE and yes_voters:
                alive_yes = [
                    game.players[uid]
                    for uid in yes_voters
                    if uid in game.players and game.players[uid].alive
                ]
                if alive_yes:
                    victim = random.choice(alive_yes)
                    outcome = resolve_attack(candidate, victim)
                    if outcome.consumed_super_shield:
                        await self.db.consume_item(victim.user_id, "super_shield")
                    elif outcome.saved_by_shield_item and "shield" in victim.used_items:
                        await self.db.consume_item(victim.user_id, "shield")
                    if outcome.used_medkit:
                        await self.db.consume_item(victim.user_id, "medkit")
                    msg += "\n\n💣 <b>KAMIKADZE PORTLADI!</b>\n" + self._format_combat_report(
                        outcome, "💣 Kamikadze", victim
                    )

            linked_notes = self._apply_para_linked_deaths(game)
            if linked_notes:
                msg += "\n\n" + "\n".join(linked_notes)

            await self._send_group(game.chat_id, msg)
            await self._promote_sergeant_if_needed(game)
            return msg

        await self._send_group(
            game.chat_id,
            f"🕊️ {candidate.mention_html} oqlandi (👍 {yes_weight} / 👎 {no_count}).",
        )
        return None

    async def _finish_game(self, game: GameState, winner_side: str) -> None:
        game.phase = GamePhase.FINISHED
        game.last_will_deadlines.clear()

        winner_labels = {
            "peaceful": "👨🏼 Tinch aholi",
            "mafia": "🤵🏼‍♂️ Mafiya",
            "maniac": "🔪 Manyak",
            "suicide": "🃏 Suidsid",
            "zombies": "🧟 Zombilar",
            "humans": "👨🏼 Insonlar",
            "pair": "💞 G'olib juftlik",
            "clan_red": "🔴 Qizil klan",
            "clan_blue": "🔵 Ko'k klan",
            "draw": "🤝 Durrang",
        }
        winner_title = winner_labels.get(winner_side, "")

        winners_lines: List[str] = []
        losers_lines: List[str] = []
        batch_payload: List[Dict[str, Any]] = []
        player_dm_meta: List[Tuple[PlayerState, bool, int, int]] = []
        is_double_event = game.double_event or await self.db.is_double_event()
        gs_cur = await self.db.get_group_settings(game.chat_id)
        is_group_vip = bool(getattr(gs_cur, "is_vip", False))

        for p in game.players.values():
            # Dead players CANNOT win (except lynched Suicide who joins the winners at the end)
            is_lynched_suicide = (
                game.suicide_winner_id is not None and p.user_id == game.suicide_winner_id
            )
            if winner_side == "suicide":
                won = is_lynched_suicide
            else:
                won = is_lynched_suicide or (
                    p.alive
                    and (
                        (winner_side == "peaceful" and p.role.faction == Faction.PEACEFUL)
                        or (winner_side == "mafia" and p.role.faction == Faction.MAFIA)
                        or (winner_side == "maniac" and p.role_id == RoleId.MANIAC)
                        or (winner_side == "zombies" and p.is_zombie)
                        or (winner_side == "humans" and not p.is_zombie)
                        or (winner_side == "pair" and p.alive)
                        or (winner_side == "clan_red" and p.team == "red")
                        or (winner_side == "clan_blue" and p.team == "blue")
                    )
                )
            coin_reward = self.config.win_coin_reward if won else self.config.participation_coin_reward
            olmos_reward = self.config.win_olmos_reward if won else 0
            coin_reward += p.kills * self.config.kill_coin_bonus
            if p.damage_blocked > 0:
                coin_reward += self.config.hero_block_coin_bonus
            if p.is_vip:
                coin_reward = int(round(coin_reward * 1.5))
            if is_group_vip:
                coin_reward *= 2
            if is_double_event:
                coin_reward *= 2
            if p.has_item("double_reward"):
                p.use_item_local("double_reward")
                await self.db.consume_item(p.user_id, "double_reward")
                coin_reward *= 2

            batch_payload.append(
                {
                    "user_id": p.user_id,
                    "full_name": p.full_name,
                    "won": won,
                    "kills": p.kills,
                    "damage_dealt": p.damage_dealt,
                    "damage_blocked": p.damage_blocked,
                    "reward_coin": coin_reward,
                    "reward_olmos": olmos_reward,
                    "hero_id": p.hero.id if p.hero is not None else None,
                    "role_id": p.role_id.value,
                }
            )
            player_dm_meta.append((p, won, coin_reward, olmos_reward))

            role_disp = "🧟 Zombi" if (game.mode == "zombie" and p.is_zombie) else p.role.label
            if game.mode == "clan" and p.team:
                team_dot = "🔴" if p.team == "red" else "🔵"
                role_disp = f"{team_dot} {role_disp}"
            if won:
                winners_lines.append(f"    ▪ <b>{p.mention_html}</b> — {role_disp}")
            else:
                name_disp = f"<s>{escape(p.full_name)}</s>" if not p.alive else p.mention_html
                losers_lines.append(f"    ▪ {name_disp} — {role_disp}")

        rating_map: Dict[int, Tuple[int, int, Optional[League]]] = {}
        balances_map, ref_notifications, hero_xp_map = await self.db.finish_game_batch(
            game.chat_id,
            batch_payload,
            rating_out=rating_map,
        )
        await self.db.finalize_expired_clan_wars()
        group_bonus = await self.db.record_group_match_and_bonus(
            game.chat_id,
            getattr(gs_cur, "chat_title", ""),
            len(batch_payload),
        )

        dm_payloads: List[Tuple[int, str]] = []
        for p, won, coin_reward, olmos_reward in player_dm_meta:
            # Build personal DM reward message (never shown in group)
            death_note = ""
            if winner_side == "draw":
                dm_title = "🤝 <b>Durrang!</b>"
            elif won:
                dm_title = "🏆 <b>Tabriklaymiz — g'alaba!</b>"
            else:
                dm_title = "💔 <b>O'yin tugadi — mag'lubiyat</b>"
                if not p.alive:
                    death_note = "\n<i>O'yin davomida halok bo'lganingiz uchun g'alaba hisoblanmadi.</i>"

            reward_lines = [f"💵 Xon Coin: <b>+{coin_reward:,}</b>"]
            if olmos_reward > 0:
                reward_lines.append(f"💎 Olmos: <b>+{olmos_reward:,}</b>")

            hero_xp_info = hero_xp_map.get(p.user_id)
            if hero_xp_info is not None and p.hero is not None:
                xp_g, new_lvl, new_xp, next_req, leveled = hero_xp_info
                if leveled:
                    reward_lines.append(
                        f"👑 {p.hero.label}: <b>+{xp_g} XP</b> → ⬆️ <b>Lv.{new_lvl}!</b>"
                    )
                elif next_req is not None:
                    reward_lines.append(
                        f"👑 {p.hero.label}: <b>+{xp_g} XP</b> <i>({new_xp}/{next_req})</i>"
                    )
                else:
                    reward_lines.append(f"👑 {p.hero.label}: <b>MAX Lv.{new_lvl}</b>")

            r_info = rating_map.get(p.user_id)
            if r_info is not None:
                new_r, delta_r, promo_lg = r_info
                lg = get_league_for_rating(new_r)
                reward_lines.append(f"{lg.emoji} Reyting: <b>{new_r}</b> ({delta_r:+d}) · <i>{lg.name}</i>")
                if promo_lg is not None:
                    reward_lines.append(
                        f"🎉 <b>YANGI LIGA: {promo_lg.label}!</b> (+{promo_lg.promo_coin:,} 💵 · +{promo_lg.promo_olmos} 💎)"
                    )

            balance_line = ""
            bal = balances_map.get(p.user_id)
            if bal is not None:
                balance_line = (
                    f"\n\n💳 Balansingiz: <b>{bal[0]:,} 💵</b>  ·  "
                    f"<b>{bal[1]:,} 💎</b>"
                )

            dm_text = (
                f"{dm_title}{death_note}\n\n"
                f"🎭 Rolingiz: <b>{p.role.label}</b>\n"
                + "\n".join(reward_lines)
               
                + balance_line
            )
            dm_payloads.append((p.user_id, dm_text))

        group_lines: List[str] = ["🏁 <b>O'yin tugadi!</b>"]
        if winner_side == "draw":
            group_lines.append("🤝 Natija: <b>Durrang</b>")
        elif winner_title:
            group_lines.append(f"🏆 G'olib: <b>{winner_title}</b>")

        if winners_lines:
            group_lines.append("")
            group_lines.append("<b>G'oliblar:</b>")
            group_lines.extend(winners_lines)
        if losers_lines:
            group_lines.append("")
            label_other = "<b>Ishtirokchilar:</b>" if winner_side == "draw" else "<b>Boshqa ishtirokchilar:</b>"
            group_lines.append(label_other)
            group_lines.extend(losers_lines)

        elapsed_s = (time.monotonic() - game.started_at) if game.started_at is not None else 0.0
        dur_str = format_game_duration(elapsed_s)

        # Fun end-of-game viral nominations
        awards: List[str] = []
        players_all = list(game.players.values())
        top_killer = max(players_all, key=lambda pl: (pl.kills, pl.damage_dealt), default=None)
        if top_killer is not None and top_killer.kills > 0:
            awards.append(f"⚔️ Eng xavfli hujumchi: <b>{escape(top_killer.full_name)}</b> ({top_killer.kills})")
        top_saver = max(players_all, key=lambda pl: pl.damage_blocked, default=None)
        if top_saver is not None and top_saver.damage_blocked > 0:
            awards.append(f"🛡️ Shahar qutqaruvchisi: <b>{escape(top_saver.full_name)}</b>")
        first_fallen = next((pl for pl in players_all if not pl.alive), None)
        if first_fallen is not None and len(players_all) >= 4:
            awards.append(f"💀 Ilk qurbon: <b>{escape(first_fallen.full_name)}</b>")

        if awards:
            group_lines.append("")
            group_lines.append("🏅 <b>Nominatsiyalar:</b>")
            group_lines.extend(f"    ▪ {a}" for a in awards)

        if is_group_vip:
            group_lines.append("")
            group_lines.append("👑 <i>Guruh VIP faol — barcha Xon Coin mukofotlari 2x!</i>")

        group_lines.append("")
        group_lines.append(f"⏱️ O'yin davomiyligi: <b>{dur_str}</b>")

        summary_text = "\n".join(group_lines)
        mvp_name = top_killer.full_name if (top_killer and top_killer.kills > 0) else (
            next((pl.full_name for pl in players_all if pl.alive), "")
        )

        await self._unpin_message(game.chat_id, game.lobby_message_id)
        sent_photo_ok = False
        if self.bot is not None and hasattr(self.bot, "send_photo") and len(summary_text) <= 1020:
            try:
                png_bytes = render_victory_card_png(
                    winner_title or "O'YIN TUGADI",
                    mvp_name=mvp_name,
                    duration_text=dur_str,
                    alive_count=len(game.alive_players()),
                    total_count=len(players_all),
                    mode_label=game.mode.upper(),
                )
                await self.bot.send_photo(
                    chat_id=game.chat_id,
                    photo=BufferedInputFile(png_bytes, filename="xon_victory.png"),
                    caption=summary_text,
                    parse_mode="HTML",
                )
                sent_photo_ok = True
            except TelegramAPIError:
                sent_photo_ok = False

        if not sent_photo_ok:
            await self._send_group(
                game.chat_id,
                summary_text,
            )

        extra_dms = []
        if group_bonus is not None:
            inv_id, g_title, g_olmos = group_bonus
            extra_dms.append(
                self._send_dm(
                    inv_id,
                    "🎉 <b>GURUH QO'SHISH MUKOFOTI!</b>\n\n"
                    f"Siz qo'shgan <b>{escape(g_title)}</b> guruhida ilk o'yin yakunlandi!\n"
                    f"💎 <b>+{g_olmos} Olmos</b> hisobingizga o'tkazildi.",
                )
            )

        await asyncio.gather(
            *(self._send_dm(uid, dm_text) for uid, dm_text in dm_payloads),
            *(
                self._send_dm(
                    ref_uid,
                    "🤝 <b>REFERAL MUKOFOTI!</b>\n\n"
                    f"Do'stingiz <b>{escape(friend_name)}</b> navbatdagi o'yinini yakunladi!\n"
                    + (f"💵 <b>+{r_coin:,} Xon Coin</b>  ·  " if r_coin > 0 else "")
                    + f"💎 <b>+{r_olmos:,} Olmos</b>",
                )
                for ref_uid, r_coin, r_olmos, friend_name in ref_notifications
            ),
            *extra_dms,
        )

        self.games.pop(game.chat_id, None)
        self._cleanup_chat_resources(game.chat_id)
        await self._persist_active_games()

    def format_alive_roles_summary(self, game: GameState) -> str:
        """Format a public count of currently alive roles (never reveals who holds which role)."""
        alive = game.alive_players()
        if not alive:
            return ""

        counts: Counter = Counter()
        for p in alive:
            if game.mode == "zombie" and p.is_zombie:
                counts["🧟 Zombi"] += 1
            else:
                counts[p.role.label] += 1

        # Keep consistent, readable ordering (by role catalog order, Zombies last)
        role_order = {get_role(rid).label: idx for idx, rid in enumerate(RoleId)}
        ordered_items = sorted(
            counts.items(),
            key=lambda kv: (role_order.get(kv[0], 999), kv[0]),
        )
        parts = [
            f"{label} ×<b>{cnt}</b>" if cnt > 1 else label
            for label, cnt in ordered_items
        ]
        lines = [
            f"🎭 <b>O'yindagi tirik rollar ({len(alive)} ta):</b>",
            ", ".join(parts),
        ]
        if game.mode == "clan":
            red_c = sum(1 for p in alive if p.team == "red")
            blue_c = sum(1 for p in alive if p.team == "blue")
            lines.append(f"⚔️ 🔴 Qizil: <b>{red_c}</b> · 🔵 Ko'k: <b>{blue_c}</b>")
        return "\n".join(lines)

    def format_alive_list(self, game: GameState, *, include_roles: bool = False) -> str:
        alive = game.alive_players()
        lines = [f"👥 <b>SHAHAR RO'YXATI</b>  ·  Tirik: <b>{len(alive)}</b>", ""]
        for idx, p in enumerate(game.players.values(), start=1):
            if p.alive:
                lines.append(f"{idx}. ▪ <b>{p.mention_html}</b>")
            else:
                lines.append(f"{idx}. ▪ <s>{escape(p.full_name)}</s>")
        if include_roles and alive:
            lines.append("")
            lines.append(self.format_alive_roles_summary(game))
        return "\n".join(lines)

    async def _run_game_loop(self, game: GameState) -> None:
        try:
            started = await self._run_lobby_countdown(game)
            if not started:
                return

            game.started_at = time.monotonic()
            await self.assign_roles(game)
            await self._send_role_briefings(game)

            while game.phase != GamePhase.FINISHED:
                game.day_number += 1
                night_dur, day_dur, _, _ = self._phase_durations(game)

                # -------- NIGHT --------
                game.night.clear()
                night_event = game.begin_phase(GamePhase.NIGHT)
                event_banner = await self.roll_night_event(game)

                night_text = (
                    f"🌑 <b>{game.day_number}-TUN KIRIB KELDI</b>\n\n"
                    "<i>Maxfiy rollar bot lichkasida tarqatildi. Soyalar harakatga keltirildi.\n"
                    "Aktiv rollar — bot lichkasida buyruqlarni bajaring.</i>\n\n"
                    f"⏳ <b>Tun davomiyligi: {night_dur}s</b>"
                    if game.day_number == 1
                    else (
                        f"🌑 <b>{game.day_number}-TUN KIRIB KELDI</b>\n\n"
                        "<i>Shahar chiroqlari so'ndi. Soyalar harakatga keltirildi.\n"
                        "Aktiv rollar — bot lichkasida buyruqlarni bajaring.</i>\n\n"
                        f"⏳ <b>Tun davomiyligi: {night_dur}s</b>"
                    )
                )

                sent_night = await self._send_group_phase_media(
                    game.chat_id,
                    "night",
                    night_text,
                    reply_markup=go_to_bot_kb(self.bot_username),
                )
                if sent_night is not None:
                    game.last_group_message_id = sent_night.message_id
                if event_banner:
                    await self._send_group(game.chat_id, event_banner)
                await self._send_night_prompts(game)
                await self._wait_event(night_event, night_dur)

                # -------- MORNING (SEPARATE MESSAGES PER EVENT) --------
                alive_before_night = {p.user_id for p in game.alive_players()}
                morning_reports = await self.resolve_night(game)
                morning_text = (
                    f"🌅 <b>TUN ORTDA QOLDI · {game.day_number}-TONG</b>\n\n"
                    "<i>Shahar sukunatini tonggi xabarlar buzdi...</i>"
                )
                await self._send_group_phase_media(game.chat_id, "day", morning_text)
                for report in morning_reports:
                    if self.bot is not None:
                        await asyncio.sleep(0.8)
                    await self._send_group(game.chat_id, report)

                night_dead = [
                    p for uid, p in game.players.items()
                    if uid in alive_before_night and not p.alive
                ]
                winner = game.check_winner()
                if winner is not None:
                    await self.open_last_will(game, night_dead, allow_after_finish=True)
                    await self._finish_game(game, winner)
                    return

                await self.open_last_will(game, night_dead)

                if self.bot is not None:
                    await asyncio.sleep(0.6)
                await self._send_group(game.chat_id, self.format_alive_list(game, include_roles=True))

                # -------- DAY DISCUSSION --------
                game.begin_phase(GamePhase.DAY)
                await self._send_group(
                    game.chat_id,
                    "☀️ <b>MUHOKAMA VAQTI</b>\n\n"
                    "<i>Quyosh ko'tarildi. Ko'zlar bir-biriga qadalgan — bugun kimdan shubhalanasiz?</i>\n\n"
                    f"⏳ <b>Muhokama: {day_dur}s</b>",
                )
                await asyncio.sleep(day_dur)

                # -------- VOTING & LYNCH --------
                alive_before_vote = {p.user_id for p in game.alive_players()}
                await self._run_day_voting(game)

                day_dead = [
                    p for uid, p in game.players.items()
                    if uid in alive_before_vote and not p.alive
                ]
                winner = game.check_winner()
                if winner is not None:
                    await self.open_last_will(game, day_dead, allow_after_finish=True)
                    await self._finish_game(game, winner)
                    return

                await self.open_last_will(game, day_dead)

        except asyncio.CancelledError:
            logger.info("Game loop cancelled for chat %s", game.chat_id)
        except Exception:
            logger.exception("Unexpected error in game loop for chat %s", game.chat_id)
            await self._unpin_message(game.chat_id, game.lobby_message_id)
            await self._send_group(
                game.chat_id,
                "⚠️ O'yinda texnik xatolik yuz berdi. O'yin to'xtatildi.",
            )
            self.games.pop(game.chat_id, None)
            self._cleanup_chat_resources(game.chat_id)
