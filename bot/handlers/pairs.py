from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from html import escape
from typing import Dict, Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database import Database

router = Router(name="pairs")

PROPOSAL_TTL_SECONDS = 120.0
MAX_PENDING_PROPOSALS = 500


@dataclass
class ParaProposal:
    pid: str
    from_id: int
    from_name: str
    to_id: int
    to_name: str
    expires_at: float


_pending_proposals: Dict[str, ParaProposal] = {}


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


def _prune_proposals(now: float) -> None:
    expired = [k for k, v in _pending_proposals.items() if v.expires_at <= now]
    for k in expired:
        _pending_proposals.pop(k, None)
    if len(_pending_proposals) > MAX_PENDING_PROPOSALS:
        _pending_proposals.clear()


def _proposal_kb(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💍 Qabul qilish", callback_data=f"para:yes:{pid}"),
                InlineKeyboardButton(text="❌ Rad etish", callback_data=f"para:no:{pid}"),
            ]
        ]
    )


@router.message(Command("para"))
async def cmd_para(message: Message, command: CommandObject, db: Database) -> None:
    if message.from_user is None:
        return

    sender = message.from_user
    await db.ensure_user(sender.id, sender.full_name, sender.username)

    target_id: Optional[int] = None
    target_name = ""

    if message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        if tu.is_bot:
            await message.answer("❌ Bot bilan para bo'lib bo'lmaydi.")
            return
        await db.ensure_user(tu.id, tu.full_name, tu.username)
        target_id, target_name = tu.id, tu.full_name
    elif command.args and command.args.strip():
        ref = command.args.strip().split()[0]
        found = await db.find_user(ref)
        if found is None:
            await message.answer("❌ Foydalanuvchi topilmadi. Xabariga reply qilib <code>/para</code> yozing.", parse_mode="HTML")
            return
        target_id, target_name = found.user_id, found.full_name
    else:
        await message.answer(
            "💍 <b>Para (juftlik) taklif qilish</b>\n\n"
            "• Guruhda xabarga reply qilib <code>/para</code> yozing\n"
            "• Yoki <code>/para @username</code>\n\n"
            "📋 Ko'rish: <code>/mypara</code> · Ajralish: <code>/unpara</code>",
            parse_mode="HTML",
        )
        return

    if target_id == sender.id:
        await message.answer("❌ O'zingizga para taklif qila olmaysiz.")
        return

    existing_sender = await db.get_user_pair(sender.id)
    if existing_sender is not None:
        await message.answer(
            f"⚠️ Sizda allaqachon para bor: {_profile_link(existing_sender[0], existing_sender[1])}\n"
            "Avval <code>/unpara</code> bilan ajraling.",
            parse_mode="HTML",
        )
        return

    existing_target = await db.get_user_pair(target_id)
    if existing_target is not None:
        await message.answer(
            f"⚠️ {_profile_link(target_id, target_name)} da allaqachon para bor.",
            parse_mode="HTML",
        )
        return

    now = time.monotonic()
    _prune_proposals(now)
    pid = secrets.token_hex(4)
    _pending_proposals[pid] = ParaProposal(
        pid=pid,
        from_id=sender.id,
        from_name=sender.full_name,
        to_id=target_id,
        to_name=target_name,
        expires_at=now + PROPOSAL_TTL_SECONDS,
    )

    await message.answer(
        "💍 <b>PARA TAKLIFI</b>\n\n"
        f"{_profile_link(sender.id, sender.full_name)} ➜ {_profile_link(target_id, target_name)}\n"
        "Juftlik bo'lishni taklif qildi!\n\n"
        "<i>Qabul qilasizmi? (2 daqiqa amal qiladi)</i>",
        parse_mode="HTML",
        reply_markup=_proposal_kb(pid),
    )


