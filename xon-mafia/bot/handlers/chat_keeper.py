from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
import datetime as dt
import logging
import re
import secrets
import time
from html import escape, unescape
from typing import Dict, List, Optional, Set, Tuple, Union

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.methods import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.config import Config
from bot.database import Database
from bot.models.extras import get_league_for_rating

router = Router(name="chat_keeper")


class SetChatMemberTag(TelegramMethod[bool]):
    """Telegram Bot API 9.5+ setChatMemberTag: sets a member tag WITHOUT promoting to admin."""

    __returning__ = bool
    __api_method__ = "setChatMemberTag"

    chat_id: Union[int, str]
    user_id: int
    tag: str = ""


async def _apply_member_tag(bot, chat_id: int, user_id: int, tag: str) -> bool:
    """Try setting a native non-admin member tag via Telegram Bot API setChatMemberTag."""
    if bot is None:
        return False
    clean_tag = (tag or "").strip()[:16]
    try:
        if hasattr(bot, "set_chat_member_tag"):
            await bot.set_chat_member_tag(chat_id=chat_id, user_id=user_id, tag=clean_tag)
            return True
        if callable(bot):
            await bot(SetChatMemberTag(chat_id=chat_id, user_id=user_id, tag=clean_tag))
            return True
    except (TelegramAPIError, TypeError):
        return False
    return False


@dataclass(frozen=True)
class AdminRights:
    """Mirrors a user's actual Telegram administrator permissions in a group."""

    is_owner: bool = False
    can_delete_messages: bool = False
    can_restrict_members: bool = False
    can_pin_messages: bool = False
    can_promote_members: bool = False
    can_change_info: bool = False
    can_manage_tags: bool = False
    custom_title: Optional[str] = None
    full_name: str = ""
    username: Optional[str] = None


_FULL_ADMIN_RIGHTS = AdminRights(
    is_owner=True,
    can_delete_messages=True,
    can_restrict_members=True,
    can_pin_messages=True,
    can_promote_members=True,
    can_change_info=True,
    can_manage_tags=True,
)

MAX_WARNS = 3
MAX_BULK_TARGETS = 25
MODER_ALLOWED_CMDS = frozenset({"del", "warn", "delwarn", "dwarn", "dw", "unwarn", "mute", "unmute"})
MODER_EXTRA_CMDS = frozenset({
    "delete", "dm", "delmute", "dmute", "wm", "warnmute", "dwm", "delwarnmute",
    "pin", "unpin",
})
MODER_ALLOWED_ACTIONS = frozenset({"del", "warn", "mute"})

# Bare (unprefixed) words allowed as secondary actions inside a combo (e.g. '/del warn mute').
# Short 2-3 letter shorthands like 'db', 'dm', 'dw', 'dk' are intentionally excluded here so
# reasons like '.del db' or '.del dm yozma' are NEVER misread as 'del+ban' or 'del+mute'.
SECONDARY_ACTION_WORDS = frozenset({"del", "delete", "warn", "mute", "ban", "kick"})

ACTION_TOKEN_MAP: Dict[str, Tuple[str, ...]] = {
    "del": ("del",),
    "delete": ("del",),
    "warn": ("warn",),
    "mute": ("mute",),
    "ban": ("ban",),
    "multiban": ("ban",),
    "mban": ("ban",),
    "kick": ("kick",),
    "dw": ("del", "warn"),
    "delwarn": ("del", "warn"),
    "dwarn": ("del", "warn"),
    "dm": ("del", "mute"),
    "delmute": ("del", "mute"),
    "dmute": ("del", "mute"),
    "db": ("del", "ban"),
    "delban": ("del", "ban"),
    "dban": ("del", "ban"),
    "dk": ("del", "kick"),
    "delkick": ("del", "kick"),
    "dkick": ("del", "kick"),
    "wm": ("warn", "mute"),
    "warnmute": ("warn", "mute"),
    "dwm": ("del", "warn", "mute"),
    "delwarnmute": ("del", "warn", "mute"),
    "dwb": ("del", "warn", "ban"),
    "delwarnban": ("del", "warn", "ban"),
}

DOT_CMD_RE = re.compile(
    r"^[./](mute|unmute|ban|multiban|mban|unban|kick|del|delete|delwarn|dwarn|dw|dm|delmute|dmute|db|delban|dban|dk|delkick|dkick|wm|warnmute|dwm|delwarnmute|dwb|delwarnban|warn|unwarn|warns|lock|unlock|moder|unmoder|moders|pin|unpin|tag|untag|admin|promote|unadmin|demote|info|id|admins|staff|reload|ping|grules|qoida|rules|setrules|setqoida|delrules|setlog|dellog|logchat|report|stats|keeper|khelp)(?:@[a-zA-Z0-9_]+)?(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
USERNAME_TOKEN_RE = re.compile(r"^@[a-zA-Z0-9_]{3,32}$")
# Bounded store for bulk undo buttons: token -> (action, chat_id, [user_ids])
_bulk_undo_store: Dict[str, Tuple[str, int, List[int]]] = {}
# Anti-spam cooldown for .report / @admin: chat_id -> monotonic timestamp
_report_cooldown: Dict[int, float] = {}
REPORT_COOLDOWN_SECONDS = 60.0
DURATION_RE = re.compile(
    r"^(\d+)\s*(s|sek|soniya|m|min|daq|daqiqa|h|soat|d|k|kun|w|hafta)$",
    re.IGNORECASE,
)


@dataclass
class KeeperCombo:
    actions: Set[str] = field(default_factory=set)
    target_tokens: List[str] = field(default_factory=list)
    duration: Optional[Tuple[Optional[int], str]] = None
    reason: str = ""


def _is_channel_id_token(tok: str) -> bool:
    return tok.startswith("-100") and tok[1:].isdigit() and len(tok) >= 10


def _is_target_token(tok: str) -> bool:
    return (
        bool(USERNAME_TOKEN_RE.match(tok))
        or (tok.isdigit() and len(tok) >= 5)
        or _is_channel_id_token(tok)
    )


def parse_keeper_combo(cmd: str, args: str) -> Optional[KeeperCombo]:
    """Parse any combination & order of del/warn/mute/ban/kick + targets + duration + reason.

    Examples:
      /del warn mute 10m spam
      .mute 15m del warn @user spam
      /warn @u1 @u2 del ban reklama
      /dwm 1h
    """
    first = cmd.lower()
    if first not in ACTION_TOKEN_MAP:
        return None

    combo = KeeperCombo(actions=set(ACTION_TOKEN_MAP[first]))
    tokens = (args or "").strip().split()
    idx = 0
    while idx < len(tokens):
        raw_tok = tokens[idx]
        has_prefix = raw_tok.startswith((".", "/"))
        clean_action = raw_tok.lstrip("./").lower()
        # 1. Check if token is another moderation action keyword.
        # Unprefixed tokens must be full action words (del/warn/mute/ban/kick) so short reasons
        # like '.del db' or '.del dm' stay as the reason instead of triggering del+ban / del+mute.
        if clean_action in ACTION_TOKEN_MAP and (has_prefix or clean_action in SECONDARY_ACTION_WORDS):
            combo.actions.update(ACTION_TOKEN_MAP[clean_action])
            idx += 1
            continue
        if "+" in clean_action:
            plus_parts = [p.lstrip("./") for p in clean_action.split("+") if p.lstrip("./")]
            if plus_parts and all(
                p in ACTION_TOKEN_MAP and (has_prefix or p in SECONDARY_ACTION_WORDS)
                for p in plus_parts
            ):
                for p in plus_parts:
                    combo.actions.update(ACTION_TOKEN_MAP[p])
                idx += 1
                continue

        # 2. Check if token is target(s) (@username or >=5 digit user_id, comma-separated supported)
        sub_tokens = [s.strip() for s in raw_tok.split(",") if s.strip()]
        if sub_tokens and all(_is_target_token(st) for st in sub_tokens):
            for st in sub_tokens:
                if len(combo.target_tokens) < MAX_BULK_TARGETS:
                    combo.target_tokens.append(st)
            idx += 1
            continue

        # 3. Check if token is a mute duration (never steal 5+ digit user_ids)
        if combo.duration is None and not (raw_tok.isdigit() and len(raw_tok) >= 5):
            # Look ahead to see if 'mute' is in actions or anywhere in remaining prefix tokens
            has_mute_context = "mute" in combo.actions or any(
                (
                    t.lstrip("./").lower() == "mute"
                    or (
                        t.startswith((".", "/"))
                        and t.lstrip("./").lower() in ("dm", "delmute", "dmute", "wm", "warnmute", "dwm", "delwarnmute")
                    )
                    or ("+" in t and "mute" in t.lstrip("./").lower().split("+"))
                )
                for t in tokens[idx + 1:]
            )
            if has_mute_context:
                parsed_dur = parse_mute_duration(raw_tok)
                if parsed_dur is not None:
                    combo.duration = parsed_dur
                    idx += 1
                    continue

        # First unrecognized token starts the reason
        break

    combo.reason = " ".join(tokens[idx:]).strip()
    return combo


def _is_keeper_message(message: Message) -> bool:
    if not message.text:
        return False
    raw = message.text.strip()
    m = DOT_CMD_RE.match(raw)
    if not m:
        return False
    cmd = m.group(1).lower()
    args = (m.group(2) or "").strip()
    # Keep '/tag' (without reply and without @user/id) free for game_group's '@all' game tagger!
    if cmd == "tag" and raw.startswith("/"):
        if message.reply_to_message is not None:
            return True
        first_tok = args.split()[0] if args else ""
        if first_tok and _is_target_token(first_tok):
            return True
        return False
    # Keep '/rules' free for private.py's Mafia game rules; '.rules', '.grules', '/grules', '.qoida', '/qoida' are Chat Keeper!
    if cmd == "rules" and raw.startswith("/"):
        return False
    return True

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


def _actor_tag(user) -> str:
    if user is None:
        return "Admin"
    return _user_tag_id(user.id, getattr(user, "full_name", str(user.id)), getattr(user, "username", None))


_member_event_dedup: Dict[Tuple[int, int, str], float] = {}


def mark_member_event_seen(chat_id: int, user_id: int, kind: str) -> bool:
    """Return True if this join/leave event was already logged within the last 5 seconds."""
    now = time.monotonic()
    if len(_member_event_dedup) > 1000:
        cutoff = now - 10.0
        for k in [k for k, ts in _member_event_dedup.items() if ts < cutoff]:
            _member_event_dedup.pop(k, None)
    key = (int(chat_id), int(user_id), kind)
    prev = _member_event_dedup.get(key)
    if prev is not None and (now - prev) < 5.0:
        return True
    _member_event_dedup[key] = now
    return False


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(raw: str) -> str:
    return " ".join(unescape(_HTML_TAG_RE.sub(" ", raw or "")).split())


def extract_deleted_preview(msg: Optional[Message]) -> str:
    """Extract a safe, compact preview of a message before it is deleted for Audit logs."""
    if msg is None:
        return ""
    body = " ".join(((getattr(msg, "text", None) or getattr(msg, "caption", None) or "")).split())
    media_tag = ""
    if getattr(msg, "photo", None):
        media_tag = "🖼️ [Rasm]"
    elif getattr(msg, "video", None):
        media_tag = "🎥 [Video]"
    elif getattr(msg, "animation", None):
        media_tag = "🎞️ [GIF]"
    elif getattr(msg, "sticker", None):
        em = getattr(msg.sticker, "emoji", None) or ""
        media_tag = f"🎭 [Stiker {em}]".strip()
    elif getattr(msg, "voice", None):
        media_tag = "🎤 [Ovozli xabar]"
    elif getattr(msg, "video_note", None):
        media_tag = "⭕ [Video xabar]"
    elif getattr(msg, "audio", None):
        media_tag = "🎵 [Audio]"
    elif getattr(msg, "document", None):
        fname = getattr(msg.document, "file_name", None) or "Fayl"
        media_tag = f"📄 [{fname[:28]}]"
    if media_tag and body:
        combined = f"{media_tag} {body}"
    else:
        combined = body or media_tag or "[Bo'sh xabar]"
    return combined[:180]


def _chat_group_link(chat, msg_id: Optional[int] = None) -> str:
    if chat is None:
        return ""
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}"
    raw_id = str(getattr(chat, "id", ""))
    if raw_id.startswith("-100") and msg_id:
        return f"https://t.me/c/{raw_id[4:]}/{msg_id}"
    return ""


