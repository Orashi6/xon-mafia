from __future__ import annotations

from html import escape
from typing import List, Optional, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from bot.config import Config
from bot.database import Database
from bot.game.engine import GameManager
from bot.keyboards.builders import (
    back_home_kb,
    exchange_kb,
    leaderboard_kb,
    main_menu_kb,
)
from bot.models.items import get_item

router = Router(name="private")


async def _safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> None:
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError:
        pass


def _home_text(full_name: str, coin: int, olmos: int) -> str:
    return (
        f"🎩 <b>XON MAFIA BOT</b>ga xush kelibsiz, <b>{escape(full_name)}</b>!\n\n"
        f"💵 Xon Coin: <b>{coin:,}</b>\n"
        f"💎 Olmos: <b>{olmos:,}</b>\n\n"
        "⚔️ <b>Geroylar tizimi:</b>\n"
        "• Damage beruvchi rolda (Don, Mafiya, Manyak, Snayper, Kamikadze) — "
        "Geroyingiz darajasiga qarab zarbangiz <b>+%</b> kuchayadi!\n"
        "• Tinch/himoyaviy rolda (Tinch aholi, Doktor, Komissar, Mashuqa, Advokat) — "
        "Geroyingiz sizni <b>🛡️ himoya qiladi</b>!\n\n"
        "👇 Kerakli bo'limni tanlang:"
    )


async def _build_profile_text(db: Database, user_id: int) -> str:
    user = await db.get_user(user_id)
    if user is None:
        return "❌ Profil topilmadi. /start bosing."

    active_hero = await db.get_active_hero(user_id)
    owned_heroes = await db.get_user_heroes(user_id)
    items = await db.get_user_items(user_id)

    if active_hero:
        hero_line = (
            f"🦸 Faol geroy: <b>{active_hero.hero.label}</b> (Lv.{active_hero.level})\n"
            f"   ├ ⚔️ Damage bonusi: <b>+{active_hero.damage_bonus_pct}%</b>\n"
            f"   └ 🛡️ Himoya kuchi: <b>{active_hero.defense_pct(True)}%</b> "
            f"(passiv: {active_hero.defense_pct(False)}%)"
        )
    else:
        hero_line = "🦸 Faol geroy: <i>Tanlanmagan</i>"

    if items:
        inv_parts = []
        for item_id, qty in items.items():
            meta = get_item(item_id)
            if meta:
                inv_parts.append(f"{meta.label} x{qty}")
        inv_line = ", ".join(inv_parts)
    else:
        inv_line = "<i>Bo'sh</i>"

    winrate = (user.wins / user.games_played * 100) if user.games_played > 0 else 0.0

    return (
        f"👤 <b>PROFIL — {escape(user.full_name)}</b>\n"
        f"🆔 ID: <code>{user.user_id}</code>\n\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{user.olmos:,}</b>\n\n"
        f"{hero_line}\n"
        f"📚 Jami geroylar: <b>{len(owned_heroes)}</b> ta\n"
        f"🎒 Buyumlar: {inv_line}\n\n"
        f"📊 <b>Statistika:</b>\n"
        f"• O'yinlar: <b>{user.games_played}</b> | G'alabalar: <b>{user.wins}</b> ({winrate:.1f}%)\n"
        f"• O'ldirishlar: <b>{user.kills}</b>\n"
        f"• Jami berilgan damage: <b>{user.total_damage_dealt:,}</b>\n"
        f"• Geroy to'sgan damage: <b>{user.total_damage_blocked:,}</b>\n"
        f"• 🔥 Kunlik seriya: <b>{user.daily_streak}/7</b>"
    )


def _rules_text() -> str:
    return (
        "📖 <b>XON MAFIA — O'YIN QOIDALARI</b>\n\n"
        "<b>1. O'yinni boshlash:</b>\n"
        "Botni guruhga qo'shing va <code>/game</code> buyrug'ini yozing (kamida 4 ta o'yinchi).\n\n"
        "<b>2. Valyutalar:</b>\n"
        "• 💵 <b>Xon Coin</b> — Botning asosiy puli. O'yinlar, kunlik bonus va almashish orqali topiladi.\n"
        "• 💎 <b>Olmos</b> — Premium valyuta. G'alabalar, 7-kunlik bonus va almashish orqali topiladi.\n\n"
        "<b>3. 🦸 Geroylar mexanikasi:</b>\n"
        "Har bir o'yinchi <b>100 HP</b> bilan boshlaydi.\n"
        "• Agar rolingiz <b>damage beradigan</b> bo'lsa (🎩 Don, 🔫 Mafiya, 🔪 Manyak, 🎯 Snayper, 💣 Kamikadze):\n"
        "  Geroyingiz hujum rejimiga o'tadi va darajasiga (Lv.1–10) qarab zarbangizni <b>foizda (+%)</b> kuchaytiradi!\n"
        "• Agar rolingiz <b>tinch / himoyaviy</b> bo'lsa (👤 Tinch aholi, 🩺 Doktor, 🕵️ Komissar, 💃 Mashuqa, ⚖️ Advokat):\n"
        "  Geroyingiz himoya rejimiga o'tadi — kechasi <b>🛡️ Geroy himoyasini</b> yoqib hujum zarbasini foizda kamaytirasiz va tirik qolasiz!\n\n"
        "<b>4. Foydali buyruqlar:</b>\n"
        "• <code>/profile</code> — Profil\n"
        "• <code>/characters</code> yoki <code>/roles</code> — Barcha rollar va geroylar ro'yxati\n"
        "• <code>/shop</code> — Geroylar do'koni\n"
        "• <code>/heroes</code> — Mening geroylarim\n"
        "• <code>/bonus</code> — Kunlik bonus\n"
        "• <code>/top</code> — Reyting\n"
        "• <code>/money</code> — Balansni ko'rish (yoki reply qilib Xon Coin/Olmos berish)\n"
        "• <code>/give</code> / <code>/send</code> — Guruhda Xon Coin yoki Olmos o'tkazish"
    )


