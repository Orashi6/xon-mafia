from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import random
import re
import secrets
import time
from html import escape
from typing import Any, Dict, List, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)

from bot.config import Config
from bot.database import Database
from bot.game.engine import GameManager
from bot.handlers.chat_keeper import _get_actor_rights, parse_mute_duration
from bot.models.extras import get_league_for_rating

router = Router(name="community")
logger = logging.getLogger(__name__)

# ---------------- BOUNDED IN-MEMORY STORES ----------------

# Whisper store: token -> (sender_id, sender_name, targets_lower, secret_text, created_mono)
_whisper_store: Dict[str, Tuple[int, str, List[str], str, float]] = {}
MAX_WHISPERS = 2000

# Multi-layered Karma anti-flood cooldowns:
# 1) Pair cooldown: 30 min between same giver -> receiver in a chat
# 2) Giver cooldown: 3 min between ANY two karma grants by same giver in a chat
# 3) Chat burst cooldown: min 12s between passive karma replies in one group
_karma_cooldown: Dict[Tuple[int, int, int], float] = {}
_karma_giver_cooldown: Dict[Tuple[int, int], float] = {}
_karma_chat_cooldown: Dict[int, float] = {}
KARMA_COOLDOWN_SECONDS = 1800.0
KARMA_PAIR_COOLDOWN_SECONDS = KARMA_COOLDOWN_SECONDS
KARMA_GIVER_COOLDOWN_SECONDS = 180.0
KARMA_CHAT_BURST_SECONDS = 12.0
KARMA_NOTICE_DELETE_SECONDS = 20

# Background task tracker for auto-delete and periodic activity flush
_bg_tasks: Set[asyncio.Task] = set()

# AFK mention reply cooldown: (chat_id, afk_uid) -> monotonic timestamp
_afk_notify_cooldown: Dict[Tuple[int, int], float] = {}
AFK_NOTIFY_COOLDOWN_SECONDS = 30.0

# Active reminders tracking per user: user_id -> active count
_active_reminders: Dict[int, int] = {}
_reminder_tasks: Set[asyncio.Task] = set()
MAX_REMINDERS_PER_USER = 5
MAX_REMINDER_SECONDS = 7 * 86400  # 7 days

COMMUNITY_CMD_RE = re.compile(
    r"^[./](activ|faol|rep|reptop|obro|afk|remind|eslat|tanla|kim|save|note|notes|delnote|tools|qulaylik)(?:@[a-zA-Z0-9_]+)?(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)

KARMA_TRIGGER_RE = re.compile(
    r"^(?:\+{1,3}|rahmat|raxmat|tashakkur|spasibo|sps|thanks|thx)(?:[!.\s]*)$",
    re.IGNORECASE,
)

HASH_NOTE_RE = re.compile(r"^#([a-zA-Z0-9_'\-]{2,32})$")
MENTION_RE = re.compile(r"@([a-zA-Z0-9_]{3,32})")
_WHISPER_TARGET_RE = re.compile(r"^(?:@[a-zA-Z0-9_]{3,32}|\d{5,15})$")


def _is_whisper_target(tok: str) -> bool:
    return bool(_WHISPER_TARGET_RE.match(tok))


def parse_whisper_query(query: str) -> Optional[Tuple[List[str], str]]:
    """Parse both '@user matn' and 'matn @user' (single or multiple recipients).

    Examples:
      '@ali Salom' -> (['@ali'], 'Salom')
      'Salom qalaysan @ali' -> (['@ali'], 'Salom qalaysan')
      '@ali @vali Sirli gap' -> (['@ali', '@vali'], 'Sirli gap')
      'Sirli gap @ali @vali' -> (['@ali', '@vali'], 'Sirli gap')
      '602 Salom' -> (['602'], 'Salom')
    """
    text = (query or "").strip()
    if not text:
        return None
    low = text.lower()
    if low.startswith(("moslik ", "ship ", "juft ", "tanla ", "pick ")):
        return None

    parts = text.split()
    n = len(parts)
    start = 0
    while start < n and _is_whisper_target(parts[start]):
        start += 1
    end = n
    while end > start and _is_whisper_target(parts[end - 1]):
        end -= 1

    raw_targets: List[str] = []
    seen: Set[str] = set()
    for t in parts[:start] + parts[end:]:
        norm = t.lstrip("@").lower()
        if norm not in seen and len(raw_targets) < 5:
            seen.add(norm)
            raw_targets.append(t)

    secret_text = " ".join(parts[start:end]).strip()
    if not raw_targets or not secret_text:
        return None
    return raw_targets, secret_text


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name or str(user_id))}</a>'


def _format_duration_short(seconds: int) -> str:
    secs = max(1, int(seconds))
    if secs < 60:
        return f"{secs} soniya"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins} daqiqa"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} soat {rem_m} daq" if rem_m else f"{hours} soat"
    days, rem_h = divmod(hours, 24)
    return f"{days} kun {rem_h} soat" if rem_h else f"{days} kun"


