from __future__ import annotations

import asyncio
import logging
from html import escape
from typing import List, Optional, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

from bot.config import Config
from bot.database import VIP_BADGES, Database
from bot.game.engine import GameManager
from bot.keyboards.builders import (
    back_home_kb,
    exchange_kb,
    leaderboard_kb,
    main_menu_kb,
    profile_kb,
    vip_badge_picker_kb,
)
from bot.models.extras import LEAGUES, get_gift, get_next_league
from bot.models.items import get_item
from bot.models.roles import ROLES, RoleId

router = Router(name="private")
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


def _user_profile_link(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{escape(full_name)}</a>'


async def _active_miniapp_url(db: Database, bot_username: str | None = None) -> Optional[str]:
    if not await db.is_miniapp_enabled():
        return None
    url = await db.get_miniapp_url()
    if not url or not url.startswith("https://"):
        return None
    if bot_username and "bot=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}bot={bot_username}"
    return url


def _home_text(full_name: str, coin: int, olmos: int, welcome_banner: str = "") -> str:
    return (
        "🌑 <b>XON MAFIA</b>\n"
        f"<i>Soya jamiyatiga xush kelibsiz, <b>{escape(full_name)}</b>.</i>"
        f"{welcome_banner}\n\n"
        f"💵 Xon Coin: <b>{coin:,}</b>\n"
        f"💎 Olmos: <b>{olmos:,}</b>"
        "\n\n"
        "<i>Bu shaharda hech kimga ishonma. Bo'limni tanlang:</i>"
    )


async def _build_profile_text(db: Database, user_id: int) -> str:
    user, active_hero, owned_heroes, items, clan, pair, gift_summary = await asyncio.gather(
        db.get_user(user_id),
        db.get_active_hero(user_id),
        db.get_user_heroes(user_id),
        db.get_user_items(user_id),
        db.get_user_clan(user_id),
        db.get_user_pair(user_id),
        db.get_user_gift_summary(user_id),
    )
    if user is None:
        return "❌ Profil topilmadi. <code>/start</code> bosing."

    if active_hero:
        req_xp = active_hero.next_level_xp
        xp_note = f"  ·  📊 {active_hero.xp}/{req_xp} XP" if req_xp is not None else "  ·  🏆 MAX"
        hero_line = (
            f"▪ <b>{active_hero.hero.label}</b> · Lv.{active_hero.level}{xp_note}\n"
            f"    ⚔️ 2-nishon: <b>{active_hero.damage_bonus_pct}%</b>  ·  "
            f"🛡️ Himoya: <b>{active_hero.defense_pct(True)}%</b>"
        )
    else:
        hero_line = "▪ 👑 Buyuk Xon: <i>Sotib olinmagan</i>"

    if items:
        inv_parts = []
        for item_id, qty in items.items():
            meta = get_item(item_id)
            if meta:
                inv_parts.append(f"{meta.label} ×{qty}")
        inv_line = ", ".join(inv_parts)
    else:
        inv_line = "<i>Bo'sh</i>"

    gifts_line = ""
    if gift_summary:
        g_parts = []
        for g_entry in gift_summary[:6]:
            gm_item = get_gift(g_entry["gift_id"])
            if gm_item:
                g_parts.append(f"{gm_item.emoji}×{g_entry['count']}")
        if g_parts:
            gifts_line = f"\n▪ 🎁 Sovg'alar: {' '.join(g_parts)}"

    winrate = (user.wins / user.games_played * 100) if user.games_played > 0 else 0.0
    vip_badge = f" {user.vip_badge}" if user.is_vip else ""
    lg = user.league
    nxt_lg = get_next_league(user.rating)
    lg_prog = f" <i>(keyingi: {nxt_lg.emoji} {nxt_lg.min_rating})</i>" if nxt_lg else " <i>(MAX)</i>"
    meta_lines = [
        f"🆔 ID: <code>{user.user_id}</code>",
        f"🎖️ Liga: <b>{lg.label}</b> · <b>{user.rating} ELO</b>{lg_prog}",
    ]
    if clan:
        meta_lines.append(f"🏰 Klan: <b>[{escape(clan.tag)}] {escape(clan.name)}</b> (Lv.{clan.level})")
    if pair:
        meta_lines.append(f"💍 Para: {_user_profile_link(pair[0], pair[1])}")
    if user.is_vip and user.vip_until:
        meta_lines.append(f"{user.vip_badge} VIP: <b>{user.vip_until[:10]} gacha</b>")
    if user.queued_role:
        try:
            q_lbl = ROLES[RoleId(user.queued_role)].label
        except ValueError:
            q_lbl = user.queued_role
        meta_lines.append(f"🎭 Band rol: <b>{q_lbl}</b>")
    if user.last_words:
        meta_lines.append(f"🪦 So'nggi so'z: <i>«{escape(user.last_words)}»</i>")

    return (
        f"👤 <b>{escape(user.full_name)}{vip_badge}</b>\n"
        + "\n".join(meta_lines)
        + "\n\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{user.olmos:,}</b>"
        "\n\n"
        f"{hero_line}\n"
        f"▪ 🎒 Buyumlar: {inv_line}{gifts_line}\n\n"
        "📊 <b>Statistika</b>\n"
        f"🎮 O'yinlar: <b>{user.games_played}</b>  ·  🏆 G'alaba: <b>{user.wins}</b> ({winrate:.1f}%)\n"
        f"🔪 O'ldirishlar: <b>{user.kills}</b>\n"
        f"⚔️ Zarar: <b>{user.total_damage_dealt:,}</b>  ·  🛡️ To'silgan: <b>{user.total_damage_blocked:,}</b>"
    )


async def _build_role_stats_text(db: Database, user_id: int) -> str:
    rows = await db.get_user_role_stats(user_id)
    if not rows:
        return (
            "📊 <b>ROLLAR STATISTIKASI</b>\n\n"
            "<i>Hali o'yinlar yakunlanmagan — o'yin o'ynaganingizdan so'ng har bir rolingiz bo'yicha "
            "g'alaba foizi va statistikangiz shu yerda ko'rinadi!</i>"
        )
    lines = ["📊 <b>MENING ROLLARIM STATISTIKASI</b>", ""]
    best = max(rows, key=lambda r: (r["wins"], r["wins"] / max(1, r["games_played"])))
    try:
        best_lbl = ROLES[RoleId(best["role_id"])].label
    except ValueError:
        best_lbl = best["role_id"]
    best_wr = best["wins"] / max(1, best["games_played"]) * 100
    lines.append(f"🌟 Eng kuchli rolingiz: <b>{best_lbl}</b> ({best_wr:.0f}% g'alaba)\n")
    for r in rows[:12]:
        try:
            rlbl = ROLES[RoleId(r["role_id"])].label
        except ValueError:
            rlbl = r["role_id"]
        wr = r["wins"] / max(1, r["games_played"]) * 100
        kill_part = f" · 🔪 {r['kills']}" if r["kills"] > 0 else ""
        lines.append(
            f"    ▪ <b>{rlbl}</b> — 🎮 {r['games_played']} · 🏆 {r['wins']} ({wr:.0f}%){kill_part}"
        )
    return "\n".join(lines)


async def _build_my_gifts_text(db: Database, user_id: int) -> str:
    summary, recent = await asyncio.gather(
        db.get_user_gift_summary(user_id),
        db.get_user_recent_gifts(user_id, limit=8),
    )
    if not summary:
        return (
            "🎁 <b>MENING SOVG'ALARIM</b>\n\n"
            "<i>Sizga hali sovg'a yuborilmagan.</i>\n"
            "Guruhda do'stlaringizga reply qilib <code>/gift</code> yozib sovg'a yuborishingiz mumkin!"
        )
    total_cnt = sum(x["count"] for x in summary)
    sum_parts = []
    for item in summary:
        g = get_gift(item["gift_id"])
        if g:
            sum_parts.append(f"{g.label} ×<b>{item['count']}</b>")
    lines = [
        f"🎁 <b>MENING SOVG'ALARIM ({total_cnt} ta)</b>\n",
        "  ·  ".join(sum_parts) + "\n",
        "<b>Oxirgi sovg'alar:</b>",
    ]
    for r in recent:
        g = get_gift(r["gift_id"])
        glbl = g.label if g else r["gift_id"]
        lines.append(f"    • {glbl} — {_user_profile_link(r['sender_id'], r['sender_name'])}")
    return "\n".join(lines)


def _build_leagues_info_text(rating: int) -> str:
    cur = get_next_league(rating)
    lines = [
        "🎖️ <b>REYTING LIGALARI (ELO)</b>\n",
        f"Sizning joriy reytingingiz: <b>{rating} ELO</b>\n",
    ]
    for lg in LEAGUES:
        bonus = (
            f" (+{lg.promo_coin:,} 💵 · +{lg.promo_olmos} 💎)"
            if (lg.promo_coin > 0 or lg.promo_olmos > 0)
            else ""
        )
        mark = "✅ " if rating >= lg.min_rating else "• "
        lines.append(f"{mark}<b>{lg.label}</b> — {lg.min_rating}+ ELO{bonus}")
    if cur is not None:
        lines.append(f"\n⬆️ Keyingi liga (<b>{cur.label}</b>) uchun yana <b>{cur.min_rating - rating} ELO</b> kerak!")
    lines.append("\n<i>G'alaba: +25 ELO (+3/kill) · Mag'lubiyat: -15 ELO (min 800)</i>")
    return "\n".join(lines)


def _rules_text() -> str:
    return (
        "📖 <b>XON MAFIA — QOIDALAR</b>\n\n"
        "<b>1. O'yin boshlash</b>\n"
        "Botni guruhga qo'shing va <code>/game</code> yozing (kamida 4 kishi).\n"
        "Rejimlar: <code>classic</code> · <code>fast</code> · <code>mega</code> · <code>zombi</code> · <code>para</code> · <code>clan</code>\n"
        "🔥 <b>Mega rejim</b> — tinch aholisiz, har bir o'yinchiga maxsus rol beriladi!\n\n"
        "<b>2. G'alaba sharti</b>\n"
        "O'yinda faqat <b>tirik qolgan</b> g'olib jamoa a'zolari g'alaba qozonadi. "
        "O'yin davomida halok bo'lgan o'yinchi g'olib bo'la olmaydi.\n\n"
        "<b>3. Valyutalar va 👑 Buyuk Xon</b>\n"
        "▪ 💎 <b>Olmos (Asosiy valyuta)</b> — g'alabalar, ligalar, sandiqlar, referal va Stars orqali olinadi. Buyuk Xon, Rol do'koni, VIP, Klan va Premium sovg'alar Olmosda!\n"
        "▪ 💵 <b>Xon Coin (Yordamchi)</b> — kundalik himoya/dorixona va kunlik limit doirasida 💎 Olmosga almashtirish uchun.\n"
        "▪ 👑 <b>Buyuk Xon</b> — hujumchi rollarda asosiy o'ldirishdan keyin <b>2-nishonga</b> darajaga qarab faqat geroy % zarbasi beradi; tinch rollarda <b>% himoya</b> qiladi.\n"
        "▪ ⬆️ Geroy darajasini <b>o'yin o'ynab XP yig'ib</b> yoki <b>💎 Olmos</b> evaziga oshirish mumkin.\n\n"
        "<b>4. Asosiy buyruqlar</b>\n"
        "<code>/profile</code> · <code>/characters</code> · <code>/shop</code> · "
        "<code>/heroes</code> · <code>/case</code> · <code>/clan</code> · "
        "<code>/para</code> · <code>/top</code> · <code>/give</code>"
    )


async def _build_leaderboard_text(db: Database, metric: str) -> str:
    period_map = {
        "day1": (1, "📅 TOP 10 — BUGUNGI FAOLLIK"),
        "day7": (7, "📆 TOP 10 — HAFTALIK FAOLLIK"),
        "day30": (30, "🗓 TOP 10 — OYLIK FAOLLIK"),
    }
    if metric in period_map:
        days, title = period_map[metric]
        p_rows = await db.get_period_leaderboard(days=days, limit=10)
        lines = [f"<b>{title}</b>", ""]
        if not p_rows:
            lines.append("<i>Bu davr uchun hali o'yinlar qayd etilmagan.</i>")
        else:
            medals = {1: "🥇", 2: "🥈", 3: "🥉"}
            for idx, r in enumerate(p_rows, start=1):
                icon = medals.get(idx, f"{idx}.")
                lines.append(
                    f"    {icon} <b>{escape(r['full_name'])}</b> — "
                    f"⭐ <b>{r['points']:,}</b> ball  ·  🏆 {r['wins']}  ·  🔪 {r['kills']}"
                )
        return "\n".join(lines)

    titles = {
        "wins": "🏆 TOP 10 — G'ALABALAR",
        "rating": "🎖️ TOP 10 — REYTING LIGALARI (ELO)",
        "xon_coin": "💵 TOP 10 — XON COIN",
        "olmos": "💎 TOP 10 — OLMOS",
        "damage": "⚔️ TOP 10 — ZARAR",
    }
    rows = await db.get_leaderboard(metric=metric, limit=10)
    lines = [f"<b>{titles.get(metric, titles['wins'])}</b>", ""]
    if not rows:
        lines.append("<i>Hozircha ma'lumot yo'q.</i>")
    else:
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for idx, u in enumerate(rows, start=1):
            icon = medals.get(idx, f"{idx}.")
            if metric == "wins":
                val = f"<b>{u.wins}</b> g'alaba <i>({u.games_played} o'yin)</i>"
            elif metric == "rating":
                val = f"{u.league.emoji} <b>{u.rating:,}</b> ELO <i>({u.league.name})</i>"
            elif metric == "xon_coin":
                val = f"<b>{u.xon_coin:,}</b> 💵"
            elif metric == "olmos":
                val = f"<b>{u.olmos:,}</b> 💎"
            else:
                val = f"<b>{u.total_damage_dealt:,}</b> ⚔️"
            lines.append(f"    {icon} <b>{escape(u.full_name)}</b> — {val}")
    return "\n".join(lines)


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if message.from_user is None:
        return
    user, is_new, (w_coin, w_olmos) = await db.ensure_user_with_status(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )

    welcome_note = ""
    if is_new and (w_coin > 0 or w_olmos > 0):
        bonus_parts = []
        if w_coin > 0:
            bonus_parts.append(f"+{w_coin:,} 💵")
        if w_olmos > 0:
            bonus_parts.append(f"+{w_olmos:,} 💎")
        welcome_note = f"\n🎁 <b>Welcome bonus:</b> {' · '.join(bonus_parts)}\n"

    # Handle deep link from group lobby or referral: /start join_<chat_id> | /start ref_<user_id>
    args = (command.args or "").strip()
    if args == "app" and message.chat.type == "private":
        app_url = await _active_miniapp_url(db, game_manager.bot_username)
        if app_url:
            await message.answer(
                "📱 <b>Xon Mafia Mini App</b>\n\nProfil, Vazifalar, Sandiqlar va Do'kon bitta ilovada:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="📱 Mini App ni ochish", web_app=WebAppInfo(url=app_url))]]
                ),
            )
            return
    if args.startswith("ref_") and is_new:
        raw_ref = args[len("ref_"):]
        if raw_ref.isdigit():
            await db.set_referrer(message.from_user.id, int(raw_ref))
    if args.startswith("join_"):
        raw_chat_id = args[len("join_"):]
        try:
            target_chat_id = int(raw_chat_id)
        except ValueError:
            target_chat_id = None
        if target_chat_id is not None:
            ok, msg = await game_manager.join_lobby(
                target_chat_id,
                message.from_user.id,
                message.from_user.full_name,
                message.from_user.username,
            )
            full_msg = f"{msg}{welcome_note}" if welcome_note else msg
            await message.answer(full_msg, parse_mode="HTML")
            if ok:
                return

    if message.chat.type != "private":
        await message.answer(
            "🎩 Xon Mafia tayyor! O'yin boshlash uchun <code>/game</code> yozing.",
            parse_mode="HTML",
        )
        return

    is_adm = (message.from_user.id in config.admin_ids) or await db.is_sub_admin(message.from_user.id)
    mini_url = await _active_miniapp_url(db, game_manager.bot_username)
    await message.answer(
        _home_text(user.full_name, user.xon_coin, user.olmos, welcome_banner=welcome_note),
        parse_mode="HTML",
        reply_markup=main_menu_kb(
            game_manager.bot_username,
            is_admin=is_adm,
            miniapp_url=mini_url,
        ),
    )