@router.callback_query(F.data.startswith("para:"))
async def cb_para_response(cb: CallbackQuery, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    _, decision, pid = parts
    now = time.monotonic()
    proposal = _pending_proposals.get(pid)
    if proposal is None or proposal.expires_at <= now:
        _pending_proposals.pop(pid, None)
        await cb.answer("⏳ Taklif muddati tugagan.", show_alert=True)
        if cb.message is not None:
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass
        return

    if cb.from_user.id != proposal.to_id:
        await cb.answer("❌ Bu taklif sizga yuborilmagan!", show_alert=True)
        return

    _pending_proposals.pop(pid, None)
    from_link = _profile_link(proposal.from_id, proposal.from_name)
    to_link = _profile_link(proposal.to_id, proposal.to_name)

    if decision == "no":
        await cb.answer("❌ Rad etildi.")
        if cb.message is not None:
            try:
                await cb.message.edit_text(
                    f"💔 {to_link} {from_link} ning para taklifini rad etdi.",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except TelegramAPIError:
                pass
        return

    ok, msg = await db.create_pair(proposal.from_id, proposal.to_id)
    if not ok:
        await cb.answer(msg, show_alert=True)
        if cb.message is not None:
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass
        return

    await cb.answer("💍 Nikoh o'qildi!")
    await db.log_admin_action(
        proposal.from_id,
        "para_nikoh",
        target=str(proposal.to_id),
        details=f"{proposal.from_name} & {proposal.to_name}",
        category="bot",
        chat_id=cb.message.chat.id if cb.message is not None else 0,
    )
    if cb.message is not None:
        try:
            await cb.message.edit_text(
                "💍 <b>NIKOH MAROSIMI</b>\n\n"
                f"👰‍♀️🤵‍♂️ {from_link} va {to_link} — bugun sizlarning nikohingiz rasman o'qildi!\n\n"
                "🕊️ <i>Yuraklaringiz birlashdi: o'rtangizda mehr-muhabbat, hurmat va sadoqat "
                "abadiy bo'lsin. Barcha o'yinlarda ham bir-biringizga suyanch bo'ling!</i>\n\n"
                "❤️ <b>Tabriklaymiz — endi sizlar rasmiy para (juftlik)siz!</b>",
                parse_mode="HTML",
                reply_markup=None,
            )
        except TelegramAPIError:
            pass


@router.message(Command("mypara"))
async def cmd_mypara(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    pair = await db.get_user_pair(message.from_user.id)
    if pair is None:
        await message.answer(
            "💔 Sizda hali para (juftlik) yo'q.\n"
            "Guruhda xabarga reply qilib <code>/para</code> yozing.",
            parse_mode="HTML",
        )
        return
    partner_id, partner_name, created_at = pair
    date_str = created_at[:10] if created_at else ""
    me_link = _profile_link(message.from_user.id, message.from_user.full_name)
    partner_link = _profile_link(partner_id, partner_name)
    await message.answer(
        f"{me_link} ❤️ {partner_link}\n{date_str}",
        parse_mode="HTML",
    )


@router.message(Command("unpara"))
async def cmd_unpara(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    removed, partner_id, partner_name = await db.remove_pair(message.from_user.id)
    if not removed or partner_id is None:
        await message.answer("ℹ️ Sizda hozir para yo'q.")
        return
    me_link = _profile_link(message.from_user.id, message.from_user.full_name)
    partner_link = _profile_link(partner_id, partner_name)
    await db.log_admin_action(
        message.from_user.id,
        "unpara_ajralish",
        target=str(partner_id),
        details=f"{message.from_user.full_name} & {partner_name}",
        category="bot",
        chat_id=message.chat.id if message.chat.type != "private" else 0,
    )
    await message.answer(
        "💔 <b>AJRALISH MAROSIMI</b>\n\n"
        f"⚖️ {me_link} va {partner_link} — bugun sizlarning nikohingiz (parangiz) rasman bekor qilindi.\n\n"
        "🕊️ <i>Yo'llaringiz ayri tushgan bo'lsa-da, o'rtangizda hurmat saqlansin va har ikkingizga kelgusida omad yor bo'lsin!</i>",
        parse_mode="HTML",
    )