async def _build_leaderboard_text(db: Database, metric: str) -> str:
    titles = {
        "wins": "🏆 ENG KO'P G'ALABA QOZONGANLAR",
        "xon_coin": "💵 ENG BOY O'YINCHILAR (XON COIN)",
        "olmos": "💎 ENG KO'P OLMOS EGALARI",
        "damage": "⚔️ ENG KUCHLI HUJUMCHILAR (DAMAGE)",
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
                val = f"{u.wins} g'alaba ({u.games_played} o'yin)"
            elif metric == "xon_coin":
                val = f"{u.xon_coin:,} 💵"
            elif metric == "olmos":
                val = f"{u.olmos:,} 💎"
            else:
                val = f"{u.total_damage_dealt:,} ⚔️"
            lines.append(f"{icon} <b>{escape(u.full_name)}</b> — {val}")
    return "\n".join(lines)


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    db: Database,
    game_manager: GameManager,
) -> None:
    if message.from_user is None:
        return
    user = await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )

    # Handle deep link from group lobby: /start join_<chat_id>
    args = (command.args or "").strip()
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
            await message.answer(msg, parse_mode="HTML")
            if ok:
                return

    if message.chat.type != "private":
        await message.answer(
            "🎩 Xon Mafia bot ishlamoqda! O'yin boshlash uchun <code>/game</code> yozing.",
            parse_mode="HTML",
        )
        return

    await message.answer(
        _home_text(user.full_name, user.xon_coin, user.olmos),
        parse_mode="HTML",
        reply_markup=main_menu_kb(game_manager.bot_username),
    )


@router.message(Command("profile"))
async def cmd_profile(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    text = await _build_profile_text(db, message.from_user.id)
    kb = back_home_kb() if message.chat.type == "private" else None
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("bonus"))
async def cmd_bonus(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    await db.ensure_user(
        message.from_user.id,
        message.from_user.full_name,
        message.from_user.username,
    )
    _, msg = await db.claim_daily_bonus(message.from_user.id)
    await message.answer(msg, parse_mode="HTML")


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
) -> Optional[Tuple[Optional[str], str, int]]:
    """Parse flexible transfer arguments for /give, /money, /send.

    Returns (target_ref_or_None_for_reply, currency, amount) or None if invalid.
    Supported examples:
      Reply: /give 500 | /give coin 500 | /give 500 coin | /give olmos 5 | /give 5 olmos
      Direct: /give @user 500 | /give @user coin 500 | /give @user 500 olmos | /give 12345 olmos 5
    """
    if not parts:
        return None

    # 1 argument with reply: /give 500 -> xon_coin
    if len(parts) == 1 and has_reply and parts[0].isdigit():
        return None, "xon_coin", int(parts[0])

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
        # Direct: /give @user 500  or  /give 123456 500
        if b.isdigit() and cur_a is None:
            return a, "xon_coin", int(b)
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
    parts: List[str],
    cmd_name: str,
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
    parsed = parse_currency_transfer(parts, has_reply=(replied_user is not None))
    if parsed is None:
        await message.answer(
            f"💸 <b>Xon Coin / Olmos berish formati (/{cmd_name}):</b>\n"
            f"• Xabarga reply qilib:\n"
            f"  <code>/{cmd_name} 500</code> — 500 💵 Xon Coin berish\n"
            f"  <code>/{cmd_name} olmos 5</code> — 5 💎 Olmos berish\n"
            f"• Yoki @username / ID orqali:\n"
            f"  <code>/{cmd_name} @username 500</code>\n"
            f"  <code>/{cmd_name} @username olmos 5</code>",
            parse_mode="HTML",
        )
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

    ok, result_msg = await db.transfer_currency(message.from_user.id, receiver_id, currency, amount)
    if ok:
        label = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
        sender_after = await db.get_user(message.from_user.id)
        rem = (
            f"{sender_after.xon_coin:,} 💵"
            if (sender_after and currency == "xon_coin")
            else f"{sender_after.olmos:,} 💎" if sender_after else ""
        )
        await message.answer(
            f"✅ <b>{escape(message.from_user.full_name)}</b> ➜ <b>{escape(receiver_name)}</b>\n"
            f"💸 O'tkazildi: <b>{amount:,} {label}</b>\n"
            f"💳 Qoldiq balansingiz: <b>{rem}</b>",
            parse_mode="HTML",
        )
    else:
        await message.answer(f"❌ {result_msg}")


