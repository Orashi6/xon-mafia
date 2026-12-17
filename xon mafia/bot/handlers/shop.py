from __future__ import annotations

import asyncio
import logging

from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from bot.database import Database, OwnedHero
from bot.keyboards.builders import (
    format_price_pair,
    gift_shop_kb,
    hero_detail_kb,
    hero_shop_kb,
    item_shop_kb,
    my_hero_detail_kb,
    my_heroes_kb,
    role_shop_kb,
)
from bot.models.extras import get_gift, list_gifts
from bot.models.heroes import (
    MAX_HERO_LEVEL,
    Hero,
    get_hero,
    get_upgrade_cost,
    get_xp_for_next_level,
    render_xp_bar,
)
from bot.models.items import list_items
from bot.models.roles import ROLES, RoleId

router = Router(name="shop")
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


def _hero_card_text(
    hero: Hero,
    owned: OwnedHero | None,
    coin: int,
    olmos: int,
    price_text: str | None = None,
) -> str:
    lvl = owned.level if owned else 1
    dmg_now = hero.damage_bonus_pct(lvl)
    def_now = hero.defense_pct(lvl, active=True)
    dmg_max = hero.damage_bonus_pct(MAX_HERO_LEVEL)
    def_max = hero.defense_pct(MAX_HERO_LEVEL, active=True)

    status_line = (
        f"✅ <b>Sizda mavjud</b> — Daraja: <b>Lv.{lvl}/{MAX_HERO_LEVEL}</b>"
        + (" (🟢 Faol)" if owned and owned.is_equipped else "")
        if owned
        else f"💰 Narxi: <b>{price_text or hero.price_text}</b>"
    )

    extra_upgrade = ""
    if owned:
        req_xp = get_xp_for_next_level(owned.level)
        cost = get_upgrade_cost(hero, owned.level, current_xp=owned.xp)
        if cost and req_xp is not None:
            c_cost, o_cost = cost
            parts = []
            if c_cost > 0:
                parts.append(f"{c_cost:,} 💵")
            if o_cost > 0:
                parts.append(f"{o_cost:,} 💎")
            next_dmg = hero.damage_bonus_pct(owned.level + 1)
            next_def = hero.defense_pct(owned.level + 1, active=True)
            bar = render_xp_bar(owned.xp, req_xp)
            extra_upgrade = (
                f"\n\n⬆️ <b>Keyingi daraja (Lv.{owned.level + 1})</b>\n"
                f"📊 Tajriba: <code>{bar}</code> <b>{owned.xp}/{req_xp} XP</b>\n"
                f"⚔️ 2-nishon zarbasi: {dmg_now}% ➜ <b>{next_dmg}%</b>\n"
                f"🛡️ Himoya: {def_now}% ➜ <b>{next_def}%</b>\n"
                f"💎 Tez oshirish: <b>{' + '.join(parts)}</b> <i>(yoki o'yin o'ynab XP yig'ing)</i>"
            )
        else:
            extra_upgrade = "\n\n🏆 <b>Maksimal darajaga yetgan (Lv.10)!</b>"

    return (
        f"🦸 <b>{hero.label}</b>  ·  <i>{hero.rarity.label}</i>\n\n"
        f"{hero.description}\n\n"
        f"{status_line}\n\n"
        f"📊 <b>Qobiliyatlar (Lv.{lvl})</b>\n"
        f"⚔️ Hujum rollarda (2-nishon): <b>{dmg_now}%</b> <i>(max: {dmg_max}%)</i>\n"
        f"🛡️ Tinch rollarda himoya: <b>{def_now}%</b> <i>(max: {def_max}%)</i>"
        f"{extra_upgrade}\n\n"
        f"💳 Balans: <b>{coin:,} 💵</b>  ·  <b>{olmos:,} 💎</b>"
    )


