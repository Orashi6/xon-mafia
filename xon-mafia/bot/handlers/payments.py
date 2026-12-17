from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery

from bot.database import Database
from bot.keyboards.builders import stars_shop_kb

logger = logging.getLogger(__name__)
router = Router(name="payments")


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
            logger.warning("payments _safe_edit edit_text failed (%s): %s", cb.data, exc)
    try:
        if hasattr(cb.message, "answer"):
            await cb.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        elif cb.bot is not None:
            await cb.bot.send_message(cb.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError as exc2:
        logger.warning("payments _safe_edit fallback failed (%s): %s", cb.data, exc2)


async def _build_stars_shop_view(db: Database, user_id: int):
    user = await db.get_user(user_id)
    assert user is not None
    packages = await db.get_star_packages()
    vip_price = await db.get_vip_price()
    vip_line = "👑 VIP faol!" if user.is_vip else f"👑 VIP (30 kun): <b>{vip_price:,} 💎</b>"

    text = (
        "💎 <b>OLMOS VA VIP DO'KONI</b>  ·  <i>⭐ Telegram Stars</i>\n\n"
        f"💳 Balans: <b>{user.olmos:,} 💎</b>  ·  <b>{user.xon_coin:,} 💵</b>\n"
        f"{vip_line}\n\n"
        "▪ 👑 <b>Buyuk Xon</b> — yagona afsonaviy Mifik geroy\n"
        "▪ ⬆️ Buyuk Xonni <b>Lv.6 → Lv.10</b> ga kuchaytirish\n"
        "▪ ⚜️ Super Himoya, 🎭 Aktiv rol va ⚡ 2x Mukofot\n"
        "▪ 👑 <b>VIP</b> — +50% Xon Coin va +5% Geroy kuchayishi"
        "\n\n"
        "<i>Paketni tanlang va Stars bilan darhol oling:</i>"
    )
    return text, stars_shop_kb(packages, vip_price)


@router.message(Command("buy", "stars", "vip"))
async def cmd_buy_olmos(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    if message.chat.type != "private":
        await message.answer("💎 Olmos va VIP sotib olish uchun bot lichkasida <code>/buy</code> yozing.", parse_mode="HTML")
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text, kb = await _build_stars_shop_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:buy_olmos")
async def cb_buy_olmos_menu(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _build_stars_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("stars:buy:"))
async def cb_stars_invoice(cb: CallbackQuery, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await cb.answer("Noto'g'ri paket.", show_alert=True)
        return

    req_olmos = int(parts[2])
    req_stars = int(parts[3])

    # Verify against current admin-configured packages
    packages = await db.get_star_packages()
    matched = next((p for p in packages if p.olmos == req_olmos and p.stars == req_stars), None)
    if matched is None:
        await cb.answer("⚠️ Paket narxi yangilangan, ro'yxatni qayta oching.", show_alert=True)
        return

    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    await cb.answer("⭐ To'lov oynasi yuborilmoqda...")

    if cb.bot is not None:
        await cb.bot.send_invoice(
            chat_id=cb.from_user.id,
            title=f"💎 {matched.olmos:,} Olmos — Xon Mafia",
            description=(
                f"Hisobingizga {matched.olmos:,} ta 💎 Olmos qo'shiladi. "
                "Geroylar, Lv.6-10 upgrade, Super Himoya va VIP uchun ishlating!"
            ),
            payload=f"olmos:{matched.olmos}:{matched.stars}",
            provider_token="",  # Empty string for Telegram Stars (XTR)
            currency="XTR",
            prices=[LabeledPrice(label=f"{matched.olmos:,} Olmos", amount=matched.stars)],
        )


@router.callback_query(F.data == "vip:buy")
async def cb_vip_buy(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.buy_vip(cb.from_user.id, days=30)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    if ok and cb.message is not None:
        text, kb = await _build_stars_shop_view(db, cb.from_user.id)
        await _safe_edit(cb, text, reply_markup=kb)


@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery, db: Database) -> None:
    payload = query.invoice_payload or ""
    if not payload.startswith("olmos:"):
        await query.answer(ok=False, error_message="Noto'g'ri to'lov ma'lumoti.")
        return
    parts = payload.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await query.answer(ok=False, error_message="Noto'g'ri paket.")
        return

    olmos = int(parts[1])
    stars = int(parts[2])
    packages = await db.get_star_packages()
    if not any(p.olmos == olmos and p.stars == stars for p in packages):
        await query.answer(ok=False, error_message="Paket narxi o'zgargan, iltimos qayta tanlang.")
        return

    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(message: Message, db: Database) -> None:
    if message.from_user is None or message.successful_payment is None:
        return
    payment = message.successful_payment
    payload = payment.invoice_payload or ""
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "olmos" or not parts[1].isdigit() or not parts[2].isdigit():
        logger.warning("Unexpected payment payload: %s", payload)
        return

    olmos = int(parts[1])
    stars = int(parts[2])
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    updated = await db.record_star_payment(
        user_id=message.from_user.id,
        olmos=olmos,
        stars=stars,
        charge_id=payment.telegram_payment_charge_id or "",
    )
    bal = updated.olmos if updated else olmos
    await message.answer(
        "🎉 <b>TO'LOV MUVAFFAQIYATLI!</b>\n\n"
        f"💎 Qo'shildi: <b>+{olmos:,} Olmos</b> (⭐ {stars:,} Stars)\n"
        f"💳 Yangi balans: <b>{bal:,} 💎 Olmos</b>",
        parse_mode="HTML",
    )
