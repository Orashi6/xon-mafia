from __future__ import annotations

import asyncio

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.database import Database, OwnedHero
from bot.keyboards.builders import (
    format_price_pair,
    hero_detail_kb,
    hero_shop_kb,
    item_shop_kb,
    my_hero_detail_kb,
    my_heroes_kb,
)
from bot.models.heroes import MAX_HERO_LEVEL, Hero, get_hero, get_upgrade_cost
from bot.models.items import list_items

router = Router(name="shop")


async def _safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> None:
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError:
        pass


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
        cost = get_upgrade_cost(hero, owned.level)
        if cost:
            c_cost, o_cost = cost
            parts = [f"{c_cost:,} 💵"]
            if o_cost > 0:
                parts.append(f"{o_cost:,} 💎")
            next_dmg = hero.damage_bonus_pct(owned.level + 1)
            next_def = hero.defense_pct(owned.level + 1, active=True)
            extra_upgrade = (
                f"\n\n⬆️ <b>Keyingi daraja (Lv.{owned.level + 1}):</b>\n"
                f"• ⚔️ Damage bonusi: +{dmg_now}% ➜ <b>+{next_dmg}%</b>\n"
                f"• 🛡️ Himoya kuchi: {def_now}% ➜ <b>{next_def}%</b>\n"
                f"• Narxi: <b>{' + '.join(parts)}</b>"
            )
        else:
            extra_upgrade = "\n\n🏆 <b>Maksimal darajaga yetgan!</b>"

    return (
        f"🦸 <b>{hero.label}</b> ({hero.rarity.label})\n\n"
        f"📜 {hero.description}\n\n"
        f"{status_line}\n\n"
        f"📊 <b>Qobiliyatlar (Lv.{lvl}):</b>\n"
        f"• ⚔️ Damage rollarda: <b>+{dmg_now}%</b> (Lv.{MAX_HERO_LEVEL}: +{dmg_max}%)\n"
        f"• 🛡️ Tinch rollarda himoya: <b>{def_now}%</b> (Lv.{MAX_HERO_LEVEL}: {def_max}%)"
        f"{extra_upgrade}\n\n"
        f"💳 Balansingiz: <b>{coin:,} 💵</b> | <b>{olmos:,} 💎</b>"
    )


async def _hero_shop_view(db: Database, user_id: int):
    user, owned, hero_prices = await asyncio.gather(
        db.get_user(user_id),
        db.get_user_heroes(user_id),
        db.get_all_hero_prices(),
    )
    assert user is not None
    owned_ids = {h.hero.id for h in owned}
    text = (
        "🦸 <b>GEROYLAR DO'KONI</b>\n\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b> | 💎 Olmos: <b>{user.olmos:,}</b>\n\n"
        "• <b>Damage beruvchi rollar</b> bilan geroyingiz darajasiga qarab <b>+% ko'proq damage</b> beradi.\n"
        "• <b>Tinch / oddiy rollar</b> bilan geroyingiz sizni <b>🛡️ himoya qiladi</b>!\n\n"
        "👇 Batafsil ko'rish uchun geroyni tanlang:"
    )
    return text, hero_shop_kb(owned_ids, hero_prices=hero_prices)


async def _my_heroes_view(db: Database, user_id: int):
    user, owned = await asyncio.gather(
        db.get_user(user_id),
        db.get_user_heroes(user_id),
    )
    assert user is not None
    if not owned:
        text = (
            "⚔️ <b>MENING GEROYLARIM</b>\n\n"
            "Sizda hali geroy yo'q.\n"
            "Do'kondan 💵 Xon Coin yoki 💎 Olmos evaziga ilk geroyingizni sotib oling!"
        )
    else:
        text = (
            f"⚔️ <b>MENING GEROYLARIM ({len(owned)} ta)</b>\n\n"
            f"💵 Xon Coin: <b>{user.xon_coin:,}</b> | 💎 Olmos: <b>{user.olmos:,}</b>\n\n"
            "🟢 — o'yinda faol ishlatiladigan geroy.\n"
            "👇 Tanlash yoki darajasini oshirish uchun geroyni bosing:"
        )
    return text, my_heroes_kb(owned)


async def _item_shop_view(db: Database, user_id: int):
    user, inv, item_prices = await asyncio.gather(
        db.get_user(user_id),
        db.get_user_items(user_id),
        db.get_all_item_prices(),
    )
    assert user is not None
    lines = [
        "🛒 <b>BUYUMLAR DO'KONI</b>",
        "",
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b> | 💎 Olmos: <b>{user.olmos:,}</b>",
        "",
    ]
    for item in list_items():
        c, o = item_prices.get(item.id, (item.price_coin, item.price_olmos))
        lines.append(f"• <b>{item.label}</b> ({format_price_pair(c, o)}) — {item.description}")
    lines.append("\n👇 Sotib olish uchun buyumni bosing:")
    return "\n".join(lines), item_shop_kb(inv, item_prices=item_prices)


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
