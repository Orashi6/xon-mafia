from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import datetime as dt
import re
import secrets
import time
from html import escape
from typing import Deque, Dict, List, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import Config
from bot.database import GROUP_VIP_PRICE_OLMOS, VALID_GAME_MODES, Database, GroupSettings
from bot.game.engine import GameManager
from bot.game.state import GamePhase
from bot.handlers.admin import extract_phase_media
from bot.handlers.chat_keeper import (
    MUTED_PERMISSIONS,
    _get_chat_admin_ids,
    extract_deleted_preview,
    mark_member_event_seen,
    send_group_log,
)
from bot.handlers.community import convert_or_calc_weight
from bot.keyboards.builders import group_roles_kb, group_settings_kb, group_timers_kb, lobby_kb

router = Router(name="game_group")

TAG_ALL_RE = re.compile(r"^@all(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
LINK_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|telegram\.dog/\S+)",
    re.IGNORECASE,
)
TAG_COOLDOWN_SECONDS = 60.0
TAG_BATCH_SIZE = 5
WELCOME_AUTO_DELETE_SECONDS = 30
DROP_EXPIRE_SECONDS = 300
DROP_MAX_WINNERS = 20
FLOOD_LIMIT = 5
FLOOD_WINDOW_SECONDS = 4.0
FLOOD_MUTE_SECONDS = 300
_tag_cooldowns: Dict[int, float] = {}
_active_tag_tasks: Dict[int, asyncio.Task] = {}
_flood_tracker: Dict[Tuple[int, int], Deque[float]] = {}
_bg_tasks: Set[asyncio.Task] = set()