def _progress_bar(value: int, max_value: int, width: int = 8) -> str:
    if max_value <= 0:
        return "░" * width
    filled = max(1, min(width, int(round((value / max_value) * width))))
    return "█" * filled + "░" * (width - filled)


def compute_compatibility(name_a: str, name_b: str, *, day_key: Optional[str] = None) -> Tuple[int, str, str]:
    """Deterministic daily compatibility score (0-100%) — pure social fun, zero gambling."""
    today = day_key or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5)).strftime("%Y-%m-%d")
    pair = sorted([name_a.strip().lower(), name_b.strip().lower()])
    digest = hashlib.sha256(f"{pair[0]}|{pair[1]}|{today}".encode("utf-8")).hexdigest()
    pct = int(digest[:4], 16) % 101
    bar = _progress_bar(pct, 100, width=10)
    if pct >= 90:
        verdict = "🔥 Ajoyib uyg'unlik — ideal tandem!"
    elif pct >= 70:
        verdict = "💫 Juda mos — kuchli hamkorlik!"
    elif pct >= 45:
        verdict = "🤝 Yaxshi muvozanat — birga ko'p ish qila olasiz."
    elif pct >= 25:
        verdict = "⚡ Qiziqarli juftlik — biroz sabr kerak."
    else:
        verdict = "🌀 Qarama-qarshi qutblar — lekin hamma narsa mumkin!"
    return pct, bar, verdict