@router.message(Command("profile"))
async def cmd_profile(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    u = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text = await _build_profile_text(db, message.from_user.id)
    kb = profile_kb(is_vip=u.is_vip) if message.chat.type == "private" else None
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("rolestats"))
async def cmd_rolestats(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    text = await _build_role_stats_text(db, message.from_user.id)
    kb = back_home_kb() if message.chat.type == "private" else None
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("leagues", "liga"))
async def cmd_leagues(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    u = await db.ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    kb = back_home_kb() if message.chat.type == "private" else None
    await message.answer(_build_leagues_info_text(u.rating), parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "prof:rolestats")
async def cb_prof_rolestats(cb: CallbackQuery, db: Database) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text = await _build_role_stats_text(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=profile_kb(is_vip=user.is_vip))
    await cb.answer()


@router.callback_query(F.data == "prof:gifts")
async def cb_prof_gifts(cb: CallbackQuery, db: Database) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text = await _build_my_gifts_text(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=profile_kb(is_vip=user.is_vip))
    await cb.answer()


@router.callback_query(F.data == "prof:leagues")
async def cb_prof_leagues(cb: CallbackQuery, db: Database) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    await _safe_edit(cb, _build_leagues_info_text(user.rating), reply_markup=profile_kb(is_vip=user.is_vip))
    await cb.answer()


@router.message(Command("lastwords"))
async def cmd_lastwords(message: Message, command: CommandObject, db: Database) -> None:
    if message.from_user is None:
        return
    user = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    raw = (command.args or "").strip()
    if not raw:
        cur = f"<i>«{escape(user.last_words)}»</i>" if user.last_words else "<i>O'rnatilmagan</i>"
        await message.answer(
            "🪦 <b>SO'NGGI SO'Z (/lastwords)</b>\n\n"
            f"Joriy: {cur}\n\n"
            "• O'rnatish: <code>/lastwords Men qaytaman!</code>\n"
            "• O'chirish: <code>/lastwords clear</code>",
            parse_mode="HTML",
        )
        return
    new_val = "" if raw.lower() in ("clear", "del", "off", "tozalash") else raw
    _, msg = await db.set_last_words(message.from_user.id, new_val)
    await message.answer(msg, parse_mode="HTML")


@router.callback_query(F.data == "vip:badges")
async def cb_vip_badges(cb: CallbackQuery, db: Database) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    if not user.is_vip:
        await cb.answer("👑 Maxsus nishon tanlash faqat VIP a'zolar uchun!", show_alert=True)
        return
    await _safe_edit(
        cb,
        f"✨ <b>VIP NISHON TANLASH</b>\n\n"
        f"Hozirgi nishon: <b>{user.vip_badge}</b>\n"
        "<i>Tanlangan nishon lobbi, o'yin ro'yxati va profilingizda ko'rinadi:</i>",
        reply_markup=vip_badge_picker_kb(user.vip_badge),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("vip:setbadge:"))
async def cb_vip_set_badge(cb: CallbackQuery, db: Database) -> None:
    raw_idx = (cb.data or "").split(":")[-1]
    if not raw_idx.isdigit() or not (0 <= int(raw_idx) < len(VIP_BADGES)):
        await cb.answer("❌ Noto'g'ri nishon.", show_alert=True)
        return
    badge = VIP_BADGES[int(raw_idx)]
    ok, msg = await db.set_vip_badge(cb.from_user.id, badge)
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=not ok)
    if ok:
        await _safe_edit(
            cb,
            f"✨ <b>VIP NISHON TANLASH</b>\n\n"
            f"Hozirgi nishon: <b>{badge}</b>\n"
            "<i>Tanlangan nishon lobbi, o'yin ro'yxati va profilingizda ko'rinadi:</i>",
            reply_markup=vip_badge_picker_kb(badge),
        )


