from __future__ import annotations

import logging
from urllib.parse import quote

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database import (
    GROUP_REF_REWARD_OLMOS,
    NORMAL_CASE_PRICE_COIN,
    OLMOS_CASE_PRICE_OLMOS,
    REF_MILESTONE_GAMES,
    REF_MILESTONE_OLMOS,
    REFERRAL_REWARD_COIN,
    REFERRAL_REWARD_OLMOS,
    Database,
)
from bot.game.engine import GameManager
from bot.keyboards.builders import back_home_kb, cases_kb, referral_kb

router = Router(name="extras")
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
            logger.warning("_safe_edit edit_text failed (%s), falling back to send: %s", cb.data, exc)
    try:
        if hasattr(cb.message, "answer"):
            await cb.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        elif cb.bot is not None:
            await cb.bot.send_message(cb.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError as exc2:
        logger.warning("_safe_edit fallback send failed (%s): %s", cb.data, exc2)


# ---------------- CASES (SANDIQLAR) ----------------

async def _cases_view(db: Database, user_id: int):
    user = await db.get_user(user_id)
    assert user is not None
    normal_price, olmos_price = await db.get_case_prices()
    text = (
        "📦 <b>SANDIQLAR</b>\n\n"
        f"💳 Balans: <b>{user.xon_coin:,} 💵</b>  ·  <b>{user.olmos:,} 💎</b>\n\n"
        f"📦 <b>Oddiy sandiq</b> — <b>{normal_price:,} 💵</b>\n"
        "<i>Xon Coin, buyumlar, Olmos yoki noyob 👑 Buyuk Xon</i>"
        "\n\n"
        f"💎 <b>Olmos sandig'i</b> — <b>{olmos_price:,} 💎</b>\n"
        "<i>Super Himoya, 2x Mukofot, 80 💎 Jackpot yoki 👑 Buyuk Xon!</i>"
    )
    return text, cases_kb(normal_price, olmos_price)


@router.message(Command("case", "cases"))
async def cmd_cases(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    if message.chat.type != "private":
        await message.answer("📦 Sandiq ochish uchun bot lichkasida <code>/case</code> yozing.", parse_mode="HTML")
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    text, kb = await _cases_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:cases")
async def cb_menu_cases(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _cases_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("case:open:"))
async def cb_open_case(cb: CallbackQuery, db: Database) -> None:
    case_type = (cb.data or "case:open:normal").split(":")[2]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, result_msg = await db.open_case(cb.from_user.id, case_type)
    if not ok:
        await cb.answer(result_msg, show_alert=True)
        return

    user = await db.get_user(cb.from_user.id)
    bal_line = (
        f"\n\n💳 Balansingiz: <b>{user.xon_coin:,} 💵</b> · <b>{user.olmos:,} 💎</b>"
        if user
        else ""
    )
    normal_price, olmos_price = await db.get_case_prices()
    await cb.answer("🎉 Sandiq ochildi!")
    await _safe_edit(
        cb,
        result_msg + bal_line,
        reply_markup=cases_kb(normal_price, olmos_price),
    )


# ---------------- PROMOCODES ----------------

@router.message(Command("promo"))
async def cmd_promo(message: Message, command: CommandObject, db: Database) -> None:
    if message.from_user is None:
        return
    user = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    if user.is_banned:
        await message.answer("🚫 Siz bloklangansiz.")
        return

    code = (command.args or "").strip()
    if not code:
        await message.answer(
            "🏷️ <b>PROMOKOD</b>\n\n"
            "Faollashtirish: <code>/promo KOD</code>\n"
            "Misol: <code>/promo XON2026</code>",
            parse_mode="HTML",
        )
        return

    _, msg = await db.redeem_promo(message.from_user.id, code)
    await message.answer(msg, parse_mode="HTML")


@router.callback_query(F.data == "menu:promo")
async def cb_menu_promo(cb: CallbackQuery) -> None:
    await _safe_edit(
        cb,
        "🏷️ <b>PROMOKOD</b>\n\n"
        "Promokodingiz bo'lsa quyidagicha yuboring:\n"
        "<code>/promo KOD</code>",
        reply_markup=back_home_kb(),
    )
    await cb.answer()


# ---------------- REFERRALS ----------------

async def _referral_view(db: Database, user_id: int, bot_username: str | None):
    total_inv, rewarded = await db.get_referral_stats(user_id)
    link = (
        f"https://t.me/{bot_username}?start=ref_{user_id}"
        if bot_username
        else f"/start ref_{user_id}"
    )
    share_url = (
        "https://t.me/share/url?url="
        + quote(link, safe="")
        + "&text="
        + quote("🎩 Xon Mafia o'yiniga qo'shil! Geroylar, Olmos va qiziqarli rollar bor:", safe="")
        if bot_username
        else None
    )
    text = (
        "🤝 <b>DO'ST TAKLIF QILISH VA GURUH BONUSI</b>\n\n"
        "• Do'stingiz 1-o'yinni yakunlasa: "
        f"<b>+{REFERRAL_REWARD_COIN:,} 💵</b> · <b>+{REFERRAL_REWARD_OLMOS} 💎</b>\n"
        f"• Do'stingiz {REF_MILESTONE_GAMES}-o'yinini yakunlasa: ikkalangizga <b>+{REF_MILESTONE_OLMOS} 💎 Olmos</b>!\n"
        f"• Botni yangi guruhga qo'shib 1-o'yin yakunlansa: <b>+{GROUP_REF_REWARD_OLMOS} 💎 Olmos</b>!\n\n"
        f"👥 Taklif qilinganlar: <b>{total_inv}</b>  ·  ✅ Mukofotlanganlar: <b>{rewarded}</b>\n\n"
        f"🔗 Havolangiz:\n<code>{link}</code>"
    )
    return text, referral_kb(share_url)


async def _quests_view(db: Database, user_id: int):
    quests = await db.get_daily_quests(user_id)
    lines = ["🎯 <b>KUNLIK VAZIFALAR</b>", ""]
    rows_kb = []
    for q in quests:
        status = "✅ Olingan" if q["claimed"] else ("🎁 Tayyor!" if q["completed"] else f"⏳ {q['progress']}/{q['target']}")
        lines.append(
            f"• <b>{q['title']}</b> — {status}\n"
            f"  <i>Mukofot: +{q['coin']:,} 💵 + +{q['olmos']} 💎</i>"
        )
        if q["completed"] and not q["claimed"]:
            rows_kb.append([InlineKeyboardButton(text=f"🎁 Olish: {q['title'][:24]}", callback_data=f"quest:claim:{q['id']}")])
    rows_kb.append([InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows_kb)


@router.message(Command("quests", "quest", "vazifa"))
async def cmd_quests(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    text, kb = await _quests_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:quests")
async def cb_menu_quests(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _quests_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("quest:claim:"))
async def cb_claim_quest(cb: CallbackQuery, db: Database) -> None:
    qid = (cb.data or "").split(":")[-1]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.claim_daily_quest(cb.from_user.id, qid)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    if ok:
        text, kb = await _quests_view(db, cb.from_user.id)
        await _safe_edit(cb, text, reply_markup=kb)


@router.message(Command("ref", "referral"))
async def cmd_referral(message: Message, db: Database, game_manager: GameManager) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    text, kb = await _referral_view(db, message.from_user.id, game_manager.bot_username)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:ref")
async def cb_menu_ref(cb: CallbackQuery, db: Database, game_manager: GameManager) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _referral_view(db, cb.from_user.id, game_manager.bot_username)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()