async def _create_whisper(
    db: Database,
    sender_id: int,
    sender_name: str,
    targets: List[str],
    secret_text: str,
) -> str:
    if len(_whisper_store) >= MAX_WHISPERS:
        oldest = sorted(_whisper_store.items(), key=lambda kv: kv[1][4])[: MAX_WHISPERS // 5]
        for k, _ in oldest:
            _whisper_store.pop(k, None)
    token = secrets.token_hex(5)
    norm_targets = [t.strip().lstrip("@").lower() for t in targets if t.strip()]
    clean_secret = secret_text.strip()[:190]
    _whisper_store[token] = (
        sender_id,
        sender_name[:48],
        norm_targets,
        clean_secret,
        time.monotonic(),
    )
    try:
        await db.save_whisper(token, sender_id, sender_name, norm_targets, clean_secret)
    except Exception as exc:
        logger.warning("Whisper DB persist failed: %s", exc)
    return token


def _activity_kb(chat_id: int, active_period: str, bot_username: str = "") -> InlineKeyboardMarkup:
    day_lbl = "• 📅 Bugun •" if active_period == "day" else "📅 Bugun"
    tot_lbl = "• 🏆 Umumiy •" if active_period == "total" else "🏆 Umumiy"
    rows = [
        [
            InlineKeyboardButton(text=day_lbl, callback_data=f"act:day:{chat_id}"),
            InlineKeyboardButton(text=tot_lbl, callback_data=f"act:total:{chat_id}"),
        ]
    ]
    if bot_username:
        rows.append([
            InlineKeyboardButton(
                text="➕ Guruhga qo'shish",
                url=f"https://t.me/{bot_username}?startgroup=true",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_activity_text(db: Database, chat_id: int, period: str) -> str:
    rows = await db.get_top_group_activity(chat_id, period=period, limit=10)
    title = "📅 Bugungi eng faollar" if period == "day" else "🏆 Eng faol a'zolar (Umumiy)"
    if not rows:
        return (
            f"📊 <b>{title}</b>\n\n"
            "<i>Hali yetarli xabarlar yig'ilmagan. Guruhda yozishni boshlang!</i>"
        )
    top_val = rows[0]["count"]
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"📊 <b>{title}</b>\n"]
    for idx, row in enumerate(rows, start=1):
        badge = medals[idx - 1] if idx <= 3 else f"{idx}."
        bar = _progress_bar(row["count"], top_val, width=6)
        karma_str = f" · ⭐{row['karma']}" if row["karma"] > 0 else ""
        lines.append(
            f"{badge} {_profile_link(row['user_id'], row['full_name'])}\n"
            f"   <code>{bar}</code> <b>{row['count']}</b> xabar{karma_str}"
        )
    return "\n".join(lines)


def _tools_kb(bot_username: str) -> Optional[InlineKeyboardMarkup]:
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🤫 Sirli xabar yuborish",
                switch_inline_query_current_chat="@username Salom, bu maxfiy!",
            )
        ],
        [
            InlineKeyboardButton(
                text="💞 Moslikni tekshirish",
                switch_inline_query_current_chat="moslik Ali Vali",
            )
        ],
    ]
    if bot_username:
        rows.append([
            InlineKeyboardButton(
                text="➕ Botni guruhingizga qo'shing",
                url=f"https://t.me/{bot_username}?startgroup=true",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------- VIRAL INLINE MODE (@bot ...) ----------------

@router.inline_query()
async def on_inline_query(
    inline_query: InlineQuery,
    db: Database,
    game_manager: GameManager,
) -> None:
    user = inline_query.from_user
    query = (inline_query.query or "").strip()
    bot_uname = game_manager.bot_username or ""
    results: List[InlineQueryResultArticle] = []

    # 1. Whisper mode: '@bot @username matn' OR '@bot matn @username' (supports multiple targets & numeric IDs)
    parsed_w = parse_whisper_query(query)
    if parsed_w is not None:
        raw_targets, secret_msg = parsed_w
        token = await _create_whisper(db, user.id, user.full_name, raw_targets, secret_msg)
        targets_display = ", ".join(escape(t) for t in raw_targets)
        title_targets = ", ".join(raw_targets)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔓 O'qish", callback_data=f"wsp:{token}")]]
        )
        results.append(
            InlineQueryResultArticle(
                id=f"wsp_{token}",
                title=f"🤫 {title_targets} uchun sirli xabar",
                description=secret_msg[:80],
                input_message_content=InputTextMessageContent(
                    message_text=(
                        f"🤫 <b>{targets_display}</b> uchun sirli xabar\n"
                        "<i>Faqat manzil egasi va yuboruvchi o'qiy oladi.</i>"
                    ),
                    parse_mode="HTML",
                ),
                reply_markup=kb,
            )
        )

    # 2. Compatibility meter: '@bot moslik Ali Vali' or '@bot @u1 @u2'
    low_q = query.lower()
    comp_pair: Optional[Tuple[str, str]] = None
    if low_q.startswith(("moslik ", "ship ", "juft ")):
        rest = query.split(maxsplit=1)[1].strip()
        parts = [p.strip() for p in re.split(r"[,+&]|\s+", rest) if p.strip()]
        if len(parts) >= 2:
            comp_pair = (parts[0], parts[1])
    elif len(query.split()) == 2 and all(p.startswith("@") for p in query.split()):
        p1, p2 = query.split()
        comp_pair = (p1, p2)

    if comp_pair is not None:
        a, b = comp_pair
        pct, bar, verdict = compute_compatibility(a, b)
        kb_comp = (
            InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(
                        text="💞 O'zingiznikini tekshiring",
                        switch_inline_query_current_chat="moslik ",
                    )
                ]]
            )
        )
        results.append(
            InlineQueryResultArticle(
                id=f"comp_{secrets.token_hex(4)}",
                title=f"💞 Moslik: {a} + {b} → {pct}%",
                description=verdict,
                input_message_content=InputTextMessageContent(
                    message_text=(
                        f"💞 <b>Moslik darajasi</b>\n"
                        f"👤 <b>{escape(a)}</b> + <b>{escape(b)}</b>\n\n"
                        f"<code>{bar}</code> <b>{pct}%</b>\n"
                        f"<i>{verdict}</i>"
                    ),
                    parse_mode="HTML",
                ),
                reply_markup=kb_comp,
            )
        )

    # 3. Fair option picker: '@bot tanla Osh, Shashlik, Pizza'
    if low_q.startswith(("tanla ", "pick ")):
        rest = query.split(maxsplit=1)[1].strip()
        opts = [o.strip() for o in re.split(r"[,;/|]|\s+yoki\s+", rest) if o.strip()]
        if len(opts) >= 2:
            chosen = random.choice(opts)
            results.append(
                InlineQueryResultArticle(
                    id=f"pick_{secrets.token_hex(4)}",
                    title=f"🎯 Tanlov ({len(opts)} ta variantdan)",
                    description=", ".join(opts[:5]),
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"🎯 <b>Adolatli tanlov</b>\n"
                            f"Variantlar: <i>{escape(', '.join(opts[:10]))}</i>\n"
                            f"✅ Tanlandi: <b>{escape(chosen)}</b>"
                        ),
                        parse_mode="HTML",
                    ),
                )
            )

    # 4. Personal Profile & Referral Share Card (always shown on empty query or 'profil')
    if not query or low_q in ("profil", "profile", "men", "me", "stats"):
        prof, clan, pair = await asyncio.gather(
            db.get_user(user.id),
            db.get_user_clan(user.id),
            db.get_user_pair(user.id),
        )
        rating = prof.rating if prof else 1000
        league = get_league_for_rating(rating)
        games = prof.games_played if prof else 0
        wins = prof.wins if prof else 0
        kills = prof.kills if prof else 0
        wr = int(round((wins / games) * 100)) if games > 0 else 0
        vip_mark = " 👑" if (prof and prof.is_vip) else ""
        card_lines = [
            f"🎭 <b>Xon Mafia Profili</b> · {_profile_link(user.id, user.full_name)}{vip_mark}",
            f"🏅 Liga: <b>{league.label}</b> ({rating} ELO)",
            f"📊 O'yinlar: <b>{games}</b> · 🏆 <b>{wins}</b> ({wr}%) · 🔪 <b>{kills}</b>",
        ]
        if clan:
            card_lines.append(f"🏰 Klan: <b>[{escape(clan.tag)}] {escape(clan.name)}</b>")
        if pair:
            card_lines.append(f"❤️ Para: {_profile_link(pair[0], pair[1])}")

        share_rows: List[List[InlineKeyboardButton]] = []
        if bot_uname:
            share_rows.append([
                InlineKeyboardButton(
                    text="🎭 O'ynash (Bonus bilan)",
                    url=f"https://t.me/{bot_uname}?start=ref_{user.id}",
                ),
                InlineKeyboardButton(
                    text="➕ Guruhga qo'shish",
                    url=f"https://t.me/{bot_uname}?startgroup=true",
                ),
            ])
        results.append(
            InlineQueryResultArticle(
                id=f"prof_{user.id}",
                title=f"🃏 Mening profil kartam ({league.label})",
                description=f"{games} o'yin · {wins} g'alaba · {rating} ELO",
                input_message_content=InputTextMessageContent(
                    message_text="\n".join(card_lines),
                    parse_mode="HTML",
                ),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=share_rows) if share_rows else None,
            )
        )

    # Helpful whisper tip if user hasn't formed a full whisper yet
    if not results:
        single_target = _is_whisper_target(query)
        hint_title = (
            "🤫 Endi xabar matnini yozing (masalan: @ali Salom!)"
            if single_target
            else "🤫 Sirli xabar: @user matn yoki matn @user"
        )
        results.append(
            InlineQueryResultArticle(
                id="hint_whisper",
                title=hint_title,
                description="Misol: @ali Salom · yoki · Salom @ali",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        "💡 <b>Inline imkoniyatlar:</b>\n"
                        f"• <code>@{escape(bot_uname or 'bot')} @user matn</code> (yoki <code>matn @user</code>) — sirli xabar\n"
                        f"• <code>@{escape(bot_uname or 'bot')} moslik Ali Vali</code> — moslik foizi\n"
                        f"• <code>@{escape(bot_uname or 'bot')} tanla Osh, Pizza</code> — adolatli tanlov\n"
                        f"• <code>@{escape(bot_uname or 'bot')}</code> — profil kartasi"
                    ),
                    parse_mode="HTML",
                ),
            )
        )

    try:
        await inline_query.answer(results[:5], cache_time=0, is_personal=True)
        logger.info("Inline answered: user=%s query=%r results=%d", user.id, query, len(results[:5]))
    except TelegramAPIError as exc:
        logger.warning("Inline query answer failed: %s", exc)