@router.message(Command("top"))
async def cmd_top(message: Message, db: Database) -> None:
    text = await _build_leaderboard_text(db, "wins")
    await message.answer(text, parse_mode="HTML", reply_markup=leaderboard_kb("wins"))


@router.message(Command("rules", "help"))
async def cmd_rules(message: Message) -> None:
    kb = back_home_kb() if message.chat.type == "private" else None
    await message.answer(_rules_text(), parse_mode="HTML", reply_markup=kb)


CURRENCY_ALIASES = {
    "coin": "xon_coin",
    "xon": "xon_coin",
    "xon_coin": "xon_coin",
    "xoncoin": "xon_coin",
    "pul": "xon_coin",
    "dollar": "xon_coin",
    "$": "xon_coin",
    "olmos": "olmos",
    "diamond": "olmos",
    "gem": "olmos",
    "gems": "olmos",
    "💎": "olmos",
}


def parse_currency_transfer(
    parts: List[str],
    *,
    has_reply: bool,
    default_currency: str = "xon_coin",
) -> Optional[Tuple[Optional[str], str, int]]:
    """Parse flexible transfer arguments for /give (default: olmos), /money (default: xon_coin), /send.

    Returns (target_ref_or_None_for_reply, currency, amount) or None if invalid.
    Supported examples:
      Reply: /give 5 (olmos) | /money 500 (xon_coin) | /give coin 500 | /money olmos 5
      Direct: /give @user 5 (olmos) | /money @user 500 (xon_coin) | /give @user coin 500
    """
    if not parts:
        return None

    # 1 argument with reply: /give 5 -> olmos, /money 500 -> xon_coin
    if len(parts) == 1 and has_reply and parts[0].isdigit():
        return None, default_currency, int(parts[0])

    # 2 arguments
    if len(parts) == 2:
        a, b = parts[0], parts[1]
        cur_a = CURRENCY_ALIASES.get(a.lower())
        cur_b = CURRENCY_ALIASES.get(b.lower())

        if has_reply:
            if cur_a and b.isdigit():
                return None, cur_a, int(b)
            if cur_b and a.isdigit():
                return None, cur_b, int(a)
        # Direct: /give @user 5 (olmos) or /money @user 500 (xon_coin)
        if b.isdigit() and cur_a is None:
            return a, default_currency, int(b)
        return None

    # 3 arguments: <target> <currency> <amount>  OR  <target> <amount> <currency>
    if len(parts) == 3:
        target_ref, mid, last = parts
        cur_mid = CURRENCY_ALIASES.get(mid.lower())
        cur_last = CURRENCY_ALIASES.get(last.lower())
        if cur_mid and last.isdigit():
            return target_ref, cur_mid, int(last)
        if cur_last and mid.isdigit():
            return target_ref, cur_last, int(mid)

    return None


