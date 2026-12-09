from __future__ import annotations

from html import escape
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database import CLAN_CREATE_PRICE_COIN, CLAN_MAX_MEMBERS, ClanInfo, Database

router = Router(name="clans")


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


def _clan_kb(in_clan: bool, *, is_private: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if in_clan:
        kb.row(
            InlineKeyboardButton(text="🏆 Klanlar TOP", callback_data="clan:top"),
            InlineKeyboardButton(text="🚪 Chiqish", callback_data="clan:leave"),
        )
    else:
        kb.row(InlineKeyboardButton(text="🏆 Klanlar TOP", callback_data="clan:top"))
    if is_private:
        kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def _clan_top_kb(*, is_private: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🏰 Mening klanim", callback_data="clan:my"))
    if is_private:
        kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


async def _render_my_clan(db: Database, user_id: int) -> tuple[str, bool]:
    clan: Optional[ClanInfo] = await db.get_user_clan(user_id)
    if clan is None:
        clan_price = await db.get_clan_create_price()
        text = (
            "🏰 <b>KLANLAR (MAFIYA OILALARI)</b>\n\n"
            "<i>Siz hali hech qaysi klanda emassiz.</i>\n\n"
            "<blockquote>"
            f"• Yangi klan ochish ({clan_price:,} 💵):\n"
            "  <code>/clan create XON Xonlar</code>\n"
            "• Klanga qo'shilish:\n"
            "  <code>/clan join XON</code>"
            "</blockquote>\n\n"
            "<i>Har bir g'alaba (+10 ball) va kill (+3 ball) klan reytingini oshiradi!</i>"
        )
        return text, False

    members = await db.get_clan_members(clan.id)
    member_lines = []
    for m in members:
        crown = "👑 " if m["role"] == "leader" else "• "
        member_lines.append(
            f"    {crown}{_profile_link(m['user_id'], m['full_name'])}  ·  🏆 {m['wins']}"
        )

    leader_hint = (
        "\n<i>A'zoni chiqarish: <code>/clan kick user_id</code> (yoki reply)</i>"
        if clan.leader_id == user_id
        else ""
    )
    text = (
        f"🏰 <b>[{escape(clan.tag)}] {escape(clan.name)}</b>\n\n"
        "<blockquote>"
        f"⭐ Ball: <b>{clan.score:,}</b>  ·  🏆 G'alaba: <b>{clan.wins}</b>  ·  🎮 O'yin: <b>{clan.games_played}</b>\n"
        f"👥 A'zolar: <b>{clan.member_count}/{CLAN_MAX_MEMBERS}</b>"
        "</blockquote>\n\n"
        + "\n".join(member_lines)
        + f"\n\n📨 Qo'shilish: <code>/clan join {escape(clan.tag)}</code>"
        + leader_hint
    )
    return text, True


async def _render_clan_top(db: Database) -> str:
    clans = await db.get_clan_leaderboard(limit=10)
    if not clans:
        return (
            "🏆 <b>KLANLAR REYTINGI — TOP 10</b>\n\n"
            "<i>Hali birorta ham klan yaratilmagan.</i>\n"
            "Birinchi bo'lib oching: <code>/clan create XON Xonlar</code>"
        )

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = ["🏆 <b>KLANLAR REYTINGI — TOP 10</b>", ""]
    for idx, c in enumerate(clans, start=1):
        prefix = medals.get(idx, f"{idx}.")
        lines.append(
            f"    {prefix} <b>[{escape(c.tag)}] {escape(c.name)}</b> — "
            f"⭐ <b>{c.score:,}</b>  ·  🏆 {c.wins}  ·  👥 {c.member_count}/{CLAN_MAX_MEMBERS}"
        )
    return "\n".join(lines)


@router.message(Command("clan"))
async def cmd_clan(message: Message, command: CommandObject, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )

    raw = (command.args or "").strip()
    is_private = message.chat.type == "private"

    if not raw:
        text, in_clan = await _render_my_clan(db, message.from_user.id)
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=_clan_kb(in_clan, is_private=is_private),
        )
        return

    parts = raw.split(maxsplit=2)
    sub = parts[0].lower()

    if sub == "create":
        if len(parts) < 3:
            clan_price = await db.get_clan_create_price()
            await message.answer(
                f"ℹ️ Format: <code>/clan create TAG Nomi</code>\n"
                f"Masalan: <code>/clan create XON Buyuk Xonlar</code> ({clan_price:,} 💵)",
                parse_mode="HTML",
            )
            return
        _, msg = await db.create_clan(message.from_user.id, parts[1], parts[2])
        await message.answer(msg, parse_mode="HTML")
        return

    if sub == "join":
        if len(parts) < 2:
            await message.answer("ℹ️ Format: <code>/clan join TAG</code>", parse_mode="HTML")
            return
        _, msg = await db.join_clan(message.from_user.id, parts[1])
        await message.answer(msg, parse_mode="HTML")
        return

    if sub == "leave":
        _, msg = await db.leave_clan(message.from_user.id)
        await message.answer(msg, parse_mode="HTML")
        return

    if sub == "kick":
        target_id: Optional[int] = None
        if message.reply_to_message and message.reply_to_message.from_user:
            target_id = message.reply_to_message.from_user.id
        elif len(parts) >= 2 and parts[1].isdigit():
            target_id = int(parts[1])
        if target_id is None:
            await message.answer(
                "ℹ️ A'zoni chiqarish uchun reply qilib <code>/clan kick</code> yoki <code>/clan kick user_id</code> yozing.",
                parse_mode="HTML",
            )
            return
        _, msg = await db.kick_clan_member(message.from_user.id, target_id)
        await message.answer(msg, parse_mode="HTML")
        return

    if sub == "top":
        await message.answer(
            await _render_clan_top(db),
            parse_mode="HTML",
            reply_markup=_clan_top_kb(is_private=is_private),
        )
        return

    clan_price = await db.get_clan_create_price()
    await message.answer(
        "🏰 <b>Klan buyruqlari:</b>\n"
        "• <code>/clan</code> — Mening klanim\n"
        f"• <code>/clan create TAG Nomi</code> — Klan ochish ({clan_price:,} 💵)\n"
        "• <code>/clan join TAG</code> — Qo'shilish\n"
        "• <code>/clan leave</code> — Chiqish\n"
        "• <code>/clantop</code> — Top 10 klanlar",
        parse_mode="HTML",
    )


@router.message(Command("clantop"))
async def cmd_clantop(message: Message, db: Database) -> None:
    is_private = message.chat.type == "private"
    await message.answer(
        await _render_clan_top(db),
        parse_mode="HTML",
        reply_markup=_clan_top_kb(is_private=is_private),
    )


@router.callback_query(F.data.in_({"menu:clan", "clan:my"}))
async def cb_clan_my(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    text, in_clan = await _render_my_clan(db, cb.from_user.id)
    if cb.message is not None:
        try:
            await cb.message.edit_text(
                text,
                parse_mode="HTML",
                reply_markup=_clan_kb(in_clan, is_private=is_private),
            )
        except TelegramAPIError:
            pass
    await cb.answer()


@router.callback_query(F.data == "clan:top")
async def cb_clan_top(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    if cb.message is not None:
        try:
            await cb.message.edit_text(
                await _render_clan_top(db),
                parse_mode="HTML",
                reply_markup=_clan_top_kb(is_private=is_private),
            )
        except TelegramAPIError:
            pass
    await cb.answer()


@router.callback_query(F.data == "clan:leave")
async def cb_clan_leave(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    ok, msg = await db.leave_clan(cb.from_user.id)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    if ok and cb.message is not None:
        text, in_clan = await _render_my_clan(db, cb.from_user.id)
        try:
            await cb.message.edit_text(
                text,
                parse_mode="HTML",
                reply_markup=_clan_kb(in_clan, is_private=is_private),
            )
        except TelegramAPIError:
            pass