@router.message(Command("money"))
async def cmd_money(message: Message, command: CommandObject, db: Database) -> None:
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

    # Check if this is a transfer call (e.g. /money 500 on reply, or /money olmos 5, or /money @u 500)
    if parse_currency_transfer(parts, has_reply=(replied_user is not None)) is not None:
        await _execute_currency_transfer(message, db, parts, cmd_name="money")
        return

    # Otherwise show balance card (target = @username arg, replied user, or caller)
    target = caller
    if len(parts) == 1:
        ref = parts[0].strip().lstrip("@")
        found = await db.get_user(int(ref)) if ref.isdigit() else await db.find_user_by_username(ref)
        if found is None:
            await message.answer("❌ Foydalanuvchi topilmadi.")
            return
        target = found
    elif replied_user is not None and not replied_user.is_bot:
        target = await db.ensure_user(replied_user.id, replied_user.full_name, replied_user.username)

    active_hero = await db.get_active_hero(target.user_id)
    hero_txt = f"\n🦸 Faol geroy: <b>{active_hero.hero.label}</b> (Lv.{active_hero.level})" if active_hero else ""
    await message.answer(
        f"💰 <b>{escape(target.full_name)}</b> hisobi:\n"
        f"💵 Xon Coin: <b>{target.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{target.olmos:,}</b>"
        f"{hero_txt}\n\n"
        "<i>Guruhda pul berish uchun xabarga reply qilib:</i>\n"
        "<code>/give 500</code> yoki <code>/give olmos 5</code>",
        parse_mode="HTML",
    )


@router.message(Command("give", "send"))
async def cmd_give_or_send(message: Message, command: CommandObject, db: Database) -> None:
    """Transfer Xon Coin or Olmos in groups or DM."""
    parts = (command.args or "").split()
    cmd_name = (command.command or "give").lower()
    await _execute_currency_transfer(message, db, parts, cmd_name=cmd_name)


# ---------------- MENU CALLBACKS ----------------

@router.callback_query(F.data == "menu:home")
async def cb_menu_home(cb: CallbackQuery, db: Database, game_manager: GameManager) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    await _safe_edit(
        cb,
        _home_text(user.full_name, user.xon_coin, user.olmos),
        reply_markup=main_menu_kb(game_manager.bot_username),
    )
    await cb.answer()


@router.callback_query(F.data == "menu:profile")
async def cb_menu_profile(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text = await _build_profile_text(db, cb.from_user.id)
    await _safe_edit(cb, text, reply_markup=back_home_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:daily")
async def cb_menu_daily(cb: CallbackQuery, db: Database) -> None:
    await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    ok, msg = await db.claim_daily_bonus(cb.from_user.id)
    await cb.answer(msg if not ok else "🎁 Bonus olindi!", show_alert=True)
    if ok:
        user = await db.get_user(cb.from_user.id)
        assert user is not None
        await _safe_edit(
            cb,
            f"{msg}\n\n💵 Xon Coin: <b>{user.xon_coin:,}</b>\n💎 Olmos: <b>{user.olmos:,}</b>",
            reply_markup=back_home_kb(),
        )


@router.callback_query(F.data == "menu:exchange")
async def cb_menu_exchange(cb: CallbackQuery, db: Database, config: Config) -> None:
    user = await db.ensure_user(cb.from_user.id, cb.from_user.full_name, cb.from_user.username)
    text = (
        "💱 <b>VALYUTA AYIRBOSHLASH</b>\n\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{user.olmos:,}</b>\n\n"
        f"📈 Sotib olish: <b>{config.olmos_buy_price_coin:,} 💵 = 1 💎</b>\n"
        f"📉 Sotish: <b>1 💎 = {config.olmos_sell_price_coin:,} 💵</b>"
    )
    await _safe_edit(
        cb,
        text,
        reply_markup=exchange_kb(config.olmos_buy_price_coin, config.olmos_sell_price_coin),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("ex:"))
async def cb_exchange_action(cb: CallbackQuery, db: Database, config: Config) -> None:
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
    user = await db.get_user(cb.from_user.id)
    if user:
        text = (
            "💱 <b>VALYUTA AYIRBOSHLASH</b>\n\n"
            f"{msg}\n\n"
            f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n"
            f"💎 Olmos: <b>{user.olmos:,}</b>\n\n"
            f"📈 Sotib olish: <b>{config.olmos_buy_price_coin:,} 💵 = 1 💎</b>\n"
            f"📉 Sotish: <b>1 💎 = {config.olmos_sell_price_coin:,} 💵</b>"
        )
        await _safe_edit(
            cb,
            text,
            reply_markup=exchange_kb(config.olmos_buy_price_coin, config.olmos_sell_price_coin),
        )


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