async def _hero_shop_view(db: Database, user_id: int):
    user, owned, (p_coin, p_olmos) = await asyncio.gather(
        db.get_user(user_id),
        db.get_owned_hero(user_id, "great_xon"),
        db.get_hero_price("great_xon"),
    )
    assert user is not None
    hero = get_hero("great_xon")
    assert hero is not None
    p_txt = format_price_pair(p_coin, p_olmos)
    text = _hero_card_text(hero, owned, user.xon_coin, user.olmos, price_text=p_txt)
    kb = my_hero_detail_kb(owned) if owned is not None else hero_detail_kb(hero, False, price_text=p_txt)
    return text, kb


async def _my_heroes_view(db: Database, user_id: int):
    return await _hero_shop_view(db, user_id)


async def _item_shop_view(db: Database, user_id: int):
    user, inv, item_prices = await asyncio.gather(
        db.get_user(user_id),
        db.get_user_items(user_id),
        db.get_all_item_prices(),
    )
    assert user is not None
    item_lines = []
    for item in list_items():
        c, o = item_prices.get(item.id, (item.price_coin, item.price_olmos))
        item_lines.append(f"• <b>{item.label}</b> ({format_price_pair(c, o)}) — {item.description}")
    text = (
        "🛒 <b>BUYUMLAR DO'KONI</b>\n\n"
        f"💳 Balans: <b>{user.xon_coin:,} 💵</b>  ·  <b>{user.olmos:,} 💎</b>\n\n"
        "\n".join(item_lines) + "\n\n"
        "<i>Sotib olish uchun buyumni tanlang:</i>"
    )
    return text, item_shop_kb(inv, item_prices=item_prices)


@router.message(Command("shop"))
async def cmd_shop(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text, kb = await _hero_shop_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("heroes"))
async def cmd_heroes(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text, kb = await _my_heroes_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


# ---------------- CALLBACKS ----------------

@router.callback_query(F.data == "menu:hero_shop")
async def cb_hero_shop(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _hero_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("hshop:view:"))
async def cb_hero_view(cb: CallbackQuery, db: Database) -> None:
    hero_id = (cb.data or "").split(":")[2]
    hero = get_hero(hero_id)
    if hero is None:
        await cb.answer("Geroy topilmadi.", show_alert=True)
        return
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    owned = await db.get_owned_hero(cb.from_user.id, hero_id)
    p_coin, p_olmos = await db.get_hero_price(hero_id)
    p_txt = format_price_pair(p_coin, p_olmos)
    await _safe_edit(
        cb,
        _hero_card_text(hero, owned, user.xon_coin, user.olmos, price_text=p_txt),
        reply_markup=hero_detail_kb(hero, owned is not None, price_text=p_txt),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("hshop:buy:"))
async def cb_hero_buy(cb: CallbackQuery, db: Database) -> None:
    hero_id = (cb.data or "").split(":")[2]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.buy_hero(cb.from_user.id, hero_id)
    await cb.answer(msg, show_alert=True)
    if ok:
        owned = await db.get_owned_hero(cb.from_user.id, hero_id)
        user = await db.get_user(cb.from_user.id)
        if owned and user:
            await _safe_edit(
                cb,
                _hero_card_text(owned.hero, owned, user.xon_coin, user.olmos),
                reply_markup=my_hero_detail_kb(owned),
            )


@router.callback_query(F.data == "menu:my_heroes")
async def cb_my_heroes(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _my_heroes_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("myhero:view:"))
async def cb_my_hero_view(cb: CallbackQuery, db: Database) -> None:
    hero_id = (cb.data or "").split(":")[2]
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    owned = await db.get_owned_hero(cb.from_user.id, hero_id)
    if owned is None:
        await cb.answer("Sizda bu geroy yo'q.", show_alert=True)
        return
    await _safe_edit(
        cb,
        _hero_card_text(owned.hero, owned, user.xon_coin, user.olmos),
        reply_markup=my_hero_detail_kb(owned),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("myhero:equip:"))
async def cb_my_hero_equip(cb: CallbackQuery, db: Database) -> None:
    hero_id = (cb.data or "").split(":")[2]
    ok, msg = await db.equip_hero(cb.from_user.id, hero_id)
    await cb.answer(msg, show_alert=not ok)
    user = await db.get_user(cb.from_user.id)
    owned = await db.get_owned_hero(cb.from_user.id, hero_id)
    if owned and user:
        await _safe_edit(
            cb,
            _hero_card_text(owned.hero, owned, user.xon_coin, user.olmos),
            reply_markup=my_hero_detail_kb(owned),
        )


@router.callback_query(F.data == "myhero:unequip")
async def cb_my_hero_unequip(cb: CallbackQuery, db: Database) -> None:
    await db.unequip_hero(cb.from_user.id)
    await cb.answer("🔴 Faol geroy yechildi.")
    text, kb = await _my_heroes_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data.startswith("myhero:upgrade:"))
