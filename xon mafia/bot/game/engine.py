from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from html import escape
from typing import Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from bot.config import Config
from bot.database import Database
from bot.game.combat import (
    CombatOutcome,
    calculate_attack_damage,
    resolve_attack,
)
from bot.game.state import GamePhase, GameState, PlayerState
from bot.keyboards.builders import (
    commissar_mode_kb,
    lobby_kb,
    lynch_kb,
    night_shield_only_kb,
    night_targets_kb,
    play_again_kb,
    vote_targets_kb,
)
from bot.models.roles import Faction, RoleId, distribute_roles, get_role

logger = logging.getLogger(__name__)
LAST_WILL_DURATION = 45


class GameManager:
    def __init__(self, bot: Optional[Bot], db: Database, config: Config) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self.games: Dict[int, GameState] = {}
        self._chat_locks: Dict[int, asyncio.Lock] = {}
        self.bot_username: Optional[str] = None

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
        except TelegramAPIError as exc:
            logger.warning("Failed to send group message to %s: %s", chat_id, exc)
            return None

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

    # ---------------- LOBBY MANAGEMENT ----------------

    def format_lobby_text(self, game: GameState) -> str:
        if game.players:
            players_block = "\n".join(p.mention_html for p in game.players.values())
        else:
            players_block = "<i>Hali hech kim qo'shilmadi</i>"

        return (
            "<b>Ro'yxatdan o'tish davom etmoqda!</b>\n"
            "Ro'yhatdan o'tganlar:\n\n"
            f"{players_block}\n\n"
            f"Jami: {len(game.players)} ta"
        )

    def _phase_durations(self, game: GameState) -> Tuple[int, int, int, int]:
        """Return (night, day, vote, lynch) durations based on group mode."""
        if game.mode == "fast":
            return (
                min(25, self.config.night_duration),
                min(25, self.config.day_duration),
                min(30, self.config.vote_duration),
                min(20, self.config.lynch_duration),
            )
        return (
            self.config.night_duration,
            self.config.day_duration,
            self.config.vote_duration,
            self.config.lynch_duration,
        )

    async def create_lobby(
        self,
        chat_id: int,
        creator_id: int,
        creator_name: str,
        creator_username: Optional[str] = None,
    ) -> Tuple[bool, str]:
        async with self._chat_lock(chat_id):
            if await self.db.is_maintenance():
                return False, "🛠️ Botda texnik ishlar ketmoqda. Birozdan so'ng urinib ko'ring."
            if self.has_active_game(chat_id):
                return False, "⚠️ Bu guruhda allaqachon o'yin davom etmoqda!"

            # Clean up any leftover finished entry
            self.games.pop(chat_id, None)
            gs = await self.db.get_group_settings(chat_id)

            game = GameState(
                chat_id=chat_id,
                creator_id=creator_id,
                phase=GamePhase.LOBBY,
                mode=gs.mode,
                night_silence=gs.night_silence,
                dead_silence=gs.dead_silence,
                spectator_silence=gs.spectator_silence,
                min_players=gs.min_players,
            )
            self.games[chat_id] = game

            msg = await self._send_group(
                chat_id,
                self.format_lobby_text(game),
                reply_markup=lobby_kb(chat_id, self.bot_username),
            )
            if msg is not None:
                game.lobby_message_id = msg.message_id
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
            hero=active_hero.hero if active_hero else None,
            hero_level=active_hero.level if active_hero else 0,
            is_vip=profile.is_vip,
            items=dict(items),
        )
        game.players[user_id] = player

        if not silent_edit and self.bot is not None:
            asyncio.create_task(self._edit_lobby_message(game))

        return True, "✅ <b>O'yinga qo'shildingiz!</b>\nGuruhga qaytib o'yin boshlanishini kuting."

    async def leave_lobby(self, chat_id: int, user_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Faqat ro'yxatdan o'tish vaqtida chiqish mumkin."
        if user_id not in game.players:
            return False, "Siz ro'yxatda yo'qsiz."
        del game.players[user_id]
        await self._edit_lobby_message(game)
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
        await self._clear_reply_markup(chat_id, game.lobby_message_id)
        await self._unpin_message(chat_id, game.lobby_message_id)
        await self._clear_reply_markup(chat_id, game.lynch_message_id)
        if game.task and not game.task.done():
            game.task.cancel()
        return True, "🛑 O'yin to'xtatildi."

    # ---------------- PLAYER INPUT HANDLERS ----------------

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
            if player.role_id == RoleId.CIVILIAN:
                game.night.acted_users.add(user_id)
                self._check_night_complete(game)
            pct = player.hero.defense_pct(player.hero_level, active=True)
            return True, f"🛡️ Geroy himoyasi yoqildi ({pct}%)."

        if action == "skip":
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, "⏭️ Bu kecha harakat o'tkazib yuborildi."

        target = game.players.get(target_id)
        if target is None or not target.alive:
            return False, "❌ Tanlangan o'yinchi topilmadi yoki tirik emas."

        if action == "mafia" and player.role_id in (RoleId.DON, RoleId.MAFIA):
            if target.role.faction == Faction.MAFIA:
                return False, "❌ O'z mafiya sherigingizga hujum qila olmaysiz."
            game.night.mafia_votes[user_id] = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔫 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "maniac" and player.role_id == RoleId.MANIAC:
            if target_id == user_id:
                return False, "❌ O'zingizga hujum qila olmaysiz."
            game.night.maniac_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔪 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "sniper" and player.role_id == RoleId.SNIPER:
            if player.ammo <= 0:
                return False, "❌ O'qlaringiz tugagan."
            if target_id == user_id:
                return False, "❌ O'zingizga ota olmaysiz."
            game.night.sniper_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🎯 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "doctor" and player.role_id == RoleId.DOCTOR:
            game.night.doctor_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"👨🏼‍⚕️ Davolanadi: <b>{target.full_name}</b>"

        if action in ("commissar", "comm_check") and player.role_id == RoleId.COMMISSAR:
            if target_id == user_id:
                return False, "❌ O'zingizni tekshira olmaysiz."
            game.night.commissar_mode = "check"
            game.night.commissar_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔍 Tekshiriladi: <b>{target.full_name}</b>"

        if action == "comm_shoot" and player.role_id == RoleId.COMMISSAR:
            if target_id == user_id:
                return False, "❌ O'zingizga ota olmaysiz."
            game.night.commissar_mode = "shoot"
            game.night.commissar_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🔫 O'q uziladi: <b>{target.full_name}</b>"

        if action == "lover" and player.role_id == RoleId.LOVER:
            if target_id == user_id:
                return False, "❌ O'zingizni chalg'ita olmaysiz."
            game.night.lover_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"💃🏼 Chalg'itiladi: <b>{target.full_name}</b>"

        if action == "lawyer" and player.role_id == RoleId.LAWYER:
            game.night.lawyer_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"👨🏼‍⚖️ Himoya qilinadi: <b>{target.full_name}</b>"

        if action == "bodyguard" and player.role_id == RoleId.BODYGUARD:
            if target_id == user_id:
                return False, "❌ O'zingizni emas, boshqa o'yinchini qo'riqlang."
            game.night.bodyguard_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🛡️ Qo'riqlanadi: <b>{target.full_name}</b>"

        if action == "wizard" and player.role_id == RoleId.WIZARD:
            if target_id == user_id:
                return False, "❌ O'zingizni sehrlay olmaysiz."
            game.night.wizard_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🧙🏼‍♂️ Sehrlanadi: <b>{target.full_name}</b>"

        if action == "thief" and player.role_id == RoleId.THIEF:
            if target_id == user_id or target.role.faction == Faction.MAFIA:
                return False, "❌ Mafiya sheriklaringizni emas, boshqa o'yinchini tanlang."
            game.night.thief_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🦊 Nishon tanlandi: <b>{target.full_name}</b>"

        if action == "journ1" and player.role_id == RoleId.JOURNALIST:
            if target_id == user_id:
                return False, "❌ O'zingizdan boshqa o'yinchini tanlang."
            game.night.journalist_first = target_id
            return True, f"📰 1-o'yinchi: <b>{target.full_name}</b>. Endi 2-o'yinchini tanlang."

        if action == "journ2" and player.role_id == RoleId.JOURNALIST:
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
        if ok and group_msg:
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
        yes_c = sum(1 for v in game.lynch_votes.values() if v)
        no_c = sum(1 for v in game.lynch_votes.values() if not v)

        eligible = {
            p.user_id for p in game.alive_players() if p.user_id != game.lynch_candidate_id
        }
        if eligible and eligible.issubset(game.lynch_votes.keys()):
            game.phase_done_event.set()

        label = "👍 Osilsin" if hang else "👎 Qolsin"
        return True, f"Ovozingiz: {label}", yes_c, no_c

    async def open_last_will(self, game: GameState, dead_players: List[PlayerState]) -> None:
        """Give newly eliminated players a 45-second DM window to send one last word to the group."""
        if not dead_players or game.phase == GamePhase.FINISHED or game.check_winner() is not None:
            return
        deadline = time.monotonic() + LAST_WILL_DURATION
        prompt = (
            "🪦 <b>Siz o'yindan chiqdingiz!</b>\n\n"
            f"🗣️ <b>{LAST_WILL_DURATION} soniya</b> ichida shu yerga 1 ta qisqa "
            "\"oxirgi so'z\" yozishingiz mumkin — u guruhda e'lon qilinadi."
        )
        tasks = []
        for p in dead_players:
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
                f"🪦 <b>Oxirgi so'z</b> — {player.mention_html}:\n<i>«{escape(clean)}»</i>",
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
        remaining = self.config.lobby_duration
        warned_30 = False
        warned_10 = False

        while remaining > 0:
            if game.lobby_extra_seconds > 0:
                remaining += game.lobby_extra_seconds
                game.lobby_extra_seconds = 0

            if remaining <= 30 and not warned_30 and self.config.lobby_duration > 35:
                warned_30 = True
                await self._send_group(
                    game.chat_id,
                    f"⏳ <b>30 soniya</b> qoldi · O'yinchilar: <b>{len(game.players)}</b>",
                )
            elif remaining <= 10 and not warned_10 and self.config.lobby_duration > 15:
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
            return False
        return True

    async def assign_roles(self, game: GameState) -> None:
        """Assign roles to all lobby players, applying active_role item boost."""
        boost_ids = set()
        for p in game.players.values():
            if p.has_item("active_role"):
                boost_ids.add(p.user_id)

        assignments = distribute_roles(list(game.players.keys()), active_role_boost_ids=boost_ids)

        for uid, role_id in assignments.items():
            p = game.players[uid]
            role = get_role(role_id)
            p.role_id = role_id
            p.hp = role.base_hp
            p.max_hp = role.base_hp
            p.ammo = role.initial_ammo
            if uid in boost_ids and role.is_special:
                p.use_item_local("active_role")
                await self.db.consume_item(uid, "active_role")

    async def _send_role_briefings(self, game: GameState) -> None:
        mafia_team = [
            p for p in game.players.values() if p.role.faction == Faction.MAFIA
        ]
        mafia_names = ", ".join(f"{p.full_name} ({p.role.label})" for p in mafia_team)

        tasks = []
        for p in game.players.values():
            role = p.role
            hero_info = ""
            if p.hero is not None:
                if role.can_deal_damage:
                    _, bonus = calculate_attack_damage(p)
                    hero_info = f"\n🦸 Geroy: <b>{p.hero.label}</b> (Lv.{p.hero_level} · ⚔️ +{bonus}%)"
                else:
                    def_pct = p.hero.defense_pct(p.hero_level, active=True)
                    hero_info = f"\n🦸 Geroy: <b>{p.hero.label}</b> (Lv.{p.hero_level} · 🛡️ {def_pct}%)"

            team_info = ""
            if role.faction == Faction.MAFIA and len(mafia_team) > 1:
                team_info = f"\n🤝 Mafiya: {mafia_names}"

            text = (
                f"🎭 <b>SIZNING ROLINGIZ: {role.label}</b>\n"
                f"<i>{role.faction_label}</i>\n\n"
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

            if p.role_id in (RoleId.DON, RoleId.MAFIA):
                targets = [t for t in alive if t.role.faction != Faction.MAFIA]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Nishonni tanlang:",
                        reply_markup=night_targets_kb(game.chat_id, "mafia", targets),
                    )
                )
            elif p.role_id == RoleId.MANIAC:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Kimga hujum qilasiz?",
                        reply_markup=night_targets_kb(game.chat_id, "maniac", targets),
                    )
                )
            elif p.role_id == RoleId.SNIPER and p.ammo > 0:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Snayper (o'q: {p.ammo}). Kimga otasiz?",
                        reply_markup=night_targets_kb(game.chat_id, "sniper", targets, allow_skip=True),
                    )
                )
            elif p.role_id == RoleId.DOCTOR:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Kimni davolaysiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "doctor",
                            alive,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.COMMISSAR:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun · Komissar</b>\nHarakatni tanlang:",
                        reply_markup=commissar_mode_kb(game.chat_id),
                    )
                )
            elif p.role_id == RoleId.LOVER:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Kimni chalg'itasiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "lover",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.LAWYER:
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun</b> · Kimni tekshiruvdan himoya qilasiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "lawyer",
                            alive,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.BODYGUARD:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun · 🛡️ Qorovul</b>\nKimni qo'riqlaysiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "bodyguard",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.WIZARD:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun · 🧙🏼‍♂️ Sehrgar</b>\nKimni sehrlaysiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "wizard",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.THIEF:
                targets = [t for t in alive if t.role.faction != Faction.MAFIA]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun · 🦊 Qaroqchi</b>\nKimning harakatini bloklab rolini bilasiz?",
                        reply_markup=night_targets_kb(
                            game.chat_id,
                            "thief",
                            targets,
                            show_hero_shield=show_shield,
                            hero_shield_pct=shield_pct,
                        ),
                    )
                )
            elif p.role_id == RoleId.JOURNALIST:
                targets = [t for t in alive if t.user_id != p.user_id]
                tasks.append(
                    self._send_dm(
                        p.user_id,
                        f"🌙 <b>{game.day_number}-tun · 📰 Jurnalist</b>\nSolishtirish uchun <b>1-o'yinchini</b> tanlang:",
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
                        f"🌙 <b>{game.day_number}-tun</b> · {p.hero.label} (Lv.{p.hero_level})\n"
                        f"Geroy himoyasini yoqasizmi?",
                        reply_markup=night_shield_only_kb(game.chat_id, shield_pct),
                    )
                )
        if tasks:
            await asyncio.gather(*tasks)

    def _select_mafia_strike(self, game: GameState) -> Tuple[Optional[PlayerState], Optional[PlayerState]]:
        """Choose the Mafia striker and target for the night."""
        active_votes: Dict[int, int] = {}
        for uid, tid in game.night.mafia_votes.items():
            p = game.players.get(uid)
            if p and p.alive and not p.blocked_this_night:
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
                f"👨🏼‍⚕️ {defender.mention_html} ga {attacker_label} hujum qildi, "
                f"ammo <b>Doktor</b> uni qutqarib qoldi!"
            )

        if outcome.saved_by_shield_item:
            return (
                f"🛡️ {defender.mention_html} ga {attacker_label} hujum qildi, "
                f"ammo <b>Himoya buyumi</b> uni o'limdan saqlab qoldi!"
            )

        # No Hero involved -> clean classic Mafia message (NO HP shown)
        if not outcome.hero_involved:
            if outcome.killed:
                return (
                    f"💀 {defender.mention_html} ({defender.role.label}) "
                    f"bu kecha {attacker_label} qo'lidan halok bo'ldi."
                )
            return f"🩸 {defender.mention_html} hujumdan tirik qoldi."

        # Hero combat occurred -> show Hero % and HP cleanly
        bonus_str = (
            f" ({outcome.attacker_hero_name} Lv.{outcome.attacker_hero_level} +{outcome.hero_damage_bonus_pct}%)"
            if outcome.hero_damage_bonus_pct > 0 and outcome.attacker_hero_name
            else ""
        )

        if outcome.killed:
            if outcome.used_hero_defense and outcome.defender_hero_name:
                return (
                    f"💀 {defender.mention_html} ({defender.role.label}) halok bo'ldi!\n"
                    f"⚔️ {attacker_label}{bonus_str} uning geroyi {outcome.defender_hero_name} "
                    f"(Lv.{outcome.defender_hero_level}, {outcome.defense_pct}% himoya) qalqonini yorib o'tdi "
                    f"(-{outcome.effective_damage} HP)."
                )
            return (
                f"💀 {defender.mention_html} ({defender.role.label}) halok bo'ldi!\n"
                f"⚔️ {attacker_label}{bonus_str} · -{outcome.effective_damage} HP"
            )

        medkit_txt = " (+40 HP 💊)" if outcome.used_medkit else ""
        if outcome.used_hero_defense and outcome.defender_hero_name:
            return (
                f"🛡️ {defender.mention_html} tirik qoldi!\n"
                f"{attacker_label}{bonus_str} hujum qildi, ammo geroy <b>{outcome.defender_hero_name}</b> "
                f"(Lv.{outcome.defender_hero_level}, -{outcome.defense_pct}%) zarbani to'sdi.\n"
                f"❤️ Qolgan jon: <b>{defender.hp}/{defender.max_hp} HP</b>{medkit_txt}"
            )

        return (
            f"🩸 {defender.mention_html} yaralandi (-{outcome.effective_damage} HP), tirik qoldi!\n"
            f"❤️ Qolgan jon: <b>{defender.hp}/{defender.max_hp} HP</b>{medkit_txt}"
        )

    async def resolve_night(self, game: GameState) -> List[str]:
        """Resolve all submitted night actions and return separate morning event messages."""
        reports: List[str] = []

        # 1. Lover blocks target
        for p in game.players.values():
            p.cursed_this_night = False

        lovers = game.alive_by_role(RoleId.LOVER)
        if lovers and game.night.lover_target is not None:
            blocked_target = game.players.get(game.night.lover_target)
            if blocked_target and blocked_target.alive:
                blocked_target.blocked_this_night = True
                await self._send_dm(
                    blocked_target.user_id,
                    "💃🏼 Bu kecha sizni Mashuqa chalg'itdi — harakatingiz amalga oshmadi.",
                )

        # 1a. Thief (Mafia scout) blocks target & reveals target's exact role
        thieves = game.alive_by_role(RoleId.THIEF)
        if thieves and not thieves[0].blocked_this_night and game.night.thief_target is not None:
            thief = thieves[0]
            t_target = game.players.get(game.night.thief_target)
            if t_target and t_target.alive:
                t_target.blocked_this_night = True
                await self._send_dm(
                    t_target.user_id,
                    "🦊 Bu kecha Qaroqchi sizning harakatingizni to'xtatib qo'ydi!",
                )
                await self._send_dm(
                    thief.user_id,
                    f"🦊 <b>Qaroqchi razvedkasi:</b>\n"
                    f"{t_target.full_name} — <b>{t_target.role.label}</b> ({t_target.role.faction_label})",
                )

        # 1b. Wizard curses target (disables hero shield & fools Commissar into seeing Mafia)
        wizards = game.alive_by_role(RoleId.WIZARD)
        wizard_cursed_id: Optional[int] = None
        if wizards and not wizards[0].blocked_this_night and game.night.wizard_target is not None:
            w_target = game.players.get(game.night.wizard_target)
            if w_target and w_target.alive:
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
                guarded_id = bg_target.user_id

        # 2. Lawyer protects from Commissar
        lawyer_protected_id: Optional[int] = None
        lawyers = game.alive_by_role(RoleId.LAWYER)
        if lawyers and not lawyers[0].blocked_this_night and game.night.lawyer_target is not None:
            lawyer_protected_id = game.night.lawyer_target

        # 2b. Journalist compares two players' factions
        journalists = game.alive_by_role(RoleId.JOURNALIST)
        if (
            journalists
            and not journalists[0].blocked_this_night
            and game.night.journalist_first is not None
            and game.night.journalist_second is not None
        ):
            journ = journalists[0]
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
        doctors = game.alive_by_role(RoleId.DOCTOR)
        if doctors and not doctors[0].blocked_this_night and game.night.doctor_target is not None:
            doc_target = game.players.get(game.night.doctor_target)
            if doc_target and doc_target.alive:
                doctor_healed_id = doc_target.user_id

        # 4. Commissar — Investigate OR Shoot
        commissar_shoot_pair: Optional[Tuple[PlayerState, PlayerState]] = None
        commissars = game.alive_by_role(RoleId.COMMISSAR)
        if commissars and not commissars[0].blocked_this_night and game.night.commissar_target is not None:
            comm = commissars[0]
            target = game.players.get(game.night.commissar_target)
            if target and target.alive:
                if game.night.commissar_mode == "shoot":
                    commissar_shoot_pair = (comm, target)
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

                    await self._send_dm(
                        comm.user_id,
                        f"🔍 <b>Tekshiruv natijasi:</b>\n{target.full_name} — <b>{verdict}</b>",
                    )

        # 5. Collect attacks: Mafia, Maniac, Sniper, Commissar (if shooting)
        attack_queue: List[Tuple[PlayerState, PlayerState, str]] = []

        mafia_striker, mafia_target = self._select_mafia_strike(game)
        if mafia_striker and mafia_target:
            attack_queue.append((mafia_striker, mafia_target, "🤵🏼‍♂️ Mafiya"))

        maniacs = game.alive_by_role(RoleId.MANIAC)
        if maniacs and not maniacs[0].blocked_this_night and game.night.maniac_target is not None:
            m_target = game.players.get(game.night.maniac_target)
            if m_target and m_target.alive:
                attack_queue.append((maniacs[0], m_target, "🔪 Manyak"))

        snipers = game.alive_by_role(RoleId.SNIPER)
        if (
            snipers
            and not snipers[0].blocked_this_night
            and snipers[0].ammo > 0
            and game.night.sniper_target is not None
        ):
            s_target = game.players.get(game.night.sniper_target)
            if s_target and s_target.alive:
                snipers[0].ammo -= 1
                attack_queue.append((snipers[0], s_target, "🎯 Snayper"))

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
            )
            if outcome.consumed_super_shield:
                await self.db.consume_item(actual_defender.user_id, "super_shield")
            elif outcome.saved_by_shield_item and "shield" in actual_defender.used_items:
                await self.db.consume_item(actual_defender.user_id, "shield")
            if outcome.used_medkit:
                await self.db.consume_item(actual_defender.user_id, "medkit")

            reports.append(intercept_note + self._format_combat_report(outcome, label, actual_defender))

        # Doctor heals wounded survivor who wasn't attacked tonight
        if doctor_healed_id is not None and doctor_healed_id not in attacked_ids:
            healed = game.players.get(doctor_healed_id)
            if healed and healed.alive and healed.hp < healed.max_hp:
                healed.hp = min(healed.max_hp, healed.hp + 40)
                await self._send_dm(
                    healed.user_id,
                    f"🩺 Doktor sizni davoladi! Hozirgi joningiz: ❤️ {healed.hp}/{healed.max_hp} HP",
                )

        if not reports:
            reports.append("🕊️ Tun tinch o'tdi — hech kim jabrlanmadi.")

        game.night.clear()
        return reports

    async def _run_day_voting(self, game: GameState) -> Optional[str]:
        """Run voting + lynch confirmation with phase-isolated events."""
        game.day_votes.clear()
        vote_event = game.begin_phase(GamePhase.VOTING)

        alive = game.alive_players()
        _, _, vote_dur, lynch_dur = self._phase_durations(game)
        await self._send_group(
            game.chat_id,
            f"🗳️ <b>OVOZ BERISH</b> · {vote_dur}s\n"
            "Bot lichkasida shubhali o'yinchiga ovoz bering.",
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

        counts = Counter(tid for tid in game.day_votes.values() if tid != 0)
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
        lynch_event = game.begin_phase(GamePhase.LYNCH)

        lynch_msg = await self._send_group(
            game.chat_id,
            f"⚖️ <b>HUKM</b> · {lynch_dur}s\n\n"
            f"Nomzod: {candidate.mention_html} ({vote_num} ovoz)\n"
            "Osilsinmi?",
            reply_markup=lynch_kb(game.chat_id, 0, 0, day_number=game.day_number),
        )
        if lynch_msg is not None:
            game.lynch_message_id = lynch_msg.message_id

        await self._wait_event(lynch_event, lynch_dur)
        await self._clear_reply_markup(game.chat_id, game.lynch_message_id)

        yes_voters = [uid for uid, hang in game.lynch_votes.items() if hang]
        no_count = sum(1 for hang in game.lynch_votes.values() if not hang)

        if len(yes_voters) > no_count:
            candidate.alive = False
            candidate.hp = 0
            msg = (
                f"🪢 {candidate.mention_html} osildi!\n"
                f"Roli: <b>{candidate.role.label}</b> ({candidate.role.faction_label})"
            )

            # Suicide (Joker) wins solo immediately when lynched!
            if candidate.role_id == RoleId.SUICIDE:
                game.suicide_winner_id = candidate.user_id
                msg += "\n\n🃏 <b>Suidsid o'z maqsadiga erishdi!</b>"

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

            await self._send_group(game.chat_id, msg)
            return msg

        await self._send_group(
            game.chat_id,
            f"🕊️ {candidate.mention_html} oqlandi (👍 {len(yes_voters)} / 👎 {no_count}).",
        )
        return None

    async def _finish_game(self, game: GameState, winner_side: str) -> None:
        game.phase = GamePhase.FINISHED
        game.last_will_deadlines.clear()

        banner_map = {
            "peaceful": "👨🏼 <b>Tinch aholi g'alaba qozondi!</b>",
            "mafia": "🤵🏼‍♂️ <b>Mafiya g'alaba qozondi!</b>",
            "maniac": "🔪 <b>Manyak g'alaba qozondi!</b>",
            "suicide": "🃏 <b>Suidsid yolg'iz g'alaba qozondi!</b>",
            "draw": "🤝 <b>Durrang!</b>",
        }
        subtitle = banner_map.get(winner_side, "")

        winners_lines: List[str] = []
        losers_lines: List[str] = []
        dm_payloads: List[Tuple[int, str]] = []
        ref_notifications: List[Tuple[int, int, int, str]] = []

        for p in game.players.values():
            won = (
                (winner_side == "peaceful" and p.role.faction == Faction.PEACEFUL)
                or (winner_side == "mafia" and p.role.faction == Faction.MAFIA)
                or (winner_side == "maniac" and p.role_id == RoleId.MANIAC)
                or (winner_side == "suicide" and p.user_id == game.suicide_winner_id)
            )
            coin_reward = self.config.win_coin_reward if won else self.config.participation_coin_reward
            olmos_reward = self.config.win_olmos_reward if won else 0
            coin_reward += p.kills * self.config.kill_coin_bonus
            if p.damage_blocked > 0:
                coin_reward += self.config.hero_block_coin_bonus
            if p.is_vip:
                coin_reward = int(round(coin_reward * 1.5))
            if p.has_item("double_reward"):
                p.use_item_local("double_reward")
                await self.db.consume_item(p.user_id, "double_reward")
                coin_reward *= 2

            ref_payout = await self.db.record_game_result(
                user_id=p.user_id,
                won=won,
                kills=p.kills,
                damage_dealt=p.damage_dealt,
                damage_blocked=p.damage_blocked,
                reward_coin=coin_reward,
                reward_olmos=olmos_reward,
            )
            await self.db.record_group_game_result(
                game.chat_id,
                p.user_id,
                p.full_name,
                won=won,
                kills=p.kills,
            )
            await self.db.record_clan_game_result(
                p.user_id,
                won=won,
                kills=p.kills,
            )
            if ref_payout is not None:
                ref_notifications.append((ref_payout[0], ref_payout[1], ref_payout[2], p.full_name))

            if won:
                icon = "✅" if p.alive else "🏅"
                winners_lines.append(f"{icon} {p.mention_html} — {p.role.label}")
            else:
                icon = "💀" if not p.alive else "❌"
                losers_lines.append(f"{icon} {p.mention_html} — {p.role.label}")

            # Build personal DM reward message (never shown in group)
            updated = await self.db.get_user(p.user_id)
            if winner_side == "draw":
                dm_title = "🤝 <b>Durrang!</b>"
            elif won:
                dm_title = "🏆 <b>Tabriklaymiz — g'alaba!</b>"
            else:
                dm_title = "💔 <b>O'yin tugadi — mag'lubiyat</b>"

            reward_lines = [f"💵 Xon Coin: <b>+{coin_reward:,}</b>"]
            if olmos_reward > 0:
                reward_lines.append(f"💎 Olmos: <b>+{olmos_reward:,}</b>")

            balance_line = ""
            if updated is not None:
                balance_line = (
                    f"\n\n💳 Balansingiz: <b>{updated.xon_coin:,} 💵</b> · "
                    f"<b>{updated.olmos:,} 💎</b>"
                )

            dm_text = (
                f"{dm_title}\n\n"
                f"🎭 Rolingiz: <b>{p.role.label}</b>\n"
                + "\n".join(reward_lines)
                + balance_line
            )
            dm_payloads.append((p.user_id, dm_text))

        group_lines: List[str] = ["🏁 <b>O'YIN TUGADI!</b>"]
        if subtitle:
            group_lines.append(subtitle)
        if winners_lines:
            group_lines.append("")
            group_lines.append("🏆 <b>G'oliblar:</b>")
            group_lines.extend(winners_lines)
        if losers_lines:
            group_lines.append("")
            group_lines.append("❌ <b>Mag'lublar:</b>")
            group_lines.extend(losers_lines)

        await self._unpin_message(game.chat_id, game.lobby_message_id)
        await self._send_group(
            game.chat_id,
            "\n".join(group_lines),
            reply_markup=play_again_kb(game.chat_id),
        )

        await asyncio.gather(
            *(self._send_dm(uid, dm_text) for uid, dm_text in dm_payloads),
            *(
                self._send_dm(
                    ref_uid,
                    f"🤝 <b>Referal bonusi!</b>\n"
                    f"Do'stingiz <b>{friend_name}</b> ilk o'yinini yakunladi!\n"
                    f"+{r_coin:,} 💵 Xon Coin · +{r_olmos:,} 💎 Olmos",
                )
                for ref_uid, r_coin, r_olmos, friend_name in ref_notifications
            ),
        )

        self.games.pop(game.chat_id, None)

    def format_alive_list(self, game: GameState) -> str:
        alive = game.alive_players()
        lines = [f"👥 <b>Tirik o'yinchilar ({len(alive)}):</b>"]
        for idx, p in enumerate(alive, start=1):
            lines.append(f"{idx}. {p.mention_html}")
        return "\n".join(lines)

    async def _run_game_loop(self, game: GameState) -> None:
        try:
            started = await self._run_lobby_countdown(game)
            if not started:
                return

            await self.assign_roles(game)
            await self._send_role_briefings(game)

            await self._send_group(
                game.chat_id,
                f"🎭 <b>O'YIN BOSHLANDI!</b>\nRollar barcha o'yinchilarga lichkada yuborildi.",
            )

            while game.phase != GamePhase.FINISHED:
                game.day_number += 1
                night_dur, day_dur, _, _ = self._phase_durations(game)

                # -------- NIGHT --------
                game.night.clear()
                night_event = game.begin_phase(GamePhase.NIGHT)

                night_text = (
                    f"🌙 <b>{game.day_number}-TUN</b> · {night_dur}s\n"
                    "Shahar uyquga ketdi. Aktiv rollar lichkada tanlov qiling."
                )
                if game.day_number == 1:
                    night_text += "\n\n" + self.format_alive_list(game)

                await self._send_group(game.chat_id, night_text)
                await self._send_night_prompts(game)
                await self._wait_event(night_event, night_dur)

                # -------- MORNING (SEPARATE MESSAGES PER EVENT) --------
                alive_before_night = {p.user_id for p in game.alive_players()}
                morning_reports = await self.resolve_night(game)
                await self._send_group(
                    game.chat_id,
                    f"☀️ <b>{game.day_number}-TONG OTDI</b>",
                )
                for report in morning_reports:
                    if self.bot is not None:
                        await asyncio.sleep(0.2)
                    await self._send_group(game.chat_id, report)

                winner = game.check_winner()
                if winner is not None:
                    await self._finish_game(game, winner)
                    return

                night_dead = [
                    p for uid, p in game.players.items()
                    if uid in alive_before_night and not p.alive
                ]
                await self.open_last_will(game, night_dead)

                if self.bot is not None:
                    await asyncio.sleep(0.2)
                await self._send_group(game.chat_id, self.format_alive_list(game))

                # -------- DAY DISCUSSION --------
                game.begin_phase(GamePhase.DAY)
                await self._send_group(
                    game.chat_id,
                    f"💬 <b>MUHOKAMA</b> · {day_dur}s\n"
                    "Mafiyani aniqlash uchun muhokama qiling.",
                )
                await asyncio.sleep(day_dur)

                # -------- VOTING & LYNCH --------
                alive_before_vote = {p.user_id for p in game.alive_players()}
                await self._run_day_voting(game)

                winner = game.check_winner()
                if winner is not None:
                    await self._finish_game(game, winner)
                    return

                day_dead = [
                    p for uid, p in game.players.items()
                    if uid in alive_before_vote and not p.alive
                ]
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