def _spawn_bg(coro) -> asyncio.Task:
    """Keep a strong reference to background tasks until completion."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _bg_tasks.discard(t)
        if not t.cancelled():
            t.exception()  # consume exception so asyncio doesn't warn on transient failures

    task.add_done_callback(_done)
    return task
_MODE_ALIASES = {
    "classic": "classic",
    "klassik": "classic",
    "fast": "fast",
    "tezkor": "fast",
    "mega": "mega",
    "megamod": "mega",
    "zombie": "zombie",
    "zombi": "zombie",
    "para": "para",
    "juft": "para",
    "clan": "clan",
    "klan": "clan",
}


def has_disallowed_link(text: str) -> bool:
    return bool(LINK_RE.search(text or ""))


def record_flood_hit(chat_id: int, user_id: int, now: Optional[float] = None) -> bool:
    """Return True if user sent >= FLOOD_LIMIT messages within FLOOD_WINDOW_SECONDS."""
    ts = time.monotonic() if now is None else now
    if len(_flood_tracker) > 2000:
        stale = [k for k, dq in _flood_tracker.items() if not dq or (ts - dq[-1]) > 30.0]
        for k in stale:
            _flood_tracker.pop(k, None)
        if len(_flood_tracker) > 2000:
            _flood_tracker.clear()
    key = (chat_id, user_id)
    dq = _flood_tracker.get(key)
    if dq is None:
        dq = deque(maxlen=FLOOD_LIMIT + 1)
        _flood_tracker[key] = dq
    while dq and (ts - dq[0]) > FLOOD_WINDOW_SECONDS:
        dq.popleft()
    dq.append(ts)
    if len(dq) >= FLOOD_LIMIT:
        dq.clear()
        return True
    return False


@dataclass
class ActiveDrop:
    drop_id: str
    chat_id: int
    creator_id: int
    creator_name: str
    currency: str  # "xon_coin" | "olmos"
    total_amount: int
    shares: List[int]
    claimed: List[Tuple[int, str, int]] = field(default_factory=list)
    claimed_ids: Set[int] = field(default_factory=set)
    closed: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message_id: Optional[int] = None
    expire_task: Optional[asyncio.Task] = None


_active_drops: Dict[str, ActiveDrop] = {}


def parse_drop_args(args_str: str) -> Tuple[Optional[Tuple[int, str, int]], str]:
    """Parse '/drop <amount> [olmos|coin] [winners]' arguments.

    Returns ((amount, currency, winners), '') on success or (None, error_message).
    """
    tokens = (args_str or "").strip().split()
    if not tokens:
        return None, (
            "🎁 <b>Sovg'a tarqatish</b>\n\n"
            "• <code>/drop 500</code> — 500 💵 (5 kishiga)\n"
            "• <code>/drop 500 10</code> — 500 💵 (10 kishiga)\n"
            "• <code>/drop 10 olmos 2</code> — 10 💎 (2 kishiga)"
        )

    currency = "xon_coin"
    currency_set = False
    nums: List[int] = []
    olmos_words = {"olmos", "diamond", "diamonds", "💎", "ol"}
    coin_words = {"coin", "xon", "xon_coin", "pul", "💵"}

    for tok in tokens:
        low = tok.lower()
        clean_num = low.replace(",", "").replace("_", "")
        if clean_num.isdigit():
            nums.append(int(clean_num))
        elif low in olmos_words and not currency_set:
            currency = "olmos"
            currency_set = True
        elif low in coin_words and not currency_set:
            currency = "xon_coin"
            currency_set = True
        else:
            return None, "❌ Noto'g'ri format. Masalan: <code>/drop 500</code> yoki <code>/drop 10 olmos 2</code>"

    if not nums or len(nums) > 2:
        return None, "❌ Miqdor kiriting. Masalan: <code>/drop 500</code> yoki <code>/drop 500 5</code>"

    amount = nums[0]
    min_amount = 1 if currency == "olmos" else 10
    if amount < min_amount:
        label = "💎 Olmos" if currency == "olmos" else "💵 Xon Coin"
        return None, f"❌ Minimal tarqatish miqdori: <b>{min_amount} {label}</b>."

    winners = nums[1] if len(nums) == 2 else min(5, amount)
    if winners < 1 or winners > DROP_MAX_WINNERS:
        return None, f"❌ O'rinlar soni 1 dan {DROP_MAX_WINNERS} gacha bo'lishi kerak."
    if amount < winners:
        return None, "❌ Miqdor g'oliblar sonidan kam bo'lmasligi kerak."

    return (amount, currency, winners), ""


def split_drop_shares(amount: int, winners: int) -> List[int]:
    base, rem = divmod(amount, winners)
    return [base + (1 if i < rem else 0) for i in range(winners)]


def _drop_currency_meta(currency: str) -> Tuple[str, str]:
    if currency == "olmos":
        return "💎", "Olmos"
    return "💵", "Xon Coin"


def _render_drop_text(drop: ActiveDrop, *, expired: bool = False) -> str:
    emoji, name = _drop_currency_meta(drop.currency)
    creator_link = f'<a href="tg://user?id={drop.creator_id}">{escape(drop.creator_name)}</a>'
    total_slots = len(drop.shares)
    claimed_cnt = len(drop.claimed)

    lines = [
        "🎁 <b>SOVG'A TARQATISH</b>\n",
        f"👤 Kimdan: {creator_link}\n"
        f"💰 Jami: <b>{drop.total_amount:,} {emoji} {name}</b>\n"
        f"👥 O'rinlar: <b>{claimed_cnt} / {total_slots}</b>"
    ]
    if drop.claimed:
        lines.append("")
        lines.append("<b>Olganlar:</b>")
        for uid, uname, share in drop.claimed:
            ulink = f'<a href="tg://user?id={uid}">{escape(uname)}</a>'
            lines.append(f"    • {ulink} — <b>+{share:,} {emoji}</b>")

    if expired:
        lines.append("\n⌛ <i>Muddat tugadi · Qoldiq egasiga qaytarildi.</i>")
    elif drop.closed:
        lines.append("\n🎉 <b>Barcha sovg'alar tarqatildi!</b>")
    return "\n".join(lines)


def _drop_claim_kb(drop: ActiveDrop) -> Optional[InlineKeyboardMarkup]:
    remaining = len(drop.shares) - len(drop.claimed)
    if drop.closed or remaining <= 0:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎁 Olish ({remaining} ta qoldi)",
                    callback_data=f"drop:claim:{drop.drop_id}",
                )
            ]
        ]
    )


def build_tag_batches(
    members: List[Tuple[int, str]],
    *,
    exclude_ids: Set[int] | None = None,
    batch_size: int = TAG_BATCH_SIZE,
) -> List[List[Tuple[int, str]]]:
    excluded = exclude_ids or set()
    filtered = [(uid, name) for uid, name in members if uid not in excluded]
    return [filtered[i:i + batch_size] for i in range(0, len(filtered), batch_size)]


def _is_group(message: Message) -> bool:
    return message.chat.type in ("group", "supergroup")


async def _is_group_admin(
    bot,
    chat_id: int,
    user_id: int,
    config: Config,
    *,
    sender_chat_id: int | None = None,
) -> bool:
    # Anonymous group admin / owner posting as the group itself
    if sender_chat_id is not None and sender_chat_id == chat_id:
        return True
    if user_id in config.admin_ids:
        return True
    if bot is not None:
        try:
            admin_ids = await _get_chat_admin_ids(bot, chat_id)
            if user_id in admin_ids:
                return True
        except Exception:
            pass
    return False


async def _can_manage_game(message: Message, creator_id: int, config: Config) -> bool:
    if message.from_user is None:
        return False
    if message.from_user.id == creator_id:
        return True
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    return await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    )


def _settings_text(gs: GroupSettings) -> str:
    mode_descs = {
        "classic": "🎩 Klassik (40s tun / 45s kun)",
        "fast": "⚡ Tezkor (25s tun/kun)",
        "mega": "🔥 Mega (Tinch aholisiz · hammaga maxsus rol!)",
        "zombie": "🧟 Zombi rejimi (2 zombi, Don va Qotil immunitetli)",
        "para": "💞 Paralar jangi (juftliklar + bog'langan o'lim)",
        "clan": "⚔️ Klanlar jangi (🔴 Qizil vs 🔵 Ko'k)",
    }
    mode_desc = mode_descs.get(gs.mode, mode_descs["classic"])
    disabled_note = (
        f"\n• O'chirilgan rollar: <b>{len(gs.disabled_roles)} ta</b>"
        if gs.disabled_roles
        else ""
    )
    timer_parts = []
    if gs.lobby_time > 0:
        timer_parts.append(f"Lobbi {gs.lobby_time}s")
    if gs.night_time > 0:
        timer_parts.append(f"Tun {gs.night_time}s")
    if gs.day_time > 0:
        timer_parts.append(f"Kun {gs.day_time}s")
    if gs.vote_time > 0:
        timer_parts.append(f"Ovoz {gs.vote_time}s")
    timer_note = f"\n⏱️ Maxsus taymer: <b>{' · '.join(timer_parts)}</b>" if timer_parts else ""
    return (
        "⚙️ <b>GURUH SOZLAMALARI</b>\n\n"
        f"🎮 Rejim: <b>{mode_desc}</b>\n"
        f"🎒 Buyumlar: <b>{'✅' if gs.allow_items else '❌'}</b>  ·  "
        f"👑 Geroylar: <b>{'✅' if gs.allow_heroes else '❌'}</b>  ·  "
        f"🌪️ Hodisalar: <b>{'✅' if gs.random_events else '❌'}</b>\n"
        f"🌙 Tungi sukunat: <b>{'✅' if gs.night_silence else '❌'}</b>  ·  "
        f"💀 O'liklar: <b>{'✅' if gs.dead_silence else '❌'}</b>  ·  "
        f"👀 Tomoshabin: <b>{'✅' if gs.spectator_silence else '❌'}</b>\n"
        f"👋 Welcome: <b>{'✅' if gs.welcome_enabled else '❌'}</b>  ·  "
        f"🔗 Anti-link: <b>{'✅' if gs.anti_link else '❌'}</b>  ·  "
        f"🌊 Anti-flood: <b>{'✅' if gs.anti_flood else '❌'}</b>\n"
        f"👑 Faqat admin boshlaydi: <b>{'✅' if gs.admin_only_start else '❌'}</b>  ·  "
        f"👥 Min. o'yinchi: <b>{gs.min_players}</b>  ·  "
        f"⚖️ Kg ↔ Gramm: <b>{'✅' if gs.weight_converter else '❌'}</b>"
        f"{timer_note}"
        f"{disabled_note}"
        "\n\n"
        "<i>Tez boshlash: <code>/game mega</code> · <code>/game zombi</code> · <code>/game para</code> · <code>/game clan</code>\n"
        "Tun/Kun rasmi: rasmga reply qilib <code>/setnight</code> · <code>/setday</code></i>"
    )


def _group_timers_text(gs: GroupSettings) -> str:
    l_t = f"<b>{gs.lobby_time}s</b>" if gs.lobby_time > 0 else "<i>Standart (90s)</i>"
    n_t = f"<b>{gs.night_time}s</b>" if gs.night_time > 0 else "<i>Standart (40s)</i>"
    d_t = f"<b>{gs.day_time}s</b>" if gs.day_time > 0 else "<i>Standart (45s)</i>"
    v_t = f"<b>{gs.vote_time}s</b>" if gs.vote_time > 0 else "<i>Standart (45s)</i>"
    return (
        "⏱️ <b>GURUH TAYMERLARI</b>\n\n"
        f"📋 Ro'yxat (Lobbi): {l_t}\n"
        f"🌃 Tun davomiyligi: {n_t}\n"
        f"☀️ Kunduzgi muhokama: {d_t}\n"
        f"🗳️ Ovoz berish: {v_t}"
        "\n\n"
        "<i>Har bir tugmani bosib vaqtni almashtiring:</i>"
    )


def _group_roles_text(gs: GroupSettings) -> str:
    return (
        "🎭 <b>GURUH ROLLARI SOZLAMASI</b>\n\n"
        "Qaysi rollar bu guruh o'yinlarida qatnashishini tanlang:\n"
        "✅ — yoqilgan · ❌ — o'chirilgan\n\n"
        "<i>🤵🏼‍♂️ Don va 👨🏼 Tinch aholi doim faol qoladi.</i>"
    )


@router.message(Command("game"))
async def cmd_game(
    message: Message,
    command: CommandObject,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_group(message):
        await message.answer(
            "👥 Mafia o'yinini faqat <b>guruhda</b> boshlash mumkin!\n"
            "Botni guruhingizga qo'shing va <code>/game</code> yozing.",
            parse_mode="HTML",
        )
        return
    if message.from_user is None:
        return

    gs = await db.get_group_settings(message.chat.id)
    if gs.admin_only_start:
        sender_chat_id = message.sender_chat.id if message.sender_chat else None
        if not await _is_group_admin(
            message.bot,
            message.chat.id,
            message.from_user.id,
            config,
            sender_chat_id=sender_chat_id,
        ):
            await message.answer("❌ Bu guruhda o'yinni faqat guruh adminlari boshlay oladi.")
            return

    raw_arg = (command.args or "").strip().lower().split()[0] if (command.args or "").strip() else ""
    mode_override = _MODE_ALIASES.get(raw_arg) if raw_arg else None
    if raw_arg and mode_override is None:
        await message.answer(
            "🎮 <b>Mavjud rejimlar:</b>\n"
            "• <code>/game</code> — guruh rejimi\n"
            "• <code>/game mega</code> — 🔥 Mega rejim (tinch aholisiz!)\n"
            "• <code>/game zombi</code> — 🧟 Zombi rejimi\n"
            "• <code>/game para</code> — 💞 Paralar jangi\n"
            "• <code>/game clan</code> — ⚔️ Klanlar jangi\n"
            "• <code>/game fast</code> — ⚡ Tezkor rejim",
            parse_mode="HTML",
        )
        return

    if game_manager.has_active_game(message.chat.id):
        await game_manager.repost_lobby_message(message.chat.id)
        return

    ok, msg = await game_manager.create_lobby(
        chat_id=message.chat.id,
        creator_id=message.from_user.id,
        creator_name=message.from_user.full_name,
        creator_username=message.from_user.username,
        mode_override=mode_override,
        chat_username=message.chat.username,
    )
    if not ok:
        await message.answer(msg)


@router.message(Command("startgame"))
async def cmd_startgame(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    _, msg = await game_manager.force_start(message.chat.id)
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("extend"))
async def cmd_extend(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    _, msg = await game_manager.extend_lobby(message.chat.id, seconds=30)
    await message.answer(msg)


@router.message(Command("leave"))
async def cmd_leave(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message) or message.from_user is None:
        return
    _, msg = await game_manager.leave_lobby(message.chat.id, message.from_user.id)
    await message.answer(msg)


@router.message(Command("players"))
async def cmd_players(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    game = game_manager.get_game(message.chat.id)
    if game is None:
        await message.answer("❌ Bu guruhda faol o'yin yo'q.")
        return
    await message.answer(
        game_manager.format_alive_list(game, include_roles=(game.phase != GamePhase.LOBBY)),
        parse_mode="HTML",
    )


@router.message(Command("stopgame"))
async def cmd_stopgame(message: Message, game_manager: GameManager, config: Config) -> None:
    if not _is_group(message):
        return
    game = game_manager.get_game(message.chat.id)
    if game is None:
        await message.answer("❌ Bu guruhda faol o'yin yo'q.")
        return
    if not await _can_manage_game(message, game.creator_id, config):
        await message.answer("❌ Faqat o'yin yaratuvchisi yoki guruh admini o'yinni to'xtata oladi.")
        return
    _, msg = await game_manager.stop_game(message.chat.id)
    await message.answer(msg)


@router.message(Command("tep", "kickplayer"))
async def cmd_tep_player(
    message: Message,
    command: CommandObject,
    game_manager: GameManager,
    config: Config,
) -> None:
    """Kick an AFK or disruptive player from lobby/active game by roster number or reply."""
    if not _is_group(message) or message.from_user is None:
        return
    game = game_manager.get_game(message.chat.id)
    if game is None:
        await message.answer("❌ Bu guruhda faol o'yin yo'q.")
        return
    if not await _can_manage_game(message, game.creator_id, config):
        await message.answer("❌ Faqat o'yin yaratuvchisi yoki guruh admini o'yinchini chetlata oladi.")
        return

    target_ref: str | int | None = None
    arg = (command.args or "").strip()
    if arg:
        target_ref = arg.split()[0]
    elif message.reply_to_message and message.reply_to_message.from_user:
        target_ref = message.reply_to_message.from_user.id

    if target_ref is None:
        await message.answer(
            "👢 Format: <code>/tep &lt;raqam&gt;</code> (raqamni <code>/players</code> dan ko'ring) yoki o'yinchiga reply qiling.",
            parse_mode="HTML",
        )
        return

    ok, msg = await game_manager.kick_player_from_game(message.chat.id, target_ref)
    if not ok:
        await message.answer(msg, parse_mode="HTML")
    elif game.phase == GamePhase.LOBBY:
        await message.answer(msg, parse_mode="HTML")


@router.message(Command("groupvip"))
async def cmd_group_vip(message: Message, db: Database) -> None:
    if not _is_group(message) or message.from_user is None:
        await message.answer("👑 Bu buyruq guruh ichida ishlaydi.")
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    gs = await db.get_group_settings(message.chat.id)
    if gs.is_vip:
        await message.answer(
            f"👑 Bu guruhda <b>Guruh VIP</b> allaqachon faol (2x Xon Coin mukofoti)!\n"
            f"Muddat: <code>{(gs.vip_until or '')[:10]}</code>",
            parse_mode="HTML",
        )
        return
    ok, msg = await db.activate_group_vip(
        message.chat.id,
        message.from_user.id,
        days=30,
        olmos_cost=GROUP_VIP_PRICE_OLMOS,
        chat_title=getattr(message.chat, "title", "") or "",
    )
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("settings", "setting"))
async def cmd_group_settings(message: Message, db: Database, config: Config) -> None:
    if not _is_group(message) or message.from_user is None:
        await message.answer("⚙️ Bu buyruq faqat guruh adminlari uchun guruh ichida ishlaydi.")
        return
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    ):
        await message.answer("❌ Faqat guruh adminlari sozlamalarni o'zgartira oladi.")
        return
    gs = await db.get_group_settings(message.chat.id)
    await message.answer(_settings_text(gs), parse_mode="HTML", reply_markup=group_settings_kb(gs))


@router.callback_query(F.data.startswith("gset:"))
async def cb_group_settings(cb: CallbackQuery, db: Database, config: Config) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    chat_id = int(parts[1])
    field = parts[2]
    if not await _is_group_admin(cb.bot, chat_id, cb.from_user.id, config):
        await cb.answer("❌ Faqat guruh adminlari uchun!", show_alert=True)
        return

    gs = await db.get_group_settings(chat_id)
    if field == "roles":
        if cb.message is not None:
            try:
                await cb.message.edit_text(
                    _group_roles_text(gs),
                    parse_mode="HTML",
                    reply_markup=group_roles_kb(gs),
                )
            except TelegramAPIError:
                pass
        await cb.answer()
        return
    if field == "timers":
        if cb.message is not None:
            try:
                await cb.message.edit_text(
                    _group_timers_text(gs),
                    parse_mode="HTML",
                    reply_markup=group_timers_kb(gs),
                )
            except TelegramAPIError:
                pass
        await cb.answer()
        return
    if field == "back":
        if cb.message is not None:
            try:
                await cb.message.edit_text(
                    _settings_text(gs),
                    parse_mode="HTML",
                    reply_markup=group_settings_kb(gs),
                )
            except TelegramAPIError:
                pass
        await cb.answer()
        return

    if field == "mode":
        idx = VALID_GAME_MODES.index(gs.mode) if gs.mode in VALID_GAME_MODES else 0
        next_mode = VALID_GAME_MODES[(idx + 1) % len(VALID_GAME_MODES)]
        gs = await db.update_group_settings(chat_id, mode=next_mode)
    elif field == "items":
        gs = await db.update_group_settings(chat_id, allow_items=not gs.allow_items)
    elif field == "heroes":
        gs = await db.update_group_settings(chat_id, allow_heroes=not gs.allow_heroes)
    elif field == "events":
        gs = await db.update_group_settings(chat_id, random_events=not gs.random_events)
    elif field == "night":
        gs = await db.update_group_settings(chat_id, night_silence=not gs.night_silence)
    elif field == "dead":
        gs = await db.update_group_settings(chat_id, dead_silence=not gs.dead_silence)
    elif field == "spec":
        gs = await db.update_group_settings(chat_id, spectator_silence=not gs.spectator_silence)
    elif field == "welc":
        gs = await db.update_group_settings(chat_id, welcome_enabled=not gs.welcome_enabled)
    elif field == "link":
        gs = await db.update_group_settings(chat_id, anti_link=not gs.anti_link)
    elif field == "flood":
        gs = await db.update_group_settings(chat_id, anti_flood=not gs.anti_flood)
    elif field == "adminstart":
        gs = await db.update_group_settings(chat_id, admin_only_start=not gs.admin_only_start)
    elif field == "minp":
        next_min = {4: 5, 5: 6, 6: 4}.get(gs.min_players, 4)
        gs = await db.update_group_settings(chat_id, min_players=next_min)
    elif field == "weight":
        gs = await db.update_group_settings(chat_id, weight_converter=not gs.weight_converter)

    if cb.message is not None:
        try:
            await cb.message.edit_text(
                _settings_text(gs),
                parse_mode="HTML",
                reply_markup=group_settings_kb(gs),
            )
        except TelegramAPIError:
            pass
    if field in ("mode", "items", "heroes", "events", "night", "dead", "spec", "welc", "link", "flood", "adminstart", "minp", "weight") and cb.message is not None:
        adm_tag = f'<a href="tg://user?id={cb.from_user.id}">{escape(cb.from_user.full_name)}</a> [<code>{cb.from_user.id}</code>]'
        await send_group_log(
            cb.bot,
            db,
            cb.message.chat,
            "⚙️ Guruh sozlamasi o'zgardi",
            f"👮 Admin: {adm_tag}\n🔧 Bo'lim: <b>{escape(field)}</b> · Rejim: <b>{escape(gs.mode)}</b>",
            actor_id=cb.from_user.id,
        )
    await cb.answer("✅ Saqlandi")


@router.callback_query(F.data.startswith("gtimer:"))
async def cb_group_timers(cb: CallbackQuery, db: Database, config: Config) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    chat_id = int(parts[1])
    kind = parts[2]
    if not await _is_group_admin(cb.bot, chat_id, cb.from_user.id, config):
        await cb.answer("❌ Faqat guruh adminlari uchun!", show_alert=True)
        return

    gs = await db.get_group_settings(chat_id)
    cycles = {
        "lobby": (0, 45, 60, 90, 120),
        "night": (0, 25, 40, 60),
        "day": (0, 30, 45, 60, 90),
        "vote": (0, 25, 45, 60),
    }
    if kind == "reset":
        gs = await db.update_group_settings(chat_id, lobby_time=0, night_time=0, day_time=0, vote_time=0)
    elif kind in cycles:
        seq = cycles[kind]
        cur_val = getattr(gs, f"{kind}_time")
        nxt = seq[(seq.index(cur_val) + 1) % len(seq)] if cur_val in seq else seq[1]
        gs = await db.update_group_settings(chat_id, **{f"{kind}_time": nxt})

    if cb.message is not None:
        try:
            await cb.message.edit_text(
                _group_timers_text(gs),
                parse_mode="HTML",
                reply_markup=group_timers_kb(gs),
            )
        except TelegramAPIError:
            pass
        adm_tag = f'<a href="tg://user?id={cb.from_user.id}">{escape(cb.from_user.full_name)}</a> [<code>{cb.from_user.id}</code>]'
        await send_group_log(
            cb.bot,
            db,
            cb.message.chat,
            "⏱️ O'yin taymerlari o'zgardi",
            f"👮 Admin: {adm_tag}\n🔧 Taymer: <b>{escape(kind)}</b>",
            actor_id=cb.from_user.id,
        )
    await cb.answer("✅ Saqlandi")


@router.callback_query(F.data.startswith("grole:"))
async def cb_group_role_toggle(cb: CallbackQuery, db: Database, config: Config) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    chat_id = int(parts[1])
    role_val = parts[2]
    if not await _is_group_admin(cb.bot, chat_id, cb.from_user.id, config):
        await cb.answer("❌ Faqat guruh adminlari uchun!", show_alert=True)
        return

    gs = await db.toggle_group_role(chat_id, role_val)
    if cb.message is not None:
        try:
            await cb.message.edit_text(
                _group_roles_text(gs),
                parse_mode="HTML",
                reply_markup=group_roles_kb(gs),
            )
        except TelegramAPIError:
            pass
    status_lbl = "❌ O'chirildi" if role_val in gs.disabled_roles else "✅ Yoqildi"
    if cb.message is not None:
        adm_tag = f'<a href="tg://user?id={cb.from_user.id}">{escape(cb.from_user.full_name)}</a> [<code>{cb.from_user.id}</code>]'
        await send_group_log(
            cb.bot,
            db,
            cb.message.chat,
            "🎭 Guruh roli o'zgardi",
            f"👮 Admin: {adm_tag}\n🎭 Rol: <b>{escape(role_val)}</b> — {status_lbl}",
            actor_id=cb.from_user.id,
        )
    await cb.answer(status_lbl)


# ---------------- PER-GROUP NIGHT / DAY MEDIA (/setnight, /setday) ----------------

@router.message(Command("setnight", "setday"))
async def cmd_group_set_phase_media(message: Message, db: Database, config: Config) -> None:
    if not _is_group(message) or message.from_user is None:
        await message.answer("🖼️ Bu buyruq guruh ichida ishlaydi (global sozlash uchun: /admin → 🖼️ Tun / Kun rasmi).")
        return
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    ):
        await message.answer("❌ Faqat guruh adminlari tun/kun rasmini o'zgartira oladi.")
        return

    raw_cmd = ((message.text or message.caption or "").split()[0].lstrip("/").split("@")[0]).lower()
    phase = "night" if raw_cmd == "setnight" else "day"
    extracted = extract_phase_media(message)
    if extracted is None:
        await message.answer(
            f"🖼️ Rasm, GIF yoki videoga <b>reply</b> qilib <code>/{raw_cmd}</code> yozing "
            f"(yoki rasm captioniga <code>/{raw_cmd}</code> yozib yuboring).",
            parse_mode="HTML",
        )
        return
    mtype, fid = extracted
    await db.set_phase_media(phase, mtype, fid, chat_id=message.chat.id)
    label = "🌃 Tun" if phase == "night" else "🌅 Kun"
    await message.answer(
        f"✅ Ushbu guruh uchun <b>{label}</b> rasmi o'rnatildi!\n"
        f"<i>Bekor qilish: <code>/del{phase}</code></i>",
        parse_mode="HTML",
    )
    adm_tag = f'<a href="tg://user?id={message.from_user.id}">{escape(message.from_user.full_name)}</a> [<code>{message.from_user.id}</code>]'
    await send_group_log(
        message.bot,
        db,
        message.chat,
        f"🖼️ {label} rasmi o'rnatildi",
        f"👮 Admin: {adm_tag}\n🎞️ Turi: <b>{escape(mtype)}</b>",
        actor_id=message.from_user.id,
    )


@router.message(Command("delnight", "delday"))
async def cmd_group_del_phase_media(message: Message, db: Database, config: Config) -> None:
    if not _is_group(message) or message.from_user is None:
        return
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    ):
        return
    raw_cmd = ((message.text or "").split()[0].lstrip("/").split("@")[0]).lower()
    phase = "night" if raw_cmd == "delnight" else "day"
    removed = await db.clear_phase_media(phase, chat_id=message.chat.id)
    label = "🌃 Tun" if phase == "night" else "🌅 Kun"
    await message.answer(
        f"🗑️ Guruhning shaxsiy <b>{label}</b> rasmi o'chirildi."
        if removed
        else f"⚪ Ushbu guruhda shaxsiy {label} rasmi o'rnatilmagan.",
        parse_mode="HTML",
    )
    if removed:
        adm_tag = f'<a href="tg://user?id={message.from_user.id}">{escape(message.from_user.full_name)}</a> [<code>{message.from_user.id}</code>]'
        await send_group_log(
            message.bot,
            db,
            message.chat,
            f"🗑️ {label} rasmi o'chirildi",
            f"👮 Admin: {adm_tag}",
            actor_id=message.from_user.id,
        )


# ---------------- LOBBY CALLBACKS ----------------

@router.callback_query(F.data.startswith("game:join:"))
async def cb_game_join(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:join:0").split(":")[2])
    ok, msg = await game_manager.join_lobby(
        chat_id,
        cb.from_user.id,
        cb.from_user.full_name,
        cb.from_user.username,
    )
    await cb.answer(msg, show_alert=not ok)


@router.callback_query(F.data.startswith("game:leave:"))
async def cb_game_leave(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:leave:0").split(":")[2])
    _, msg = await game_manager.leave_lobby(chat_id, cb.from_user.id)
    await cb.answer(msg, show_alert=True)


@router.callback_query(F.data.startswith("game:start:"))
async def cb_game_start(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:start:0").split(":")[2])
    ok, msg = await game_manager.force_start(chat_id)
    await cb.answer(msg, show_alert=not ok)


@router.callback_query(F.data.startswith("game:again:"))
async def cb_game_again(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    try:
        chat_id = int(parts[2])
    except ValueError:
        await cb.answer()
        return

    gs = await db.get_group_settings(chat_id)
    if gs.admin_only_start:
        if not await _is_group_admin(cb.bot, chat_id, cb.from_user.id, config):
            await cb.answer("❌ Bu guruhda o'yinni faqat guruh adminlari boshlay oladi.", show_alert=True)
            return

    ok, msg = await game_manager.create_lobby(
        chat_id=chat_id,
        creator_id=cb.from_user.id,
        creator_name=cb.from_user.full_name,
        creator_username=cb.from_user.username,
        chat_username=(cb.message.chat.username if cb.message else None),
    )
    if ok and cb.message is not None:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        await cb.answer("🎮 Yangi lobbi ochildi!")
        return
    await cb.answer(msg, show_alert=True)


# ---------------- GROUP TAG / CALL TO GAME (/tag, /call, /chaqir, @all) ----------------

async def _run_group_tag(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
    custom_note: str,
) -> None:
    if not _is_group(message) or message.from_user is None or message.bot is None:
        return

    chat_id = message.chat.id
    game = game_manager.get_game(chat_id)
    sender_chat_id = message.sender_chat.id if message.sender_chat else None

    is_admin = await _is_group_admin(
        message.bot,
        chat_id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    )
    is_lobby_creator = (
        game is not None
        and game.phase == GamePhase.LOBBY
        and message.from_user.id == game.creator_id
    )
    if not (is_admin or is_lobby_creator):
        await message.answer("❌ Guruh a'zolarini faqat adminlar yoki o'yin yaratuvchisi chaqira oladi.")
        return

    existing_task = _active_tag_tasks.get(chat_id)
    if existing_task is not None and not existing_task.done():
        await message.answer("📣 Chaqiruv allaqachon davom etmoqda. To'xtatish: <code>/stoptag</code>", parse_mode="HTML")
        return

    now = time.monotonic()
    last_tag = _tag_cooldowns.get(chat_id, 0.0)
    if (now - last_tag) < TAG_COOLDOWN_SECONDS:
        wait_s = int(TAG_COOLDOWN_SECONDS - (now - last_tag)) + 1
        await message.answer(f"⏳ Qayta chaqirish uchun <b>{wait_s} soniya</b> kuting.", parse_mode="HTML")
        return

    # Seed group admins into group_members so tagging works even in freshly added groups
    try:
        admins = await message.bot.get_chat_administrators(chat_id)
        for adm in admins:
            if not adm.user.is_bot:
                await db.record_group_member(chat_id, adm.user.id, adm.user.full_name, adm.user.username)
    except TelegramAPIError:
        pass

    members = await db.get_group_members(chat_id, limit=100)
    exclude_ids: Set[int] = {message.from_user.id}
    if game is not None and game.phase == GamePhase.LOBBY:
        exclude_ids.update(game.players.keys())

    batches = build_tag_batches(members, exclude_ids=exclude_ids, batch_size=TAG_BATCH_SIZE)
    if not batches:
        await message.answer(
            "👥 Chaqirish uchun hali faol a'zolar yig'ilmagan (yoki barcha faol a'zolar o'yinga qo'shilib bo'lgan)."
        )
        return

    if len(_tag_cooldowns) > 500:
        stale_chats = [cid for cid, ts in _tag_cooldowns.items() if (now - ts) >= TAG_COOLDOWN_SECONDS]
        for cid in stale_chats:
            _tag_cooldowns.pop(cid, None)
        if len(_tag_cooldowns) > 500:
            _tag_cooldowns.clear()
    _tag_cooldowns[chat_id] = now
    header_text = escape(custom_note.strip()) if custom_note.strip() else "🎭 <b>O'yinga qo'shiling!</b>"
    lobby_open = game is not None and game.phase == GamePhase.LOBBY
    join_markup = lobby_kb(chat_id, game_manager.bot_username) if lobby_open else None

    async def _tag_worker() -> None:
        try:
            for idx, batch in enumerate(batches):
                mentions = " · ".join(
                    f'<a href="tg://user?id={uid}">{escape(name)}</a>'
                    for uid, name in batch
                )
                is_last = idx == len(batches) - 1
                prefix = f"📣 {header_text}\n\n" if idx == 0 else "📣 "
                await message.bot.send_message(
                    chat_id=chat_id,
                    text=f"{prefix}{mentions}",
                    parse_mode="HTML",
                    reply_markup=(join_markup if is_last else None),
                )
                if not is_last:
                    await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            pass
        except TelegramAPIError:
            pass
        finally:
            _active_tag_tasks.pop(chat_id, None)

    _active_tag_tasks[chat_id] = _spawn_bg(_tag_worker())


@router.message(Command("tag", "call", "chaqir"))
async def cmd_tag_group(
    message: Message,
    command: CommandObject,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_group(message):
        await message.answer("📣 Bu buyruq faqat guruh ichida ishlaydi.")
        return
    await _run_group_tag(message, db, game_manager, config, command.args or "")


@router.message(Command("stoptag"))
async def cmd_stop_tag(message: Message, config: Config) -> None:
    if not _is_group(message) or message.from_user is None:
        return
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    ):
        return
    task = _active_tag_tasks.pop(message.chat.id, None)
    if task is not None and not task.done():
        task.cancel()
        await message.answer("🛑 Chaqiruv to'xtatildi.")
    else:
        await message.answer("ℹ️ Hozir faol chaqiruv yo'q.")


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text.regexp(TAG_ALL_RE),
)
async def on_at_all_tag(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    m = TAG_ALL_RE.match((message.text or "").strip())
    note = (m.group(1) or "") if m else ""
    await _run_group_tag(message, db, game_manager, config, note)


# ---------------- GROUP GIVEAWAY (/drop) ----------------

async def _pin_drop_message(bot, chat_id: int, message_id: Optional[int]) -> None:
    if bot is None or message_id is None:
        return
    try:
        await bot.pin_chat_message(
            chat_id=chat_id,
            message_id=message_id,
            disable_notification=True,
        )
    except TelegramAPIError:
        pass


async def _unpin_drop_message(bot, chat_id: int, message_id: Optional[int]) -> None:
    if bot is None or message_id is None:
        return
    try:
        await bot.unpin_chat_message(
            chat_id=chat_id,
            message_id=message_id,
        )
    except TelegramAPIError:
        pass


async def _expire_drop_later(bot, db: Database, drop: ActiveDrop) -> None:
    try:
        await asyncio.sleep(DROP_EXPIRE_SECONDS)
    except asyncio.CancelledError:
        return

    async with drop.lock:
        if drop.closed:
            return
        drop.closed = True
        _active_drops.pop(drop.drop_id, None)
        unclaimed = sum(drop.shares[len(drop.claimed):])

    if unclaimed > 0:
        if drop.currency == "olmos":
            await db.add_balance(drop.creator_id, olmos=unclaimed, reason=f"drop_refund:{drop.drop_id}")
        else:
            await db.add_balance(drop.creator_id, coin=unclaimed, reason=f"drop_refund:{drop.drop_id}")

    await _unpin_drop_message(bot, drop.chat_id, drop.message_id)
    if bot is not None and drop.message_id is not None:
        try:
            await bot.edit_message_text(
                chat_id=drop.chat_id,
                message_id=drop.message_id,
                text=_render_drop_text(drop, expired=True),
                parse_mode="HTML",
                reply_markup=None,
            )
        except TelegramAPIError:
            pass


@router.message(Command("drop"))
async def cmd_group_drop(message: Message, command: CommandObject, db: Database) -> None:
    if not _is_group(message) or message.from_user is None:
        await message.answer("🎁 /drop buyrug'i faqat guruh ichida ishlaydi.")
        return

    parsed, err = parse_drop_args(command.args or "")
    if parsed is None:
        await message.answer(err, parse_mode="HTML")
        return

    amount, currency, winners = parsed
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    ok, debit_err = await db.debit_balance(
        message.from_user.id,
        currency,
        amount,
        reason=f"group_drop:{message.chat.id}",
    )
    if not ok:
        await message.answer(f"❌ {debit_err}")
        return

    drop_id = secrets.token_hex(4)
    drop = ActiveDrop(
        drop_id=drop_id,
        chat_id=message.chat.id,
        creator_id=message.from_user.id,
        creator_name=message.from_user.full_name,
        currency=currency,
        total_amount=amount,
        shares=split_drop_shares(amount, winners),
    )
    _active_drops[drop_id] = drop

    try:
        sent = await message.answer(
            _render_drop_text(drop),
            parse_mode="HTML",
            reply_markup=_drop_claim_kb(drop),
        )
    except TelegramAPIError:
        _active_drops.pop(drop_id, None)
        if currency == "olmos":
            await db.add_balance(message.from_user.id, olmos=amount, reason="drop_send_fail_refund")
        else:
            await db.add_balance(message.from_user.id, coin=amount, reason="drop_send_fail_refund")
        return

    drop.message_id = sent.message_id
    await _pin_drop_message(message.bot, message.chat.id, sent.message_id)
    drop.expire_task = _spawn_bg(_expire_drop_later(message.bot, db, drop))


@router.callback_query(F.data.startswith("drop:claim:"))
async def cb_drop_claim(cb: CallbackQuery, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    drop_id = parts[2]
    drop = _active_drops.get(drop_id)
    if drop is None:
        await cb.answer("⏳ Bu tarqatish yakunlangan.", show_alert=True)
        return

    async with drop.lock:
        if drop.closed or len(drop.claimed) >= len(drop.shares):
            await cb.answer("⏳ Barcha sovg'alar allaqachon olingan.", show_alert=True)
            return
        if cb.from_user.id == drop.creator_id:
            await cb.answer("❌ O'zingiz tashlagan sovg'ani ololmaysiz.", show_alert=True)
            return
        if cb.from_user.id in drop.claimed_ids:
            await cb.answer("⚠️ Siz bu sovg'adan allaqachon olgansiz!", show_alert=True)
            return

        share = drop.shares[len(drop.claimed)]
        drop.claimed_ids.add(cb.from_user.id)
        drop.claimed.append((cb.from_user.id, cb.from_user.full_name, share))
        finished_now = len(drop.claimed) >= len(drop.shares)
        if finished_now:
            drop.closed = True
            _active_drops.pop(drop_id, None)
            if drop.expire_task and not drop.expire_task.done():
                drop.expire_task.cancel()

    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    if drop.currency == "olmos":
        await db.add_balance(cb.from_user.id, olmos=share, reason=f"drop_claim:{drop_id}")
    else:
        await db.add_balance(cb.from_user.id, coin=share, reason=f"drop_claim:{drop_id}")

    emoji, name = _drop_currency_meta(drop.currency)
    await cb.answer(f"🎉 +{share:,} {emoji} {name} hisobingizga tushdi!", show_alert=True)

    if finished_now:
        await _unpin_drop_message(cb.bot, drop.chat_id, drop.message_id)

    if cb.message is not None:
        try:
            await cb.message.edit_text(
                _render_drop_text(drop),
                parse_mode="HTML",
                reply_markup=_drop_claim_kb(drop),
            )
        except TelegramAPIError:
            pass


# ---------------- GROUP LEADERBOARD (/gtop) ----------------

@router.message(Command("gtop", "grouptop"))
async def cmd_group_top(message: Message, db: Database) -> None:
    if not _is_group(message):
        await message.answer("🏆 Guruh reytingi faqat guruh ichida ishlaydi.")
        return

    rows = await db.get_group_leaderboard(message.chat.id, limit=10)
    if not rows:
        await message.answer(
            "🏆 <b>GURUH REYTINGI</b>\n\n"
            "<i>Bu guruhda hali yakunlangan o'yinlar yo'q.</i>\n"
            "Boshlash uchun: <code>/game</code>",
            parse_mode="HTML",
        )
        return

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    title = escape(message.chat.title or "Guruh")
    lines = [f"🏆 <b>{title} — TOP 10</b>", ""]
    for idx, r in enumerate(rows, start=1):
        prefix = medals.get(idx, f"{idx}.")
        link = f'<a href="tg://user?id={r["user_id"]}">{escape(r["full_name"])}</a>'
        lines.append(
            f"    {prefix} {link} — 🏆 <b>{r['wins']}</b>  ·  🎮 {r['games_played']}  ·  🔪 {r['kills']}"
        )
    await message.answer("\n".join(lines), parse_mode="HTML")


# ---------------- AUTO-DELETE GROUP WELCOME ----------------

async def _delete_message_later(msg: Message, delay: int) -> None:
    try:
        await asyncio.sleep(delay)
        await msg.delete()
    except (asyncio.CancelledError, TelegramAPIError):
        pass


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.new_chat_members,
)
async def on_new_chat_members(message: Message, db: Database) -> None:
    if not message.new_chat_members:
        return
    humans = [m for m in message.new_chat_members if not m.is_bot]
    if not humans:
        return

    for member in humans:
        await db.record_group_member(
            message.chat.id,
            member.id,
            member.full_name,
            member.username,
            force=True,
        )

    joined_tags = []
    for m in humans:
        if mark_member_event_seen(message.chat.id, m.id, "join"):
            continue
        tag = f"@{escape(m.username)} [<code>{m.id}</code>]" if m.username else f'<a href="tg://user?id={m.id}">{escape(m.full_name)}</a> [<code>{m.id}</code>]'
        joined_tags.append(tag)
    if joined_tags:
        inviter_note = ""
        if message.from_user is not None and len(humans) == 1 and message.from_user.id != humans[0].id:
            inv_tag = f'<a href="tg://user?id={message.from_user.id}">{escape(message.from_user.full_name)}</a> [<code>{message.from_user.id}</code>]'
            inviter_note = f"\n➕ Qo'shdi: {inv_tag}"
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🟢 Guruhga kirdi",
            f"👤 A'zo: {', '.join(joined_tags)}{inviter_note}",
            actor_id=message.from_user.id if message.from_user else humans[0].id,
        )

    gs = await db.get_group_settings(message.chat.id)
    if not gs.welcome_enabled:
        return

    mentions = ", ".join(
        f'<a href="tg://user?id={m.id}">{escape(m.full_name)}</a>'
        for m in humans
    )
    sent = await message.answer(
        f"👋 <b>Xush kelibsiz, {mentions}!</b>\n"
        "🎭 Mafia o'ynash uchun: <code>/game</code>",
        parse_mode="HTML",
    )
    _spawn_bg(_delete_message_later(sent, WELCOME_AUTO_DELETE_SECONDS))


@router.message(F.chat.type.in_({"group", "supergroup"}), F.left_chat_member)
async def on_left_chat_member(message: Message, db: Database) -> None:
    """Log member leaves/removals to the group's linked log chat."""
    left = message.left_chat_member
    if left is None or left.is_bot:
        return
    if mark_member_event_seen(message.chat.id, left.id, "leave"):
        return
    left_tag = (
        f"@{escape(left.username)} [<code>{left.id}</code>]"
        if left.username
        else f'<a href="tg://user?id={left.id}">{escape(left.full_name)}</a> [<code>{left.id}</code>]'
    )
    if message.from_user is not None and message.from_user.id != left.id:
        actor_tag = f'<a href="tg://user?id={message.from_user.id}">{escape(message.from_user.full_name)}</a> [<code>{message.from_user.id}</code>]'
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "👢 Guruhdan chiqarildi",
            f"👤 A'zo: {left_tag}\n👮 Kim: {actor_tag}",
            actor_id=message.from_user.id,
        )
    else:
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🔴 Guruhdan chiqdi",
            f"👤 A'zo: {left_tag}",
            actor_id=left.id,
        )