async def _execute_currency_transfer(
    message: Message,
    db: Database,
    config: Config,
    parts: List[str],
    cmd_name: str,
    *,
    default_currency: str = "xon_coin",
) -> None:
    if message.from_user is None:
        return
    sender = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    if sender.is_banned:
        await message.answer("🚫 Siz bloklangansiz va pul o'tkaza olmaysiz.")
        return

    replied_user = (
        message.reply_to_message.from_user
        if (message.reply_to_message and message.reply_to_message.from_user)
        else None
    )
    parsed = parse_currency_transfer(
        parts,
        has_reply=(replied_user is not None),
        default_currency=default_currency,
    )
    if parsed is None:
        if default_currency == "olmos":
            help_text = (
                f"💎 <b>Olmos berish (/{cmd_name})</b>\n\n"
                f"▪ Reply qilib: <code>/{cmd_name} 5</code>\n"
                f"▪ Username / ID: <code>/{cmd_name} @username 5</code>"
                "\n\n"
                "<i>💵 Xon Coin berish uchun: <code>/money 500</code></i>"
            )
        else:
            help_text = (
                f"💵 <b>Xon Coin berish (/{cmd_name})</b>\n\n"
                f"▪ Reply qilib: <code>/{cmd_name} 500</code>\n"
                f"▪ Username / ID: <code>/{cmd_name} @username 500</code>"
                "\n\n"
                "<i>💎 Olmos berish uchun: <code>/give 5</code></i>"
            )
        await message.answer(help_text, parse_mode="HTML")
        return

    target_ref, currency, amount = parsed
    receiver_id: Optional[int] = None
    receiver_name: str = ""

    if target_ref is None:
        assert replied_user is not None
        if replied_user.is_bot:
            await message.answer("❌ Botga pul o'tkazib bo'lmaydi.")
            return
        rec = await db.ensure_user(replied_user.id, replied_user.full_name, replied_user.username)
        receiver_id = rec.user_id
        receiver_name = rec.full_name
    else:
        clean_ref = target_ref.strip().lstrip("@")
        if clean_ref.isdigit():
            found = await db.get_user(int(clean_ref))
        else:
            found = await db.find_user_by_username(clean_ref)
        if found is not None:
            receiver_id = found.user_id
            receiver_name = found.full_name

    if receiver_id is None:
        await message.answer(
            "❌ Qabul qiluvchi bazada topilmadi (avval botga /start bosishi yoki uning xabariga reply qiling)."
        )
        return

    ok, result_msg = await db.transfer_currency(
        message.from_user.id,
        receiver_id,
        currency,
        amount,
        enforce_limits=(message.from_user.id not in config.admin_ids),
    )
    if ok:
        label = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
        sender_link = _user_profile_link(message.from_user.id, message.from_user.full_name)
        receiver_link = _user_profile_link(receiver_id, receiver_name)
        await message.answer(
            "💸 <b>O'TKAZMA MUVAFFAQIYATLI</b>\n\n"
            f"{sender_link} ➜ {receiver_link}\n"
            f"Miqdor: <b>{amount:,} {label}</b>",
            parse_mode="HTML",
        )
        await db.log_admin_action(
            message.from_user.id,
            f"transfer_{currency}",
            target=str(receiver_id),
            details=f"{amount:,} {label}",
            category="bot",
            chat_id=message.chat.id if message.chat.type != "private" else 0,
        )
    else:
        await message.answer(f"❌ {result_msg}")


