from __future__ import annotations

import logging
from collections import Counter

from typing import Dict, Optional, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.database import Database
from bot.keyboards.builders import characters_tabs_kb, format_price_pair, role_detail_kb
from bot.models.heroes import MAX_HERO_LEVEL, list_heroes
from bot.models.roles import ROLES, RoleId, build_role_pool

router = Router(name="characters")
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


def build_roles_list_text() -> str:
    damage_roles = [r for r in ROLES.values() if r.can_deal_damage]
    peaceful_roles = [r for r in ROLES.values() if not r.can_deal_damage]

    lines = [
        f"🎭 <b>XON MAFIA — BARCHA ROLLAR ({len(ROLES)} ta)</b>",
        "",
        "⚔️ <b>Damage beruvchi rollar</b> <i>(Geroy = +% Hujum bonusi)</i>:",
    ]
    for r in damage_roles:
        ammo_note = f" ({r.initial_ammo} o'q)" if r.initial_ammo > 0 else ""
        lines.append(
            f"▪ <b>{r.label}</b> — <i>{r.faction_label}</i>{ammo_note}"
        )

    lines.append("")
    lines.append("🛡️ <b>Tinch / Himoyaviy rollar</b> <i>(Geroy = % Himoya qalqoni)</i>:")
    for r in peaceful_roles:
        lines.append(f"▪ <b>{r.label}</b> — <i>{r.faction_label}</i>")

    lines.append("")
    lines.append("👇 Batafsil ma'lumot uchun pastdagi rol tugmasini bosing:")
    return "\n".join(lines)


def build_role_detail_text(role_id: RoleId) -> str:
    role = ROLES[role_id]
    if role.can_deal_damage:
        hero_mode = (
            "⚔️ <b>2-nishon zarbasi:</b> Asosiy nishoningizni bitta zarbada o'ldirgach, "
            "<b>👑 Buyuk Xon</b> bilan yana bir nishonni tanlab darajasiga qarab "
            "<b>20%–92%</b> kuch bilan zarba berasiz!"
        )
    else:
        hero_mode = (
            "🛡️ <b>Himoya rejimi:</b> Kechasi geroy qalqonini yoqib, kelgan hujumni "
            "geroy darajasiga qarab <b>% ehtimol bilan</b> qaytarasiz!"
        )

    ammo_line = f"🔫 O'qlar soni: <b>{role.initial_ammo} ta</b>\n\n" if role.initial_ammo > 0 else ""

    return (
        f"🎭 <b>{role.label}</b>\n"
        f"<i>{role.faction_label}</i>\n\n"
        f"{ammo_line}{role.description}"
        "\n\n"
        f"🦸 <b>Geroy bilan ishlashi</b>\n"
        f"{hero_mode}"
    )


def build_heroes_catalog_text(
    hero_prices: Optional[Dict[str, Tuple[int, int]]] = None,
) -> str:
    heroes = list_heroes()
    lines = [
        f"🦸 <b>GEROYLAR KATALOGI ({len(heroes)} ta)</b>",
        "<i>Har bir geroy Lv.1 dan Lv.10 gacha ko'tariladi:</i>",
        "",
    ]
    for h in heroes:
        d1, d10 = h.damage_bonus_pct(1), h.damage_bonus_pct(MAX_HERO_LEVEL)
        s1, s10 = h.defense_pct(1, active=True), h.defense_pct(MAX_HERO_LEVEL, active=True)
        c, o = (hero_prices or {}).get(h.id, (h.price_coin, h.price_olmos))
        lines.append(
            f"<b>{h.label}</b> ({h.rarity.label}) — {format_price_pair(c, o)}\n"
            f"   ⚔️ 2-nishon zarbasi: <b>{d1}% ➜ {d10}%</b> | 🛡️ Himoya: <b>{s1}% ➜ {s10}%</b>\n"
            "   ⬆️ Daraja: <i>O'yin o'ynab XP yig'ing yoki 💎 Olmos bilan oshiring</i>"
        )
    lines.append("\n🛒 Sotib olish uchun shaxsiy chatda <code>/shop</code> yozing.")
    return "\n".join(lines)


def build_distribution_text() -> str:
    lines = [
        "📋 <b>O'YINCHILAR SONIGA QARAB ROLLAR TAQSIMOTI</b>",
        "",
    ]
    for count in (4, 5, 6, 7, 8, 10, 12, 16):
        pool = build_role_pool(count)
        cnt = Counter(pool)
        parts = [
            f"{ROLES[rid].emoji}{ROLES[rid].name}" + (f" ×{num}" if num > 1 else "")
            for rid, num in cnt.items()
        ]
        lines.append(f"👥 <b>{count} kishi:</b> " + ", ".join(parts))
    return "\n".join(lines)


@router.message(Command("characters", "roles", "chars"))
async def cmd_characters(message: Message) -> None:
    is_private = message.chat.type == "private"
    await message.answer(
        build_roles_list_text(),
        parse_mode="HTML",
        reply_markup=characters_tabs_kb("roles", show_home=is_private),
    )


@router.callback_query(F.data == "chars:roles")
async def cb_chars_roles(cb: CallbackQuery) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    await _safe_edit(
        cb,
        build_roles_list_text(),
        reply_markup=characters_tabs_kb("roles", show_home=is_private),
    )
    await cb.answer()


@router.callback_query(F.data == "chars:heroes")
async def cb_chars_heroes(cb: CallbackQuery, db: Database) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    hero_prices = await db.get_all_hero_prices()
    await _safe_edit(
        cb,
        build_heroes_catalog_text(hero_prices),
        reply_markup=characters_tabs_kb("heroes", show_home=is_private),
    )
    await cb.answer()


@router.callback_query(F.data == "chars:dist")
async def cb_chars_dist(cb: CallbackQuery) -> None:
    is_private = cb.message is not None and cb.message.chat.type == "private"
    await _safe_edit(
        cb,
        build_distribution_text(),
        reply_markup=characters_tabs_kb("dist", show_home=is_private),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("chars:role:"))
async def cb_chars_role_detail(cb: CallbackQuery) -> None:
    raw_id = (cb.data or "").split(":")[2]
    try:
        role_id = RoleId(raw_id)
    except ValueError:
        await cb.answer("Rol topilmadi.", show_alert=True)
        return
    is_private = cb.message is not None and cb.message.chat.type == "private"
    await _safe_edit(
        cb,
        build_role_detail_text(role_id),
        reply_markup=role_detail_kb(show_home=is_private),
    )
    await cb.answer()