# ---------------- GROUP SECURITY (ANTI-LINK / ANTI-FLOOD) & IN-GAME SILENCE ----------------

@router.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_game_chat_guard(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    """Passively record active group members, enforce Anti-link/Anti-flood, and Night/Dead/Spectator silence."""
    if message.from_user is None or message.from_user.is_bot:
        return

    # Passively track group member (0ms when already cached in memory!)
    if message.sender_chat is None:
        _spawn_bg(
            db.record_group_member(
                message.chat.id,
                message.from_user.id,
                message.from_user.full_name,
                message.from_user.username,
            )
        )

    is_anon_admin = message.sender_chat is not None and message.sender_chat.id == message.chat.id
    text_body = message.text or message.caption or ""

    # 1. Group security filters (Anti-link & Anti-flood) for non-admin, non-moder users
    gs = await db.get_group_settings(message.chat.id)
    if (gs.anti_link or gs.anti_flood) and not is_anon_admin:
        uid = message.from_user.id
        is_privileged = (
            uid in config.admin_ids
            or uid in await _get_chat_admin_ids(message.bot, message.chat.id)
            or await db.is_group_moder(message.chat.id, uid)
        )
        if not is_privileged:
            if gs.anti_link:
                entities = list(message.entities or ()) + list(message.caption_entities or ())
                has_link_entity = any(e.type in ("url", "text_link") for e in entities)
                if has_link_entity or has_disallowed_link(text_body):
                    del_preview = extract_deleted_preview(message)
                    try:
                        await message.delete()
                    except TelegramAPIError:
                        pass
                    u_tag = (
                        f"@{escape(message.from_user.username)} [<code>{uid}</code>]"
                        if message.from_user.username
                        else f'<a href="tg://user?id={uid}">{escape(message.from_user.full_name)}</a> [<code>{uid}</code>]'
                    )
                    del_line = f"\n🗑️ O'chirilgan xabar: <i>{escape(del_preview)}</i>" if del_preview else ""
                    await send_group_log(
                        message.bot,
                        db,
                        message.chat,
                        "🔗 Anti-link (Xabar o'chirildi)",
                        f"👤 Foydalanuvchi: {u_tag}{del_line}",
                        actor_id=uid,
                        msg_id=getattr(message, "message_id", None),
                    )
                    return

            if gs.anti_flood and record_flood_hit(message.chat.id, uid):
                del_preview = extract_deleted_preview(message)
                try:
                    await message.delete()
                except TelegramAPIError:
                    pass
                if message.bot is not None:
                    try:
                        until_dt = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=FLOOD_MUTE_SECONDS)
                        await message.bot.restrict_chat_member(
                            chat_id=message.chat.id,
                            user_id=uid,
                            permissions=MUTED_PERMISSIONS,
                            until_date=until_dt,
                        )
                        u_link = f'<a href="tg://user?id={uid}">{escape(message.from_user.full_name)}</a>'
                        notice = await message.answer(
                            f"🌊 {u_link} flood (spam) uchun <b>5 daqiqa</b>ga mute qilindi.",
                            parse_mode="HTML",
                        )
                        asyncio.create_task(_delete_message_later(notice, 20))
                        u_tag = (
                            f"@{escape(message.from_user.username)} [<code>{uid}</code>]"
                            if message.from_user.username
                            else f"{u_link} [<code>{uid}</code>]"
                        )
                        del_line = f"\n🗑️ O'chirilgan xabar: <i>{escape(del_preview)}</i>" if del_preview else ""
                        await send_group_log(
                            message.bot,
                            db,
                            message.chat,
                            "🌊 Anti-flood (5 daqiqa mute)",
                            f"👤 Foydalanuvchi: {u_tag}{del_line}",
                            actor_id=uid,
                            msg_id=getattr(message, "message_id", None),
                        )
                    except TelegramAPIError:
                        pass
                return

    if (message.text or "").startswith("/"):
        return

    # 2. In-game anti-cheat silence
    should_delete = False
    game = game_manager.get_game(message.chat.id)
    if game is not None and game.phase not in (GamePhase.LOBBY, GamePhase.FINISHED):
        player = game.players.get(message.from_user.id)
        if game.phase == GamePhase.NIGHT and game.night_silence:
            should_delete = True
        elif game.dead_silence and player is not None and not player.alive:
            should_delete = True
        elif game.spectator_silence and player is None and not is_anon_admin:
            should_delete = True

        if should_delete:
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            return

    # 3. Group Kg <-> Gram auto-converter & calculator (toggleable in /settings)
    if gs.weight_converter and text_body:
        weight_reply = convert_or_calc_weight(text_body)
        if weight_reply is not None:
            try:
                await message.reply(weight_reply, parse_mode="HTML")
            except TelegramAPIError:
                pass