async def cb_my_hero_upgrade(cb: CallbackQuery, db: Database) -> None:
    hero_id = (cb.data or "").split(":")[2]
    ok, msg = await db.upgrade_hero(cb.from_user.id, hero_id)
    await cb.answer(msg, show_alert=True)
    user = await db.get_user(cb.from_user.id)
    owned = await db.get_owned_hero(cb.from_user.id, hero_id)
    if owned and user:
        await _safe_edit(
            cb,
            _hero_card_text(owned.hero, owned, user.xon_coin, user.olmos),
            reply_markup=my_hero_detail_kb(owned),
        )


@router.callback_query(F.data == "menu:item_shop")
async def cb_item_shop(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _item_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("ishop:buy:"))
async def cb_item_buy(cb: CallbackQuery, db: Database) -> None:
    item_id = (cb.data or "").split(":")[2]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.buy_item(cb.from_user.id, item_id, qty=1)
    await cb.answer(msg, show_alert=not ok)
    text, kb = await _item_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)


# ---------------- ROLE SHOP (BUY SPECIFIC ROLE FOR NEXT GAME) ----------------

async def _role_shop_view(db: Database, user_id: int):
    user, role_prices = await asyncio.gather(
        db.get_user(user_id),
        db.get_all_role_prices(),
    )
    assert user is not None
    queued_line = ""
    if user.queued_role:
        try:
            r_lbl = ROLES[RoleId(user.queued_role)].label
        except ValueError:
            r_lbl = user.queued_role
        queued_line = f"\n✅ <b>Band qilingan rol:</b> {r_lbl} <i>(keyingi o'yinda avtomatik beriladi)</i>\n"

    text = (
        "🎭 <b>ROLLAR DO'KONI</b>\n\n"
        f"💳 Balans: <b>{user.xon_coin:,} 💵</b>  ·  <b>{user.olmos:,} 💎</b>\n"
        f"{queued_line}\n"
        "Keyingi o'yiningizda kafolatlangan maxsus rol olish uchun rolni tanlang.\n"
        "<i>Agar guruhda bu rol o'chirilgan bo'lsa, band saqlanib qoladi va keyingi mos o'yinda beriladi.</i>"
    )
    return text, role_shop_kb(role_prices, queued_role=user.queued_role)