@router.message(Command("money"))
async def cmd_money(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    """In groups or DM:
    - /money -> show your own Xon Coin & Olmos balance
    - /money (reply or @username) -> show that user's balance
    - /money <amount> (reply) or /money <@user> <amount> [olmos|coin] -> transfer Xon Coin / Olmos!
    """
    if message.from_user is None:
        return
    caller = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    parts = (command.args or "").split()
    replied_user = (
        message.reply_to_message.from_user
        if (message.reply_to_message and message.reply_to_message.from_user)
        else None
    )

    # Check if this is a transfer call (default: xon_coin -> /money 500, /money @user 500)
    if parse_currency_transfer(parts, has_reply=(replied_user is not None), default_currency="xon_coin") is not None:
        await _execute_currency_transfer(
            message,
            db,
            config,
            parts,
            cmd_name="money",
            default_currency="xon_coin",
        )
        return

    # Never expose user balances in groups; send balance privately to DM instead
    active_hero = await db.get_active_hero(caller.user_id)
    hero_txt = f"\n🦸 Geroy: <b>{active_hero.hero.label}</b> (Lv.{active_hero.level})" if active_hero else ""
    caller_link = _user_profile_link(caller.user_id, caller.full_name)
    balance_text = (
        f"💳 <b>HAMYON</b> · {caller_link}\n\n"
        f"💵 Xon Coin: <b>{caller.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{caller.olmos:,}</b>"
        f"{hero_txt}"
    )

    if message.chat.type != "private":
        sent_dm = False
        if message.bot is not None:
            try:
                await message.bot.send_message(
                    chat_id=caller.user_id,
                    text=balance_text,
                    parse_mode="HTML",
                )
                sent_dm = True
            except TelegramAPIError:
                sent_dm = False
        if sent_dm:
            await message.answer("🔒 Balansingiz shaxsiy xabaringizga yuborildi.")
        else:
            await message.answer(
                "🔒 Balans guruhda ko'rsatilmaydi. Bot lichkasida <code>/money</code> yozing.",
                parse_mode="HTML",
            )
        return

    await message.answer(balance_text, parse_mode="HTML")


@router.message(Command("give", "send"))
async def cmd_give_or_send(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    """Transfer Olmos by default (/give 5, /give @user 5) in groups or DM."""
    parts = (command.args or "").split()
    cmd_name = (command.command or "give").lower()
    await _execute_currency_transfer(
        message,
        db,
        config,
        parts,
        cmd_name=cmd_name,
        default_currency="olmos",
    )


# ---------------- MENU CALLBACKS ----------------

@router.callback_query(F.data == "menu:home")
async def cb_menu_home(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    is_adm = (cb.from_user.id in config.admin_ids) or await db.is_sub_admin(cb.from_user.id)
    mini_url = await _active_miniapp_url(db, game_manager.bot_username)
    await _safe_edit(
        cb,
        _home_text(user.full_name, user.xon_coin, user.olmos),
        reply_markup=main_menu_kb(
            game_manager.bot_username,
            is_admin=is_adm,
            miniapp_url=mini_url,
        ),
    )
    await cb.answer()


@router.message(Command("app"))
async def cmd_open_miniapp(message: Message, db: Database, game_manager: GameManager) -> None:
    if message.chat.type != "private":
        if game_manager.bot_username:
            await message.answer(
                "📱 Mini App ni shaxsiy chatda oching:",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="📱 Mini App", url=f"https://t.me/{game_manager.bot_username}?start=app")]]
                ),
            )
        return
    if not await db.is_miniapp_enabled():
        await message.answer("📴 Mini App hozircha admin tomonidan o'chirilgan.")
        return
    app_url = await _active_miniapp_url(db, game_manager.bot_username)
    if not app_url:
        await message.answer(
            "🔗 Mini App URL hali sozlanmagan.\n"
            "<i>Admin: <code>/miniapp https://sizning-domeningiz/app</code> orqali ulang.</i>",
            parse_mode="HTML",
        )
        return
    await message.answer(
        "📱 <b>XON MAFIA MINI APP</b>\n\nQuyidagi tugma orqali oching:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📱 Mini App ni ochish", web_app=WebAppInfo(url=app_url))]]
        ),
    )


