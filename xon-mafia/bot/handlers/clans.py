from __future__ import annotations

import logging
from html import escape
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database import ClanInfo, ClanWarInfo, Database
from bot.keyboards.builders import format_price_pair

router = Router(name="clans")
logger = logging.getLogger(__name__)


async def _safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> None:
    if cb.message is None:
        return
    if hasattr(cb.message, "edit_text"):
        try:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            return
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.warning("clans _safe_edit edit_text failed (%s): %s", cb.data, exc)
    try:
        if hasattr(cb.message, "answer"):
            await cb.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        elif cb.bot is not None:
            await cb.bot.send_message(cb.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError as exc2:
        logger.warning("clans _safe_edit fallback failed (%s): %s", cb.data, exc2)


def _profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


def _clan_kb(
    in_clan: bool,
    *,
    is_private: bool = True,
    is_leader: bool = False,
    is_open: bool = True,
    req_count: int = 0,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if in_clan:
        if is_leader:
            open_lbl = "🔓 Holat: Ochiq" if is_open else "🔒 Holat: Ariza bilan"
            kb.row(
                InlineKeyboardButton(text=open_lbl, callback_data="clan:toggle_open"),
                InlineKeyboardButton(text=f"📨 Arizalar ({req_count})", callback_data="clan:reqs"),
            )
        kb.row(
            InlineKeyboardButton(text="⚔️ Urushlar", callback_data="clan:wars"),
            InlineKeyboardButton(text="🏆 Klanlar TOP", callback_data="clan:top"),
        )
        kb.row(InlineKeyboardButton(text="🚪 Chiqish", callback_data="clan:leave"))
    else:
        kb.row(InlineKeyboardButton(text="🏆 Klanlar TOP", callback_data="clan:top"))
    if is_private:
        kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def _clan_requests_kb(reqs: list, *, is_private: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for r in reqs[:10]:
        uid = r["user_id"]
        name = str(r["full_name"])[:18]
        kb.row(
            InlineKeyboardButton(text=f"✅ {name}", callback_data=f"clan:app:{uid}"),
            InlineKeyboardButton(text="❌ Rad etish", callback_data=f"clan:rej:{uid}"),
        )
    kb.row(InlineKeyboardButton(text="⬅️ Mening klanim", callback_data="clan:my"))
    if is_private:
        kb.row(InlineKeyboardButton(text="🏠 Menyu", callback_data="menu:home"))
    return kb.as_markup()


def _clan_wars_kb(
    wars: list[ClanWarInfo],
    my_clan_id: int,
    *,
    is_leader: bool = False,
    is_private: bool = True,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if is_leader:
        for w in wars:
            if w.status == "pending":
                if w.target_clan_id == my_clan_id:
                    kb.row(
                        InlineKeyboardButton(text=f"✅ [{w.challenger_tag}] qabul qilish", callback_data=f"clan:war_acc:{w.id}"),
                        InlineKeyboardButton(text="❌ Rad etish", callback_data=f"clan:war_dec:{w.id}"),
                    )
                elif w.challenger_clan_id == my_clan_id:
                    kb.row(
                        InlineKeyboardButton(text=f"❌ [{w.target_tag}] taklifini bekor qilish", callback_data=f"clan:war_dec:{w.id}"),
                    )
    kb.row(
        InlineKeyboardButton(text="🔄 Yangilash", callback_data="clan:wars"),
        InlineKeyboardButton(text="⬅️ Mening klanim", callback_data="clan:my"),
    )
    if is_private:
        kb.row(InlineKeyboardButton(text="🏠 Menyu", callback_data="menu:home"))
    return kb.as_markup()


async def _render_clan_wars(db: Database, clan: ClanInfo) -> tuple[str, list[ClanWarInfo]]:
    wars = await db.get_clan_wars_for_clan(clan.id)
    lines = [f"⚔️ <b>[{escape(clan.tag)}] KLANLARARO URUSHLAR</b>", ""]
    if not wars:
        lines.append("<i>Hozircha faol yoki o'tgan klan urushlari yo'q.</i>")
    else:
        for w in wars[:6]:
            cur_ico = "💵" if w.currency == "xon_coin" else "💎"
            pot_str = f"Fond: <b>{w.stake * 2:,} {cur_ico}</b>" if w.stake > 0 else "Do'stona"
            if w.status == "active":
                lines.append(
                    f"🔥 <b>FAOL:</b> [{escape(w.challenger_tag)}] <b>{w.challenger_score}</b> : "
                    f"<b>{w.target_score}</b> [{escape(w.target_tag)}]\n"
                    f"    {pot_str} · Tugash: <code>{w.ends_at[5:16].replace('T', ' ')} UTC</code>"
                )
            elif w.status == "pending":
                lines.append(
                    f"⏳ <b>KUTILMOQDA:</b> [{escape(w.challenger_tag)}] ⚔️ [{escape(w.target_tag)}] "
                    f"({w.stake:,} {cur_ico})"
                )
            elif w.status == "finished":
                if w.winner_clan_id == w.challenger_clan_id:
                    res = f"🏆 [{escape(w.challenger_tag)}]"
                elif w.winner_clan_id == w.target_clan_id:
                    res = f"🏆 [{escape(w.target_tag)}]"
                else:
                    res = "🤝 Durrang"
                lines.append(
                    f"🏁 [{escape(w.challenger_tag)}] {w.challenger_score}:{w.target_score} [{escape(w.target_tag)}] — {res}"
                )
    lines.extend(
        [
            "",
            "⚔️ Urush e'lon qilish (sardor, 24 soat):\n"
            "<code>/clan war RAQIB_TAG 500</code>\n"
            "<code>/clan war RAQIB_TAG 5 olmos</code>"
        ]
    )
    return "\n".join(lines), wars


def _clan_top_kb(*, is_private: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🏰 Mening klanim", callback_data="clan:my"))
    if is_private:
        kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


async def _render_my_clan(db: Database, user_id: int) -> tuple[str, bool, bool, bool, int]:
    clan: Optional[ClanInfo] = await db.get_user_clan(user_id)
    if clan is None:
        cc, co = await db.get_clan_create_price_pair()
        c_price_txt = format_price_pair(cc, co, short=True)
        text = (
            "🏰 <b>KLANLAR (MAFIYA OILALARI)</b>\n\n"
            "<i>Siz hali hech qaysi klanda emassiz.</i>\n\n"
            f"• Yangi klan ochish ({c_price_txt}):\n"
            "  <code>/clan create XON Xonlar</code>\n"
            "• Klanga qo'shilish:\n"
            "  <code>/clan join XON</code>"
            "\n\n"
            "<i>Har bir o'yin klan XP va darajasini oshiradi — yuqori darajada ko'proq a'zo sig'adi!</i>"
        )
        return text, False, False, True, 0

    members = await db.get_clan_members(clan.id)
    reqs = await db.list_clan_requests(clan.id) if clan.leader_id == user_id else []
    member_lines = []
    for m in members:
        crown = "👑 " if m["role"] == "leader" else "• "
        member_lines.append(
            f"    {crown}{_profile_link(m['user_id'], m['full_name'])}  ·  🏆 {m['wins']}"
        )

    is_leader = clan.leader_id == user_id
    xp_str = f"{clan.xp}/{clan.next_level_xp} XP" if clan.next_level_xp is not None else "MAX"
    status_str = "🔓 Ochiq" if clan.is_open else "🔒 Ariza bilan"
    leader_hint = (
        "\n<i>Sardor: <code>/clan kick ID</code> · <code>/clan payout ID 500 [olmos]</code></i>"
        if is_leader
        else ""
    )
    text = (
        f"🏰 <b>[{escape(clan.tag)}] {escape(clan.name)}</b>  ·  <b>Lv.{clan.level}</b>\n\n"
        f"⭐ Ball: <b>{clan.score:,}</b>  ·  📊 Tajriba: <b>{xp_str}</b>\n"
        f"🏆 G'alaba: <b>{clan.wins}</b>  ·  🎮 O'yin: <b>{clan.games_played}</b>\n"
        f"👥 A'zolar: <b>{clan.member_count}/{clan.max_members}</b>  ·  {status_str}\n"
        f"🏦 Xazina: <b>{clan.treasury_coin:,} 💵</b>  ·  <b>{clan.treasury_olmos:,} 💎</b>"
        "\n\n"
        + "\n".join(member_lines)
        + f"\n\n📨 Qo'shilish: <code>/clan join {escape(clan.tag)}</code>\n"
        + "🏦 Xazinaga qo'shish: <code>/clan deposit 500</code> yoki <code>/clan deposit 5 olmos</code>"
        + leader_hint
    )
    return text, True, is_leader, clan.is_open, len(reqs)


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
            f"    {prefix} <b>[{escape(c.tag)}] {escape(c.name)}</b> (Lv.{c.level}) — "
            f"⭐ <b>{c.score:,}</b>  ·  🏆 {c.wins}  ·  👥 {c.member_count}/{c.max_members}"
        )
    return "\n".join(lines)


def _parse_clan_currency(tokens: list[str]) -> tuple[Optional[int], str]:
    """Parse amount and optional currency ('olmos' | 'xon_coin') from tokens."""
    currency = "xon_coin"
    amount: Optional[int] = None
    for tok in tokens:
        low = tok.lower()
        clean_num = low.replace(",", "").replace("_", "")
        if clean_num.isdigit() and amount is None:
            amount = int(clean_num)
        elif low in ("olmos", "diamond", "💎", "ol"):
            currency = "olmos"
        elif low in ("coin", "xon", "pul", "💵"):
            currency = "xon_coin"
    return amount, currency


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
        text, in_clan, is_leader, is_open, req_cnt = await _render_my_clan(db, message.from_user.id)
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=_clan_kb(
                in_clan,
                is_private=is_private,
                is_leader=is_leader,
                is_open=is_open,
                req_count=req_cnt,
            ),
        )
        return

    parts = raw.split(maxsplit=2)
    sub = parts[0].lower()

    if sub == "create":
        if len(parts) < 3:
            cc, co = await db.get_clan_create_price_pair()
            c_price_txt = format_price_pair(cc, co, short=True)
            await message.answer(
                f"ℹ️ Format: <code>/clan create TAG Nomi</code>\n"
                f"Masalan: <code>/clan create XON Buyuk Xonlar</code> ({c_price_txt})",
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

    if sub in ("deposit", "dep", "xazina"):
        tokens = raw.split()[1:]
        amount, currency = _parse_clan_currency(tokens)
        if amount is None or amount <= 0:
            await message.answer(
                "🏦 Format: <code>/clan deposit 500</code> yoki <code>/clan deposit 5 olmos</code>",
                parse_mode="HTML",
            )
            return
        _, msg = await db.deposit_clan_treasury(message.from_user.id, currency, amount)
        await message.answer(msg, parse_mode="HTML")
        return

    if sub in ("payout", "pay", "mukofot"):
        tokens = raw.split()[1:]
        target_id = None
        if message.reply_to_message and message.reply_to_message.from_user:
            target_id = message.reply_to_message.from_user.id
            amt_tokens = tokens
        elif tokens and tokens[0].isdigit():
            target_id = int(tokens[0])
            amt_tokens = tokens[1:]
        else:
            amt_tokens = []
        amount, currency = _parse_clan_currency(amt_tokens)
        if target_id is None or amount is None or amount <= 0:
            await message.answer(
                "🏦 Format: <code>/clan payout user_id 500 [olmos]</code> (yoki reply: <code>/clan payout 500</code>)",
                parse_mode="HTML",
            )
            return
        _, msg = await db.payout_clan_treasury(message.from_user.id, target_id, currency, amount)
        await message.answer(msg, parse_mode="HTML")
        return

    if sub in ("war", "urush", "wars"):
        tokens = raw.split()[1:]
        if not tokens:
            clan = await db.get_user_clan(message.from_user.id)
            if clan is None:
                await message.answer("❌ Urushlarni ko'rish uchun avval klanga qo'shiling.")
                return
            wtext, wars = await _render_clan_wars(db, clan)
            await message.answer(
                wtext,
                parse_mode="HTML",
                reply_markup=_clan_wars_kb(
                    wars,
                    clan.id,
                    is_leader=(clan.leader_id == message.from_user.id),
                    is_private=is_private,
                ),
            )
            return
        target_tag = tokens[0]
        amount, currency = _parse_clan_currency(tokens[1:])
        stake = amount if (amount is not None and amount >= 0) else 0
        _, msg = await db.create_clan_war(message.from_user.id, target_tag, currency, stake)
        await message.answer(msg, parse_mode="HTML")
        return

    if sub == "top":
        await message.answer(
            await _render_clan_top(db),
            parse_mode="HTML",
            reply_markup=_clan_top_kb(is_private=is_private),
        )
        return

    cc, co = await db.get_clan_create_price_pair()
    c_price_txt = format_price_pair(cc, co, short=True)
    await message.answer(
        "🏰 <b>Klan buyruqlari:</b>\n"
        "• <code>/clan</code> — Mening klanim\n"
        f"• <code>/clan create TAG Nomi</code> — Klan ochish ({c_price_txt})\n"
        "• <code>/clan join TAG</code> — Qo'shilish / Ariza yuborish\n"
        "• <code>/clan war TAG 500 [olmos]</code> — 24 soatlik klan urushi\n"
        "• <code>/clan deposit 500 [olmos]</code> — Xazinaga qo'shish\n"
        "• <code>/clan payout ID 500 [olmos]</code> — Xazinadan mukofot (sardor)\n"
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
    text, in_clan, is_leader, is_open, req_cnt = await _render_my_clan(db, cb.from_user.id)
    await _safe_edit(
        cb,
        text,
        reply_markup=_clan_kb(
            in_clan,
            is_private=is_private,
            is_leader=is_leader,
            is_open=is_open,
            req_count=req_cnt,
        ),
    )
    await cb.answer()


@router.callback_query(F.data == "clan:toggle_open")
async def cb_clan_toggle_open(cb: CallbackQuery, db: Database) -> None:
    clan = await db.get_user_clan(cb.from_user.id)
    if clan is None or clan.leader_id != cb.from_user.id:
        await cb.answer("❌ Faqat klan sardori uchun!", show_alert=True)
        return
    _, msg = await db.set_clan_open(cb.from_user.id, not clan.is_open)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    await cb_clan_my(cb, db)


@router.callback_query(F.data == "clan:reqs")
async def cb_clan_reqs(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    clan = await db.get_user_clan(cb.from_user.id)
    if clan is None or clan.leader_id != cb.from_user.id:
        await cb.answer("❌ Faqat klan sardori ko'ra oladi!", show_alert=True)
        return
    reqs = await db.list_clan_requests(clan.id)
    if not reqs:
        text = f"📨 <b>[{escape(clan.tag)}] KLAN ARIZALARI</b>\n\n<i>Hozircha kutilayotgan arizalar yo'q.</i>"
    else:
        lines = [f"📨 <b>[{escape(clan.tag)}] KLAN ARIZALARI ({len(reqs)} ta)</b>", ""]
        for r in reqs[:10]:
            lines.append(f"• {_profile_link(r['user_id'], r['full_name'])} (<code>{r['user_id']}</code>)")
        text = "\n".join(lines)
    await _safe_edit(
        cb,
        text,
        reply_markup=_clan_requests_kb(reqs, is_private=is_private),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("clan:app:"))
async def cb_clan_approve(cb: CallbackQuery, db: Database) -> None:
    raw = (cb.data or "").split(":")[-1]
    if not raw.isdigit():
        await cb.answer()
        return
    _, msg = await db.approve_clan_request(cb.from_user.id, int(raw))
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    await cb_clan_reqs(cb, db)


@router.callback_query(F.data.startswith("clan:rej:"))
async def cb_clan_reject(cb: CallbackQuery, db: Database) -> None:
    raw = (cb.data or "").split(":")[-1]
    if not raw.isdigit():
        await cb.answer()
        return
    _, msg = await db.reject_clan_request(cb.from_user.id, int(raw))
    await cb.answer(msg, show_alert=True)
    await cb_clan_reqs(cb, db)


@router.callback_query(F.data == "clan:wars")
async def cb_clan_wars(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    clan = await db.get_user_clan(cb.from_user.id)
    if clan is None:
        await cb.answer("❌ Siz klanda emassiz.", show_alert=True)
        return
    wtext, wars = await _render_clan_wars(db, clan)
    await _safe_edit(
        cb,
        wtext,
        reply_markup=_clan_wars_kb(
            wars,
            clan.id,
            is_leader=(clan.leader_id == cb.from_user.id),
            is_private=is_private,
        ),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("clan:war_acc:"))
async def cb_clan_war_accept(cb: CallbackQuery, db: Database) -> None:
    raw = (cb.data or "").split(":")[-1]
    if not raw.isdigit():
        await cb.answer()
        return
    _, msg = await db.accept_clan_war(cb.from_user.id, int(raw))
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    await cb_clan_wars(cb, db)


@router.callback_query(F.data.startswith("clan:war_dec:"))
async def cb_clan_war_decline(cb: CallbackQuery, db: Database) -> None:
    raw = (cb.data or "").split(":")[-1]
    if not raw.isdigit():
        await cb.answer()
        return
    _, msg = await db.decline_clan_war(cb.from_user.id, int(raw))
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    await cb_clan_wars(cb, db)


@router.callback_query(F.data == "clan:top")
async def cb_clan_top(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    await _safe_edit(
        cb,
        await _render_clan_top(db),
        reply_markup=_clan_top_kb(is_private=is_private),
    )
    await cb.answer()


@router.callback_query(F.data == "clan:leave")
async def cb_clan_leave(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    ok, msg = await db.leave_clan(cb.from_user.id)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    if ok and cb.message is not None:
        text, in_clan, is_leader, is_open, req_cnt = await _render_my_clan(db, cb.from_user.id)
        await _safe_edit(
            cb,
            text,
            reply_markup=_clan_kb(
                in_clan,
                is_private=is_private,
                is_leader=is_leader,
                is_open=is_open,
                req_count=req_cnt,
            ),
        )