@router.message(Command("roleshop"))
async def cmd_role_shop(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text, kb = await _role_shop_view(db, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:role_shop")
async def cb_role_shop(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _role_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("rshop:buy:"))
async def cb_role_shop_buy(cb: CallbackQuery, db: Database) -> None:
    role_val = (cb.data or "").split(":")[2]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.buy_role(cb.from_user.id, role_val)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    text, kb = await _role_shop_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)


# ---------------- GIFT SHOP (/gifts, /gift) ----------------

async def _gift_shop_view(db: Database, user_id: int, target_id: int | None = None, target_name: str = "", *, show_home: bool = True):
    user, gift_prices = await asyncio.gather(
        db.get_user(user_id),
        db.get_all_gift_prices(),
    )
    assert user is not None
    lines = []
    for g in list_gifts():
        c, o = gift_prices.get(g.id, (g.price_coin, g.price_olmos))
        lines.append(f"• <b>{g.label}</b> ({format_price_pair(c, o)}) — <i>{g.description}</i>")

    if target_id is not None:
        header = f"🎁 <b>{escape(target_name)}</b> ga sovg'a tanlang:"
        footer = "<i>Quyidagi sovg'alardan birini bosing — darhol yuboriladi!</i>"
    else:
        header = "🎁 <b>SOVG'ALAR DO'KONI</b>"
        footer = (
            "<i>Sovg'a yuborish: guruhda xabarga reply qilib <code>/gift</code> yozing "
            "yoki <code>/gift @username</code></i>"
        )

    text = (
        f"{header}\n\n"
        f"💳 Balans: <b>{user.xon_coin:,} 💵</b>  ·  <b>{user.olmos:,} 💎</b>\n\n"
        "\n".join(lines) + "\n\n"
        f"{footer}"
    )
    return text, gift_shop_kb(gift_prices, target_user_id=target_id, show_home=show_home)


@router.message(Command("gifts", "gift"))
async def cmd_gifts(message: Message, command: CommandObject, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    target_id: int | None = None
    target_name = ""

    raw = (command.args or "").strip()
    if message.reply_to_message and message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot:
        tu = message.reply_to_message.from_user
        rec = await db.ensure_user(tu.id, tu.full_name, tu.username)
        target_id = rec.user_id
        target_name = rec.full_name
    elif raw:
        ref = raw.split()[0].lstrip("@")
        found = await (db.get_user(int(ref)) if ref.isdigit() else db.find_user_by_username(ref))
        if found is None:
            await message.answer("❌ Foydalanuvchi bazada topilmadi (reply qiling yoki @username kiriting).")
            return
        target_id = found.user_id
        target_name = found.full_name

    if target_id == message.from_user.id:
        await message.answer("❌ O'zingizga sovg'a yubora olmaysiz.")
        return

    is_private = message.chat.type == "private"
    text, kb = await _gift_shop_view(
        db,
        message.from_user.id,
        target_id=target_id,
        target_name=target_name,
        show_home=is_private,
    )
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "menu:gifts")
async def cb_gift_shop(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _gift_shop_view(db, cb.from_user.id, show_home=True)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("gift:info:"))
async def cb_gift_info(cb: CallbackQuery) -> None:
    gid = (cb.data or "").split(":")[2]
    g = get_gift(gid)
    if g is None:
        await cb.answer("Sovg'a topilmadi.", show_alert=True)
        return
    await cb.answer(
        f"{g.label}: guruhda reply qilib /gift yoki /gift @username orqali yuboring!",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("gift:send:"))
async def cb_gift_send(cb: CallbackQuery, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await cb.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    target_id = int(parts[2])
    gift_id = parts[3]
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.send_gift(cb.from_user.id, target_id, gift_id)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=True)
    if ok and cb.message is not None:
        gift = get_gift(gift_id)
        sender_link = f'<a href="tg://user?id={cb.from_user.id}">{escape(cb.from_user.full_name)}</a>'
        rec = await db.get_user(target_id)
        rec_name = rec.full_name if rec else f"User {target_id}"
        rec_link = f'<a href="tg://user?id={target_id}">{escape(rec_name)}</a>'
        try:
            await cb.message.edit_text(
                "🎁 <b>SOVG'A YUBORILDI!</b>\n\n"
                f"{sender_link} ➜ {rec_link}\n"
                f"Sovg'a: <b>{gift.label if gift else gift_id}</b>",
                parse_mode="HTML",
            )
        except TelegramAPIError:
            pass
        if cb.bot is not None:
            try:
                await cb.bot.send_message(
                    target_id,
                    f"🎁 <b>Yangi sovg'a!</b>\n\n"
                    f"{sender_link} sizga <b>{gift.label if gift else gift_id}</b> sovg'a qildi!",
                    parse_mode="HTML",
                )
            except TelegramAPIError:
                pass