@router.callback_query(F.data.startswith("wsp:"))
async def cb_open_whisper(cb: CallbackQuery, db: Database) -> None:
    token = (cb.data or "").split(":", 1)[1] if ":" in (cb.data or "") else ""
    entry = _whisper_store.get(token)
    if entry is None and token:
        db_row = await db.get_whisper(token)
        if db_row is not None:
            entry = (
                int(db_row["sender_id"]),
                str(db_row["sender_name"]),
                list(db_row["targets"]),
                str(db_row["secret_text"]),
                time.monotonic(),
            )
            if len(_whisper_store) < MAX_WHISPERS:
                _whisper_store[token] = entry
    if entry is None:
        await cb.answer("⏳ Bu sirli xabar muddati tugagan.", show_alert=True)
        return

    sender_id, sender_name, targets, secret_text, _ = entry
    viewer_id = cb.from_user.id
    viewer_uname = (cb.from_user.username or "").lstrip("@").lower()

    is_sender = viewer_id == sender_id
    is_recipient = any(
        (t.isdigit() and int(t) == viewer_id)
        or (bool(viewer_uname) and viewer_uname == t)
        for t in targets
    )
    # DB username fallback in case viewer's Telegram update omitted username
    if not is_sender and not is_recipient:
        for t in targets:
            if not t.isdigit():
                prof = await db.find_user_by_username(t)
                if prof is not None and prof.user_id == viewer_id:
                    is_recipient = True
                    break

    if not is_sender and not is_recipient:
        shown = ", ".join(f"@{t}" if not t.isdigit() else f"ID {t}" for t in targets)
        await cb.answer(f"🔒 Bu sirli xabar faqat {shown} uchun!", show_alert=True)
        return

    header = f"🤫 {sender_name}:\n\n"
    max_body = max(20, 200 - len(header))
    await cb.answer(f"{header}{secret_text[:max_body]}", show_alert=True)


# ---------------- ACTIVITY TOGGLE CALLBACK ----------------

@router.callback_query(F.data.startswith("act:"))
async def cb_activity_toggle(cb: CallbackQuery, db: Database, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    _, period, raw_cid = parts
    if period not in ("day", "total"):
        await cb.answer()
        return
    try:
        chat_id = int(raw_cid)
    except ValueError:
        await cb.answer()
        return

    text = await _render_activity_text(db, chat_id, period)
    kb = _activity_kb(chat_id, period, game_manager.bot_username or "")
    if cb.message is not None:
        try:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except TelegramAPIError:
            pass
    await cb.answer()


# ---------------- REMINDER TASK HELPER ----------------

async def _run_reminder(
    bot,
    chat_id: int,
    user_id: int,
    full_name: str,
    delay_seconds: int,
    note_text: str,
) -> None:
    try:
        await asyncio.sleep(delay_seconds)
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⏰ <b>Eslatma!</b>\n"
                f"👤 {_profile_link(user_id, full_name)}\n"
                f"📝 <i>{escape(note_text)}</i>"
            ),
            parse_mode="HTML",
        )
    except (asyncio.CancelledError, TelegramAPIError):
        pass
    finally:
        cur = _active_reminders.get(user_id, 0)
        if cur <= 1:
            _active_reminders.pop(user_id, None)
        else:
            _active_reminders[user_id] = cur - 1


