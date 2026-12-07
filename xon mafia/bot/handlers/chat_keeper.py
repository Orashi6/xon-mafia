from __future__ import annotations

import datetime as dt
import re
import time
from html import escape
from typing import Dict, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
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
MODER_ALLOWED_CMDS = frozenset({"del", "warn", "unwarn", "mute", "unmute"})
DOT_CMD_RE = re.compile(
    r"^\.(mute|unmute|ban|unban|del|warn|unwarn|warns|lock|unlock|moder|unmoder|moders)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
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


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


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
    label = "🔊 Bekor qilish" if action == "unmute" else "↩️ Bekor qilish"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"ck:{action}:{chat_id}:{target_id}",
                )
            ]
        ]
    )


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

    # -------- .warns (available to any group member) --------
    if cmd == "warns":
        target = (
            message.reply_to_message.from_user
            if (message.reply_to_message and message.reply_to_message.from_user)
            else message.from_user
        )
        count = await db.get_warns(message.chat.id, target.id)
        await message.answer(
            f"⚠️ {_profile_link(target.id, target.full_name)} — ogohlantirishlar: <b>{count}/{MAX_WARNS}</b>",
            parse_mode="HTML",
        )
        return

    # -------- .moders (available to any group member) --------
    if cmd == "moders":
        moders = await db.list_group_moders(message.chat.id)
        if not moders:
            await message.answer("🛡️ Bu guruhda hali moderatorlar tayinlanmagan.")
            return
        lines = ["🛡️ <b>GURUH MODERATORLARI</b>\n"]
        for idx, (uid, uname) in enumerate(moders, start=1):
            lines.append(f"{idx}. {_profile_link(uid, uname)}")
        lines.append("\n<i>Huquqlar: .mute, .unmute, .warn, .unwarn, .del</i>")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    is_admin = await _is_group_admin(message, message.from_user.id, config)
    is_moder = False if is_admin else await db.is_group_moder(message.chat.id, message.from_user.id)

    if not is_admin and not is_moder:
        return

    if not is_admin and cmd not in MODER_ALLOWED_CMDS:
        await message.answer(
            "❌ Bu buyruq faqat <b>guruh adminlari</b> uchun.\n"
            "<i>Moderator faqat .mute, .unmute, .warn, .unwarn, .del ishlata oladi.</i>",
            parse_mode="HTML",
        )
        return

    actor_role_label = "👮 Admin" if is_admin else "🛡️ Moder"

    # -------- .moder (admin only, reply) --------
    if cmd == "moder":
        if message.reply_to_message is None or message.reply_to_message.from_user is None:
            await message.answer("ℹ️ Moderator tayinlash uchun foydalanuvchi xabariga reply qilib <code>.moder</code> yozing.", parse_mode="HTML")
            return
        tu = message.reply_to_message.from_user
        if tu.is_bot:
            await message.answer("❌ Botni moderator qilib bo'lmaydi.")
            return
        await db.add_group_moder(message.chat.id, tu.id, tu.full_name, added_by=message.from_user.id)
        await message.answer(
            f"🛡️ {_profile_link(tu.id, tu.full_name)} <b>moderator</b> etib tayinlandi!\n\n"
            "<i>Huquqlari: .mute, .unmute, .warn, .unwarn, .del (ban yo'q)</i>",
            parse_mode="HTML",
        )
        return

    # -------- .unmoder (admin only, reply or user_id) --------
    if cmd == "unmoder":
        target_id_m: Optional[int] = None
        target_name_m = ""
        if message.reply_to_message and message.reply_to_message.from_user:
            tu = message.reply_to_message.from_user
            target_id_m, target_name_m = tu.id, tu.full_name
        elif args.isdigit():
            target_id_m, target_name_m = int(args), args

        if target_id_m is None:
            await message.answer("ℹ️ Reply qilib <code>.unmoder</code> yoki <code>.unmoder &lt;user_id&gt;</code> yozing.", parse_mode="HTML")
            return
        removed = await db.remove_group_moder(message.chat.id, target_id_m)
        if removed:
            await message.answer(
                f"✅ {_profile_link(target_id_m, target_name_m)} moderatorlikdan olindi.",
                parse_mode="HTML",
            )
        else:
            await message.answer("ℹ️ Bu foydalanuvchi moderator emas.")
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
            await message.answer(
                "❌ Guruhni qulflash uchun botga admin (foydalanuvchilarni cheklash) huquqi kerak."
            )
            return
        reason_line = f"\n📝 Sabab: <i>{escape(args)}</i>" if args else ""
        await message.answer(
            f"🔒 <b>GURUH QULFLANDI</b>{reason_line}\n👮 Admin: {admin_link}",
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
            await message.answer(
                "❌ Guruhni ochish uchun botga admin (foydalanuvchilarni cheklash) huquqi kerak."
            )
            return
        await message.answer(
            f"🔓 <b>Guruh chati ochildi!</b>\n👮 Admin: {admin_link}",
            parse_mode="HTML",
        )
        return

    # -------- .del [sabab] --------
    if cmd == "del":
        if message.reply_to_message is None:
            await message.answer(
                "ℹ️ O'chirish uchun xabarga reply qilib <code>.del [sabab]</code> yozing.",
                parse_mode="HTML",
            )
            return
        replied_user = message.reply_to_message.from_user
        try:
            await message.reply_to_message.delete()
        except TelegramAPIError:
            await message.answer("❌ Xabarni o'chirish uchun botga admin (xabar o'chirish) huquqi kerak.")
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

    # -------- .unban (supports reply OR numeric user_id) --------
    if cmd == "unban":
        target_id: Optional[int] = None
        target_name = ""
        if message.reply_to_message and message.reply_to_message.from_user:
            tu = message.reply_to_message.from_user
            target_id, target_name = tu.id, tu.full_name
        elif args.isdigit():
            target_id, target_name = int(args), args

        if target_id is None:
            await message.answer("ℹ️ Reply qilib <code>.unban</code> yoki <code>.unban &lt;user_id&gt;</code> yozing.", parse_mode="HTML")
            return
        try:
            await message.bot.unban_chat_member(
                chat_id=message.chat.id,
                user_id=target_id,
                only_if_banned=True,
            )
            await message.answer(
                f"✅ {_profile_link(target_id, target_name)} guruh banidan chiqarildi.",
                parse_mode="HTML",
            )
        except TelegramAPIError:
            await message.answer("❌ Bandan chiqarib bo'lmadi (botda yetarli admin huquqi yo'q).")
        return

    # Commands below require reply to target user
    if message.reply_to_message is None or message.reply_to_message.from_user is None:
        hints = {
            "mute": "<code>.mute 15m sabab</code>",
            "unmute": "<code>.unmute</code>",
            "ban": "<code>.ban sabab</code>",
            "warn": "<code>.warn sabab</code>",
            "unwarn": "<code>.unwarn</code>",
        }
        await message.answer(
            f"ℹ️ Foydalanuvchi xabariga reply qilib {hints.get(cmd, '')} yozing.",
            parse_mode="HTML",
        )
        return

    target = message.reply_to_message.from_user
    admin_link = _profile_link(message.from_user.id, message.from_user.full_name)
    target_link = _profile_link(target.id, target.full_name)

    # -------- .unmute --------
    if cmd == "unmute":
        try:
            await message.bot.restrict_chat_member(
                chat_id=message.chat.id,
                user_id=target.id,
                permissions=UNMUTED_PERMISSIONS,
            )
            await message.answer(
                f"🔊 {target_link} ning mute holati olib tashlandi.",
                parse_mode="HTML",
            )
        except TelegramAPIError:
            await message.answer("❌ Mute ni olib tashlab bo'lmadi (botga admin huquqi kerak).")
        return

    # -------- .unwarn --------
    if cmd == "unwarn":
        new_count = await db.remove_warn(message.chat.id, target.id)
        await message.answer(
            f"✅ {target_link} dan 1 ta ogohlantirish olindi (<b>{new_count}/{MAX_WARNS}</b>).",
            parse_mode="HTML",
        )
        return

    # Prevent muting/banning/warning admins or the bot itself (and moders cannot punish other moders)
    if await _is_target_protected(message, target.id):
        await message.answer("❌ Guruh admini yoki botni cheklab bo'lmaydi.")
        return
    if not is_admin and await db.is_group_moder(message.chat.id, target.id):
        await message.answer("❌ Moderator boshqa moderatorni cheklay olmaydi.")
        return

    # -------- .warn [sabab] --------
    if cmd == "warn":
        reason = args
        count = await db.add_warn(message.chat.id, target.id, reason)
        if count >= MAX_WARNS:
            await db.reset_warns(message.chat.id, target.id)
            until_date = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
            try:
                await message.bot.restrict_chat_member(
                    chat_id=message.chat.id,
                    user_id=target.id,
                    permissions=MUTED_PERMISSIONS,
                    until_date=until_date,
                )
            except TelegramAPIError:
                await message.answer(
                    f"⚠️ {target_link} <b>{MAX_WARNS}/{MAX_WARNS}</b> ogohlantirish oldi, "
                    "lekin auto-mute uchun botga cheklash huquqi kerak.",
                    parse_mode="HTML",
                )
                return

            await message.answer(
                f"⚠️ <b>{MAX_WARNS}/{MAX_WARNS} OGOHLANTIRISH — AUTO MUTE</b>\n\n"
                f"👤 Foydalanuvchi: {target_link}\n"
                f"⏱️ Muddat: <b>24 soat</b>"
                f"{_reason_line(reason)}\n"
                f"{actor_role_label}: {admin_link}",
                parse_mode="HTML",
                reply_markup=_cancel_action_kb("unmute", message.chat.id, target.id),
            )
            return

        await message.answer(
            f"⚠️ <b>OGOHLANTIRISH ({count}/{MAX_WARNS})</b>\n\n"
            f"👤 Foydalanuvchi: {target_link}"
            f"{_reason_line(reason)}\n"
            f"{actor_role_label}: {admin_link}",
            parse_mode="HTML",
            reply_markup=_cancel_action_kb("unwarn", message.chat.id, target.id),
        )
        return

    # -------- .mute [vaqt] [sabab] --------
    if cmd == "mute":
        seconds, duration_label, reason = parse_mute_args(args)
        until_date = (
            dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)
            if seconds is not None
            else None
        )
        try:
            await message.bot.restrict_chat_member(
                chat_id=message.chat.id,
                user_id=target.id,
                permissions=MUTED_PERMISSIONS,
                until_date=until_date,
            )
        except TelegramAPIError:
            await message.answer("❌ Mute qilib bo'lmadi (botga foydalanuvchilarni cheklash huquqi kerak).")
            return

        await message.answer(
            "🔇 <b>MUTE</b>\n\n"
            f"👤 Foydalanuvchi: {target_link}\n"
            f"⏱️ Muddat: <b>{duration_label}</b>"
            f"{_reason_line(reason)}\n"
            f"{actor_role_label}: {admin_link}",
            parse_mode="HTML",
            reply_markup=_cancel_action_kb("unmute", message.chat.id, target.id),
        )
        return

    # -------- .ban [sabab] --------
    if cmd == "ban":
        reason = args
        try:
            await message.bot.ban_chat_member(
                chat_id=message.chat.id,
                user_id=target.id,
            )
        except TelegramAPIError:
            await message.answer("❌ Ban qilib bo'lmadi (botga foydalanuvchilarni ban qilish huquqi kerak).")
            return

        await message.answer(
            "🚫 <b>BAN</b>\n\n"
            f"👤 Foydalanuvchi: {target_link}"
            f"{_reason_line(reason)}\n"
            f"👮 Admin: {admin_link}",
            parse_mode="HTML",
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
    if not is_admin and not is_moder:
        await cb.answer("❌ Faqat guruh adminlari yoki moderatorlari bekor qila oladi!", show_alert=True)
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
            await cb.answer("❌ Mute ni bekor qilib bo'lmadi (admin huquqi yetarli emas).", show_alert=True)
            return

        if cb.message is not None:
            base_text = cb.message.html_text or ""
            try:
                await cb.message.edit_text(
                    f"{base_text}\n\n✅ <i>Mute bekor qilindi · {admin_link}</i>",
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
                    f"{base_text}\n\n✅ <i>Ogohlantirish bekor qilindi ({new_count}/{MAX_WARNS}) · {admin_link}</i>",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except TelegramAPIError:
                pass
        await cb.answer(f"✅ Warn bekor qilindi ({new_count}/{MAX_WARNS})")
        return

    await cb.answer()