async def send_group_log(
    bot,
    db: Database,
    chat,
    title: str,
    body: str,
    *,
    actor_id: int = 0,
    msg_id: Optional[int] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Send a formatted event log to the group's /setlog chat AND mirror to the Audit Group + Audit DB."""
    if chat is None:
        return
    chat_title_raw = getattr(chat, "title", None) or str(chat.id)
    chat_title = escape(chat_title_raw)
    group_url = _chat_group_link(chat, msg_id=msg_id)
    group_display = (
        f'<a href="{escape(group_url)}"><b>{chat_title}</b></a>'
        if group_url
        else f"<b>{chat_title}</b>"
    )
    link_line = f"\n🔗 Guruh linki: {escape(group_url)}" if group_url else ""
    destinations: List[int] = []

    try:
        gs = await db.get_group_settings(chat.id)
        log_chat_id = int(getattr(gs, "log_chat_id", 0) or 0)
        if log_chat_id and log_chat_id != chat.id:
            destinations.append(log_chat_id)
    except Exception as exc:
        logging.warning("send_group_log get_group_settings failed chat=%s: %s", chat.id, exc)

    try:
        audit_cid = await db.get_admin_log_chat()
        if (
            audit_cid is not None
            and audit_cid != chat.id
            and audit_cid not in destinations
            and await db.is_audit_mirror_enabled()
        ):
            destinations.append(int(audit_cid))
    except Exception as exc:
        logging.warning("send_group_log audit mirror lookup failed chat=%s: %s", chat.id, exc)

    try:
        clean_title = _strip_html(title)[:64] or "group_event"
        clean_body = _strip_html(f"{body}{link_line}")[:220]
        await db.log_admin_action(
            int(actor_id),
            clean_title,
            target=f"{chat_title_raw[:45]} [{chat.id}]",
            details=clean_body,
            category="group",
            chat_id=chat.id,
        )
    except Exception as exc:
        logging.warning("send_group_log DB audit record failed chat=%s: %s", chat.id, exc)

    if bot is None or not destinations:
        return

    now_str = _fmt_uz_dt(dt.datetime.now(dt.timezone.utc))
    text = (
        f"📋 <b>{title}</b>\n"
        f"💬 Guruh: {group_display} [<code>{chat.id}</code>]"
        f"{link_line}\n"
        f"{body}\n"
        f"🕒 <i>{now_str}</i>"
    )
    for dest_cid in destinations:
        kwargs = {"chat_id": dest_cid, "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        try:
            await bot.send_message(**kwargs)
        except TelegramAPIError as exc:
            logging.warning("send_group_log send_message failed chat=%s dest=%s: %s", chat.id, dest_cid, exc)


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
        "unbanch": "🔓 Bekor qilish",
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


def _combo_cancel_kb(
    undo_actions: List[str],
    chat_id: int,
    target_ids: List[int],
) -> Optional[InlineKeyboardMarkup]:
    """Build single or multi-button Undo keyboard for composable actions (e.g. Warn + Mute)."""
    if not undo_actions or not target_ids:
        return None
    if len(undo_actions) == 1:
        return _bulk_cancel_kb(undo_actions[0], chat_id, target_ids)

    row: List[InlineKeyboardButton] = []
    short_labels = {
        "unwarn": "↩️ Warn bekor",
        "unmute": "🔊 Mute bekor",
        "unban": "🔓 Ban bekor",
    }
    for act in undo_actions:
        lbl = short_labels.get(act, "↩️ Bekor")
        if len(target_ids) == 1:
            row.append(InlineKeyboardButton(text=lbl, callback_data=f"ck:{act}:{chat_id}:{target_ids[0]}"))
        else:
            if len(_bulk_undo_store) > 500:
                _bulk_undo_store.clear()
            tok = secrets.token_hex(4)
            _bulk_undo_store[tok] = (act, chat_id, list(target_ids))
            row.append(InlineKeyboardButton(text=lbl, callback_data=f"ckm:{tok}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def _invalidate_admin_cache(chat_id: int) -> None:
    _group_admins_cache.pop(chat_id, None)


def _strip_clicked_button(
    reply_markup: Optional[InlineKeyboardMarkup],
    clicked_data: str,
) -> Optional[InlineKeyboardMarkup]:
    """Remove only the clicked undo button; return None when no buttons remain."""
    if reply_markup is None or not reply_markup.inline_keyboard:
        return None
    new_rows: List[List[InlineKeyboardButton]] = []
    for row in reply_markup.inline_keyboard:
        kept = [btn for btn in row if btn.callback_data != clicked_data]
        if kept:
            new_rows.append(kept)
    return InlineKeyboardMarkup(inline_keyboard=new_rows) if new_rows else None


def _get_reply_channel(message: Message):
    """Return sender_chat if the replied message was posted on behalf of a channel (not this group)."""
    rm = message.reply_to_message
    if rm is None:
        return None
    sc = getattr(rm, "sender_chat", None)
    if sc is not None and getattr(sc, "id", None) != message.chat.id:
        return sc
    return None


def _msg_jump_url(chat_id: int, message_id: int, chat_username: Optional[str] = None) -> str:
    if chat_username:
        return f"https://t.me/{chat_username}/{message_id}"
    raw_id = str(chat_id)
    if raw_id.startswith("-100"):
        return f"https://t.me/c/{raw_id[4:]}/{message_id}"
    return ""


def extract_target_tokens(args_str: str) -> Tuple[List[str], str]:
    """Split leading @username, numeric user_id (>=5 digits), or channel_id (-100...) tokens from remaining args.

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
        if all(_is_target_token(st) for st in sub_tokens):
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

    # 2. Extract leading @username / numeric user_id / channel_id tokens from args
    tokens, rest = extract_target_tokens(args)
    admins_map: Optional[Dict[int, AdminRights]] = None
    for tok in tokens:
        if _is_channel_id_token(tok):
            _add(int(tok), tok, None)
        elif tok.isdigit():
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
                    # Fallback: check cached group administrators by username
                    if admins_map is None and message.chat.type in ("group", "supergroup"):
                        admins_map = await _get_chat_admins_map(message.bot, message.chat.id)
                    want_u = tok.lstrip("@").lower()
                    matched_adm = None
                    if admins_map:
                        for a_uid, a_rights in admins_map.items():
                            if a_rights.username and a_rights.username.lstrip("@").lower() == want_u:
                                matched_adm = (a_uid, a_rights.full_name or tok, a_rights.username)
                                break
                    if matched_adm is not None:
                        _add(*matched_adm)
                    else:
                        unresolved.append(tok)

    # 3. Include replied user if reply exists and either no tokens were provided or reply should be included
    if (
        allow_reply
        and message.reply_to_message
        and message.reply_to_message.from_user
        and _get_reply_channel(message) is None
    ):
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

    is_group = message.chat.type in ("group", "supergroup")
    if is_group and not message.from_user.is_bot and message.sender_chat is None:
        await db.record_group_member(
            message.chat.id,
            message.from_user.id,
            message.from_user.full_name,
            message.from_user.username,
        )

    # If replying to a channel message (and no explicit args), show channel info cleanly!
    reply_ch = _get_reply_channel(message) if not args else None
    if reply_ch is not None:
        ch_title = getattr(reply_ch, "title", None) or "Kanal"
        ch_user = getattr(reply_ch, "username", None)
        ch_lines = [
            f"🆔 Kanal ID: <code>{reply_ch.id}</code>",
            f"📢 Nomi: <b>{escape(ch_title)}</b>",
        ]
        if ch_user:
            ch_lines.append(f"🌐 Username: @{escape(ch_user.lstrip('@'))}")
        ch_lines.append("👀 Holat: <b>Kanal nomidan yozilgan</b>")
        await message.answer("\n".join(ch_lines), parse_mode="HTML")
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
                gm_hit = await db.find_group_member(message.chat.id, ref) if is_group else None
                if gm_hit is not None:
                    target_uid, target_name, target_username = gm_hit[0], gm_hit[1], ref.lstrip("@")
                elif ref.isdigit():
                    target_uid, target_name = int(ref), ref
                else:
                    await message.answer(
                        "❌ Foydalanuvchi topilmadi. Xabariga reply qilib <code>.info</code> yozing yoki <code>.info ID</code> kiriting.",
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
        saved_tag,
    ) = await asyncio.gather(
        db.get_user(target_uid),
        db.get_group_member_record(message.chat.id, target_uid),
        db.get_warns(message.chat.id, target_uid),
        db.get_group_user_stats(message.chat.id, target_uid),
        db.get_user_clan(target_uid),
        db.get_user_pair(target_uid),
        db.is_group_moder(message.chat.id, target_uid),
        db.get_group_member_tag(message.chat.id, target_uid),
    )

    chat_status: Optional[str] = None
    custom_title: Optional[str] = None
    is_muted = False
    mute_until: Optional[object] = None
    if is_group:
        try:
            cm = await message.bot.get_chat_member(message.chat.id, target_uid)
            chat_status = cm.status
            custom_title = getattr(cm, "custom_title", None) or getattr(cm, "tag", None)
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
    ) if is_group else "Foydalanuvchi"
    clan_lbl = f"[{clan.tag}] {clan.name}" if clan else None
    games = g_stats["games_played"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.games_played if user_prof else 0)
    wins = g_stats["wins"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.wins if user_prof else 0)
    kills = g_stats["kills"] if (g_stats and g_stats["games_played"] > 0) else (user_prof.kills if user_prof else 0)

    text = build_user_info_text(
        user_id=target_uid,
        full_name=target_name or str(target_uid),
        username=target_username,
        status_label=status_lbl,
        custom_title=custom_title or saved_tag,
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
    F.chat.type.in_({"group", "supergroup", "private"}),
    Command("info"),
)
async def cmd_slash_info(message: Message, command: CommandObject, db: Database) -> None:
    await _handle_info(message, db, (command.args or "").strip())


@router.message(
    F.chat.type == "private",
    F.text.regexp(r"^[./]info(?:\s+(.*))?$", flags=re.IGNORECASE | re.DOTALL),
)
async def cmd_private_dot_info(message: Message, db: Database) -> None:
    raw = (message.text or "").strip()
    parts = raw.split(maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""
    await _handle_info(message, db, args)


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


_group_admins_cache: Dict[int, Tuple[Dict[int, AdminRights], float]] = {}
_ADMIN_CACHE_TTL = 60.0
_cached_bot_id: Optional[int] = None


def _member_to_admin_rights(member) -> AdminRights:
    user = getattr(member, "user", None)
    fname = getattr(user, "full_name", "") or ""
    uname = getattr(user, "username", None)
    status = getattr(member, "status", None)
    title = getattr(member, "custom_title", None)
    if status == "creator" or status is None:
        return AdminRights(
            is_owner=(status == "creator"),
            can_delete_messages=True,
            can_restrict_members=True,
            can_pin_messages=True,
            can_promote_members=True,
            can_change_info=True,
            can_manage_tags=True,
            custom_title=title,
            full_name=fname,
            username=uname,
        )
    can_promote = bool(getattr(member, "can_promote_members", False))
    return AdminRights(
        is_owner=False,
        can_delete_messages=bool(getattr(member, "can_delete_messages", False)),
        can_restrict_members=bool(getattr(member, "can_restrict_members", False)),
        can_pin_messages=bool(getattr(member, "can_pin_messages", False)),
        can_promote_members=can_promote,
        can_change_info=bool(getattr(member, "can_change_info", False)),
        can_manage_tags=bool(getattr(member, "can_manage_tags", False)) or can_promote,
        custom_title=title,
        full_name=fname,
        username=uname,
    )


async def _get_chat_admins_map(bot, chat_id: int) -> Dict[int, AdminRights]:
    if bot is None:
        return {}
    now = time.monotonic()
    cached = _group_admins_cache.get(chat_id)
    if cached is not None and cached[1] > now:
        return cached[0]
    try:
        admins = await bot.get_chat_administrators(chat_id)
        rights_map: Dict[int, AdminRights] = {
            m.user.id: _member_to_admin_rights(m)
            for m in admins
            if getattr(m, "user", None) is not None
        }
        if len(_group_admins_cache) > 500:
            _group_admins_cache.clear()
        _group_admins_cache[chat_id] = (rights_map, now + _ADMIN_CACHE_TTL)
        return rights_map
    except TelegramAPIError:
        return {}


async def _get_chat_admin_ids(bot, chat_id: int) -> Set[int]:
    return set((await _get_chat_admins_map(bot, chat_id)).keys())


async def _get_group_admin_ids(message: Message) -> Set[int]:
    return await _get_chat_admin_ids(message.bot, message.chat.id)


async def _get_actor_rights(
    bot,
    chat_id: int,
    user_id: int,
    config: Config,
    *,
    sender_chat_id: Optional[int] = None,
) -> Optional[AdminRights]:
    if sender_chat_id is not None and sender_chat_id == chat_id:
        return _FULL_ADMIN_RIGHTS
    if user_id in config.admin_ids:
        return _FULL_ADMIN_RIGHTS
    admins_map = await _get_chat_admins_map(bot, chat_id)
    return admins_map.get(user_id)


def _check_keeper_permission(
    rights: Optional[AdminRights],
    is_moder: bool,
    *,
    cmd: str,
    combo: Optional[KeeperCombo],
) -> Tuple[bool, str]:
    """Verify exact Telegram administrator rights (or bot moderator rights) for a command/combo."""
    if rights is None and not is_moder:
        return False, ""

    # 1. Composable moderation actions (del / warn / mute / ban / kick)
    if combo is not None:
        if rights is None:
            # Moderator: allowed up to del/warn/mute only
            if combo.actions.issubset(MODER_ALLOWED_ACTIONS):
                return True, ""
            return False, "❌ Faqat <b>guruh adminlari</b> uchun."
        if "del" in combo.actions and not rights.can_delete_messages:
            return False, "❌ Sizda guruhda <b>xabarlarni o'chirish</b> huquqi yo'q."
        if combo.actions & {"warn", "mute", "ban", "kick"} and not rights.can_restrict_members:
            return False, "❌ Sizda guruhda <b>foydalanuvchilarni cheklash (mute/warn/ban)</b> huquqi yo'q."
        return True, ""

    # 2. Pin / Unpin
    if cmd in ("pin", "unpin"):
        if rights is not None:
            return (True, "") if rights.can_pin_messages else (False, "❌ Sizda guruhda <b>xabarlarni mahkamlash (pin)</b> huquqi yo'q.")
        return (True, "") if is_moder else (False, "❌ Faqat <b>guruh adminlari</b> uchun.")

    # 3. Unwarn / Unmute (admin with can_restrict_members OR moder)
    if cmd in ("unwarn", "unmute"):
        if rights is not None:
            return (True, "") if rights.can_restrict_members else (False, "❌ Sizda guruhda <b>foydalanuvchilarni cheklash</b> huquqi yo'q.")
        return (True, "") if is_moder else (False, "❌ Faqat <b>guruh adminlari</b> uchun.")

    # 4. Unban / Lock / Unlock (admin with can_restrict_members)
    if cmd in ("unban", "lock", "unlock"):
        if rights is None:
            return False, "❌ Faqat <b>guruh adminlari</b> uchun."
        return (True, "") if rights.can_restrict_members else (False, "❌ Sizda guruhda <b>foydalanuvchilarni cheklash / ban</b> huquqi yo'q.")

    # 5. Admin / Unadmin / Moder / Unmoder (admin with can_promote_members)
    if cmd in ("admin", "promote", "unadmin", "demote", "moder", "unmoder"):
        if rights is None:
            return False, "❌ Faqat <b>guruh adminlari</b> uchun."
        return (True, "") if rights.can_promote_members else (False, "❌ Sizda guruhda <b>admin qo'shish</b> huquqi yo'q.")

    # 6. Tag / Untag (admin with can_manage_tags or can_promote_members)
    if cmd in ("tag", "untag"):
        if rights is None:
            return False, "❌ Faqat <b>guruh adminlari</b> uchun."
        if rights.can_manage_tags or rights.can_promote_members:
            return True, ""
        return False, "❌ Sizda guruhda <b>teg o'rnatish</b> huquqi yo'q."

    # 7. Group Rules & Log Chat settings (admin with can_change_info or owner)
    if cmd in ("setrules", "setqoida", "delrules", "setlog", "dellog", "logchat"):
        if rights is None:
            return False, "❌ Faqat <b>guruh adminlari</b> uchun."
        if rights.can_change_info or rights.is_owner:
            return True, ""
        return False, "❌ Sizda guruh <b>ma'lumotlarini o'zgartirish</b> huquqi yo'q."

    return False, "❌ Ruxsat yo'q."


async def _is_group_admin(message: Message, user_id: int, config: Config) -> bool:
    rights = await _get_actor_rights(
        message.bot,
        message.chat.id,
        user_id,
        config,
        sender_chat_id=message.sender_chat.id if message.sender_chat else None,
    )
    return rights is not None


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


async def _handle_report(message: Message, db: Database, reason: str) -> None:
    if message.from_user is None or message.bot is None:
        return
    if message.reply_to_message is None:
        await message.answer(
            "ℹ️ Shikoyat qilinayotgan xabarga reply qilib <code>/report [sabab]</code> yoki <code>@admin</code> yozing.",
            parse_mode="HTML",
        )
        return
    now = time.monotonic()
    last = _report_cooldown.get(message.chat.id)
    if last is not None and (now - last) < REPORT_COOLDOWN_SECONDS:
        wait = int(REPORT_COOLDOWN_SECONDS - (now - last)) + 1
        await message.answer(f"⏳ Biroz kuting ({wait}s) — shikoyat yaqinda yuborildi.")
        return
    if len(_report_cooldown) > 500:
        _report_cooldown.clear()
    _report_cooldown[message.chat.id] = now

    admins_map = await _get_chat_admins_map(message.bot, message.chat.id)
    moders = await db.list_group_moders(message.chat.id)
    staff_mentions: List[str] = []
    seen_staff: Set[int] = set()
    for uid, r in admins_map.items():
        if uid not in seen_staff and uid != message.from_user.id:
            seen_staff.add(uid)
            # Invisible zero-width ping so admins get notified without visual clutter
            staff_mentions.append(f'<a href="tg://user?id={uid}">\u2060</a>')
    for uid, _ in moders:
        if uid not in seen_staff and uid != message.from_user.id:
            seen_staff.add(uid)
            staff_mentions.append(f'<a href="tg://user?id={uid}">\u2060</a>')

    reporter_link = _profile_link(message.from_user.id, message.from_user.full_name)
    reply_ch = _get_reply_channel(message)
    if reply_ch is not None:
        accused = f"📢 <b>{escape(getattr(reply_ch, 'title', None) or 'Kanal')}</b>"
    elif message.reply_to_message.from_user is not None:
        ru = message.reply_to_message.from_user
        accused = _profile_link(ru.id, ru.full_name)
    else:
        accused = "Noma'lum"

    jump = _msg_jump_url(
        message.chat.id,
        message.reply_to_message.message_id,
        getattr(message.chat, "username", None),
    )
    jump_kb = (
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔗 Xabarga o'tish", url=jump)]]
        )
        if jump
        else None
    )
    pings = "".join(staff_mentions[:15])
    await message.answer(
        f"🚨 <b>Adminlarga shikoyat yuborildi</b>{pings}\n"
        f"👤 Shikoyatchi: {reporter_link}\n"
        f"🎯 Shikoyat qilingan: {accused}"
        f"{_reason_line(reason)}",
        parse_mode="HTML",
        reply_markup=jump_kb,
    )
    await send_group_log(
        message.bot,
        db,
        message.chat,
        "🚨 Shikoyat (@admin)",
        f"👤 Shikoyatchi: {_actor_tag(message.from_user)}\n🎯 Shikoyat qilingan: {accused}{_reason_line(reason)}",
        reply_markup=jump_kb,
    )


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text.regexp(r"^@admins?(?:\s+(.*))?$", flags=re.IGNORECASE | re.DOTALL),
)
async def on_at_admin_report(message: Message, db: Database) -> None:
    if not message.text:
        return
    parts = message.text.strip().split(maxsplit=1)
    reason = parts[1].strip() if len(parts) > 1 else ""
    await _handle_report(message, db, reason)


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    _is_keeper_message,
)
async def on_chat_keeper_command(message: Message, config: Config, db: Database) -> None:
    if message.from_user is None or message.bot is None or not message.text:
        return

    match = DOT_CMD_RE.match(message.text.strip())
    if not match:
        return

    cmd = match.group(1).lower()
    args = (match.group(2) or "").strip()

    # -------- .info / /info (available to any group member: reply / @username / user_id / self / channel) --------
    if cmd == "info":
        await _handle_info(message, db, args)
        return

    # -------- .id / /id (available to any group member) --------
    if cmd == "id":
        reply_ch = _get_reply_channel(message) if not args else None
        if reply_ch is not None:
            ch_title = getattr(reply_ch, "title", None) or "Kanal"
            await message.answer(
                f"📢 <b>{escape(ch_title)}</b>\n"
                f"🆔 Kanal ID: <code>{reply_ch.id}</code>\n"
                f"💬 Guruh ID: <code>{message.chat.id}</code>",
                parse_mode="HTML",
            )
            return
        if args:
            resolved_id, _, _ = await _resolve_targets(message, db, args, allow_reply=False)
            if resolved_id:
                t_uid, t_name, t_un = resolved_id[0]
            else:
                await message.answer("❌ Foydalanuvchi topilmadi.")
                return
        elif message.reply_to_message and message.reply_to_message.from_user:
            ru = message.reply_to_message.from_user
            t_uid, t_name, t_un = ru.id, ru.full_name, ru.username
        else:
            fu = message.from_user
            t_uid, t_name, t_un = fu.id, fu.full_name, fu.username
        lines = [
            f"👤 {_user_tag_id(t_uid, t_name, t_un)}",
            f"💬 Guruh ID: <code>{message.chat.id}</code>",
        ]
        if message.reply_to_message is not None:
            lines.append(f"✉️ Xabar ID: <code>{message.reply_to_message.message_id}</code>")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # -------- .ping / /ping (available to any group member) --------
    if cmd == "ping":
        t0 = time.perf_counter()
        sent = await message.answer("🏓 <b>Pong!</b>", parse_mode="HTML")
        ms = int((time.perf_counter() - t0) * 1000)
        if sent is not None and hasattr(sent, "edit_text"):
            try:
                await sent.edit_text(f"🏓 <b>Pong!</b> · <code>{ms} ms</code>", parse_mode="HTML")
            except TelegramAPIError:
                pass
        return

    # -------- .admins / .staff / /admins / /staff (available to any group member, no ping spam) --------
    if cmd in ("admins", "staff"):
        admins_map = await _get_chat_admins_map(message.bot, message.chat.id)
        moders = await db.list_group_moders(message.chat.id)
        lines = ["👮 <b>Guruh rahbariyati (.staff)</b>"]
        owners = [(uid, r) for uid, r in admins_map.items() if r.is_owner]
        regular_admins = [(uid, r) for uid, r in admins_map.items() if not r.is_owner]
        for uid, r in owners:
            name = escape(r.full_name or str(uid))
            title = f" — <i>{escape(r.custom_title)}</i>" if r.custom_title else ""
            lines.append(f"👑 <b>{name}</b>{title}")
        for uid, r in regular_admins:
            name = escape(r.full_name or str(uid))
            title = f" — <i>{escape(r.custom_title)}</i>" if r.custom_title else ""
            lines.append(f"👮 {name}{title}")
        if moders:
            lines.append("")
            lines.append("🛡️ <b>Bot moderatorlari:</b>")
            for uid, uname in moders:
                lines.append(f"• {escape(uname)}")
        if len(lines) == 1:
            lines.append("<i>Ro'yxatni olish imkoni bo'lmadi.</i>")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # -------- .reload / /reload (refresh cached group admins & moderators) --------
    if cmd == "reload":
        _invalidate_admin_cache(message.chat.id)
        db._cache_group_moders.pop(message.chat.id, None)
        admins_map = await _get_chat_admins_map(message.bot, message.chat.id)
        moders = await db.list_group_moders(message.chat.id)
        await message.answer(
            "🔄 <b>Guruh adminlari ro'yxati yangilandi!</b>\n"
            f"👮 Adminlar: <b>{len(admins_map)}</b> · 🛡️ Moderatorlar: <b>{len(moders)}</b>",
            parse_mode="HTML",
        )
        return

    # -------- .grules / /grules / .qoida / /qoida / .rules (available to any group member) --------
    if cmd in ("grules", "qoida", "rules"):
        rules_text = await db.get_group_rules(message.chat.id)
        if not rules_text:
            await message.answer(
                "📜 Guruh qoidalari hali o'rnatilmagan.\n"
                "<i>Adminlar: <code>/setrules matn</code> · Mafia qoidalari: <code>/rules</code></i>",
                parse_mode="HTML",
            )
            return
        await message.answer(
            f"📜 <b>Guruh qoidalari</b>\n\n{escape(rules_text)}",
            parse_mode="HTML",
        )
        return

    # -------- .report / /report [sabab] (available to any group member) --------
    if cmd == "report":
        await _handle_report(message, db, args)
        return

    # -------- .stats / /stats (available to any group member) --------
    if cmd == "stats":
        if args:
            res_s, _, _ = await _resolve_targets(message, db, args, allow_reply=False)
            if not res_s:
                await message.answer("❌ Foydalanuvchi topilmadi.")
                return
            s_uid, s_name, _ = res_s[0]
        elif message.reply_to_message and message.reply_to_message.from_user and _get_reply_channel(message) is None:
            ru = message.reply_to_message.from_user
            s_uid, s_name = ru.id, ru.full_name
        else:
            s_uid, s_name = message.from_user.id, message.from_user.full_name

        prof, g_stats, clan, pair = await asyncio.gather(
            db.get_user(s_uid),
            db.get_group_user_stats(message.chat.id, s_uid),
            db.get_user_clan(s_uid),
            db.get_user_pair(s_uid),
        )
        g_games = g_stats["games_played"] if g_stats else 0
        g_wins = g_stats["wins"] if g_stats else 0
        g_kills = g_stats["kills"] if g_stats else 0
        t_games = prof.games_played if prof else g_games
        t_wins = prof.wins if prof else g_wins
        t_kills = prof.kills if prof else g_kills
        wr = int(round((t_wins / t_games) * 100)) if t_games > 0 else 0
        rating = prof.rating if prof else 1000
        league = get_league_for_rating(rating)
        lines = [
            f"📊 <b>Statistika</b> · {_profile_link(s_uid, prof.full_name if prof else s_name)}",
            f"🏅 Liga: <b>{league.label}</b> ({rating} ELO)",
            f"🎭 Umumiy: <b>{t_games}</b> o'yin · 🏆 <b>{t_wins}</b> ({wr}%) · 🔪 <b>{t_kills}</b>",
        ]
        if g_games > 0:
            lines.append(f"💬 Shu guruhda: <b>{g_games}</b> o'yin · 🏆 <b>{g_wins}</b> · 🔪 <b>{g_kills}</b>")
        if clan:
            lines.append(f"🏰 Klan: <b>[{escape(clan.tag)}] {escape(clan.name)}</b>")
        if pair:
            lines.append(f"❤️ Para: {_profile_link(pair[0], pair[1])}")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    # -------- .keeper / /keeper / .khelp (available to any group member) --------
    if cmd in ("keeper", "khelp"):
        await message.answer(
            "🛡️ <b>Chat Keeper buyruqlari</b> (<code>/</code> yoki <code>.</code>)\n\n"
            "<b>👥 Hamma a'zolar uchun:</b>\n"
            "• <code>/info</code> [@user/id/reply] — foydalanuvchi ma'lumotlari\n"
            "• <code>/id</code> [@user/reply] — Telegram ID va guruh ID\n"
            "• <code>/stats</code> [@user/reply] — Mafia statistikasi va liga\n"
            "• <code>/admins</code> · <code>/moders</code> — adminlar va moderatorlar\n"
            "• <code>/warns</code> — ogohlantirishlar soni\n"
            "• <code>/qoida</code> (<code>/grules</code>) — guruh qoidalari\n"
            "• <code>/report</code> (yoki <code>@admin</code> reply) — adminlarga shikoyat\n"
            "• <code>/ping</code> — bot tezligi\n\n"
            "<b>👮 Admin va moderatorlar (huquqiga qarab):</b>\n"
            "• <code>/del</code> · <code>/warn</code> · <code>/mute</code> · <code>/kick</code> · <code>/ban</code>\n"
            "• Kombinatsiya: <code>/del warn mute 15m spam</code> (istalgan tartib)\n"
            "• Kanaldan yozganga reply + <code>/ban</code> — barcha kanallari bloklanadi\n"
            "• <code>/unwarn</code> · <code>/unmute</code> · <code>/unban</code>\n"
            "• <code>/pin</code> [loud] · <code>/unpin</code> [all]\n"
            "• <code>/tag Unvon</code> · <code>/untag</code> (admin qilmasdan teg!)\n"
            "• <code>/admin</code> · <code>/unadmin</code> · <code>/moder</code> · <code>/unmoder</code>\n"
            "• <code>/lock</code> · <code>/unlock</code> · <code>/setrules</code> · <code>/delrules</code>\n"
            "• <code>/setlog &lt;id/@kanal&gt;</code> · <code>/dellog</code> — guruh log tizimi",
            parse_mode="HTML",
        )
        return

    # -------- .warns / /warns (available to any group member) --------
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

    # -------- .moders / /moders (available to any group member) --------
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

    rights = await _get_actor_rights(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=message.sender_chat.id if message.sender_chat else None,
    )
    is_admin = rights is not None
    is_moder = False if is_admin else await db.is_group_moder(message.chat.id, message.from_user.id)

    if not is_admin and not is_moder:
        return

    combo = parse_keeper_combo(cmd, args)
    allowed, deny_reason = _check_keeper_permission(rights, is_moder, cmd=cmd, combo=combo)
    if not allowed:
        if deny_reason:
            await message.answer(deny_reason, parse_mode="HTML")
        return

    # -------- .setlog / /setlog / .dellog / .logchat (admin with can_change_info) --------
    if cmd in ("setlog", "dellog", "logchat"):
        if cmd == "dellog" or args.lower() in ("off", "0", "del", "clear", "none", "ochir"):
            await db.set_group_log_chat(message.chat.id, 0)
            await message.answer("🗑️ Guruh log kanali/guruhi uzildi.")
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🗑️ Setlog uzildi",
                f"👮 Admin: {_actor_tag(message.from_user)}",
                actor_id=message.from_user.id,
            )
            return
        if not args:
            gs = await db.get_group_settings(message.chat.id)
            cur = f"\n📌 Hozirgi log ID: <code>{gs.log_chat_id}</code>" if gs.log_chat_id else "\n📌 Hozirgi log: <i>ulanmagan</i>"
            await message.answer(
                "📋 <b>Guruh Log Tizimi</b>"
                f"{cur}\n\n"
                "Ulash uchun:\n"
                "1. Botni alohida log guruh/kanalga qo'shing va admin qiling.\n"
                "2. Log chat ID (<code>/id</code>) yoki @username bilan yuboring:\n"
                "<code>/setlog -1001234567890</code> yoki <code>/setlog @log_kanal</code>\n"
                "Uzish: <code>/dellog</code>",
                parse_mode="HTML",
            )
            return
        target_tok = args.split()[0].strip()
        target_log_id: Optional[int] = None
        if target_tok.lstrip("-").isdigit():
            target_log_id = int(target_tok)
        elif target_tok.startswith("@"):
            try:
                ch_info = await message.bot.get_chat(target_tok)
                target_log_id = ch_info.id
            except TelegramAPIError:
                target_log_id = None
        if target_log_id is None:
            await message.answer(
                "❌ Noto'g'ri chat ID yoki @username.\n"
                "Misol: <code>/setlog -1001234567890</code> yoki <code>/setlog @log_kanal</code>",
                parse_mode="HTML",
            )
            return
        if target_log_id == message.chat.id:
            await message.answer("❌ Log guruh shu guruhning o'zi bo'lishi mumkin emas.")
            return
        try:
            await message.bot.send_message(
                chat_id=target_log_id,
                text=(
                    "📋 <b>Guruh log tizimi ulandi!</b>\n"
                    f"💬 Guruh: <b>{escape(getattr(message.chat, 'title', None) or str(message.chat.id))}</b> [<code>{message.chat.id}</code>]\n"
                    f"👮 Uladi: {_actor_tag(message.from_user)}\n"
                    "<i>Endi kirish/chiqish va barcha admin/moderator harakatlari shu yerga yuboriladi.</i>"
                ),
                parse_mode="HTML",
            )
        except TelegramAPIError:
            await message.answer(
                "❌ Log guruh/kanalga xabar yuborib bo'lmadi.\n"
                "<i>Botni o'sha guruh yoki kanalga admin qiling va qayta urinib ko'ring.</i>",
                parse_mode="HTML",
            )
            return
        await db.set_group_log_chat(message.chat.id, target_log_id)
        await message.answer(
            f"✅ Guruh log tizimi ulandi!\n📋 Log chat ID: <code>{target_log_id}</code>",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "📋 Setlog ulandi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n📌 Log ID: <code>{target_log_id}</code>",
            actor_id=message.from_user.id,
        )
        return

    # -------- .setrules / /setrules / .setqoida / .delrules (admin with can_change_info) --------
    if cmd in ("setrules", "setqoida"):
        if not args:
            await message.answer(
                "ℹ️ Misol: <code>/setrules 1. Hurmat saqlang\n2. Reklama taqiqlangan</code>",
                parse_mode="HTML",
            )
            return
        await db.set_group_rules(message.chat.id, args)
        await message.answer("📜 Guruh qoidalari saqlandi! Ko'rish uchun: <code>/qoida</code>", parse_mode="HTML")
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "📜 Qoidalar yangilandi",
            f"👮 Admin: {_actor_tag(message.from_user)}",
        )
        return

    if cmd == "delrules":
        await db.set_group_rules(message.chat.id, "")
        await message.answer("🗑️ Guruh qoidalari o'chirildi.")
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🗑️ Qoidalar o'chirildi",
            f"👮 Admin: {_actor_tag(message.from_user)}",
        )
        return

    # -------- .pin / /pin [loud|ovozli] (admin & moder) --------
    if cmd == "pin":
        if message.reply_to_message is None:
            await message.answer(
                "ℹ️ Xabarga reply qilib <code>/pin</code> yoki <code>.pin</code> yozing.",
                parse_mode="HTML",
            )
            return
        loud = args.lower() in ("loud", "ovozli", "notify", "all")
        try:
            await message.bot.pin_chat_message(
                chat_id=message.chat.id,
                message_id=message.reply_to_message.message_id,
                disable_notification=not loud,
            )
        except TelegramAPIError:
            await message.answer("❌ Botga xabarlarni mahkamlash (pin) huquqi kerak.")
            return
        mode_lbl = "🔔 ovozli" if loud else "🔕 ovozsiz"
        await message.answer(f"📌 Xabar mahkamlandi ({mode_lbl}).", parse_mode="HTML")
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "📌 Xabar pin qilindi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n⚙️ Rejim: {mode_lbl}",
        )
        return

    # -------- .unpin / /unpin [all|hamma] (admin & moder) --------
    if cmd == "unpin":
        try:
            if args.lower() in ("all", "hamma", "barchasi"):
                await message.bot.unpin_all_chat_messages(chat_id=message.chat.id)
                await message.answer("📌 Barcha mahkamlangan xabarlar olib tashlandi.")
                await send_group_log(
                    message.bot,
                    db,
                    message.chat,
                    "📌 Barcha pinlar olindi",
                    f"👮 Admin: {_actor_tag(message.from_user)}",
                )
                return
            if message.reply_to_message is not None:
                await message.bot.unpin_chat_message(
                    chat_id=message.chat.id,
                    message_id=message.reply_to_message.message_id,
                )
            else:
                await message.bot.unpin_chat_message(chat_id=message.chat.id)
        except TelegramAPIError:
            await message.answer("❌ Xabarni unpin qilib bo'lmadi (huquq yetarli emas yoki pin yo'q).")
            return
        await message.answer("📌 Xabar mahkamlashdan olindi.")
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "📌 Pin olib tashlandi",
            f"👮 Admin: {_actor_tag(message.from_user)}",
        )
        return

    # -------- .admin / /admin / .promote [target] [unvon] (admin only) --------
    if cmd in ("admin", "promote"):
        targets_a, not_found_a, title_raw = await _resolve_targets(message, db, args)
        if not targets_a:
            await message.answer(
                "ℹ️ Reply qilib <code>/admin [unvon]</code> yoki <code>/admin @user [unvon]</code> yozing.",
                parse_mode="HTML",
            )
            return
        custom_title = title_raw.strip()[:16] if title_raw.strip() else ""
        promoted_tags: List[str] = []
        for uid, uname, uhandle in targets_a:
            try:
                await message.bot.promote_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    can_manage_chat=True,
                    can_delete_messages=True,
                    can_restrict_members=True,
                    can_pin_messages=True,
                    can_invite_users=True,
                    can_manage_video_chats=True,
                )
                if custom_title:
                    try:
                        await message.bot.set_chat_administrator_custom_title(
                            chat_id=message.chat.id,
                            user_id=uid,
                            custom_title=custom_title,
                        )
                    except TelegramAPIError:
                        pass
                promoted_tags.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not promoted_tags:
            await message.answer("❌ Admin qilib bo'lmadi (botga «Admin qo'shish» huquqi kerak).")
            return
        _invalidate_admin_cache(message.chat.id)
        title_note = f"\n🏷 Unvon: <b>{escape(custom_title)}</b>" if custom_title else ""
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_a)}</i>" if not_found_a else ""
        await message.answer(
            f"👮 {', '.join(promoted_tags)} guruh admini etib tayinlandi!{title_note}{nf_note}",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "👮 Admin tayinlandi",
            f"👮 Kim: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(promoted_tags)}{title_note}",
        )
        return

    # -------- .unadmin / /unadmin / .demote [target] (admin only) --------
    if cmd in ("unadmin", "demote"):
        targets_ua, not_found_ua, _ = await _resolve_targets(message, db, args)
        if not targets_ua:
            await message.answer(
                "ℹ️ Reply qilib <code>/unadmin</code> yoki <code>/unadmin @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        demoted_tags: List[str] = []
        for uid, uname, uhandle in targets_ua:
            try:
                await message.bot.promote_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    is_anonymous=False,
                    can_manage_chat=False,
                    can_delete_messages=False,
                    can_manage_video_chats=False,
                    can_restrict_members=False,
                    can_promote_members=False,
                    can_change_info=False,
                    can_invite_users=False,
                    can_post_messages=False,
                    can_edit_messages=False,
                    can_pin_messages=False,
                    can_manage_topics=False,
                )
                demoted_tags.append(_user_tag_id(uid, uname, uhandle))
            except TelegramAPIError:
                pass
        if not demoted_tags:
            await message.answer("❌ Adminlikdan olib bo'lmadi (faqat bot tayinlagan adminlarni olish mumkin).")
            return
        _invalidate_admin_cache(message.chat.id)
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_ua)}</i>" if not_found_ua else ""
        await message.answer(
            f"⬇️ {', '.join(demoted_tags)} adminlikdan olindi.{nf_note}",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "⬇️ Adminlikdan olindi",
            f"👮 Kim: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(demoted_tags)}",
        )
        return

    # -------- .tag / /tag [target] <unvon> (ONLY sets tag — NEVER promotes to admin!) --------
    if cmd == "tag":
        targets_t, not_found_t, title_raw = await _resolve_targets(message, db, args)
        custom_title = title_raw.strip()[:16]
        if not targets_t or not custom_title:
            await message.answer(
                "ℹ️ Reply qilib <code>/tag Unvon</code> yoki <code>/tag @user Unvon</code> yozing (maks. 16 belgi).\n"
                "<i>Olib tashlash: <code>/untag</code></i>",
                parse_mode="HTML",
            )
            return
        clearing = custom_title.lower() in ("-", "clear", "off", "ochir", "olib")
        final_tag = "" if clearing else custom_title
        tagged_list: List[str] = []
        bot_only_note = False
        for uid, uname, uhandle in targets_t:
            cm_status = None
            try:
                cm = await message.bot.get_chat_member(message.chat.id, uid)
                cm_status = getattr(cm, "status", None)
            except TelegramAPIError:
                pass

            if cm_status == "administrator":
                try:
                    await message.bot.set_chat_administrator_custom_title(
                        chat_id=message.chat.id,
                        user_id=uid,
                        custom_title=final_tag,
                    )
                except TelegramAPIError:
                    bot_only_note = True
                await db.set_group_member_tag(message.chat.id, uid, final_tag)
                tagged_list.append(_user_tag_id(uid, uname, uhandle))
            else:
                # Non-admin member: use Telegram native setChatMemberTag — NEVER promote_chat_member!
                native_ok = await _apply_member_tag(message.bot, message.chat.id, uid, final_tag)
                if not native_ok:
                    bot_only_note = True
                await db.set_group_member_tag(message.chat.id, uid, final_tag)
                tagged_list.append(_user_tag_id(uid, uname, uhandle))

        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_t)}</i>" if not_found_t else ""
        if clearing:
            await message.answer(
                f"🏷 {', '.join(tagged_list)} tegi olib tashlandi.{nf_note}",
                parse_mode="HTML",
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🏷 Teg olib tashlandi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(tagged_list)}",
            )
        else:
            extra_hint = (
                "\n<i>Telegram chat yonida ko'rinishi uchun botga «Teglarni boshqarish» huquqini bering.</i>"
                if bot_only_note
                else ""
            )
            await message.answer(
                f"🏷 {', '.join(tagged_list)} tegi o'rnatildi: <b>{escape(final_tag)}</b>{extra_hint}{nf_note}",
                parse_mode="HTML",
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🏷 Teg o'rnatildi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(tagged_list)}\n🏷 Teg: <b>{escape(final_tag)}</b>",
            )
        return

    # -------- .untag / /untag [target] --------
    if cmd == "untag":
        targets_ut, not_found_ut, _ = await _resolve_targets(message, db, args)
        if not targets_ut:
            await message.answer(
                "ℹ️ Reply qilib <code>/untag</code> yoki <code>/untag @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        cleared_list: List[str] = []
        for uid, uname, uhandle in targets_ut:
            cm_status = None
            try:
                cm = await message.bot.get_chat_member(message.chat.id, uid)
                cm_status = getattr(cm, "status", None)
            except TelegramAPIError:
                pass
            if cm_status == "administrator":
                try:
                    await message.bot.set_chat_administrator_custom_title(
                        chat_id=message.chat.id,
                        user_id=uid,
                        custom_title="",
                    )
                except TelegramAPIError:
                    pass
            else:
                await _apply_member_tag(message.bot, message.chat.id, uid, "")
            await db.set_group_member_tag(message.chat.id, uid, "")
            cleared_list.append(_user_tag_id(uid, uname, uhandle))
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_ut)}</i>" if not_found_ut else ""
        await message.answer(
            f"🏷 {', '.join(cleared_list)} tegi olib tashlandi.{nf_note}",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🏷 Teg olib tashlandi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(cleared_list)}",
        )
        return

    # -------- .moder / /moder (admin only: reply / @username / id / multi) --------
    if cmd == "moder":
        targets_m, not_found_m, _ = await _resolve_targets(message, db, args)
        if not targets_m:
            await message.answer(
                "ℹ️ Reply qilib <code>/moder</code> yoki <code>/moder @user / id</code> yozing.",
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
            f"<i>/del · /warn · /mute · /pin va kombinatsiyalar</i>{nf_note}",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🛡️ Moderator tayinlandi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(added_links)}",
        )
        return

    # -------- .unmoder / /unmoder (admin only: reply / @username / id / multi) --------
    if cmd == "unmoder":
        targets_um, not_found_um, _ = await _resolve_targets(message, db, args)
        if not targets_um:
            await message.answer(
                "ℹ️ Reply qilib <code>/unmoder</code> yoki <code>/unmoder @user / id</code> yozing.",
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
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🛡️ Moderatorlikdan olindi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(removed_links)}",
            )
        else:
            await message.answer("ℹ️ Moderator emas.")
        return

    # -------- .lock / /lock [sabab] --------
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
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🔒 Chat qulflandi",
            f"👮 Admin: {_actor_tag(message.from_user)}{_reason_line(args)}",
        )
        return

    # -------- .unlock / /unlock --------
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
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🔓 Chat ochildi",
            f"👮 Admin: {_actor_tag(message.from_user)}",
        )
        return

    # -------- .unban / /unban (supports users AND channels via reply or -100... ID) --------
    if cmd == "unban":
        reply_ch = _get_reply_channel(message)
        if reply_ch is not None and not args:
            try:
                await message.bot.unban_chat_sender_chat(
                    chat_id=message.chat.id,
                    sender_chat_id=reply_ch.id,
                )
            except TelegramAPIError:
                await message.answer("❌ Kanalni bandan chiqarib bo'lmadi.")
                return
            ch_title = escape(getattr(reply_ch, "title", None) or "Kanal")
            await message.answer(
                f"📢 <b>{ch_title}</b> [<code>{reply_ch.id}</code>] bandan chiqarildi 🔓",
                parse_mode="HTML",
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🔓 Kanal bandan chiqarildi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n📢 Kanal: <b>{ch_title}</b> [<code>{reply_ch.id}</code>]",
            )
            return
        targets_ub, not_found_ub, _ = await _resolve_targets(message, db, args)
        if not targets_ub:
            await message.answer(
                "ℹ️ Reply qilib <code>/unban</code> yoki <code>/unban @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        done_links: List[str] = []
        for uid, uname, uhandle in targets_ub:
            try:
                if uid < 0:
                    await message.bot.unban_chat_sender_chat(
                        chat_id=message.chat.id,
                        sender_chat_id=uid,
                    )
                    done_links.append(f"📢 [<code>{uid}</code>]")
                else:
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
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🔓 Bandan chiqarildi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(done_links)}",
        )
        return

    # -------- .unmute / /unmute --------
    if cmd == "unmute":
        targets_u, not_found_u, _ = await _resolve_targets(message, db, args)
        if not targets_u:
            await message.answer(
                "ℹ️ Reply qilib <code>/unmute</code> yoki <code>/unmute @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        done_links = []
        for uid, uname, uhandle in targets_u:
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
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_u)}</i>" if not_found_u else ""
        await message.answer(
            f"{', '.join(done_links)} mute holatidan chiqarildi 🔊{nf_note}",
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🔊 Mutedan chiqarildi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(done_links)}",
        )
        return

    # -------- .unwarn / /unwarn --------
    if cmd == "unwarn":
        targets_uw, not_found_uw, _ = await _resolve_targets(message, db, args)
        if not targets_uw:
            await message.answer(
                "ℹ️ Reply qilib <code>/unwarn</code> yoki <code>/unwarn @user / id</code> yozing.",
                parse_mode="HTML",
            )
            return
        if len(targets_uw) == 1:
            uid, uname, uhandle = targets_uw[0]
            new_count = await db.remove_warn(message.chat.id, uid)
            u_tag = _user_tag_id(uid, uname, uhandle)
            await message.answer(
                f"{u_tag} ogohlantirishi olindi ({new_count}/{MAX_WARNS}) ↩️",
                parse_mode="HTML",
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "↩️ Warn olindi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {u_tag} ({new_count}/{MAX_WARNS})",
            )
            return
        parts_out: List[str] = []
        for uid, uname, uhandle in targets_uw:
            nc = await db.remove_warn(message.chat.id, uid)
            parts_out.append(f"• {_user_tag_id(uid, uname, uhandle)} ({nc}/{MAX_WARNS})")
        nf_note = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found_uw)}</i>" if not_found_uw else ""
        await message.answer(
            "↩️ <b>Ogohlantirish olindi</b>\n" + "\n".join(parts_out) + nf_note,
            parse_mode="HTML",
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "↩️ Warnlar olindi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n" + "\n".join(parts_out),
        )
        return

    # -------- Composable Moderation Engine: any combination of del / warn / mute / ban / kick --------
    if combo is None:
        return

    actions = combo.actions
    reason = combo.reason

    # Pure .del / /del [sabab] (no other moderation actions)
    if actions == {"del"}:
        if message.reply_to_message is None:
            await message.answer(
                "ℹ️ Reply qilib <code>/del [sabab]</code> yozing.",
                parse_mode="HTML",
            )
            return
        replied_user = message.reply_to_message.from_user
        del_preview = extract_deleted_preview(message.reply_to_message)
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
            reason,
        )
        if notice:
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=notice,
                parse_mode="HTML",
            )
        target_str = (
            _user_tag_id(replied_user.id, replied_user.full_name, replied_user.username)
            if replied_user
            else "Xabar"
        )
        del_line = f"\n🗑️ O'chirilgan xabar: <i>{escape(del_preview)}</i>" if del_preview else ""
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🗑️ Xabar o'chirildi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {target_str}{del_line}{_reason_line(reason)}",
            actor_id=message.from_user.id,
            msg_id=getattr(message, "message_id", None),
        )
        return

    # -------- Channel Sender Ban: when replying to a channel post (bans ALL channels of that user!) --------
    reply_ch = _get_reply_channel(message)
    if reply_ch is not None and not combo.target_tokens:
        ch_del_preview = extract_deleted_preview(message.reply_to_message) if ("del" in actions and message.reply_to_message is not None) else ""
        if "del" in actions and message.reply_to_message is not None:
            try:
                await message.reply_to_message.delete()
            except TelegramAPIError:
                pass
            try:
                await message.delete()
            except TelegramAPIError:
                pass
        if actions & {"ban", "mute", "kick"}:
            try:
                await message.bot.ban_chat_sender_chat(
                    chat_id=message.chat.id,
                    sender_chat_id=reply_ch.id,
                )
            except TelegramAPIError:
                await message.bot.send_message(
                    message.chat.id,
                    "❌ Kanalni ban qilish uchun botga «Foydalanuvchilarni ban qilish» huquqi kerak.",
                )
                return
            ch_title = escape(getattr(reply_ch, "title", None) or "Kanal")
            del_p = "🗑️ " if "del" in actions else ""
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    f"{del_p}📢 <b>{ch_title}</b> [<code>{reply_ch.id}</code>] ban qilindi 🚫\n"
                    "<i>Endi bu foydalanuvchi guruhda boshqa kanal nomidan ham yoza olmaydi.</i>"
                    f"{_reason_line(reason)}"
                ),
                parse_mode="HTML",
                reply_markup=_cancel_action_kb("unbanch", message.chat.id, reply_ch.id),
            )
            ch_del_line = f"\n🗑️ O'chirilgan xabar: <i>{escape(ch_del_preview)}</i>" if ch_del_preview else ""
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🚫 Kanal ban qilindi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n📢 Kanal: <b>{ch_title}</b> [<code>{reply_ch.id}</code>]{ch_del_line}{_reason_line(reason)}",
                actor_id=message.from_user.id,
                msg_id=getattr(message, "message_id", None),
            )
            return
        if "warn" in actions:
            await message.bot.send_message(
                message.chat.id,
                "ℹ️ Kanal nomidan yozilgan xabarga warn emas, <code>/ban</code> yoki <code>/del ban</code> bering — barcha kanallari bloklanadi.",
                parse_mode="HTML",
            )
            return

    # Resolve targets from combo.target_tokens + text_mention + reply_to_message
    targets, not_found, _ = await _resolve_targets(
        message,
        db,
        " ".join(combo.target_tokens),
        allow_reply=True,
    )
    if not targets:
        nf_extra = f"\n<i>Topilmadi: {', '.join(escape(x) for x in not_found)}</i>" if not_found else ""
        await message.answer(
            f"ℹ️ Reply qiling yoki <code>/{cmd} @user / id [vaqt] [sabab]</code> yozing.{nf_extra}",
            parse_mode="HTML",
        )
        return

    # Separate negative channel IDs (-100...) from human users when banning by ID
    channel_targets = [(uid, uname) for uid, uname, _ in targets if uid < 0]
    user_targets = [(uid, uname, uhandle) for uid, uname, uhandle in targets if uid > 0]
    if channel_targets and not user_targets and ("ban" in actions or "kick" in actions or "mute" in actions):
        if "del" in actions and message.reply_to_message is not None:
            try:
                await message.reply_to_message.delete()
            except TelegramAPIError:
                pass
        banned_chs: List[Tuple[int, str]] = []
        for ch_id, ch_lbl in channel_targets:
            try:
                await message.bot.ban_chat_sender_chat(chat_id=message.chat.id, sender_chat_id=ch_id)
                banned_chs.append((ch_id, ch_lbl))
            except TelegramAPIError:
                pass
        if not banned_chs:
            await message.answer("❌ Kanalni ban qilib bo'lmadi.")
            return
        ch_list = ", ".join(f"📢 [<code>{cid}</code>]" for cid, _ in banned_chs)
        kb = _cancel_action_kb("unbanch", message.chat.id, banned_chs[0][0]) if len(banned_chs) == 1 else None
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=(
                f"{ch_list} ban qilindi 🚫\n"
                "<i>Endi bu foydalanuvchi guruhda boshqa kanal nomidan ham yoza olmaydi.</i>"
                f"{_reason_line(reason)}"
            ),
            parse_mode="HTML",
            reply_markup=kb,
        )
        await send_group_log(
            message.bot,
            db,
            message.chat,
            "🚫 Kanal ban qilindi",
            f"👮 Admin: {_actor_tag(message.from_user)}\n📢 Kanal: {ch_list}{_reason_line(reason)}",
        )
        return

    # Filter out protected targets (admins, bot, and moders when actor is moder)
    actionable: List[Tuple[int, str, Optional[str]]] = []
    skipped_protected: List[str] = []
    for uid, uname, uhandle in user_targets:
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

    want_del = "del" in actions
    want_warn = "warn" in actions
    want_ban = "ban" in actions
    want_kick = "kick" in actions and not want_ban
    want_mute = "mute" in actions and not (want_ban or want_kick)

    # 1. Execute delete first if requested
    deleted_ok = False
    deleted_preview = ""
    if want_del and message.reply_to_message is not None:
        deleted_preview = extract_deleted_preview(message.reply_to_message)
        try:
            await message.reply_to_message.delete()
            deleted_ok = True
        except TelegramAPIError:
            pass
        try:
            await message.delete()
        except TelegramAPIError:
            pass
    del_log_line = f"\n🗑️ O'chirilgan xabar: <i>{escape(deleted_preview)}</i>" if deleted_preview else ""
    cmd_mid = getattr(message, "message_id", None)

    # Prepare mute until_date if mute requested
    mute_until: Optional[dt.datetime] = None
    if want_mute:
        if combo.duration is not None:
            seconds, _dur_lbl = combo.duration
        else:
            seconds = 3600
        if seconds is not None:
            mute_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)

    # 2. Execute warn / mute / ban / kick per actionable user
    warned_ids: List[int] = []
    muted_ids: List[int] = []
    auto_muted_ids: List[int] = []
    banned_ids: List[int] = []
    kicked_ids: List[int] = []
    per_user: List[Tuple[int, str, Optional[int], bool, bool, bool, bool]] = []
    # Tuple: (uid, user_tag, warn_count_or_None, was_auto_muted, was_muted, was_banned, was_kicked)

    until_24h = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)

    for uid, uname, uhandle in actionable:
        user_tag = _user_tag_id(uid, uname, uhandle)
        w_cnt: Optional[int] = None
        was_auto_muted = False
        was_muted = False
        was_banned = False
        was_kicked = False

        if want_warn:
            w_cnt = await db.add_warn(message.chat.id, uid, reason)
            if w_cnt >= MAX_WARNS:
                await db.reset_warns(message.chat.id, uid)
                if not (want_mute or want_ban or want_kick):
                    try:
                        await message.bot.restrict_chat_member(
                            chat_id=message.chat.id,
                            user_id=uid,
                            permissions=MUTED_PERMISSIONS,
                            until_date=until_24h,
                        )
                        was_auto_muted = True
                        auto_muted_ids.append(uid)
                    except TelegramAPIError:
                        pass
            else:
                warned_ids.append(uid)

        if want_mute:
            try:
                await message.bot.restrict_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    permissions=MUTED_PERMISSIONS,
                    until_date=mute_until,
                )
                was_muted = True
                muted_ids.append(uid)
            except TelegramAPIError:
                pass

        if want_ban:
            try:
                await message.bot.ban_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                )
                was_banned = True
                banned_ids.append(uid)
            except TelegramAPIError:
                pass

        if want_kick:
            try:
                await message.bot.ban_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                )
                await message.bot.unban_chat_member(
                    chat_id=message.chat.id,
                    user_id=uid,
                    only_if_banned=False,
                )
                was_kicked = True
                kicked_ids.append(uid)
            except TelegramAPIError:
                pass

        per_user.append((uid, user_tag, w_cnt, was_auto_muted, was_muted, was_banned, was_kicked))

    # Check if purely API-dependent actions all failed
    if not want_warn:
        if want_mute and not muted_ids and not deleted_ok:
            await message.bot.send_message(message.chat.id, "❌ Botga cheklash huquqi kerak.")
            return
        if want_ban and not banned_ids and not deleted_ok:
            await message.bot.send_message(message.chat.id, "❌ Botga ban qilish huquqi kerak.")
            return
        if want_kick and not kicked_ids and not deleted_ok:
            await message.bot.send_message(message.chat.id, "❌ Botga chiqarish (kick) huquqi kerak.")
            return

    del_prefix = "🗑️ " if want_del else ""
    penalty_kinds = [k for k, on in (("warn", want_warn), ("mute", want_mute), ("ban", want_ban), ("kick", want_kick)) if on]

    # ---- Clean single-penalty formatting (preserves crisp classic messages) ----
    if len(penalty_kinds) == 1:
        only = penalty_kinds[0]

        if only == "warn":
            if len(per_user) == 1:
                uid, user_tag, w_cnt, was_auto_muted, _, _, _ = per_user[0]
                assert w_cnt is not None
                if w_cnt >= MAX_WARNS:
                    if was_auto_muted:
                        await message.bot.send_message(
                            chat_id=message.chat.id,
                            text=(
                                f"{del_prefix}{user_tag} mute holatiga solindi 🔇\n"
                                f"Muddat: <b>{_fmt_uz_dt(until_24h)}</b> ({MAX_WARNS}/{MAX_WARNS})"
                                f"{_reason_line(reason)}{footer_note}"
                            ),
                            parse_mode="HTML",
                            reply_markup=_cancel_action_kb("unmute", message.chat.id, uid),
                        )
                    else:
                        await message.bot.send_message(
                            chat_id=message.chat.id,
                            text=(
                                f"{del_prefix}{user_tag} <b>{MAX_WARNS}</b> marta ogohlantirildi ({MAX_WARNS}/{MAX_WARNS}).\n"
                                "<i>Auto-mute uchun botga cheklash huquqi kerak.</i>"
                            ),
                            parse_mode="HTML",
                        )
                    await send_group_log(
                        message.bot,
                        db,
                        message.chat,
                        "⚠️ 3/3 Ogohlantirish" + (" + Auto-mute 🔇" if was_auto_muted else ""),
                        f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {user_tag}{del_log_line}{_reason_line(reason)}",
                        actor_id=message.from_user.id,
                        msg_id=cmd_mid,
                    )
                    return
                await message.bot.send_message(
                    chat_id=message.chat.id,
                    text=(
                        f"{del_prefix}{user_tag} <b>{w_cnt}</b> marta ogohlantirildi ({w_cnt}/{MAX_WARNS})."
                        f"{_reason_line(reason)}{footer_note}"
                    ),
                    parse_mode="HTML",
                    reply_markup=_cancel_action_kb("unwarn", message.chat.id, uid),
                )
                await send_group_log(
                    message.bot,
                    db,
                    message.chat,
                    "⚠️ Ogohlantirish (Warn)",
                    f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {user_tag} ({w_cnt}/{MAX_WARNS}){del_log_line}{_reason_line(reason)}",
                    actor_id=message.from_user.id,
                    msg_id=cmd_mid,
                )
                return

            warned_lines = [
                (f"• {tag} — 3/3 mute 🔇" if (wc or 0) >= MAX_WARNS else f"• {tag} — <b>{wc}</b> ({wc}/{MAX_WARNS})")
                for _, tag, wc, _, _, _, _ in per_user
            ]
            markup = _bulk_cancel_kb("unwarn", message.chat.id, warned_ids) if warned_ids else None
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=(
                    f"{del_prefix}⚠️ <b>Ogohlantirildi</b> ({len(per_user)} ta)\n"
                    + "\n".join(warned_lines)
                    + f"{_reason_line(reason)}{footer_note}"
                ),
                parse_mode="HTML",
                reply_markup=markup,
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "⚠️ Ommaviy ogohlantirish",
                f"👮 Admin: {_actor_tag(message.from_user)}\n" + "\n".join(warned_lines) + f"{del_log_line}{_reason_line(reason)}",
                actor_id=message.from_user.id,
                msg_id=cmd_mid,
            )
            return

        if only == "mute":
            until_line = f"\nMuddat: <b>{_fmt_uz_dt(mute_until)}</b>" if mute_until is not None else ""
            muted_tags = [tag for _, tag, _, _, wm, _, _ in per_user if wm]
            if len(muted_ids) == 1:
                body = f"{del_prefix}{muted_tags[0]} mute holatiga solindi 🔇{until_line}{_reason_line(reason)}{footer_note}"
            else:
                body = (
                    f"{del_prefix}🔇 <b>Mute holatiga solindi</b> ({len(muted_ids)} ta)\n"
                    + "\n".join(f"• {t}" for t in muted_tags)
                    + f"{until_line}{_reason_line(reason)}{footer_note}"
                )
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=body,
                parse_mode="HTML",
                reply_markup=_bulk_cancel_kb("unmute", message.chat.id, muted_ids),
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🔇 Mute qilindi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(muted_tags)}{until_line}{del_log_line}{_reason_line(reason)}",
                actor_id=message.from_user.id,
                msg_id=cmd_mid,
            )
            return

        if only == "ban":
            banned_tags = [tag for _, tag, _, _, _, wb, _ in per_user if wb]
            if len(banned_ids) == 1:
                body = f"{del_prefix}{banned_tags[0]} ban qilindi 🚫{_reason_line(reason)}{footer_note}"
            else:
                body = (
                    f"{del_prefix}🚫 <b>Ban qilindi</b> ({len(banned_ids)} ta)\n"
                    + "\n".join(f"• {t}" for t in banned_tags)
                    + f"{_reason_line(reason)}{footer_note}"
                )
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=body,
                parse_mode="HTML",
                reply_markup=_bulk_cancel_kb("unban", message.chat.id, banned_ids),
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "🚫 Ban qilindi",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(banned_tags)}{del_log_line}{_reason_line(reason)}",
                actor_id=message.from_user.id,
                msg_id=cmd_mid,
            )
            return

        if only == "kick":
            kicked_tags = [tag for _, tag, _, _, _, _, wk in per_user if wk]
            if len(kicked_ids) == 1:
                body = f"{del_prefix}{kicked_tags[0]} guruhdan chiqarildi 👢{_reason_line(reason)}{footer_note}"
            else:
                body = (
                    f"{del_prefix}👢 <b>Guruhdan chiqarildi</b> ({len(kicked_ids)} ta)\n"
                    + "\n".join(f"• {t}" for t in kicked_tags)
                    + f"{_reason_line(reason)}{footer_note}"
                )
            await message.bot.send_message(
                chat_id=message.chat.id,
                text=body,
                parse_mode="HTML",
            )
            await send_group_log(
                message.bot,
                db,
                message.chat,
                "👢 Guruhdan chiqarildi (Kick)",
                f"👮 Admin: {_actor_tag(message.from_user)}\n🎯 Nishon: {', '.join(kicked_tags)}{del_log_line}{_reason_line(reason)}",
                actor_id=message.from_user.id,
                msg_id=cmd_mid,
            )
            return

    # ---- Multi-action combo formatting (e.g. /del warn mute 10m, /warn ban, /del warn kick, etc.) ----
    undo_actions: List[str] = []
    if warned_ids:
        undo_actions.append("unwarn")
    if muted_ids:
        undo_actions.append("unmute")
    if banned_ids:
        undo_actions.append("unban")

    # Determine target list for undo buttons (all affected users)
    undo_target_ids = [uid for uid, _, _, _, _, _, _ in per_user]
    markup = _combo_cancel_kb(undo_actions, message.chat.id, undo_target_ids)

    if len(per_user) == 1:
        uid, user_tag, w_cnt, _, was_muted, was_banned, was_kicked = per_user[0]
        lines = [f"{del_prefix}{user_tag}"]
        if want_warn and w_cnt is not None:
            if w_cnt >= MAX_WARNS:
                lines.append(f"• ⚠️ Ogohlantirildi: <b>{MAX_WARNS}/{MAX_WARNS}</b> (nollashtirildi)")
            else:
                lines.append(f"• ⚠️ Ogohlantirildi: <b>{w_cnt}</b> ({w_cnt}/{MAX_WARNS})")
        if want_mute:
            if was_muted:
                m_str = f"<b>{_fmt_uz_dt(mute_until)}</b> gacha" if mute_until is not None else "<b>Abadiy</b>"
                lines.append(f"• 🔇 Mute: {m_str}")
            else:
                lines.append("• 🔇 Mute: <i>huquq yetmadi</i>")
        if want_ban:
            lines.append("• 🚫 Ban qilindi" if was_banned else "• 🚫 Ban: <i>huquq yetmadi</i>")
        if want_kick:
            lines.append("• 👢 Guruhdan chiqarildi" if was_kicked else "• 👢 Kick: <i>huquq yetmadi</i>")
        body = "\n".join(lines) + f"{_reason_line(reason)}{footer_note}"
    else:
        badge_parts: List[str] = []
        if want_del:
            badge_parts.append("🗑️ Del")
        if want_warn:
            badge_parts.append("⚠️ Warn")
        if want_mute:
            badge_parts.append("🔇 Mute")
        if want_ban:
            badge_parts.append("🚫 Ban")
        if want_kick:
            badge_parts.append("👢 Kick")

        user_lines: List[str] = []
        for _, user_tag, w_cnt, _, was_muted, was_banned, was_kicked in per_user:
            tags_u: List[str] = []
            if want_warn and w_cnt is not None:
                tags_u.append(f"{min(w_cnt, MAX_WARNS)}/{MAX_WARNS}")
            if was_muted:
                tags_u.append("🔇")
            if was_banned:
                tags_u.append("🚫")
            if was_kicked:
                tags_u.append("👢")
            user_lines.append(f"• {user_tag}" + (f" — {' · '.join(tags_u)}" if tags_u else ""))

        until_line = f"\nMuddat: <b>{_fmt_uz_dt(mute_until)}</b>" if (want_mute and mute_until is not None) else ""
        body = (
            f"⚡ <b>Jazo qo'llandi</b> ({len(per_user)} ta) · {' + '.join(badge_parts)}\n"
            + "\n".join(user_lines)
            + f"{until_line}{_reason_line(reason)}{footer_note}"
        )

    await message.bot.send_message(
        chat_id=message.chat.id,
        text=body,
        parse_mode="HTML",
        reply_markup=markup,
    )
    await send_group_log(
        message.bot,
        db,
        message.chat,
        "⚡ Jazo qo'llandi (Kombo)",
        f"👮 Admin: {_actor_tag(message.from_user)}\n{body}{del_log_line}",
        actor_id=message.from_user.id,
        msg_id=cmd_mid,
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

    rights = await _get_actor_rights(cb.bot, chat_id, cb.from_user.id, config)
    is_admin = rights is not None
    is_moder = False if is_admin else await db.is_group_moder(chat_id, cb.from_user.id)

    if action in ("unban", "unbanch"):
        if not is_admin:
            await cb.answer("❌ Banni faqat guruh adminlari bekor qila oladi!", show_alert=True)
            return
        if not rights.can_restrict_members:
            await cb.answer("❌ Sizda guruhda ban/cheklash huquqi yo'q!", show_alert=True)
            return
    else:
        if is_admin:
            if not rights.can_restrict_members:
                await cb.answer("❌ Sizda guruhda cheklash huquqi yo'q!", show_alert=True)
                return
        elif not is_moder:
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
            next_kb = _strip_clicked_button(cb.message.reply_markup, cb.data or "")
            try:
                await cb.message.edit_text(
                    f"{base_text}\n✅ <i>Mute bekor qilindi · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=next_kb,
                )
            except TelegramAPIError:
                pass
            await send_group_log(
                cb.bot,
                db,
                cb.message.chat,
                "🔊 Mute bekor qilindi (Tugma)",
                f"👮 Admin: {_actor_tag(cb.from_user)}\n🆔 Nishon ID: <code>{target_id}</code>",
            )
        await cb.answer("✅ Mute bekor qilindi")
        return

    if action == "unwarn":
        new_count = await db.remove_warn(chat_id, target_id)
        if cb.message is not None:
            base_text = cb.message.html_text or ""
            next_kb = _strip_clicked_button(cb.message.reply_markup, cb.data or "")
            try:
                await cb.message.edit_text(
                    f"{base_text}\n✅ <i>Warn bekor qilindi ({new_count}/{MAX_WARNS}) · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=next_kb,
                )
            except TelegramAPIError:
                pass
            await send_group_log(
                cb.bot,
                db,
                cb.message.chat,
                "↩️ Warn bekor qilindi (Tugma)",
                f"👮 Admin: {_actor_tag(cb.from_user)}\n🆔 Nishon ID: <code>{target_id}</code> ({new_count}/{MAX_WARNS})",
            )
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
            next_kb = _strip_clicked_button(cb.message.reply_markup, cb.data or "")
            try:
                await cb.message.edit_text(
                    f"{base_text}\n✅ <i>Ban bekor qilindi · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=next_kb,
                )
            except TelegramAPIError:
                pass
            await send_group_log(
                cb.bot,
                db,
                cb.message.chat,
                "🔓 Ban bekor qilindi (Tugma)",
                f"👮 Admin: {_actor_tag(cb.from_user)}\n🆔 Nishon ID: <code>{target_id}</code>",
            )
        await cb.answer("✅ Ban bekor qilindi")
        return

    if action == "unbanch":
        try:
            await cb.bot.unban_chat_sender_chat(
                chat_id=chat_id,
                sender_chat_id=target_id,
            )
        except TelegramAPIError:
            await cb.answer("❌ Kanalni bandan chiqarib bo'lmadi.", show_alert=True)
            return

        if cb.message is not None:
            base_text = cb.message.html_text or ""
            next_kb = _strip_clicked_button(cb.message.reply_markup, cb.data or "")
            try:
                await cb.message.edit_text(
                    f"{base_text}\n✅ <i>Kanal bani bekor qilindi · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=next_kb,
                )
            except TelegramAPIError:
                pass
            await send_group_log(
                cb.bot,
                db,
                cb.message.chat,
                "🔓 Kanal bani bekor qilindi (Tugma)",
                f"👮 Admin: {_actor_tag(cb.from_user)}\n📢 Kanal ID: <code>{target_id}</code>",
            )
        await cb.answer("✅ Kanal bani bekor qilindi")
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
    rights = await _get_actor_rights(cb.bot, chat_id, cb.from_user.id, config)
    is_admin = rights is not None
    is_moder = False if is_admin else await db.is_group_moder(chat_id, cb.from_user.id)

    if action == "unban":
        if not is_admin:
            await cb.answer("❌ Banni faqat guruh adminlari bekor qila oladi!", show_alert=True)
            return
        if not rights.can_restrict_members:
            await cb.answer("❌ Sizda guruhda ban/cheklash huquqi yo'q!", show_alert=True)
            return
    else:
        if is_admin:
            if not rights.can_restrict_members:
                await cb.answer("❌ Sizda guruhda cheklash huquqi yo'q!", show_alert=True)
                return
        elif not is_moder:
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
        next_kb = _strip_clicked_button(cb.message.reply_markup, cb.data or "")
        lbl_map = {"unwarn": "Warnlar", "unmute": "Mutelar", "unban": "Banlar"}
        done_lbl = lbl_map.get(action, "Barchasi")
        try:
            await cb.message.edit_text(
                f"{base_text}\n✅ <i>{done_lbl} bekor qilindi · {admin_link}</i>",
                parse_mode="HTML",
                reply_markup=next_kb,
            )
        except TelegramAPIError:
            pass
        await send_group_log(
            cb.bot,
            db,
            cb.message.chat,
            f"↩️ {done_lbl} bekor qilindi (Tugma)",
            f"👮 Admin: {_actor_tag(cb.from_user)}\n🎯 IDlar: {', '.join(f'<code>{x}</code>' for x in target_ids)}",
        )
    await cb.answer("✅ Bekor qilindi")


@router.chat_member(F.chat.type.in_({"group", "supergroup"}))
async def on_native_chat_member_update(event: ChatMemberUpdated, db: Database) -> None:
    """Log manual Telegram UI mutes, unmutes, bans, unbans, and admin role changes to group log chat."""
    global _cached_bot_id
    if event.bot is None or event.from_user is None:
        return
    if _cached_bot_id is None:
        try:
            _cached_bot_id = (await event.bot.get_me()).id
        except TelegramAPIError:
            pass
    # Actions done by the bot itself (/mute, /ban, /admin, etc.) are already logged with command context.
    if _cached_bot_id is not None and event.from_user.id == _cached_bot_id:
        return

    old_m = event.old_chat_member
    new_m = event.new_chat_member
    target_u = getattr(new_m, "user", None) or getattr(old_m, "user", None)
    if target_u is None or getattr(target_u, "is_bot", False):
        return

    old_s = getattr(old_m, "status", "")
    new_s = getattr(new_m, "status", "")
    old_can_send = bool(getattr(old_m, "can_send_messages", old_s != "restricted"))
    new_can_send = bool(getattr(new_m, "can_send_messages", new_s != "restricted"))

    actor = _actor_tag(event.from_user)
    target = _user_tag_id(target_u.id, getattr(target_u, "full_name", str(target_u.id)), getattr(target_u, "username", None))

    # Native join/leave (covers large supergroups where service messages may be hidden; deduped with message handlers)
    if old_s in ("left", "kicked") and new_s in ("member", "restricted"):
        if not mark_member_event_seen(event.chat.id, target_u.id, "join"):
            extra = f"\n➕ Qo'shdi: {actor}" if target_u.id != event.from_user.id else ""
            await send_group_log(
                event.bot,
                db,
                event.chat,
                "🟢 Guruhga kirdi",
                f"👤 A'zo: {target}{extra}",
                actor_id=event.from_user.id,
            )
        return
    if old_s in ("member", "restricted", "administrator") and new_s == "left":
        if not mark_member_event_seen(event.chat.id, target_u.id, "leave"):
            if target_u.id != event.from_user.id:
                await send_group_log(
                    event.bot,
                    db,
                    event.chat,
                    "👢 Guruhdan chiqarildi",
                    f"👤 A'zo: {target}\n👮 Kim: {actor}",
                    actor_id=event.from_user.id,
                )
            else:
                await send_group_log(
                    event.bot,
                    db,
                    event.chat,
                    "🔴 Guruhdan chiqdi",
                    f"👤 A'zo: {target}",
                    actor_id=target_u.id,
                )
        return

    if target_u.id == event.from_user.id:
        return

    if new_s == "restricted" and not new_can_send and (old_s != "restricted" or old_can_send):
        until_dt = getattr(new_m, "until_date", None)
        until_str = f"\nMuddat: <b>{_fmt_uz_dt(until_dt)}</b>" if until_dt else ""
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "🔇 Mute qilindi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}{until_str}",
            actor_id=event.from_user.id,
        )
    elif old_s == "restricted" and not old_can_send and (new_s == "member" or (new_s == "restricted" and new_can_send)):
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "🔊 Mutedan chiqarildi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}",
            actor_id=event.from_user.id,
        )
    elif old_s != "kicked" and new_s == "kicked":
        mark_member_event_seen(event.chat.id, target_u.id, "leave")
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "🚫 Ban qilindi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}",
            actor_id=event.from_user.id,
        )
    elif old_s == "kicked" and new_s != "kicked":
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "🔓 Bandan chiqarildi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}",
            actor_id=event.from_user.id,
        )
    elif old_s != "administrator" and new_s == "administrator":
        _invalidate_admin_cache(event.chat.id)
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "👮 Admin tayinlandi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}",
            actor_id=event.from_user.id,
        )
    elif old_s == "administrator" and new_s not in ("administrator", "creator", "kicked"):
        _invalidate_admin_cache(event.chat.id)
        await send_group_log(
            event.bot,
            db,
            event.chat,
            "⬇️ Adminlikdan olindi (Telegram)",
            f"👮 Admin: {actor}\n🎯 Nishon: {target}",
            actor_id=event.from_user.id,
        )
