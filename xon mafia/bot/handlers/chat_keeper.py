from __future__ import annotations

import asyncio
import datetime as dt
import re
import secrets
import time
from html import escape
from typing import Dict, List, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import Config
from bot.database import Database

router = Router(name="chat_keeper")

MAX_WARNS = 3
MAX_BULK_TARGETS = 25
MODER_ALLOWED_CMDS = frozenset({"del", "warn", "unwarn", "mute", "unmute", "delwarn", "dwarn", "dw"})
DOT_CMD_RE = re.compile(
    r"^\.(mute|unmute|ban|multiban|mban|unban|del|delwarn|dwarn|dw|warn|unwarn|warns|lock|unlock|moder|unmoder|moders|info)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
USERNAME_TOKEN_RE = re.compile(r"^@[a-zA-Z0-9_]{3,32}$")
# Bounded store for bulk undo buttons: token -> (action, chat_id, [user_ids])
_bulk_undo_store: Dict[str, Tuple[str, int, List[int]]] = {}
DURATION_RE = re.compile(
    r"^(\d+)\s*(s|sek|soniya|m|min|daq|daqiqa|h|soat|d|k|kun|w|hafta)$",
    re.IGNORECASE,
)

MUTED_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

UNMUTED_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


UZ_TZ = dt.timezone(dt.timedelta(hours=5))
_LANG_MAP = {
    "uz": "🇺🇿 O'zbek",
    "ru": "🇷🇺 Русский",
    "en": "🇬🇧 English",
    "tr": "🇹🇷 Türkçe",
    "kk": "🇰🇿 Қазақша",
    "ky": "🇰🇬 Кыргызча",
    "tg": "🇹🇯 Тоҷикӣ",
    "az": "🇦🇿 Azərbaycanca",
    "ar": "🇸🇦 العربية",
    "fa": "🇮🇷 فارسی",
}


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


def _user_tag_id(user_id: int, full_name: str, username: Optional[str] = None) -> str:
    if username:
        return f"@{escape(username.lstrip('@'))} [<code>{user_id}</code>]"
    return f"{_profile_link(user_id, full_name)} [<code>{user_id}</code>]"


def _fmt_uz_dt(value: Optional[object]) -> str:
    """Format a datetime, int unix timestamp, or ISO string as 'DD/MM/YY · HH:MM' in UTC+5."""
    if value is None or value == "":
        return ""
    parsed: Optional[dt.datetime] = None
    if isinstance(value, dt.datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    elif isinstance(value, (int, float)) and value > 0:
        parsed = dt.datetime.fromtimestamp(value, tz=dt.timezone.utc)
    elif isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return value[:16]
    if parsed is None:
        return ""
    local_dt = parsed.astimezone(UZ_TZ)
    return local_dt.strftime("%d/%m/%y · %H:%M")


def _fmt_lang(lang_code: Optional[str]) -> str:
    if not lang_code:
        return ""
    code = lang_code.strip().lower().split("-")[0]
    return _LANG_MAP.get(code, f"🌐 {code.upper()}")


def _reason_line(reason: str) -> str:
    clean = (reason or "").strip()
    return f"\n📝 Sabab: <i>{escape(clean)}</i>" if clean else ""


def format_del_notice(target_id: Optional[int], target_name: str, reason: str = "") -> Optional[str]:
    clean_reason = (reason or "").strip()
    if not clean_reason:
        return None
    if target_id is not None:
        header = f"🗑️ Hurmatli {_profile_link(target_id, target_name)}, sizning xabaringiz o'chirildi!"
    else:
        header = "🗑️ Xabar o'chirildi!"
    return f"{header}\n📝 Sababi: <i>{escape(clean_reason)}</i>"


def _cancel_action_kb(action: str, chat_id: int, target_id: int) -> InlineKeyboardMarkup:
    labels = {
        "unmute": "🔊 Bekor qilish",
        "unwarn": "↩️ Bekor qilish",
        "unban": "🔓 Bekor qilish",
    }
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=labels.get(action, "↩️ Bekor qilish"),
                    callback_data=f"ck:{action}:{chat_id}:{target_id}",
                )
            ]
        ]
    )


def _bulk_cancel_kb(action: str, chat_id: int, target_ids: List[int]) -> InlineKeyboardMarkup:
    if len(target_ids) == 1:
        return _cancel_action_kb(action, chat_id, target_ids[0])
    if len(_bulk_undo_store) > 500:
        _bulk_undo_store.clear()
    token = secrets.token_hex(4)
    _bulk_undo_store[token] = (action, chat_id, list(target_ids))
    labels = {
        "unmute": "🔊 Barchasini bekor qilish",
        "unwarn": "↩️ Barchasini bekor qilish",
        "unban": "🔓 Barchasini bekor qilish",
    }
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=labels.get(action, "↩️ Barchasini bekor qilish"),
                    callback_data=f"ckm:{token}",
                )
            ]
        ]
    )