@router.my_chat_member()
async def on_bot_added_to_group(event: ChatMemberUpdated, db: Database) -> None:
    """Track who added the bot to a group so they receive the +10 Olmos bonus after the 1st match."""
    if event.chat.type not in ("group", "supergroup") or event.from_user is None or event.from_user.is_bot:
        return
    old_s = getattr(event.old_chat_member, "status", "")
    new_s = getattr(event.new_chat_member, "status", "")
    if old_s in ("left", "kicked") and new_s in ("member", "administrator"):
        await db.ensure_user(event.from_user.id, event.from_user.full_name, event.from_user.username)
        await db.record_group_inviter(
            event.chat.id,
            event.from_user.id,
            getattr(event.chat, "title", "") or str(event.chat.id),
        )
        bot = getattr(event, "bot", None)
        if bot is not None:
            welcome_note = (
                "🎩 <b>Xon Mafia</b> guruhga qo'shildi!\n"
                "🛡️ Bot to'liq ishlashi uchun <b>Admin</b> berishingiz afzal.\n"
                "🎮 Boshlash: <code>/game</code>"
                if new_s == "member"
                else "🎩 <b>Xon Mafia</b> guruhga qo'shildi! 🎮 Boshlash: <code>/game</code>"
            )
            try:
                await bot.send_message(chat_id=event.chat.id, text=welcome_note, parse_mode="HTML")
            except TelegramAPIError:
                pass