async def _build_top_groups_text(db: Database) -> str:
    overall = await db.get_overall_group_stats(limit=10)
    groups = [g for g in overall["top_groups"] if g["games_count"] > 0]
    lines = [
        "🏘️ <b>ENG FAOL TOP GURUHLAR</b>",
        f"📊 Jami: <b>{overall['total_groups']:,}</b> guruh · "
        f"Faol: <b>{overall['active_groups']:,}</b> · "
        f"O'yinlar: <b>{overall['total_games']:,}</b> · "
        f"VIP: <b>{overall['vip_groups']:,}</b>",
        "",
    ]
    if not groups:
        lines.append("<i>Hozircha faol guruhlar reytingi bo'sh. Guruhda <code>/game</code> o'ynang!</i>")
    else:
        for idx, g in enumerate(groups, start=1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
            vip_tag = " 👑 VIP" if g["is_vip"] else ""
            lines.append(
                f"{medal} <b>{escape(g['title'])}</b>{vip_tag} — 🎮 <b>{g['games_count']}</b> o'yin · 👥 {g['members_count']}"
            )
    lines.append("\n<i>💡 Yangi guruhga botni qo'shib 1-o'yinni tugatsangiz +10 💎 Olmos olasiz!</i>")
    return "\n".join(lines)


@router.message(Command("topgroups"))
async def cmd_top_groups(message: Message, db: Database) -> None:
    await message.answer(await _build_top_groups_text(db), parse_mode="HTML")


@router.callback_query(F.data == "menu:topgroups")
async def cb_menu_top_groups(cb: CallbackQuery, db: Database) -> None:
    await _safe_edit(cb, await _build_top_groups_text(db), reply_markup=back_home_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:profile")
async def cb_menu_profile(cb: CallbackQuery, db: Database) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text = await _build_profile_text(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=profile_kb(is_vip=user.is_vip))
    await cb.answer()


async def _render_exchange_view(db: Database, user_id: int, notice: str = ""):
    user, (buy_price, sell_price), daily_limit, used_today, sell_enabled = await asyncio.gather(
        db.get_user(user_id),
        db.get_exchange_rates(),
        db.get_exchange_daily_limit(),
        db.get_user_daily_exchanged_olmos(user_id),
        db.is_olmos_sell_enabled(),
    )
    assert user is not None
    rem_line = (
        f"⏳ Kunlik limit: <b>{used_today:,} / {daily_limit:,} 💎</b> (qolgan: <b>{max(0, daily_limit - used_today):,} 💎</b>)"
        if daily_limit > 0
        else "⏳ Kunlik limit: <b>♾️ Cheksiz</b>"
    )
    sell_line = (
        f"\n📉 Sotish: <b>1 💎 = {sell_price:,} 💵</b>"
        if sell_enabled
        else "\n🔒 <i>💎 Olmos — asosiy valyuta (Coin'ga sotilmaydi)</i>"
    )
    notice_block = f"{notice}\n\n" if notice else ""
    text = (
        "💱 <b>VALYUTA AYIRBOSHLASH</b>\n\n"
        f"{notice_block}"
        f"💎 Olmos: <b>{user.olmos:,}</b>\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n\n"
        f"📈 Kurs: <b>{buy_price:,} 💵 Xon Coin = 1 💎 Olmos</b>\n"
        f"{rem_line}{sell_line}"
    )
    return text, exchange_kb(buy_price, sell_price, sell_enabled=sell_enabled)


@router.callback_query(F.data == "menu:exchange")
async def cb_menu_exchange(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text, kb = await _render_exchange_view(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("ex:"))
async def cb_exchange_action(cb: CallbackQuery, db: Database) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await cb.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    direction, qty = parts[1], int(parts[2])
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)

    if direction == "c2o":
        ok, msg = await db.exchange_coin_to_olmos(cb.from_user.id, qty)
    elif direction == "o2c":
        ok, msg = await db.exchange_olmos_to_coin(cb.from_user.id, qty)
    else:
        ok, msg = False, "Noma'lum amal."

    await cb.answer(msg, show_alert=not ok)
    text, kb = await _render_exchange_view(db, cb.from_user.id, notice=msg)
    await _safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data.startswith("menu:top:"))
async def cb_menu_top(cb: CallbackQuery, db: Database) -> None:
    metric = (cb.data or "menu:top:wins").split(":")[2]
    text = await _build_leaderboard_text(db, metric)
    await _safe_edit(cb, text, reply_markup=leaderboard_kb(metric))
    await cb.answer()


@router.callback_query(F.data == "menu:rules")
async def cb_menu_rules(cb: CallbackQuery) -> None:
    await _safe_edit(cb, _rules_text(), reply_markup=back_home_kb())
    await cb.answer()


@router.callback_query(F.data.startswith("sub:check:"))
async def cb_check_subscription(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    from bot.keyboards.builders import force_sub_kb
    from bot.middlewares.force_sub import build_force_sub_text, get_missing_channels

    if cb.bot is None:
        await cb.answer()
        return
    missing = await get_missing_channels(cb.bot, db, cb.from_user.id, force_refresh=True)
    pending = (cb.data or "sub:check:")[len("sub:check:"):]
    if missing:
        await cb.answer("❌ Hali barcha kanallarga obuna bo'lmadingiz!", show_alert=True)
        await _safe_edit(
            cb,
            build_force_sub_text(),
            reply_markup=force_sub_kb(missing, pending_payload=pending),
        )
        return

    user, _, _ = await db.ensure_user_with_status(
        cb.from_user.id,
        cb.from_user.full_name,
        cb.from_user.username,
    )
    await cb.answer("✅ Obuna tasdiqlandi!")

    if pending.startswith("join_"):
        raw_chat_id = pending[len("join_"):]
        try:
            target_chat_id = int(raw_chat_id)
        except ValueError:
            target_chat_id = None
        if target_chat_id is not None:
            ok, msg = await game_manager.join_lobby(
                target_chat_id,
                cb.from_user.id,
                cb.from_user.full_name,
                cb.from_user.username,
            )
            await _safe_edit(cb, msg)
            if ok:
                return

    await _safe_edit(
        cb,
        _home_text(user.full_name, user.xon_coin, user.olmos),
        reply_markup=main_menu_kb(
            game_manager.bot_username,
            is_admin=(cb.from_user.id in config.admin_ids),
        ),
    )