# ---------------- COMMUNITY COMMANDS (BOTH '/' AND '.') ----------------

@router.message(
    F.text.regexp(COMMUNITY_CMD_RE),
)
async def on_community_command(
    message: Message,
    config: Config,
    db: Database,
    game_manager: GameManager,
) -> None:
    if message.from_user is None or message.bot is None or not message.text:
        return
    m = COMMUNITY_CMD_RE.match(message.text.strip())
    if not m:
        return

    cmd = m.group(1).lower()
    args = (m.group(2) or "").strip()
    is_group = message.chat.type in ("group", "supergroup")
    bot_uname = game_manager.bot_username or ""

    # -------- /tools / .tools / /qulaylik --------
    if cmd in ("tools", "qulaylik"):
        mention_ex = f"@{bot_uname}" if bot_uname else "@bot"
        await message.answer(
            "✨ <b>Hamma uchun qulayliklar</b>\n\n"
            "<b>🌐 Istalgan chatda (Inline):</b>\n"
            f"• <code>{escape(mention_ex)} @user matn</code> (yoki <code>matn @user</code>) — 🤫 Sirli xabar (faqat u o'qiydi)\n"
            f"• <code>{escape(mention_ex)} moslik Ali Vali</code> — 💞 Kunlik moslik foizi\n"
            f"• <code>{escape(mention_ex)} tanla Osh, Pizza</code> — 🎯 Adolatli tanlov\n"
            f"• <code>{escape(mention_ex)}</code> — 🃏 Profil va liga kartasini ulashish\n\n"
            "<b>💬 Guruh qulayliklari (<code>/</code> yoki <code>.</code>):</b>\n"
            "• <code>/activ</code> (<code>/faol</code>) — bugungi va umumiy eng faollar\n"
            "• Reply + <code>+</code> yoki <code>rahmat</code> — ⭐ obro' (karma) berish\n"
            "• <code>/reptop</code> (<code>.obro</code>) — eng obro'li a'zolar reytingi\n"
            "• <code>/afk [sabab]</code> — band holat (chaqirishsa bot javob beradi)\n"
            "• <code>/eslat 15m matn</code> — ⏰ vaqtli eslatma\n"
            "• <code>/tanla A, B, C</code> · <code>/kim [savol]</code> — adolatli tanlov\n"
            "• <code>/notes</code> · <code>#nom</code> — guruh qaydlari (adminlar: <code>/save</code>)\n"
            "• <code>/info</code> · <code>/id</code> · <code>/stats</code> · <code>/admins</code> · <code>/qoida</code> · <code>@admin</code>",
            parse_mode="HTML",
            reply_markup=_tools_kb(bot_uname),
        )
        return

    # -------- /afk / .afk [sabab] --------
    if cmd == "afk":
        reason = args[:140]
        await db.set_user_afk(message.from_user.id, message.from_user.full_name, reason)
        r_line = f"\n📝 Sabab: <i>{escape(reason)}</i>" if reason else ""
        await message.answer(
            f"💤 {_profile_link(message.from_user.id, message.from_user.full_name)} <b>AFK</b> holatiga o'tdi.{r_line}",
            parse_mode="HTML",
        )
        return

    # -------- /remind / /eslat <vaqt> <matn> --------
    if cmd in ("remind", "eslat"):
        parts = args.split(maxsplit=1)
        if len(parts) < 2:
            await message.answer(
                "⏰ Misol: <code>/eslat 15m Choy ichish</code> yoki <code>.eslat 2h Dars</code>\n"
                "<i>Vaqt birliklari: s, m, h/soat, k/kun (maks. 7 kun)</i>",
                parse_mode="HTML",
            )
            return
        parsed = parse_mute_duration(parts[0])
        if parsed is None or parsed[0] is None:
            await message.answer(
                "❌ Vaqt noto'g'ri. Misol: <code>/eslat 10m Qayta tekshirish</code>",
                parse_mode="HTML",
            )
            return
        raw_secs, label = parsed
        # Allow short 10s reminders for quick tests/tasks, cap at 7 days
        dur_m = re.match(r"^(\d+)\s*(s|sek|soniya)$", parts[0].strip(), re.IGNORECASE)
        secs = max(10, int(dur_m.group(1))) if dur_m else raw_secs
        if secs > MAX_REMINDER_SECONDS:
            await message.answer("❌ Eslatma muddati ko'pi bilan 7 kun bo'lishi mumkin.")
            return
        cur_cnt = _active_reminders.get(message.from_user.id, 0)
        if cur_cnt >= MAX_REMINDERS_PER_USER:
            await message.answer(f"⏳ Sizda allaqachon {MAX_REMINDERS_PER_USER} ta faol eslatma bor.")
            return
        note_text = parts[1].strip()[:200]
        _active_reminders[message.from_user.id] = cur_cnt + 1
        task = asyncio.create_task(
            _run_reminder(
                message.bot,
                message.chat.id,
                message.from_user.id,
                message.from_user.full_name,
                secs,
                note_text,
            )
        )
        _reminder_tasks.add(task)
        task.add_done_callback(_reminder_tasks.discard)
        await message.answer(
            f"⏰ Eslatma o'rnatildi: <b>{escape(label)}</b> dan keyin\n"
            f"📝 <i>{escape(note_text)}</i>",
            parse_mode="HTML",
        )
        return

    # -------- /tanla / .tanla A, B, C --------
    if cmd == "tanla":
        opts = [o.strip() for o in re.split(r"[,;/|]|\s+yoki\s+", args) if o.strip()]
        if len(opts) < 2:
            await message.answer(
                "🎯 Misol: <code>/tanla Osh, Shashlik, Pizza</code>",
                parse_mode="HTML",
            )
            return
        chosen = random.choice(opts)
        await message.answer(
            f"🎯 <b>Tanlov natijasi:</b> <b>{escape(chosen)}</b>\n"
            f"<i>({len(opts)} ta variant ichidan adolatli tanlandi)</i>",
            parse_mode="HTML",
        )
        return

    # Below commands are group-specific
    if not is_group:
        await message.answer("ℹ️ Bu buyruq guruhlarda ishlaydi.")
        return

    # -------- /activ / /faol [bugun|umumiy] --------
    if cmd in ("activ", "faol"):
        period = "day" if args.lower() in ("bugun", "day", "kun", "today") else "total"
        text = await _render_activity_text(db, message.chat.id, period)
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=_activity_kb(message.chat.id, period, bot_uname),
        )
        return

    # -------- /rep (reply to give +1 karma) --------
    if cmd == "rep":
        if message.reply_to_message is None or message.reply_to_message.from_user is None:
            my_karma = await db.get_group_karma(message.chat.id, message.from_user.id)
            await message.answer(
                f"⭐ Sizning obro'ingiz: <b>{my_karma}</b>\n"
                "<i>Boshqaga obro' berish uchun xabariga reply qilib <code>+</code>, <code>rahmat</code> yoki <code>/rep</code> yozing.</i>",
                parse_mode="HTML",
            )
            return
        await _try_give_karma(message, db, explicit=True)
        return

    # -------- /reptop / .obro --------
    if cmd in ("reptop", "obro"):
        top = await db.get_top_group_karma(message.chat.id, limit=10)
        if not top:
            await message.answer(
                "⭐ <b>Eng obro'li a'zolar</b>\n\n"
                "<i>Hali hech kim obro' olmagan. Foydali xabarga reply qilib <code>+</code> yoki <code>rahmat</code> yozing!</i>",
                parse_mode="HTML",
            )
            return
        medals = ["🥇", "🥈", "🥉"]
        lines = ["⭐ <b>Guruhning eng obro'li a'zolari</b>\n"]
        for idx, row in enumerate(top, start=1):
            badge = medals[idx - 1] if idx <= 3 else f"{idx}."
            lines.append(
                f"{badge} {_profile_link(row['user_id'], row['full_name'])} — <b>⭐ {row['karma']}</b>"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # -------- /kim / .kim [savol] --------
    if cmd == "kim":
        members = await db.get_group_members(message.chat.id, limit=100)
        if not members:
            await message.answer("ℹ️ Guruhda hali faol a'zolar ro'yxati shakllanmagan.")
            return
        uid, uname = random.choice(members)
        q_part = f" <i>«{escape(args[:100])}»</i>" if args else ""
        await message.answer(
            f"🎯{q_part}\n👤 Menimcha bu — {_profile_link(uid, uname)}!",
            parse_mode="HTML",
        )
        return

    # -------- /notes / .notes --------
    if cmd == "notes":
        keys = await db.list_group_notes(message.chat.id)
        if not keys:
            await message.answer(
                "📌 Bu guruhda hali saqlangan qaydlar yo'q.\n"
                "<i>Adminlar: <code>/save nom matn</code></i>",
                parse_mode="HTML",
            )
            return
        tags = " · ".join(f"<code>#{escape(k)}</code>" for k in keys)
        await message.answer(
            f"📌 <b>Guruh qaydlari</b> ({len(keys)} ta)\n\n{tags}\n\n"
            "<i>O'qish uchun <code>#nom</code> yoki <code>/note nom</code> yozing.</i>",
            parse_mode="HTML",
        )
        return

    # -------- /note <nom> --------
    if cmd == "note":
        if not args:
            await message.answer("ℹ️ Misol: <code>/note wifi</code> yoki <code>#wifi</code>", parse_mode="HTML")
            return
        key = args.split()[0].lstrip("#").lower()
        content = await db.get_group_note(message.chat.id, key)
        if content is None:
            await message.answer(f"❌ <code>#{escape(key)}</code> nomli qayd topilmadi.", parse_mode="HTML")
            return
        await message.answer(f"📌 <b>#{escape(key)}</b>\n\n{escape(content)}", parse_mode="HTML")
        return

    # -------- /save <nom> [matn|reply] & /delnote <nom> (Admin with can_change_info or owner) --------
    if cmd in ("save", "delnote"):
        rights = await _get_actor_rights(
            message.bot,
            message.chat.id,
            message.from_user.id,
            config,
            sender_chat_id=message.sender_chat.id if message.sender_chat else None,
        )
        if rights is None or not (rights.can_change_info or rights.is_owner):
            await message.answer(
                "❌ Qaydlarni faqat guruh ma'lumotlarini o'zgartirish huquqiga ega adminlar boshqara oladi.",
                parse_mode="HTML",
            )
            return

        if cmd == "delnote":
            if not args:
                await message.answer("ℹ️ Misol: <code>/delnote wifi</code>", parse_mode="HTML")
                return
            key = args.split()[0].lstrip("#").lower()
            ok = await db.delete_group_note(message.chat.id, key)
            if ok:
                await message.answer(f"🗑️ <code>#{escape(key)}</code> qaydi o'chirildi.", parse_mode="HTML")
            else:
                await message.answer(f"❌ <code>#{escape(key)}</code> topilmadi.", parse_mode="HTML")
            return

        parts = args.split(maxsplit=1)
        if not parts:
            await message.answer(
                "ℹ️ Misol: <code>/save wifi Parol: 123456</code> (yoki xabarga reply qilib <code>/save nom</code>)",
                parse_mode="HTML",
            )
            return
        key = parts[0]
        content = parts[1].strip() if len(parts) > 1 else ""
        if not content and message.reply_to_message is not None:
            content = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
        if not content:
            await message.answer(
                "ℹ️ Matn kiriting yoki matnli xabarga reply qilib <code>/save nom</code> yozing.",
                parse_mode="HTML",
            )
            return
        saved_key = await db.save_group_note(message.chat.id, key, content, updated_by=message.from_user.id)
        if not saved_key:
            await message.answer("❌ Qayd nomi harf/raqamlardan iborat bo'lishi kerak.")
            return
        await message.answer(
            f"📌 Qayd saqlandi! Istalgan a'zo <code>#{escape(saved_key)}</code> yozib o'qishi mumkin.",
            parse_mode="HTML",
        )


# ---------------- PASSIVE GROUP HOOK (ACTIVITY + AFK + KARMA + #NOTE) ----------------

def _spawn_bg(coro) -> None:
    try:
        task = asyncio.create_task(coro)
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    except RuntimeError:
        pass


async def _delete_later(msg: Any, delay_seconds: int) -> None:
    try:
        await asyncio.sleep(delay_seconds)
        if msg is not None and hasattr(msg, "delete"):
            await msg.delete()
    except (asyncio.CancelledError, TelegramAPIError):
        pass


async def _try_give_karma(message: Message, db: Database, *, explicit: bool = False) -> bool:
    if (
        message.from_user is None
        or message.reply_to_message is None
        or message.reply_to_message.from_user is None
    ):
        return False
    giver = message.from_user
    target = message.reply_to_message.from_user
    if target.is_bot or target.id == giver.id:
        if explicit:
            await message.answer("❌ O'zingizga yoki botga obro' bera olmaysiz.")
        return False

    now = time.monotonic()
    chat_id = message.chat.id
    pair_key = (chat_id, giver.id, target.id)
    giver_key = (chat_id, giver.id)

    # 1. Pair cooldown (30 min per giver -> receiver)
    last_pair = _karma_cooldown.get(pair_key)
    if last_pair is not None and (now - last_pair) < KARMA_PAIR_COOLDOWN_SECONDS:
        if explicit:
            wait = int(KARMA_PAIR_COOLDOWN_SECONDS - (now - last_pair)) + 1
            await message.answer(
                f"⏳ Bu foydalanuvchiga <b>{_format_duration_short(wait)}</b> dan keyin yana obro' bera olasiz.",
                parse_mode="HTML",
            )
        return False

    # 2. Giver cooldown (3 min between any two karma grants by same giver)
    last_giver = _karma_giver_cooldown.get(giver_key)
    if last_giver is not None and (now - last_giver) < KARMA_GIVER_COOLDOWN_SECONDS:
        if explicit:
            wait = int(KARMA_GIVER_COOLDOWN_SECONDS - (now - last_giver)) + 1
            await message.answer(
                f"⏳ Navbatdagi obro'ni <b>{_format_duration_short(wait)}</b> dan keyin bera olasiz.",
                parse_mode="HTML",
            )
        return False

    # 3. Chat burst cooldown (prevents Telegram 429 flood in active groups)
    if not explicit:
        last_chat = _karma_chat_cooldown.get(chat_id)
        if last_chat is not None and (now - last_chat) < KARMA_CHAT_BURST_SECONDS:
            return False

    if len(_karma_cooldown) > 5000:
        cutoff = now - KARMA_PAIR_COOLDOWN_SECONDS
        for k in [k for k, ts in _karma_cooldown.items() if ts < cutoff]:
            _karma_cooldown.pop(k, None)
    if len(_karma_giver_cooldown) > 5000:
        cutoff_g = now - KARMA_GIVER_COOLDOWN_SECONDS
        for k in [k for k, ts in _karma_giver_cooldown.items() if ts < cutoff_g]:
            _karma_giver_cooldown.pop(k, None)
    if len(_karma_chat_cooldown) > 2000:
        _karma_chat_cooldown.clear()

    _karma_cooldown[pair_key] = now
    _karma_giver_cooldown[giver_key] = now
    _karma_chat_cooldown[chat_id] = now

    new_karma = await db.add_group_karma(chat_id, target.id, target.full_name, delta=1)
    sent = await message.answer(
        f"⭐ {_profile_link(target.id, target.full_name)} <b>+1</b> obro' oldi (Jami: <b>{new_karma}</b>) · "
        f"<i>{escape(giver.full_name)} dan</i>",
        parse_mode="HTML",
    )
    if sent is not None and hasattr(sent, "delete"):
        _spawn_bg(_delete_later(sent, KARMA_NOTICE_DELETE_SECONDS))
    return True


async def handle_group_community_passive(message: Message, db: Database) -> None:
    """Called on normal (non-silenced) group messages for Activity, AFK, Karma, and #note expansion."""
    if message.from_user is None or message.from_user.is_bot or message.sender_chat is not None:
        return

    chat_id = message.chat.id
    sender = message.from_user
    text = (message.text or message.caption or "").strip()

    # 1. Queue group activity in RAM & flush periodically in a background batch (0ms hot path)
    db.queue_group_activity(chat_id, sender.id, sender.full_name)
    _spawn_bg(db.flush_group_activity())

    # 2. Auto-clear sender's own AFK status on speaking + check AFK mentions only if anyone is AFK
    if await db.has_any_afk_users():
        prev_afk = await db.clear_user_afk(sender.id)
        if prev_afk is not None:
            elapsed = max(1, int(dt.datetime.now(dt.timezone.utc).timestamp()) - int(prev_afk["since_ts"]))
            try:
                await message.answer(
                    f"👋 {_profile_link(sender.id, sender.full_name)} qaytdi! "
                    f"<i>(AFK: {_format_duration_short(elapsed)})</i>",
                    parse_mode="HTML",
                )
            except TelegramAPIError:
                pass

        # 3. Notify if replying to or mentioning an AFK user
        afk_targets: List[Dict[str, Any]] = []
        seen_afk: Set[int] = set()
        if (
            message.reply_to_message is not None
            and message.reply_to_message.from_user is not None
            and message.reply_to_message.from_user.id != sender.id
        ):
            ru = message.reply_to_message.from_user
            rec = await db.get_user_afk(ru.id)
            if rec is not None:
                seen_afk.add(ru.id)
                afk_targets.append(rec)

        if text:
            for uname in MENTION_RE.findall(text)[:3]:
                prof = await db.find_user_by_username(uname)
                if prof is not None and prof.user_id != sender.id and prof.user_id not in seen_afk:
                    rec = await db.get_user_afk(prof.user_id)
                    if rec is not None:
                        seen_afk.add(prof.user_id)
                        afk_targets.append(rec)

        now_mono = time.monotonic()
        for rec in afk_targets[:2]:
            uid = int(rec["user_id"])
            cd_key = (chat_id, uid)
            last_n = _afk_notify_cooldown.get(cd_key)
            if last_n is not None and (now_mono - last_n) < AFK_NOTIFY_COOLDOWN_SECONDS:
                continue
            _afk_notify_cooldown[cd_key] = now_mono
            elapsed = max(1, int(dt.datetime.now(dt.timezone.utc).timestamp()) - int(rec["since_ts"]))
            r_txt = f" · Sabab: <i>{escape(rec['reason'])}</i>" if rec.get("reason") else ""
            try:
                await message.answer(
                    f"💤 <b>{escape(rec['full_name'])}</b> hozir AFK "
                    f"({_format_duration_short(elapsed)}){r_txt}",
                    parse_mode="HTML",
                )
            except TelegramAPIError:
                pass

    # 4. Karma trigger on reply ('+', '++', 'rahmat', 'raxmat', etc.)
    if text and message.reply_to_message is not None and KARMA_TRIGGER_RE.match(text):
        await _try_give_karma(message, db, explicit=False)
        return

    # 5. Saved #note quick trigger (e.g. '#wifi')
    if text:
        hm = HASH_NOTE_RE.match(text)
        if hm:
            key = hm.group(1).lower()
            content = await db.get_group_note(chat_id, key)
            if content is not None:
                try:
                    await message.answer(f"📌 <b>#{escape(key)}</b>\n\n{escape(content)}", parse_mode="HTML")
                except TelegramAPIError:
                    pass