def extract_target_tokens(args_str: str) -> Tuple[List[str], str]:
    """Split leading @username and numeric Telegram user_id (>=5 digits) tokens from remaining args.

    Supports space or comma separators (e.g. '@ali, @vali 123456789 15m spam').
    Returns (target_tokens, remaining_args_string).
    """
    text = (args_str or "").strip()
    if not text:
        return [], ""

    raw_parts = text.split()
    targets: List[str] = []
    idx = 0
    while idx < len(raw_parts) and len(targets) < MAX_BULK_TARGETS:
        part = raw_parts[idx]
        # Handle comma-joined tokens like '@ali,@vali'
        sub_tokens = [s.strip() for s in part.split(",") if s.strip()]
        if not sub_tokens:
            idx += 1
            continue
        all_match = True
        for st in sub_tokens:
            is_user = bool(USERNAME_TOKEN_RE.match(st))
            is_uid = st.isdigit() and len(st) >= 5
            if not (is_user or is_uid):
                all_match = False
                break
        if all_match:
            for st in sub_tokens:
                if len(targets) < MAX_BULK_TARGETS:
                    targets.append(st)
            idx += 1
        else:
            break

    rest = " ".join(raw_parts[idx:]).strip()
    return targets, rest


async def _resolve_targets(
    message: Message,
    db: Database,
    args: str,
    *,
    allow_reply: bool = True,
) -> Tuple[List[Tuple[int, str, Optional[str]]], List[str], str]:
    """Resolve one or more target users from reply, text_mention entities, @username, or user_id.

    Returns (resolved_list[(uid, full_name, username)], unresolved_tokens, remaining_args).
    """
    resolved: List[Tuple[int, str, Optional[str]]] = []
    seen_ids: Set[int] = set()
    unresolved: List[str] = []

    def _add(uid: int, name: str, uname: Optional[str] = None) -> None:
        if uid not in seen_ids and len(resolved) < MAX_BULK_TARGETS:
            seen_ids.add(uid)
            resolved.append((uid, name or str(uid), uname))

    # 1. Check inline text_mention entities (for users without @username mentioned via Telegram UI)
    if message.entities:
        for ent in message.entities:
            if ent.type == "text_mention" and ent.user is not None and not ent.user.is_bot:
                _add(ent.user.id, ent.user.full_name, ent.user.username)

    # 2. Extract leading @username / numeric user_id tokens from args
    tokens, rest = extract_target_tokens(args)
    for tok in tokens:
        if tok.isdigit():
            uid = int(tok)
            prof = await db.get_user(uid)
            if prof is not None:
                _add(uid, prof.full_name, prof.username)
            else:
                gm = await db.get_group_member_record(message.chat.id, uid)
                if gm:
                    _add(uid, gm["full_name"], gm.get("username"))
                else:
                    _add(uid, tok, None)
        else:
            prof = await db.find_user(tok)
            if prof is not None:
                _add(prof.user_id, prof.full_name, prof.username)
            else:
                gm_hit = await db.find_group_member(message.chat.id, tok)
                if gm_hit is not None:
                    _add(gm_hit[0], gm_hit[1], tok.lstrip("@"))
                else:
                    unresolved.append(tok)

    # 3. Include replied user if reply exists and either no tokens were provided or reply should be included
    if allow_reply and message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        if not tokens and not resolved:
            _add(tu.id, tu.full_name, tu.username)
            rest = args
        elif tu.id not in seen_ids and len(resolved) < MAX_BULK_TARGETS:
            _add(tu.id, tu.full_name, tu.username)

    return resolved, unresolved, rest


def _format_member_status(
    status: Optional[str],
    *,
    is_moder: bool = False,
    is_muted: bool = False,
    until_date: Optional[object] = None,
) -> str:
    if status == "creator":
        return "Egasi 👑"
    if status == "administrator":
        return "Admin 👮"
    if is_moder:
        return "Moderator 🛡️"
    if status == "kicked":
        return "Ban qilingan 🚫"
    if status == "left":
        return "Guruhda emas"
    if status == "restricted" and is_muted:
        until_str = _fmt_uz_dt(until_date)
        if until_str:
            return f"A'zo · Mute 🔇 (Muddat: {until_str})"
        return "A'zo · Mute 🔇"
    return "A'zo"


