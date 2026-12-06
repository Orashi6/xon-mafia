from __future__ import annotations

import asyncio
import logging
import random
from collections import Counter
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
    lobby_kb,
    lynch_kb,
    night_shield_only_kb,
    night_targets_kb,
    vote_targets_kb,
)
from bot.models.roles import Faction, RoleId, distribute_roles, get_role

logger = logging.getLogger(__name__)


class GameManager:
    def __init__(self, bot: Optional[Bot], db: Database, config: Config) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self.games: Dict[int, GameState] = {}
        self.bot_username: Optional[str] = None

    async def init_bot_info(self) -> None:
        if self.bot is not None:
            me = await self.bot.get_me()
            self.bot_username = me.username

    def get_game(self, chat_id: int) -> Optional[GameState]:
        return self.games.get(chat_id)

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
        players_lines = []
        for idx, p in enumerate(game.players.values(), start=1):
            players_lines.append(f"{idx}. {p.mention_html}{p.hero_badge}")
        players_block = "\n".join(players_lines) if players_lines else "<i>Hali hech kim qo'shilmadi</i>"
        return (
            "🎩 <b>XON MAFIA — RO'YXATDAN O'TISH BOSHLANDI!</b>\n\n"
            f"👥 O'yinchilar ({len(game.players)}/{self.config.max_players}):\n"
            f"{players_block}\n\n"
            f"📌 Minimal o'yinchilar: <b>{self.config.min_players}</b>\n"
            "⚔️ Geroylar faol: Damage rollari +% zarba, Tinch rollar 🛡️ himoya oladi!\n"
            "👇 O'yinga qo'shilish uchun tugmani bosing:"
        )

    async def create_lobby(
        self,
        chat_id: int,
        creator_id: int,
        creator_name: str,
        creator_username: Optional[str] = None,
    ) -> Tuple[bool, str]:
        if chat_id in self.games and self.games[chat_id].phase != GamePhase.FINISHED:
            return False, "⚠️ Bu guruhda allaqachon o'yin davom etmoqda!"

        game = GameState(chat_id=chat_id, creator_id=creator_id, phase=GamePhase.LOBBY)
        self.games[chat_id] = game

        # Ensure creator in DB and auto-join them
        await self.join_lobby(chat_id, creator_id, creator_name, creator_username, silent_edit=True)

        msg = await self._send_group(
            chat_id,
            self.format_lobby_text(game),
            reply_markup=lobby_kb(chat_id, self.bot_username),
        )
        if msg is not None:
            game.lobby_message_id = msg.message_id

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
            return False, "✅ Siz allaqachon o'yinga qo'shilgansiz!"
        if len(game.players) >= self.config.max_players:
            return False, "⚠️ O'yin to'lib bo'ldi!"

        profile = await self.db.ensure_user(user_id, full_name, username)
        if profile.is_banned:
            return False, "🚫 Siz admin tomonidan bloklangansiz va o'yinlarga qo'shila olmaysiz."
        active_hero = await self.db.get_active_hero(user_id)
        items = await self.db.get_user_items(user_id)

        player = PlayerState(
            user_id=user_id,
            full_name=full_name,
            username=username,
            hero=active_hero.hero if active_hero else None,
            hero_level=active_hero.level if active_hero else 0,
            items=dict(items),
        )
        game.players[user_id] = player

        if not silent_edit:
            await self._edit_lobby_message(game)

        hero_note = (
            f"\n🦸 Faol geroyingiz: <b>{active_hero.hero.label}</b> (Lv.{active_hero.level})"
            if active_hero
            else "\n💡 Faol geroyingiz yo'q (do'kondan olishingiz mumkin)."
        )
        return True, f"✅ Siz Xon Mafia o'yiniga qo'shildingiz!{hero_note}"

    async def leave_lobby(self, chat_id: int, user_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Faqat ro'yxatdan o'tish vaqtida chiqish mumkin."
        if user_id not in game.players:
            return False, "Siz ro'yxatda yo'qsiz."
        del game.players[user_id]
        await self._edit_lobby_message(game)
        return True, "🚪 Siz o'yindan chiqdingiz."

    async def extend_lobby(self, chat_id: int, seconds: int = 30) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Hozir ro'yxatdan o'tish jarayoni yo'q."
        game.lobby_extra_seconds += seconds
        return True, f"⏱️ Ro'yxatdan o'tish vaqti +{seconds} soniyaga uzaytirildi!"

    async def force_start(self, chat_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LOBBY:
            return False, "❌ Boshlash uchun ochiq o'yin yo'q."
        if len(game.players) < self.config.min_players:
            return (
                False,
                f"⚠️ O'yinni boshlash uchun kamida {self.config.min_players} ta o'yinchi kerak "
                f"(hozir: {len(game.players)}).",
            )
        game.start_now_event.set()
        return True, "▶️ O'yin boshlanmoqda!"

    async def stop_game(self, chat_id: int) -> Tuple[bool, str]:
        game = self.games.pop(chat_id, None)
        if game is None:
            return False, "❌ Bu guruhda faol o'yin yo'q."
        game.phase = GamePhase.FINISHED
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
                return False, "❌ Sizning rolingiz yoki geroyingiz himoya rejimiga ega emas."
            player.hero_shield_active = True
            if player.role_id == RoleId.CIVILIAN:
                game.night.acted_users.add(user_id)
                self._check_night_complete(game)
            pct = player.hero.defense_pct(player.hero_level, active=True)
            return True, f"🛡️ Geroy himoyasi yoqildi! Bu kecha zarbani {pct}% ga kamaytirasiz."

        if action == "skip":
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, "⏭️ Bu kecha harakat o'tkazib yuborildi."

        target = game.players.get(target_id)
        if target is None or not target.alive:
            return False, "❌ Tanlangan o'yinchi topilmadi yoki o'lgan."

        if action == "mafia" and player.role_id in (RoleId.DON, RoleId.MAFIA):
            if target.role.faction == Faction.MAFIA:
                return False, "❌ O'z mafiya sherigingizga hujum qila olmaysiz."
            game.night.mafia_votes[user_id] = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            dmg, bonus = calculate_attack_damage(player)
            extra = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
            return True, f"🔫 Nishon tanlandi: {target.full_name}{extra}"

        if action == "maniac" and player.role_id == RoleId.MANIAC:
            if target_id == user_id:
                return False, "❌ O'zingizga hujum qila olmaysiz."
            game.night.maniac_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            dmg, bonus = calculate_attack_damage(player)
            extra = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
            return True, f"🔪 Qurbon tanlandi: {target.full_name}{extra}"

        if action == "sniper" and player.role_id == RoleId.SNIPER:
            if player.ammo <= 0:
                return False, "❌ O'qlaringiz tugagan!"
            if target_id == user_id:
                return False, "❌ O'zingizga ota olmaysiz."
            game.night.sniper_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            dmg, bonus = calculate_attack_damage(player)
            extra = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
            return True, f"🎯 Nishon olindi: {target.full_name}{extra}"

        if action == "doctor" and player.role_id == RoleId.DOCTOR:
            game.night.doctor_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🩺 Siz {target.full_name} ni davolashni tanladingiz."

        if action == "commissar" and player.role_id == RoleId.COMMISSAR:
            if target_id == user_id:
                return False, "❌ O'zingizni tekshira olmaysiz."
            game.night.commissar_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"🕵️ Siz {target.full_name} ni tekshiruvga tanladingiz."

        if action == "lover" and player.role_id == RoleId.LOVER:
            if target_id == user_id:
                return False, "❌ O'zingizni chalg'ita olmaysiz."
            game.night.lover_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"💃 Siz bu kecha {target.full_name} ning oldiga borasiz."

        if action == "lawyer" and player.role_id == RoleId.LAWYER:
            game.night.lawyer_target = target_id
            game.night.acted_users.add(user_id)
            self._check_night_complete(game)
            return True, f"⚖️ Siz {target.full_name} ni tekshiruvdan himoya qilasiz."

        return False, "❌ Bu harakat sizning rolingizga mos emas."

    def _check_night_complete(self, game: GameState) -> None:
        expected = game.expected_night_actors()
        if expected and expected.issubset(game.night.acted_users):
            game.phase_done_event.set()

    def submit_day_vote(self, chat_id: int, voter_id: int, target_id: int) -> Tuple[bool, str]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.VOTING:
            return False, "⏳ Hozir ovoz berish fazasi emas."
        voter = game.players.get(voter_id)
        if voter is None or not voter.alive:
            return False, "❌ Faqat tirik o'yinchilar ovoz bera oladi."

        if target_id == 0:
            game.day_votes[voter_id] = 0
            msg = "⏭️ Siz hech kimga ovoz bermadingiz."
        else:
            target = game.players.get(target_id)
            if target is None or not target.alive:
                return False, "❌ O'yinchi tirik emas."
            if target_id == voter_id:
                return False, "❌ O'zingizga ovoz bera olmaysiz."
            game.day_votes[voter_id] = target_id
            msg = f"🗳️ Siz {target.full_name} ga ovoz berdingiz."

        alive_ids = {p.user_id for p in game.alive_players()}
        if alive_ids.issubset(game.day_votes.keys()):
            game.phase_done_event.set()
        return True, msg

    def submit_lynch_vote(
        self,
        chat_id: int,
        voter_id: int,
        hang: bool,
    ) -> Tuple[bool, str, int, int]:
        game = self.games.get(chat_id)
        if game is None or game.phase != GamePhase.LYNCH:
            return False, "⏳ Hozir tasdiqlash fazasi emas.", 0, 0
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
        if eligible.issubset(game.lynch_votes.keys()):
            game.phase_done_event.set()

        label = "👍 Osilsin" if hang else "👎 Qolsin"
        return True, f"Ovozingiz qabul qilindi: {label}", yes_c, no_c

    # ---------------- CORE GAME LOOP ----------------

    async def _wait_phase(self, game: GameState, duration: int) -> None:
        game.phase_done_event.clear()
        try:
            await asyncio.wait_for(game.phase_done_event.wait(), timeout=duration)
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
                    f"⏳ Ro'yxatdan o'tish tugashiga <b>30 soniya</b> qoldi! "
                    f"(O'yinchilar: {len(game.players)})",
                )
            elif remaining <= 10 and not warned_10 and self.config.lobby_duration > 15:
                warned_10 = True
                await self._send_group(
                    game.chat_id,
                    f"⏳ <b>10 soniya</b> qoldi! Tezroq qo'shiling!",
                )

            step = min(2, remaining)
            try:
                await asyncio.wait_for(game.start_now_event.wait(), timeout=step)
                break
            except asyncio.TimeoutError:
                remaining -= step

        if len(game.players) < self.config.min_players:
            await self._send_group(
                game.chat_id,
                f"❌ Yetarli o'yinchi yig'ilmadi ({len(game.players)}/{self.config.min_players}). "
                "O'yin bekor qilindi.",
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

        for p in game.players.values():
            role = p.role
            if p.hero is not None:
                if role.can_deal_damage:
                    dmg, bonus = calculate_attack_damage(p)
                    hero_info = (
                        f"\n🦸 <b>Geroy:</b> {p.hero.label} (Lv.{p.hero_level})\n"
                        f"⚔️ <b>Hujum rejimi faol!</b> Zarbangiz <b>+{bonus}%</b> kuchaydi "
                        f"({role.base_damage} -> <b>{dmg} damage</b>)!"
                    )
                else:
                    def_pct = p.hero.defense_pct(p.hero_level, active=True)
                    hero_info = (
                        f"\n🦸 <b>Geroy:</b> {p.hero.label} (Lv.{p.hero_level})\n"
                        f"🛡️ <b>Himoya rejimi faol!</b> Kechasi geroy qalqonini yoqib "
                        f"zarbani <b>{def_pct}%</b> gacha kamaytira olasiz!"
                    )
            else:
                hero_info = "\n💡 Faol geroyingiz yo'q."

            team_info = ""
            if role.faction == Faction.MAFIA and len(mafia_team) > 1:
                team_info = f"\n🤝 <b>Mafiya jamoasi:</b> {mafia_names}"

            text = (
                f"🎭 <b>O'YIN BOSHLANDI! SIZNING ROLINGIZ:</b>\n\n"
                f"Rol: <b>{role.label}</b> ({role.faction_label})\n"
                f"❤️ Jon (HP): <b>{p.hp}/{p.max_hp}</b>\n\n"
                f"📜 {role.description}"
                f"{hero_info}"
                f"{team_info}"
            )
            await self._send_dm(p.user_id, text)

    async def _send_night_prompts(self, game: GameState) -> None:
        alive = game.alive_players()
        for p in alive:
            p.hero_shield_active = False
            p.blocked_this_night = False

            show_shield = (not p.role.can_deal_damage) and (p.hero is not None)
            shield_pct = p.hero.defense_pct(p.hero_level, active=True) if show_shield and p.hero else 0

            if p.role_id in (RoleId.DON, RoleId.MAFIA):
                targets = [t for t in alive if t.role.faction != Faction.MAFIA]
                dmg, bonus = calculate_attack_damage(p)
                bonus_txt = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Mafiya nishonini tanlang{bonus_txt}:",
                    reply_markup=night_targets_kb(game.chat_id, "mafia", targets),
                )
            elif p.role_id == RoleId.MANIAC:
                targets = [t for t in alive if t.user_id != p.user_id]
                dmg, bonus = calculate_attack_damage(p)
                bonus_txt = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Kimga hujum qilasiz{bonus_txt}?",
                    reply_markup=night_targets_kb(game.chat_id, "maniac", targets),
                )
            elif p.role_id == RoleId.SNIPER and p.ammo > 0:
                targets = [t for t in alive if t.user_id != p.user_id]
                dmg, bonus = calculate_attack_damage(p)
                bonus_txt = f" (⚔️ Geroy +{bonus}% -> {dmg} dmg)" if bonus > 0 else f" ({dmg} dmg)"
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Snayper o'qi (qoldi: {p.ammo}){bonus_txt}. Kimga otasiz?",
                    reply_markup=night_targets_kb(game.chat_id, "sniper", targets, allow_skip=True),
                )
            elif p.role_id == RoleId.DOCTOR:
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Kimni davolaysiz?",
                    reply_markup=night_targets_kb(
                        game.chat_id,
                        "doctor",
                        alive,
                        show_hero_shield=show_shield,
                        hero_shield_pct=shield_pct,
                    ),
                )
            elif p.role_id == RoleId.COMMISSAR:
                targets = [t for t in alive if t.user_id != p.user_id]
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Kimni tekshirasiz?",
                    reply_markup=night_targets_kb(
                        game.chat_id,
                        "commissar",
                        targets,
                        show_hero_shield=show_shield,
                        hero_shield_pct=shield_pct,
                    ),
                )
            elif p.role_id == RoleId.LOVER:
                targets = [t for t in alive if t.user_id != p.user_id]
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Kimning oldiga borasiz (harakatini bloklash)?",
                    reply_markup=night_targets_kb(
                        game.chat_id,
                        "lover",
                        targets,
                        show_hero_shield=show_shield,
                        hero_shield_pct=shield_pct,
                    ),
                )
            elif p.role_id == RoleId.LAWYER:
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Kimni Komissar tekshiruvidan himoya qilasiz?",
                    reply_markup=night_targets_kb(
                        game.chat_id,
                        "lawyer",
                        alive,
                        show_hero_shield=show_shield,
                        hero_shield_pct=shield_pct,
                    ),
                )
            elif show_shield:
                # Civilian / peaceful role with Hero!
                await self._send_dm(
                    p.user_id,
                    f"🌙 <b>{game.day_number}-TUN.</b> Sizda {p.hero.label} (Lv.{p.hero_level}) bor!\n"
                    f"🛡️ Geroy himoyasini yoqsangiz, hujum zarbasi <b>{shield_pct}%</b> ga kamayadi!",
                    reply_markup=night_shield_only_kb(game.chat_id, shield_pct),
                )

    def _select_mafia_strike(self, game: GameState) -> Tuple[Optional[PlayerState], Optional[PlayerState]]:
        """Choose the Mafia striker and target for the night."""
        active_votes: Dict[int, int] = {}
        for uid, tid in game.night.mafia_votes.items():
            p = game.players.get(uid)
            if p and p.alive and not p.blocked_this_night:
                active_votes[uid] = tid

        if not active_votes:
            return None, None

        # Don has priority if alive, not blocked, and voted
        don = next(
            (p for p in game.alive_by_role(RoleId.DON) if p.user_id in active_votes),
            None,
        )
        if don is not None:
            target = game.players.get(active_votes[don.user_id])
            return (don, target) if target and target.alive else (None, None)

        # Otherwise pick most-voted target and strongest surviving Mafia voter as striker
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
        bonus_str = (
            f" ({outcome.attacker_hero_name} Lv.{outcome.attacker_hero_level} +{outcome.hero_damage_bonus_pct}%)"
            if outcome.hero_damage_bonus_pct > 0 and outcome.attacker_hero_name
            else ""
        )
        if outcome.saved_by_doctor:
            return (
                f"🩺 {defender.mention_html} ga {attacker_label} hujum qildi, "
                f"ammo <b>Doktor</b> uni o'limdan saqlab qoldi!"
            )

        if outcome.killed:
            if outcome.used_hero_defense and outcome.defender_hero_name:
                return (
                    f"💀 {defender.mention_html} ({defender.role.label}) o'ldirildi! "
                    f"{attacker_label}{bonus_str} uning geroyi {outcome.defender_hero_name} "
                    f"(Lv.{outcome.defender_hero_level}, {outcome.defense_pct}% himoya) qalqonini yorib o'tdi "
                    f"(-{outcome.effective_damage} HP)!"
                )
            return (
                f"💀 {defender.mention_html} ({defender.role.label}) bu kecha halok bo'ldi! "
                f"({attacker_label}{bonus_str}, -{outcome.effective_damage} HP)"
            )

        if outcome.saved_by_shield_item:
            return (
                f"🛡️ {defender.mention_html} ga {attacker_label} hujum qildi, "
                f"ammo <b>Himoya buyumi</b> uni o'limdan qutqardi! (❤️ {defender.hp}/{defender.max_hp} HP)"
            )

        medkit_txt = " + 💊 Dorixona (+40 HP)" if outcome.used_medkit else ""
        if outcome.used_hero_defense and outcome.defender_hero_name:
            mode_txt = "faol qalqon" if outcome.hero_defense_active else "passiv qalqon"
            return (
                f"🛡️ {defender.mention_html} ga {attacker_label}{bonus_str} hujum qildi, "
                f"ammo uning geroyi <b>{outcome.defender_hero_name}</b> (Lv.{outcome.defender_hero_level}, "
                f"{mode_txt}: -{outcome.defense_pct}%) zarbani to'sdi! "
                f"Tirik qoldi: ❤️ <b>{defender.hp}/{defender.max_hp} HP</b>{medkit_txt}"
            )

        return (
            f"🩸 {defender.mention_html} yaralandi (-{outcome.effective_damage} HP), "
            f"ammo tirik qoldi! ❤️ <b>{defender.hp}/{defender.max_hp} HP</b>{medkit_txt}"
        )

    async def resolve_night(self, game: GameState) -> List[str]:
        """Resolve all submitted night actions and return morning report lines."""
        reports: List[str] = []

        # 1. Lover blocks target
        lovers = game.alive_by_role(RoleId.LOVER)
        if lovers and game.night.lover_target is not None:
            blocked_target = game.players.get(game.night.lover_target)
            if blocked_target and blocked_target.alive:
                blocked_target.blocked_this_night = True
                await self._send_dm(
                    blocked_target.user_id,
                    "💃 Bu kecha sizni Mashuqa chalg'itdi! Tungi harakatingiz amalga oshmadi.",
                )

        # 2. Lawyer protects from Commissar
        lawyer_protected_id: Optional[int] = None
        lawyers = game.alive_by_role(RoleId.LAWYER)
        if lawyers and not lawyers[0].blocked_this_night and game.night.lawyer_target is not None:
            lawyer_protected_id = game.night.lawyer_target

        # 3. Doctor heals
        doctor_healed_id: Optional[int] = None
        doctors = game.alive_by_role(RoleId.DOCTOR)
        if doctors and not doctors[0].blocked_this_night and game.night.doctor_target is not None:
            doc_target = game.players.get(game.night.doctor_target)
            if doc_target and doc_target.alive:
                doctor_healed_id = doc_target.user_id

        # 4. Commissar investigates
        commissars = game.alive_by_role(RoleId.COMMISSAR)
        if commissars and not commissars[0].blocked_this_night and game.night.commissar_target is not None:
            comm = commissars[0]
            target = game.players.get(game.night.commissar_target)
            if target and target.alive:
                used_fake_docs = False
                if target.user_id != lawyer_protected_id and target.role.faction != Faction.PEACEFUL:
                    if target.has_item("fake_docs"):
                        target.use_item_local("fake_docs")
                        await self.db.consume_item(target.user_id, "fake_docs")
                        used_fake_docs = True

                if target.user_id == lawyer_protected_id or used_fake_docs:
                    verdict = "👤 Tinch aholi (hujjatlari toza)"
                elif target.role.faction == Faction.MAFIA:
                    verdict = f"🚨 MAFIYA! ({target.role.label})"
                elif target.role_id == RoleId.MANIAC:
                    verdict = "🔪 MANYAK! (Xavfli qotil)"
                else:
                    verdict = "👤 Tinch aholi"

                await self._send_dm(
                    comm.user_id,
                    f"🕵️ <b>Tekshiruv natijasi:</b>\n{target.full_name} — <b>{verdict}</b>",
                )

        # 5. Collect attacks: Mafia, Maniac, Sniper
        attack_queue: List[Tuple[PlayerState, PlayerState, str]] = []

        mafia_striker, mafia_target = self._select_mafia_strike(game)
        if mafia_striker and mafia_target:
            attack_queue.append((mafia_striker, mafia_target, "🎩 Mafiya"))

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

        attacked_ids = set()
        for attacker, defender, label in attack_queue:
            if not defender.alive:
                continue
            attacked_ids.add(defender.user_id)
            outcome = resolve_attack(
                attacker,
                defender,
                is_healed_by_doctor=(defender.user_id == doctor_healed_id),
            )
            # Persist any consumed shop items in DB
            if outcome.saved_by_shield_item:
                await self.db.consume_item(defender.user_id, "shield")
            if outcome.used_medkit:
                await self.db.consume_item(defender.user_id, "medkit")

            reports.append(self._format_combat_report(outcome, label, defender))

        # If doctor healed a wounded player who wasn't attacked tonight, restore +40 HP
        if doctor_healed_id is not None and doctor_healed_id not in attacked_ids:
            healed = game.players.get(doctor_healed_id)
            if healed and healed.alive and healed.hp < healed.max_hp:
                healed.hp = min(healed.max_hp, healed.hp + 40)
                await self._send_dm(
                    healed.user_id,
                    f"🩺 Doktor sizni davoladi! Hozirgi joningiz: ❤️ {healed.hp}/{healed.max_hp} HP",
                )

        if not reports:
            reports.append("🌅 Tun tinch o'tdi — hech kim jabrlanmadi!")

        game.night.clear()
        return reports

    async def _run_day_voting(self, game: GameState) -> Optional[str]:
        """Run voting + lynch confirmation; return report text if someone was lynched."""
        game.phase = GamePhase.VOTING
        game.day_votes.clear()

        alive = game.alive_players()
        await self._send_group(
            game.chat_id,
            f"🗳️ <b>OVOZ BERISH BOSHLANDI!</b> ({self.config.vote_duration} soniya)\n"
            "Shaxsiy xabarda (bot lichkasida) shubhali o'yinchiga ovoz bering!",
        )

        for p in alive:
            targets = [t for t in alive if t.user_id != p.user_id]
            await self._send_dm(
                p.user_id,
                f"🗳️ <b>{game.day_number}-KUN OVOZ BERISH.</b> Kimni osishga nomzod qilasiz?",
                reply_markup=vote_targets_kb(game.chat_id, targets),
            )

        await self._wait_phase(game, self.config.vote_duration)

        counts = Counter(tid for tid in game.day_votes.values() if tid != 0)
        if not counts:
            await self._send_group(game.chat_id, "🤷 Hech kim ovoz bermadi. Bugun hech kim osilmadi.")
            return None

        top = counts.most_common(2)
        if len(top) >= 2 and top[0][1] == top[1][1]:
            await self._send_group(
                game.chat_id,
                "⚖️ Ovozlar teng keldi! Bugun hech kim osilmadi.",
            )
            return None

        candidate_id, vote_num = top[0]
        candidate = game.players.get(candidate_id)
        if candidate is None or not candidate.alive:
            return None

        # Lynch confirmation in group
        game.phase = GamePhase.LYNCH
        game.lynch_candidate_id = candidate_id
        game.lynch_votes.clear()

        await self._send_group(
            game.chat_id,
            f"⚖️ <b>HUKM TASDIQLASH ({self.config.lynch_duration} soniya)</b>\n\n"
            f"Nomzod: {candidate.mention_html} ({vote_num} ta ovoz)\n"
            "Haqiqatan ham bu o'yinchi osilsinmi?",
            reply_markup=lynch_kb(game.chat_id, 0, 0),
        )

        await self._wait_phase(game, self.config.lynch_duration)

        yes_voters = [uid for uid, hang in game.lynch_votes.items() if hang]
        no_count = sum(1 for hang in game.lynch_votes.values() if not hang)

        if len(yes_voters) > no_count:
            candidate.alive = False
            candidate.hp = 0
            msg = (
                f"🪢 Shahar qarori bilan {candidate.mention_html} osildi!\n"
                f"Uning roli: <b>{candidate.role.label}</b> ({candidate.role.faction_label})"
            )

            # Kamikadze revenge explosion (uses Hero damage % vs victim's Hero defense %!)
            if candidate.role_id == RoleId.KAMIKAZE and yes_voters:
                alive_yes = [
                    game.players[uid]
                    for uid in yes_voters
                    if uid in game.players and game.players[uid].alive
                ]
                if alive_yes:
                    victim = random.choice(alive_yes)
                    outcome = resolve_attack(candidate, victim)
                    if outcome.saved_by_shield_item:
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
            f"🕊️ {candidate.mention_html} oqlandi (👍 {len(yes_voters)} / 👎 {no_count})!",
        )
        return None

    async def _finish_game(self, game: GameState, winner_side: str) -> None:
        game.phase = GamePhase.FINISHED

        banner_map = {
            "peaceful": "🏙️ <b>TINCH AHOLI G'ALABA QOZONDI!</b>",
            "mafia": "🎩 <b>MAFIYA G'ALABA QOZONDI!</b>",
            "maniac": "🔪 <b>MANYAK G'ALABA QOZONDI!</b>",
            "draw": "🤝 <b>O'YIN DURRANG BILAN TUGADI!</b>",
        }
        header = banner_map.get(winner_side, "🏁 <b>O'YIN TUGADI!</b>")

        lines: List[str] = [header, "", "📋 <b>O'yinchilar natijalari:</b>"]
        for p in game.players.values():
            won = (
                (winner_side == "peaceful" and p.role.faction == Faction.PEACEFUL)
                or (winner_side == "mafia" and p.role.faction == Faction.MAFIA)
                or (winner_side == "maniac" and p.role_id == RoleId.MANIAC)
            )
            coin_reward = self.config.win_coin_reward if won else self.config.participation_coin_reward
            olmos_reward = self.config.win_olmos_reward if won else 0
            coin_reward += p.kills * self.config.kill_coin_bonus
            if p.damage_blocked > 0:
                coin_reward += self.config.hero_block_coin_bonus

            await self.db.record_game_result(
                user_id=p.user_id,
                won=won,
                kills=p.kills,
                damage_dealt=p.damage_dealt,
                damage_blocked=p.damage_blocked,
                reward_coin=coin_reward,
                reward_olmos=olmos_reward,
            )

            status_icon = "🏆" if won else ("❤️" if p.alive else "💀")
            stats_bits = []
            if p.damage_dealt > 0:
                stats_bits.append(f"⚔️{p.damage_dealt}")
            if p.damage_blocked > 0:
                stats_bits.append(f"🛡️{p.damage_blocked}")
            stat_str = f" ({' '.join(stats_bits)})" if stats_bits else ""
            olmos_str = f" +{olmos_reward}💎" if olmos_reward > 0 else ""

            lines.append(
                f"{status_icon} {p.mention_html} — {p.role.label}{p.hero_badge}{stat_str} "
                f"➜ +{coin_reward}💵{olmos_str}"
            )

        await self._send_group(game.chat_id, "\n".join(lines))
        self.games.pop(game.chat_id, None)

    def format_alive_list(self, game: GameState) -> str:
        alive = game.alive_players()
        lines = [f"👥 <b>Tirik o'yinchilar ({len(alive)}):</b>"]
        for idx, p in enumerate(alive, start=1):
            lines.append(f"{idx}. {p.mention_html} — ❤️ {p.hp}/{p.max_hp} HP{p.hero_badge}")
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
                f"🎭 <b>O'YIN BOSHLANDI!</b> ({len(game.players)} ta o'yinchi)\n"
                "Hammaga rollar shaxsiy xabarda yuborildi. Shahar uyquga ketmoqda...",
            )

            while game.phase != GamePhase.FINISHED:
                game.day_number += 1

                # -------- NIGHT --------
                game.phase = GamePhase.NIGHT
                game.night.clear()
                await self._send_group(
                    game.chat_id,
                    f"🌙 <b>{game.day_number}-TUN BOSHLANDI</b> ({self.config.night_duration} soniya)\n"
                    "Aktiv rollar va Geroy egalari shaxsiy xabarda tanlov qiling!",
                )
                await self._send_night_prompts(game)
                await self._wait_phase(game, self.config.night_duration)

                morning_reports = await self.resolve_night(game)
                await self._send_group(
                    game.chat_id,
                    f"☀️ <b>{game.day_number}-TONG OTDI!</b>\n\n"
                    + "\n".join(morning_reports)
                    + "\n\n"
                    + self.format_alive_list(game),
                )

                winner = game.check_winner()
                if winner is not None:
                    await self._finish_game(game, winner)
                    return

                # -------- DAY DISCUSSION --------
                game.phase = GamePhase.DAY
                await self._send_group(
                    game.chat_id,
                    f"💬 <b>MUHOKAMA VAQTI</b> ({self.config.day_duration} soniya)\n"
                    "Mafiyani aniqlash uchun guruhda muhokama qiling!",
                )
                await asyncio.sleep(self.config.day_duration)

                # -------- VOTING & LYNCH --------
                await self._run_day_voting(game)

                winner = game.check_winner()
                if winner is not None:
                    await self._finish_game(game, winner)
                    return

        except asyncio.CancelledError:
            logger.info("Game loop cancelled for chat %s", game.chat_id)
        except Exception:
            logger.exception("Unexpected error in game loop for chat %s", game.chat_id)
            await self._send_group(
                game.chat_id,
                "⚠️ O'yinda kutilmagan texnik xatolik yuz berdi. O'yin to'xtatildi.",
            )
            self.games.pop(game.chat_id, None)