def build_user_info_text(
    *,
    user_id: int,
    full_name: str,
    username: Optional[str] = None,
    status_label: str = "A'zo",
    custom_title: Optional[str] = None,
    warns_count: int = 0,
    joined_at: str = "",
    lang_code: Optional[str] = None,
    is_vip: bool = False,
    clan_label: Optional[str] = None,
    pair: Optional[Tuple[int, str, str]] = None,
    games_played: int = 0,
    wins: int = 0,
    kills: int = 0,
) -> str:
    lines = [
        f"🆔 ID: <code>{user_id}</code> #id{user_id}",
        f"👱 Ism: {_profile_link(user_id, full_name)}" + (" 👑" if is_vip else ""),
    ]
    if username:
        lines.append(f"🌐 Foydalanuvchi nomi: @{escape(username.lstrip('@'))}")
    lines.append(f"👀 Holat: <b>{status_label}</b>")
    tag_val = custom_title or clan_label
    if tag_val:
        lines.append(f"🏷 Teg: <b>{escape(tag_val)}</b>")
    lines.append(f"❕ Ogohlantirish: <b>{warns_count}/{MAX_WARNS}</b>")
    joined_fmt = _fmt_uz_dt(joined_at)
    if joined_fmt:
        lines.append(f"⤵️ Qo'shilish: <b>{joined_fmt}</b>")
    lang_str = _fmt_lang(lang_code)
    if lang_str:
        lines.append(f"🗣️ Til: <b>{lang_str}</b>")
    if games_played > 0:
        lines.append(f"🎭 O'yinlar: <b>{games_played}</b> (🏆 {wins} · 🔪 {kills})")
    if pair is not None:
        lines.append(f"❤️ Para: {_profile_link(pair[0], pair[1])}")
    return "\n".join(lines)


async def _handle_info(message: Message, db: Database, args: str) -> None:
    if message.from_user is None or message.bot is None:
        return

    target_uid: Optional[int] = None
    target_name = ""
    target_username: Optional[str] = None
    target_lang: Optional[str] = None

    if message.reply_to_message and message.reply_to_message.from_user and not args:
        tu = message.reply_to_message.from_user
        target_uid, target_name, target_username, target_lang = (
            tu.id,
            tu.full_name,
            tu.username,
            tu.language_code,
        )
    elif args:
        resolved_list, _, _ = await _resolve_targets(message, db, args, allow_reply=False)
        if resolved_list:
            target_uid, target_name, target_username = resolved_list[0]
        else:
            ref = args.split()[0]
            found = await db.find_user(ref)
            if found is not None:
                target_uid, target_name, target_username = found.user_id, found.full_name, found.username
            else:
                gm_hit = await db.find_group_member(message.chat.id, ref)
                if gm_hit is not None:
                    target_uid, target_name, target_username = gm_hit[0], gm_hit[1], ref.lstrip("@")
                elif ref.isdigit():
                    target_uid, target_name = int(ref), ref
                else:
                    await message.answer(
                        "❌ Foydalanuvchi topilmadi. Xabariga reply qilib <code>.info</code> yozing.",
                        parse_mode="HTML",
                    )
                    return
    else:
        tu = message.from_user
        target_uid, target_name, target_username, target_lang = (
            tu.id,
            tu.full_name,
            tu.username,
            tu.language_code,
        )

    assert target_uid is not None
    (
        user_prof,
        gm_rec,
        warns_cnt,
        g_stats,
        clan,
        pair,
        target_is_moder,
    ) = await asyncio.gather(
        db.get_user(target_uid),
        db.get_group_member_record(message.chat.id, target_uid),
        db.get_warns(message.chat.id, target_uid),
        db.get_group_user_stats(message.chat.id, target_uid),
        db.get_user_clan(target_uid),
        db.get_user_pair(target_uid),
        db.is_group_moder(message.chat.id, target_uid),
    )

    chat_status: Optional[str] = None
    custom_title: Optional[str] = None
    is_muted = False
    mute_until: Optional[object] = None
    try:
        cm = await message.bot.get_chat_member(message.chat.id, target_uid)
        chat_status = cm.status
        custom_title = getattr(cm, "custom_title", None)
        if cm.status == "restricted":
            is_muted = not bool(getattr(cm, "can_send_messages", True))
            mute_until = getattr(cm, "until_date", None)
        if cm.user:
            if cm.user.full_name:
                target_name = cm.user.full_name
            if cm.user.username:
                target_username = cm.user.username
            if cm.user.language_code and not target_lang:
                target_lang = cm.user.language_code
    except TelegramAPIError:
        pass

    if user_prof:
        if not target_name or target_name.isdigit():
            target_name = user_prof.full_name
        if not target_username:
            target_username = user_prof.username
    elif gm_rec:
        if not target_name or target_name.isdigit():
            target_name = gm_rec["full_name"]
        if not target_username:
            target_username = gm_rec.get("username")

    joined_iso = (
        (gm_rec.get("first_seen_at") if gm_rec else "")
        or (user_prof.created_at if user_prof else "")
    )
    status_lbl = _format_member_status(
        chat_status,
        is_moder=target_is_moder,
        is_muted=is_muted,
        until_date=mute_until,
    )
    clan_lbl = f"[{clan.tag}] {clan.name}" if clan else None
    games = g_stats["games_played"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.games_played if user_prof else 0)
    wins = g_stats["wins"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.wins if user_prof else 0)
    kills = g_stats["kills"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.kills if user_prof else 0)

    text = build_user_info_text(
        user_id=target_uid,
        full_name=target_name or str(target_uid),
        username=target_username,
        status_label=status_lbl,
        custom_title=custom_title,
        warns_count=warns_cnt,
        joined_at=joined_iso,
        lang_code=target_lang,
        is_vip=bool(user_prof and user_prof.is_vip),
        clan_label=clan_lbl,
        pair=pair,
        games_played=games,
        wins=wins,
        kills=kills,
    )
    await message.answer(text, parse_mode="HTML")


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    Command("info"),
)
async def cmd_slash_info(message: Message, command: CommandObject, db: Database) -> None:
    await _handle_info(message, db, (command.args or "").strip())


def parse_mute_duration(token: str) -> Optional[Tuple[Optional[int], str]]:
    """Parse a mute duration token like '10m', '2soat', '1k', '30s', '15', 'abadiy'.

    Returns:
      - (seconds, human_label) for timed mutes (seconds > 0)
      - (None, "Abadiy") for permanent mute
      - None if the token is NOT a duration (e.g. start of reason text)
    """
    raw = (token or "").strip().lower()
    if not raw:
        return None
    if raw in ("abadiy", "forever", "perm", "0"):
        return None, "Abadiy"
    if raw.isdigit():
        mins = int(raw)
        if mins <= 0:
            return None, "Abadiy"
        return mins * 60, f"{mins} daqiqa"

    m = DURATION_RE.match(raw)
    if not m:
        return None
    value = int(m.group(1))
    unit = m.group(2).lower()
    if value <= 0:
        return None, "Abadiy"

    if unit in ("s", "sek", "soniya"):
        return max(35, value), f"{value} soniya"
    if unit in ("m", "min", "daq", "daqiqa"):
        return value * 60, f"{value} daqiqa"
    if unit in ("h", "soat"):
        return value * 3600, f"{value} soat"
    if unit in ("d", "k", "kun"):
        return value * 86400, f"{value} kun"
    if unit in ("w", "hafta"):
        return value * 604800, f"{value} hafta"
    return None


def parse_mute_args(args_str: str) -> Tuple[Optional[int], str, str]:
    """Parse '.mute [vaqt] [sabab]' arguments.

    Returns (duration_seconds_or_None_for_forever, duration_label, reason).
    Defaults to 1 hour if no duration token is given; reason is '' when omitted.
    """
    text = (args_str or "").strip()
    if not text:
        return 3600, "1 soat", ""

    parts = text.split(maxsplit=1)
    parsed = parse_mute_duration(parts[0])
    if parsed is not None:
        seconds, label = parsed
        reason = parts[1].strip() if len(parts) > 1 and parts[1].strip() else ""
        return seconds, label, reason

    # First word wasn't a duration -> entire args is the reason, default 1 hour mute
    return 3600, "1 soat", text


_group_admins_cache: Dict[int, Tuple[Set[int], float]] = {}
_ADMIN_CACHE_TTL = 60.0
_cached_bot_id: Optional[int] = None


async def _get_chat_admin_ids(bot, chat_id: int) -> Set[int]:
    if bot is None:
        return set()
    now = time.monotonic()
    cached = _group_admins_cache.get(chat_id)
    if cached is not None and cached[1] > now:
        return cached[0]
    try:
        admins = await bot.get_chat_administrators(chat_id)
        admin_ids = {m.user.id for m in admins}
        if len(_group_admins_cache) > 500:
            _group_admins_cache.clear()
        _group_admins_cache[chat_id] = (admin_ids, now + _ADMIN_CACHE_TTL)
        return admin_ids
    except TelegramAPIError:
        return set()


async def _get_group_admin_ids(message: Message) -> Set[int]:
    return await _get_chat_admin_ids(message.bot, message.chat.id)


async def _is_group_admin(message: Message, user_id: int, config: Config) -> bool:
    if message.sender_chat is not None and message.sender_chat.id == message.chat.id:
        return True
    if user_id in config.admin_ids:
        return True
    admin_ids = await _get_group_admin_ids(message)
    return user_id in admin_ids


async def _is_target_protected(message: Message, target_id: int) -> bool:
    global _cached_bot_id
    if message.bot is None:
        return False
    if _cached_bot_id is None:
        try:
            _cached_bot_id = (await message.bot.get_me()).id
        except TelegramAPIError:
            pass
    if _cached_bot_id is not None and target_id == _cached_bot_id:
        return True
    admin_ids = await _get_group_admin_ids(message)
    return target_id in admin_ids


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text.regexp(DOT_CMD_RE),
)
async def on_chat_keeper_command(message: Message, config: Config, db: Database) -> None:
    if message.from_user is None or message.bot is None or not message.text:
        return

    match = DOT_CMD_RE.match(message.text.strip())
    if not match:
        return

    cmd = match.group(1).lower()
    args = (match.group(2) or "").strip()

    # -------- .info (available to any group member: reply / @username / user_id / self) --------
    if cmd == "info":
        await _handle_info(message, db, args)
        return

    # -------- .warns (available to any group member) --------
    if cmd == "warns":
        target = (
            message.reply_to_message.from_user
            if (message.reply_to_message and message.reply_to_message.from_user)
            else message.from_user
        )
        count = await db.get_warns(message.chat.id, target.id)
        await message.answer(
            f"⚠️ {_profile_link(target.id, target.full_name)} · <b>{count}/{MAX_WARNS}</b>",
            parse_mode="HTML",
        )
        return

    # -------- .moders (available to any group member) --------
    if cmd == "moders":
        moders = await db.list_group_moders(message.chat.id)
        if not moders:
            await message.answer("🛡️ Moderatorlar tayinlanmagan.")
            return
        lines = ["🛡️ <b>Moderatorlar</b>"]
        for idx, (uid, uname) in enumerate(moders, start=1):
            lines.append(f"{idx}. {_profile_link(uid, uname)}")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    is_admin = await _is_group_admin(message, message.from_user.id, config)
    is_moder = False if is_admin else await db.is_group_moder(message.chat.id, message.from_user.id)

    if not is_admin and not is_moder:
        return

    if not is_admin and cmd not in MODER_ALLOWED_CMDS:
        await message.answer(
            "❌ Faqat <b>guruh adminlari</b> uchun.",
            parse_mode="HTML",
        )
        return

    actor_icon = "👮" if is_admin else "🛡️"

    # Support '.del warn [sabab]' syntax as combined Del + Warn
    delete_and_warn = cmd in ("delwarn", "dwarn", "dw")
    if cmd == "del" and args:
        low_args = args.lower()
        if low_args == "warn" or low_args.startswith("warn "):
            delete_and_warn = True
            args = args[4:].strip()
            cmd = "delwarn"

    # -------- .moder (admin only: reply / @username / id / multi) --------
    if cmd == "moder":
        targets_m, not_found_m, _ = await _resolve_targets(message, db, args)
        if not targets_m:
            await message.answer(
                "ℹ️ Reply qilib <code>.moder</code> yoki <code>.moder @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        added_links: List[str] = []
        for uid, uname, _uhandle in targets_m:
            await db.add_group_moder(message.chat.id, uid, uname, added_by=message.from_user.id)
            added_links.append(_profile_link(uid, uname))
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_m)}</i>" if not_found_m else ""
        await message.answer(
            f"🛡️ {', '.join(added_links)} · <b>Moderator</b>\n"
            f"<i>.mute · .warn · .del · .dw</i>{nf_note}",
            parse_mode="HTML",
        )
        return

    # -------- .unmoder (admin only: reply / @username / id / multi) --------
    if cmd == "unmoder":
        targets_um, not_found_um, _ = await _resolve_targets(message, db, args)
        if not targets_um:
            await message.answer(
                "ℹ️ Reply qilib <code>.unmoder</code> yoki <code>.unmoder @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        removed_links: List[str] = []
        for uid, uname, _uhandle in targets_um:
            if await db.remove_group_moder(message.chat.id, uid):
                removed_links.append(_profile_link(uid, uname))
        if removed_links:
            await message.answer(
                f"✅ {', '.join(removed_links)} moderatorlikdan olindi.",
                parse_mode="HTML",
            )
        else:
            await message.answer("ℹ️ Moderator emas.")
        return

    # -------- .lock [sabab] --------
    if cmd == "lock":
        admin_link = _profile_link(message.from_user.id, message.from_user.full_name)
        try:
            await message.bot.set_chat_permissions(
                chat_id=message.chat.id,
                permissions=MUTED_PERMISSIONS,
            )
        except TelegramAPIError:
            await message.answer("❌ Botga foydalanuvchilarni cheklash huquqi kerak.")
            return
        await message.answer(
            f"🔒 <b>Chat qulflandi</b>{_reason_line(args)}\n👮 {admin_link}",
            parse_mode="HTML",
        )
        return

    # -------- .unlock --------
    if cmd == "unlock":
        admin_link = _profile_link(message.from_user.id, message.from_user.full_name)
        try:
            await message.bot.set_chat_permissions(
                chat_id=message.chat.id,
                permissions=UNMUTED_PERMISSIONS,
            )
        except TelegramAPIError:
            await message.answer("❌ Botga foydalanuvchilarni cheklash huquqi kerak.")
            return
        await message.answer(
            f"🔓 <b>Chat ochildi</b> · 👮 {admin_link}",
            parse_mode="HTML",
        )
        return

    # -------- .del [sabab] --------
    if cmd == "del":
        if message.reply_to_message is None:
            await message.answer(
                "ℹ️ Reply qilib <code>.del [sabab]</code> yozing.",
                parse_mode="HTML",
            )
            return
        replied_user = message.reply_to_message.from_user
        try:
            await message.reply_to_message.delete()
        except TelegramAPIError:
            await message.answer("❌ Botga xabar o'chirish huquqi kerak.")
            return
        try:
            await message.delete()
        except TelegramAPIError:
            pass
        notice = format_del_notice(
            replied_user.id if replied_user else None,
            replied_user.full_name if replied_user else "",
            args,
        )
        if notice:
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=notice,
                parse_mode="HTML",
            )
        return

    # -------- .unban (supports reply, @username, numeric id, or multiple targets) --------
    if cmd == "unban":
        targets_ub, not_found_ub, _ = await _resolve_targets(message, db, args)
        if not targets_ub:
            await message.answer(
                "ℹ️ Reply qilib <code>.unban</code> yoki <code>.unban @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        done_links: List[str] = []
        for uid, uname, uhandle in targets_ub:
            try:
                await message.bot.unban_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    only_if_banned=True,
                )
                done_links.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not done_links:
            await message.answer("❌ Bandan chiqarib bo'lmadi.")
            return
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_ub)}</i>" if not_found_ub else ""
        await message.answer(
            f"{', '.join(done_links)} bandan chiqarildi 🔓{nf_note}",
            parse_mode="HTML",
        )
        return

    # -------- Resolve 1 or many targets for .mute / .unmute / .warn / .unwarn / .dw / .ban / .multiban --------
    if delete_and_warn and (message.reply_to_message is None or message.reply_to_message.from_user is None):
        await message.answer("ℹ️ Reply qilib <code>.dw [sabab]</code> yozing.", parse_mode="HTML")
        return

    targets, not_found, rest_args = await _resolve_targets(
        message,
        db,
        args,
        allow_reply=True,
    )
    if not targets:
        hints = {
            "mute": "<code>.mute @user 15m sabab</code>",
            "unmute": "<code>.unmute @user</code>",
            "ban": "<code>.ban @user / id sabab</code>",
            "multiban": "<code>.multiban @user1 @user2 id sabab</code>",
            "mban": "<code>.mban @user1 @user2 id sabab</code>",
            "warn": "<code>.warn @user sabab</code>",
            "unwarn": "<code>.unwarn @user</code>",
        }
        nf_extra = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found)}</i>" if not_found else ""
        await message.answer(
            f"ℹ️ Reply qiling yoki {hints.get(cmd, '')} yozing.{nf_extra}",
            parse_mode="HTML",
        )
        return

    # -------- .unmute (1 or many) --------
    if cmd == "unmute":
        done_links: List[str] = []
        for uid, uname, uhandle in targets:
            try:
                await message.bot.restrict_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    permissions=UNMUTED_PERMISSIONS,
                )
                done_links.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not done_links:
            await message.answer("❌ Botga cheklash huquqi kerak.")
            return
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found)}</i>" if not_found else ""
        await message.answer(
            f"{', '.join(done_links)} mute holatidan chiqarildi 🔊{nf_note}",
            parse_mode="HTML",
        )
        return

    # -------- .unwarn (1 or many) --------
    if cmd == "unwarn":
        if len(targets) == 1:
            uid, uname, uhandle = targets[0]
            new_count = await db.remove_warn(message.chat.id, uid)
            await message.answer(
                f"{_user_tag_id(uid, uname, uhandle)} ogohlantirishi olindi ({new_count}/{MAX_WARNS}) ↩️",
                parse_mode="HTML",
            )
            return
        parts_out: List[str] = []
        for uid, uname, uhandle in targets:
            nc = await db.remove_warn(message.chat.id, uid)
            parts_out.append(f"• {_user_tag_id(uid, uname, uhandle)} ({nc}/{MAX_WARNS})")
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found)}</i>" if not_found else ""
        await message.answer(
            "↩️ <b>Ogohlantirish olindi</b>\n" + "\n".join(parts_out) + nf_note,
            parse_mode="HTML",
        )
        return

    # Filter out protected targets (admins, bot, and moders when actor is moder)
    actionable: List[Tuple[int, str, Optional[str]]] = []
    skipped_protected: List[str] = []
    for uid, uname, uhandle in targets:
        if await _is_target_protected(message, uid):
            skipped_protected.append(uname)
            continue
        if not is_admin and await db.is_group_moder(message.chat.id, uid):
            skipped_protected.append(uname)
            continue
        actionable.append((uid, uname, uhandle))

    if not actionable:
        await message.answer("❌ Guruh admini, moderator yoki botni cheklab bo'lmaydi.")
        return

    extra_notes: List[str] = []
    if not_found:
        extra_notes.append(f"Topilmadi: {', '.join(escape(x) for x in not_found)}")
    if skipped_protected:
        extra_notes.append(f"Himoyalangan: {', '.join(escape(x) for x in skipped_protected)}")
    footer_note = f"\n<i>⚠️ {' | '.join(extra_notes)}</i>" if extra_notes else ""

    # -------- .warn [sabab] / .dw / .delwarn / .del warn [sabab] --------
    if cmd == "warn" or delete_and_warn:
        if delete_and_warn and message.reply_to_message is not None:
            try:
                await message.reply_to_message.delete()
            except TelegramAPIError:
                pass
            try:
                await message.delete()
            except TelegramAPIError:
                pass

        reason = rest_args

        if len(actionable) == 1:
            uid, uname, uhandle = actionable[0]
            user_tag = _user_tag_id(uid, uname, uhandle)
            count = await db.add_warn(message.chat.id, uid, reason)
            if count >= MAX_WARNS:
                await db.reset_warns(message.chat.id, uid)
                until_date = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
                try:
                    await message.bot.restrict_chat_member(
                        chat_id=message.chat.id,
                        user_id=uid,
                        permissions=MUTED_PERMISSIONS,
                        until_date=until_date,
                    )
                except TelegramAPIError:
                    await message.bot.send_message(
                        chat_id=message.chat.id,
                        text=(
                            f"{user_tag} <b>{MAX_WARNS}°</b> marta ogohlantirildi ({MAX_WARNS}/{MAX_WARNS}).\n"
                            "<i>Auto-mute uchun botga cheklash huquqi kerak.</i>"
                        ),
                        parse_mode="HTML",
                    )
                    return

                del_prefix = "🗑️ " if delete_and_warn else ""
                await message.bot.send_message(
                    chat_id=message.chat.id,
                    text=(
                        f"{del_prefix}{user_tag} mute holatiga solindi 🔇\n"
                        f"Muddat: <b>{_fmt_uz_dt(until_date)}</b> ({MAX_WARNS}/{MAX_WARNS})"
                        f"{_reason_line(reason)}{footer_note}"
                    ),
                    parse_mode="HTML",
                    reply_markup=_cancel_action_kb("unmute", message.chat.id, uid),
                )
                return

            del_prefix = "🗑️ " if delete_and_warn else ""
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    f"{del_prefix}{user_tag} <b>{count}°</b> marta ogohlantirildi ({count}/{MAX_WARNS})."
                    f"{_reason_line(reason)}{footer_note}"
                ),
                parse_mode="HTML",
                reply_markup=_cancel_action_kb("unwarn", message.chat.id, uid),
            )
            return

        # Multi-warn
        warned_lines: List[str] = []
        warned_ids: List[int] = []
        until_24h = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
        for uid, uname, uhandle in actionable:
            user_tag = _user_tag_id(uid, uname, uhandle)
            cnt = await db.add_warn(message.chat.id, uid, reason)
            if cnt >= MAX_WARNS:
                await db.reset_warns(message.chat.id, uid)
                try:
                    await message.bot.restrict_chat_member(
                        chat_id=message.chat.id,
                        user_id=uid,
                        permissions=MUTED_PERMISSIONS,
                        until_date=until_24h,
                    )
                except TelegramAPIError:
                    pass
                warned_lines.append(f"• {user_tag} — 3/3 mute 🔇")
            else:
                warned_ids.append(uid)
                warned_lines.append(f"• {user_tag} — <b>{cnt}°</b> ({cnt}/{MAX_WARNS})")
        markup = _bulk_cancel_kb("unwarn", message.chat.id, warned_ids) if warned_ids else None
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=(
                f"⚠️ <b>Ogohlantirildi</b> ({len(actionable)} ta)\n"
                + "\n".join(warned_lines)
                + f"{_reason_line(reason)}{footer_note}"
            ),
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    # -------- .mute [target(s)] [vaqt] [sabab] --------
    if cmd == "mute":
        seconds, _duration_label, reason = parse_mute_args(rest_args)
        until_date = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)
            if seconds is not None
            else None
        )
        muted_ids: List[int] = []
        muted_tags: List[str] = []
        for uid, uname, uhandle in actionable:
            try:
                await message.bot.restrict_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    permissions=MUTED_PERMISSIONS,
                    until_date=until_date,
                )
                muted_ids.append(uid)
                muted_tags.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not muted_ids:
            await message.answer("❌ Botga cheklash huquqi kerak.")
            return

        until_line = f"\nMuddat: <b>{_fmt_uz_dt(until_date)}</b>" if until_date is not None else ""
        if len(muted_ids) == 1:
            body = f"{muted_tags[0]} mute holatiga solindi 🔇{until_line}{_reason_line(reason)}{footer_note}"
        else:
            body = (
                f"🔇 <b>Mute holatiga solindi</b> ({len(muted_ids)} ta)\n"
                + "\n".join(f"• {t}" for t in muted_tags)
                + f"{until_line}{_reason_line(reason)}{footer_note}"
            )
        await message.answer(
            body,
            parse_mode="HTML",
            reply_markup=_bulk_cancel_kb("unmute", message.chat.id, muted_ids),
        )
        return

    # -------- .ban / .multiban / .mban [target(s)] [sabab] --------
    if cmd in ("ban", "multiban", "mban"):
        reason = rest_args
        banned_ids: List[int] = []
        banned_tags: List[str] = []
        for uid, uname, uhandle in actionable:
            try:
                await message.bot.ban_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                )
                banned_ids.append(uid)
                banned_tags.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not banned_ids:
            await message.answer("❌ Botga ban qilish huquqi kerak.")
            return

        if len(banned_ids) == 1:
            body = f"{banned_tags[0]} ban qilindi 🚫{_reason_line(reason)}{footer_note}"
        else:
            body = (
                f"🚫 <b>Ban qilindi</b> ({len(banned_ids)} ta)\n"
                + "\n".join(f"• {t}" for t in banned_tags)
                + f"{_reason_line(reason)}{footer_note}"
            )
        await message.answer(
            body,
            parse_mode="HTML",
            reply_markup=_bulk_cancel_kb("unban", message.chat.id, banned_ids),
        )


@router.callback_query(F.data.startswith("ck:"))
async def cb_chat_keeper_undo(cb: CallbackQuery, config: Config, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4 or cb.bot is None:
        await cb.answer()
        return

    _, action, raw_chat_id, raw_target_id = parts
    try:
        chat_id = int(raw_chat_id)
        target_id = int(raw_target_id)
    except ValueError:
        await cb.answer()
        return

    is_admin = (
        cb.from_user.id in config.admin_ids
        or cb.from_user.id in await _get_chat_admin_ids(cb.bot, chat_id)
    )
    is_moder = False if is_admin else await db.is_group_moder(chat_id, cb.from_user.id)

    if action == "unban":
        if not is_admin:
            await cb.answer("❌ Banni faqat guruh adminlari bekor qila oladi!", show_alert=True)
            return
    elif not is_admin and not is_moder:
        await cb.answer("❌ Faqat admin yoki moderator bekor qila oladi!", show_alert=True)
        return

    admin_link = _profile_link(cb.from_user.id, cb.from_user.full_name)

    if action == "unmute":
        try:
            await cb.bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=target_id,
                permissions=UNMUTED_PERMISSIONS,
            )
        except TelegramAPIError:
            await cb.answer("❌ Botga cheklash huquqi kerak.", show_alert=True)
            return

        if cb.message is not None:
            base_text = cb.message.html_text or ""
            try:
                await cb.message.edit_text(
                    f"{base_text}\n\n✅ <i>Bekor qilindi · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except TelegramAPIError:
                pass
        await cb.answer("✅ Mute bekor qilindi")
        return

    if action == "unwarn":
        new_count = await db.remove_warn(chat_id, target_id)
        if cb.message is not None:
            base_text = cb.message.html_text or ""
            try:
                await cb.message.edit_text(
                    f"{base_text}\n\n✅ <i>Bekor qilindi ({new_count}/{MAX_WARNS}) · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except TelegramAPIError:
                pass
        await cb.answer(f"✅ Warn bekor qilindi ({new_count}/{MAX_WARNS})")
        return

    if action == "unban":
        try:
            await cb.bot.unban_chat_member(
                chat_id=chat_id,
                user_id=target_id,
                only_if_banned=True,
            )
        except TelegramAPIError:
            await cb.answer("❌ Bandan chiqarib bo'lmadi.", show_alert=True)
            return

        if cb.message is not None:
            base_text = cb.message.html_text or ""
            try:
                await cb.message.edit_text(
                    f"{base_text}\n\n✅ <i>Ban bekor qilindi · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except TelegramAPIError:
                pass
        await cb.answer("✅ Ban bekor qilindi")
        return

    await cb.answer()


@router.callback_query(F.data.startswith("ckm:"))
async def cb_chat_keeper_bulk_undo(cb: CallbackQuery, config: Config, db: Database) -> None:
    token = (cb.data or "").split(":", 1)[1] if ":" in (cb.data or "") else ""
    entry = _bulk_undo_store.get(token)
    if entry is None or cb.bot is None:
        await cb.answer("⏳ Muddat tugagan.", show_alert=True)
        if cb.message is not None:
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass
        return

    action, chat_id, target_ids = entry
    is_admin = (
        cb.from_user.id in config.admin_ids
        or cb.from_user.id in await _get_chat_admin_ids(cb.bot, chat_id)
    )
    is_moder = False if is_admin else await db.is_group_moder(chat_id, cb.from_user.id)

    if action == "unban":
        if not is_admin:
            await cb.answer("❌ Banni faqat guruh adminlari bekor qila oladi!", show_alert=True)
            return
    elif not is_admin and not is_moder:
        await cb.answer("❌ Faqat admin yoki moderator bekor qila oladi!", show_alert=True)
        return

    _bulk_undo_store.pop(token, None)
    admin_link = _profile_link(cb.from_user.id, cb.from_user.full_name)

    for uid in target_ids:
        if action == "unmute":
            try:
                await cb.bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=uid,
                    permissions=UNMUTED_PERMISSIONS,
                )
            except TelegramAPIError:
                pass
        elif action == "unwarn":
            await db.remove_warn(chat_id, uid)
        elif action == "unban":
            try:
                await cb.bot.unban_chat_member(
                    chat_id=chat_id,
                    user_id=uid,
                    only_if_banned=True,
                )
            except TelegramAPIError:
                pass

    if cb.message is not None:
        base_text = cb.message.html_text or ""
        try:
            await cb.message.edit_text(
                f"{base_text}\n\n✅ <i>Barchasi bekor qilindi · {admin_link}</i>",
                parse_mode="HTML",
                reply_markup=None,
            )
        except TelegramAPIError:
            pass
    await cb.answer("✅ Barchasi bekor qilindi")
