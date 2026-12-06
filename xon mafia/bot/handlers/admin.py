from __future__ import annotations

from html import escape
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from bot.config import Config
from bot.database import Database, UserProfile
from bot.game.engine import GameManager
from bot.keyboards.builders import (
    admin_grant_hero_kb,
    admin_home_kb,
    admin_user_manage_kb,
    admin_users_kb,
    admin_welcome_kb,
)
from bot.models.heroes import list_heroes
from bot.models.items import get_item

router = Router(name="admin")

USERS_PER_PAGE = 8


def _is_admin_id(user_id: int, config: Config) -> bool:
    return user_id in config.admin_ids


def _is_admin(message: Message, config: Config) -> bool:
    return message.from_user is not None and _is_admin_id(message.from_user.id, config)


async def _safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> None:
    if cb.message is None:
        return
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError:
        pass


async def _resolve_target_user(
    message: Message,
    db: Database,
    ref: Optional[str] = None,
) -> Optional[UserProfile]:
    """Resolve target user from reply_to_message, numeric user_id, @username, or name search."""
    if ref:
        clean = ref.strip().lstrip("@")
        if clean.isdigit():
            return await db.get_user(int(clean))
        found = await db.find_user_by_username(clean)
        if found:
            return found
        matches = await db.search_users(clean, limit=1)
        return matches[0] if matches else None

    if message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        return await db.ensure_user(tu.id, tu.full_name, tu.username)

    return None


async def _build_admin_home_text(db: Database, game_manager: GameManager) -> str:
    stats = await db.get_bot_stats()
    w_coin, w_olmos = await db.get_welcome_bonus()
    return (
        "🛠️ <b>ADMIN PANEL</b>\n\n"
        f"🗄️ Baza: <b>{db.backend_label}</b>\n"
        f"👥 Foydalanuvchilar: <b>{stats['total_users']:,}</b> (🚫 {stats['banned_users']})\n"
        f"💵 Xon Coin: <b>{stats['total_coin']:,}</b> | 💎 Olmos: <b>{stats['total_olmos']:,}</b>\n"
        f"🎁 Welcome bonus: <b>{w_coin:,} 💵</b> + <b>{w_olmos:,} 💎</b>\n"
        f"🎮 Faol o'yinlar: <b>{len(game_manager.games)}</b>\n\n"
        "<b>Buyruqlar:</b>\n"
        "• <code>/user &lt;id|@user&gt;</code> — Profil boshqaruvi\n"
        "• <code>/set_welcome &lt;coin&gt; &lt;olmos&gt;</code> — Welcome bonus\n"
        "• <code>/give_coin</code> | <code>/give_olmos</code> | <code>/give_hero</code>\n"
        "• <code>/ban</code> | <code>/unban</code>"
    )


async def _build_welcome_text(db: Database) -> str:
    w_coin, w_olmos = await db.get_welcome_bonus()
    return (
        "🎁 <b>WELCOME BONUS SOZLAMALARI</b>\n\n"
        "Botga ilk bor kirgan yangi foydalanuvchiga beriladi:\n\n"
        f"💵 Xon Coin: <b>{w_coin:,}</b>\n"
        f"💎 Olmos: <b>{w_olmos:,}</b>\n\n"
        "Aniq qiymat berish: <code>/set_welcome &lt;coin&gt; &lt;olmos&gt;</code>"
    )


async def _build_admin_stats_text(db: Database, game_manager: GameManager) -> str:
    stats = await db.get_bot_stats()
    top_wins = await db.get_leaderboard("wins", limit=3)
    top_coin = await db.get_leaderboard("xon_coin", limit=3)

    wins_lines = [
        f"  {i}. {escape(u.full_name)} — {u.wins} g'alaba"
        for i, u in enumerate(top_wins, start=1)
    ] or ["  <i>Hali yo'q</i>"]
    coin_lines = [
        f"  {i}. {escape(u.full_name)} — {u.xon_coin:,} 💵"
        for i, u in enumerate(top_coin, start=1)
    ] or ["  <i>Hali yo'q</i>"]

    return (
        "📊 <b>BOTNING BATAFSIL STATISTIKASI</b>\n\n"
        f"🗄️ Baza: <b>{db.backend_label}</b>\n"
        f"👥 Jami foydalanuvchilar: <b>{stats['total_users']:,}</b>\n"
        f"🚫 Bloklanganlar: <b>{stats['banned_users']:,}</b>\n"
        f"🎮 Hozir faol o'yinlar: <b>{len(game_manager.games)}</b>\n\n"
        f"💰 <b>Iqtisodiyot:</b>\n"
        f"• Jami 💵 Xon Coin: <b>{stats['total_coin']:,}</b>\n"
        f"• Jami 💎 Olmos: <b>{stats['total_olmos']:,}</b>\n"
        f"• Jami geroylar: <b>{stats['total_heroes_owned']:,}</b>\n"
        f"• Jami buyumlar: <b>{stats['total_items_owned']:,}</b>\n"
        f"• Tranzaksiyalar soni: <b>{stats['total_transactions']:,}</b>\n\n"
        f"⚔️ <b>O'yin ko'rsatkichlari:</b>\n"
        f"• Jami ishtiroklar: <b>{stats['total_player_games']:,}</b>\n"
        f"• Jami g'alabalar: <b>{stats['total_wins']:,}</b>\n"
        f"• Jami o'ldirishlar: <b>{stats['total_kills']:,}</b>\n"
        f"• Jami berilgan damage: <b>{stats['total_damage_dealt']:,}</b>\n\n"
        "🏆 <b>Top g'oliblar:</b>\n" + "\n".join(wins_lines) + "\n\n"
        "💵 <b>Eng boy o'yinchilar:</b>\n" + "\n".join(coin_lines)
    )


async def _build_admin_user_text(db: Database, user_id: int) -> Optional[str]:
    user = await db.get_user(user_id)
    if user is None:
        return None
    heroes = await db.get_user_heroes(user_id)
    items = await db.get_user_items(user_id)
    txs = await db.get_recent_transactions(user_id, limit=5)

    uname = f"@{escape(user.username)}" if user.username else "<i>yo'q</i>"
    status = "🚫 BLOKLANGAN" if user.is_banned else "🟢 Faol"

    if heroes:
        hero_lines = [
            f"{'🟢 ' if h.is_equipped else '• '}{h.hero.label} (Lv.{h.level}, ⚔️+{h.damage_bonus_pct}% / 🛡️{h.defense_pct(True)}%)"
            for h in heroes
        ]
        heroes_block = "\n".join(hero_lines)
    else:
        heroes_block = "<i>Geroylari yo'q</i>"

    if items:
        inv_parts = []
        for iid, qty in items.items():
            meta = get_item(iid)
            inv_parts.append(f"{meta.label if meta else iid} x{qty}")
        inv_text = ", ".join(inv_parts)
    else:
        inv_text = "<i>Bo'sh</i>"

    if txs:
        tx_lines = []
        for t in txs:
            cur_icon = "💵" if t["currency"] == "xon_coin" else "💎"
            tx_lines.append(f"  • {int(t['amount']):+,} {cur_icon} ({escape(str(t['reason']))})")
        tx_block = "\n".join(tx_lines)
    else:
        tx_block = "  <i>Tranzaksiya yo'q</i>"

    return (
        f"👤 <b>USER BOSHQARUVI — {escape(user.full_name)}</b>\n"
        f"🆔 ID: <code>{user.user_id}</code> | {uname}\n"
        f"📌 Holat: <b>{status}</b>\n\n"
        f"💵 Xon Coin: <b>{user.xon_coin:,}</b>\n"
        f"💎 Olmos: <b>{user.olmos:,}</b>\n\n"
        f"🦸 <b>Geroylari ({len(heroes)}):</b>\n{heroes_block}\n\n"
        f"🎒 Buyumlar: {inv_text}\n\n"
        f"📊 O'yinlar: <b>{user.games_played}</b> | G'alaba: <b>{user.wins}</b> | "
        f"Kill: <b>{user.kills}</b> | Damage: <b>{user.total_damage_dealt:,}</b>\n\n"
        f"🧾 <b>Oxirgi tranzaksiyalar:</b>\n{tx_block}"
    )


# ---------------- ADMIN COMMANDS ----------------

@router.message(Command("admin"))
async def cmd_admin(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if message.from_user is None:
        return
    if not _is_admin(message, config):
        if message.chat.type == "private":
            await message.answer(
                "🔒 <b>Admin huquqi yo'q.</b>\n\n"
                f"🆔 Sizning Telegram ID: <code>{message.from_user.id}</code>\n"
                f"Admin bo'lish uchun Render / <code>.env</code> sozlamasiga:\n"
                f"<code>ADMIN_IDS={message.from_user.id}</code> deb kiriting.",
                parse_mode="HTML",
            )
        return
    text = await _build_admin_home_text(db, game_manager)
    await message.answer(text, parse_mode="HTML", reply_markup=admin_home_kb())


@router.message(Command("user"))
async def cmd_admin_user(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    query = (command.args or "").strip() or None
    target = await _resolve_target_user(message, db, query)
    if target is None:
        await message.answer(
            "❌ Foydalanuvchi topilmadi.\nFormat: <code>/user &lt;user_id|@username|ism&gt;</code> "
            "yoki xabarga reply qiling.",
            parse_mode="HTML",
        )
        return

    text = await _build_admin_user_text(db, target.user_id)
    active = await db.get_active_hero(target.user_id)
    assert text is not None
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=admin_user_manage_kb(target, has_active_hero=(active is not None)),
    )


@router.message(Command("give_coin"))
async def cmd_give_coin(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    ref: Optional[str] = None
    amount_raw: Optional[str] = None
    if len(parts) == 1 and message.reply_to_message:
        amount_raw = parts[0]
    elif len(parts) == 2:
        ref, amount_raw = parts[0], parts[1]
    else:
        await message.answer(
            "Format: <code>/give_coin &lt;user_id|@username&gt; &lt;miqdor&gt;</code> "
            "yoki reply: <code>/give_coin &lt;miqdor&gt;</code>",
            parse_mode="HTML",
        )
        return

    try:
        amount = int(amount_raw)
    except (TypeError, ValueError):
        await message.answer("❌ Miqdor butun son bo'lishi kerak.")
        return

    target = await _resolve_target_user(message, db, ref)
    if target is None:
        await message.answer("❌ Foydalanuvchi bazada topilmadi.")
        return

    updated = await db.add_balance(target.user_id, coin=amount, reason=f"admin:{message.from_user.id}")
    assert updated is not None
    await message.answer(
        f"✅ <b>{escape(updated.full_name)}</b> (<code>{updated.user_id}</code>) hisobiga "
        f"<b>{amount:+,} 💵 Xon Coin</b> o'zgartirildi.\n"
        f"Yangi balans: <b>{updated.xon_coin:,} 💵</b>",
        parse_mode="HTML",
    )


@router.message(Command("give_olmos"))
async def cmd_give_olmos(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    ref: Optional[str] = None
    amount_raw: Optional[str] = None
    if len(parts) == 1 and message.reply_to_message:
        amount_raw = parts[0]
    elif len(parts) == 2:
        ref, amount_raw = parts[0], parts[1]
    else:
        await message.answer(
            "Format: <code>/give_olmos &lt;user_id|@username&gt; &lt;miqdor&gt;</code> "
            "yoki reply: <code>/give_olmos &lt;miqdor&gt;</code>",
            parse_mode="HTML",
        )
        return

    try:
        amount = int(amount_raw)
    except (TypeError, ValueError):
        await message.answer("❌ Miqdor butun son bo'lishi kerak.")
        return

    target = await _resolve_target_user(message, db, ref)
    if target is None:
        await message.answer("❌ Foydalanuvchi bazada topilmadi.")
        return

    updated = await db.add_balance(target.user_id, olmos=amount, reason=f"admin:{message.from_user.id}")
    assert updated is not None
    await message.answer(
        f"✅ <b>{escape(updated.full_name)}</b> (<code>{updated.user_id}</code>) hisobiga "
        f"<b>{amount:+,} 💎 Olmos</b> o'zgartirildi.\n"
        f"Yangi balans: <b>{updated.olmos:,} 💎</b>",
        parse_mode="HTML",
    )


@router.message(Command("set_coin"))
async def cmd_set_coin(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    ref = None
    if len(parts) == 1 and message.reply_to_message:
        amount_raw = parts[0]
    elif len(parts) == 2:
        ref, amount_raw = parts[0], parts[1]
    else:
        await message.answer("Format: <code>/set_coin &lt;user_id|@username&gt; &lt;miqdor&gt;</code>", parse_mode="HTML")
        return

    if not amount_raw.isdigit():
        await message.answer("❌ Miqdor 0 yoki musbat son bo'lishi kerak.")
        return
    target = await _resolve_target_user(message, db, ref)
    if target is None:
        await message.answer("❌ Foydalanuvchi topilmadi.")
        return
    updated = await db.set_balance(target.user_id, coin=int(amount_raw), reason=f"admin_set:{message.from_user.id}")
    assert updated is not None
    await message.answer(
        f"✅ <b>{escape(updated.full_name)}</b> balansi <b>{updated.xon_coin:,} 💵 Xon Coin</b> etib belgilandi.",
        parse_mode="HTML",
    )


@router.message(Command("set_olmos"))
async def cmd_set_olmos(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    ref = None
    if len(parts) == 1 and message.reply_to_message:
        amount_raw = parts[0]
    elif len(parts) == 2:
        ref, amount_raw = parts[0], parts[1]
    else:
        await message.answer("Format: <code>/set_olmos &lt;user_id|@username&gt; &lt;miqdor&gt;</code>", parse_mode="HTML")
        return

    if not amount_raw.isdigit():
        await message.answer("❌ Miqdor 0 yoki musbat son bo'lishi kerak.")
        return
    target = await _resolve_target_user(message, db, ref)
    if target is None:
        await message.answer("❌ Foydalanuvchi topilmadi.")
        return
    updated = await db.set_balance(target.user_id, olmos=int(amount_raw), reason=f"admin_set:{message.from_user.id}")
    assert updated is not None
    await message.answer(
        f"✅ <b>{escape(updated.full_name)}</b> balansi <b>{updated.olmos:,} 💎 Olmos</b> etib belgilandi.",
        parse_mode="HTML",
    )


@router.message(Command("give_hero"))
async def cmd_give_hero(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    hero_ids = ", ".join(h.id for h in list_heroes())

    ref: Optional[str] = None
    hero_id: Optional[str] = None
    level = 1

    if message.reply_to_message and len(parts) in (1, 2):
        hero_id = parts[0]
        if len(parts) == 2 and parts[1].isdigit():
            level = int(parts[1])
    elif len(parts) in (2, 3):
        ref, hero_id = parts[0], parts[1]
        if len(parts) == 3 and parts[2].isdigit():
            level = int(parts[2])
    else:
        await message.answer(
            "Format: <code>/give_hero &lt;user_id|@username&gt; &lt;hero_id&gt; [daraja]</code>\n"
            f"Mavjud hero_id lar: <code>{hero_ids}</code>",
            parse_mode="HTML",
        )
        return

    target = await _resolve_target_user(message, db, ref)
    if target is None:
        await message.answer("❌ Foydalanuvchi bazada topilmadi.")
        return
    assert hero_id is not None
    _, msg = await db.grant_hero(target.user_id, hero_id, level=level)
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("ban", "unban"))
async def cmd_ban_unban(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    ban_flag = (command.command or "").lower() == "ban"
    query = (command.args or "").strip() or None
    target = await _resolve_target_user(message, db, query)
    if target is None:
        await message.answer("❌ Foydalanuvchi topilmadi. ID, @username yoki reply ishlating.")
        return
    if ban_flag and target.user_id in config.admin_ids:
        await message.answer("❌ Adminni bloklab bo'lmaydi.")
        return
    updated = await db.set_banned(target.user_id, ban_flag)
    assert updated is not None
    status = "🚫 bloklandi" if ban_flag else "✅ blokdan chiqarildi"
    await message.answer(
        f"<b>{escape(updated.full_name)}</b> (<code>{updated.user_id}</code>) {status}.",
        parse_mode="HTML",
    )


@router.message(Command("set_welcome"))
async def cmd_set_welcome(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer(
            "Format: <code>/set_welcome &lt;xon_coin&gt; &lt;olmos&gt;</code>\n"
            "Misol: <code>/set_welcome 1000 10</code>",
            parse_mode="HTML",
        )
        return
    w_coin, w_olmos = await db.set_welcome_bonus(coin=int(parts[0]), olmos=int(parts[1]))
    await message.answer(
        f"✅ Welcome bonus yangilandi!\n"
        f"💵 Xon Coin: <b>{w_coin:,}</b>\n💎 Olmos: <b>{w_olmos:,}</b>",
        parse_mode="HTML",
        reply_markup=admin_welcome_kb(),
    )


# ---------------- ADMIN CALLBACKS ----------------

@router.callback_query(F.data == "adm:home")
async def cb_admin_home(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    text = await _build_admin_home_text(db, game_manager)
    await _safe_edit(cb, text, reply_markup=admin_home_kb())
    await cb.answer()


@router.callback_query(F.data == "adm:stats")
async def cb_admin_stats(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    text = await _build_admin_stats_text(db, game_manager)
    await _safe_edit(cb, text, reply_markup=admin_home_kb())
    await cb.answer()


@router.callback_query(F.data == "adm:games")
async def cb_admin_games(
    cb: CallbackQuery,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    if not game_manager.games:
        text = "🎮 <b>FAOL O'YINLAR</b>\n\n<i>Hozir hech qaysi guruhda o'yin ketmayapti.</i>"
    else:
        lines = [f"🎮 <b>FAOL O'YINLAR ({len(game_manager.games)} ta)</b>", ""]
        for chat_id, g in game_manager.games.items():
            alive_cnt = len(g.alive_players())
            lines.append(
                f"• Guruh: <code>{chat_id}</code> | Faza: <b>{g.phase.value}</b> | "
                f"Kun: {g.day_number} | O'yinchilar: {alive_cnt}/{len(g.players)}"
            )
        text = "\n".join(lines)
    await _safe_edit(cb, text, reply_markup=admin_home_kb())
    await cb.answer()


@router.callback_query(F.data.startswith("adm:users:"))
async def cb_admin_users(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    raw_page = (cb.data or "adm:users:0").split(":")[2]
    page = max(0, int(raw_page)) if raw_page.isdigit() else 0
    users, total = await db.list_users(offset=page * USERS_PER_PAGE, limit=USERS_PER_PAGE)
    total_pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)

    text = (
        f"👥 <b>FOYDALANUVCHILAR RO'YXATI ({total:,} ta)</b>\n"
        f"📄 Sahifa: <b>{page + 1}/{total_pages}</b>\n\n"
        "Profilni ko'rish va boshqarish uchun foydalanuvchini tanlang.\n"
        "Yoki qidirish: <code>/user &lt;id|@username|ism&gt;</code>"
    )
    await _safe_edit(
        cb,
        text,
        reply_markup=admin_users_kb(users, page=page, total=total, per_page=USERS_PER_PAGE),
    )
    await cb.answer()


async def _render_admin_user_card(cb: CallbackQuery, db: Database, user_id: int) -> None:
    user = await db.get_user(user_id)
    text = await _build_admin_user_text(db, user_id)
    if user is None or text is None:
        await cb.answer("❌ Foydalanuvchi topilmadi.", show_alert=True)
        return
    active = await db.get_active_hero(user_id)
    await _safe_edit(
        cb,
        text,
        reply_markup=admin_user_manage_kb(user, has_active_hero=(active is not None)),
    )


@router.callback_query(F.data.startswith("adm:user:"))
async def cb_admin_user_view(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    uid = int((cb.data or "adm:user:0").split(":")[2])
    await _render_admin_user_card(cb, db, uid)
    await cb.answer()


@router.callback_query(F.data.startswith("adm:coin:"))
async def cb_admin_coin_delta(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    uid, delta = int(parts[2]), int(parts[3])
    await db.add_balance(uid, coin=delta, reason=f"admin_panel:{cb.from_user.id}")
    await cb.answer(f"💵 {delta:+,} Xon Coin bajarildi!")
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data.startswith("adm:olmos:"))
async def cb_admin_olmos_delta(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    uid, delta = int(parts[2]), int(parts[3])
    await db.add_balance(uid, olmos=delta, reason=f"admin_panel:{cb.from_user.id}")
    await cb.answer(f"💎 {delta:+,} Olmos bajarildi!")
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data.startswith("adm:ghero:"))
async def cb_admin_grant_hero_menu(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    uid = int((cb.data or "adm:ghero:0").split(":")[2])
    user = await db.get_user(uid)
    if user is None:
        await cb.answer("❌ Foydalanuvchi topilmadi.", show_alert=True)
        return
    await _safe_edit(
        cb,
        f"🦸 <b>{escape(user.full_name)}</b> ga qaysi geroyni berasiz?",
        reply_markup=admin_grant_hero_kb(uid),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:set_hero:"))
async def cb_admin_set_hero(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    uid, hero_id = int(parts[2]), parts[3]
    existing = await db.get_owned_hero(uid, hero_id)
    new_lvl = (existing.level + 1) if existing else 1
    ok, msg = await db.grant_hero(uid, hero_id, level=new_lvl)
    await cb.answer(msg, show_alert=not ok)
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data.startswith("adm:boost:"))
async def cb_admin_boost_hero(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    uid = int((cb.data or "adm:boost:0").split(":")[2])
    ok, msg = await db.boost_active_hero_level(uid, delta=1)
    await cb.answer(msg, show_alert=not ok)
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data.startswith("adm:reset:"))
async def cb_admin_reset_stats(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    uid = int((cb.data or "adm:reset:0").split(":")[2])
    await db.reset_user_stats(uid)
    await cb.answer("🔄 Foydalanuvchi statistikasi tozalandi!", show_alert=True)
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data.startswith("adm:ban:"))
async def cb_admin_toggle_ban(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    uid = int((cb.data or "adm:ban:0").split(":")[2])
    if uid in config.admin_ids:
        await cb.answer("❌ Adminni bloklab bo'lmaydi!", show_alert=True)
        return
    user = await db.get_user(uid)
    if user is None:
        await cb.answer("❌ Foydalanuvchi topilmadi.", show_alert=True)
        return
    new_state = not user.is_banned
    await db.set_banned(uid, new_state)
    await cb.answer("🚫 Bloklandi!" if new_state else "✅ Blokdan chiqarildi!", show_alert=True)
    await _render_admin_user_card(cb, db, uid)


@router.callback_query(F.data == "adm:welcome")
async def cb_admin_welcome(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    await _safe_edit(cb, await _build_welcome_text(db), reply_markup=admin_welcome_kb())
    await cb.answer()


@router.callback_query(F.data.startswith("adm:wcoin:"))
async def cb_admin_welcome_coin(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    delta = int((cb.data or "adm:wcoin:0").split(":")[2])
    cur_coin, _ = await db.get_welcome_bonus()
    new_coin, _ = await db.set_welcome_bonus(coin=max(0, cur_coin + delta))
    await cb.answer(f"💵 Welcome Xon Coin: {new_coin:,}")
    await _safe_edit(cb, await _build_welcome_text(db), reply_markup=admin_welcome_kb())


@router.callback_query(F.data.startswith("adm:wolmos:"))
async def cb_admin_welcome_olmos(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    delta = int((cb.data or "adm:wolmos:0").split(":")[2])
    _, cur_olmos = await db.get_welcome_bonus()
    _, new_olmos = await db.set_welcome_bonus(olmos=max(0, cur_olmos + delta))
    await cb.answer(f"💎 Welcome Olmos: {new_olmos:,}")
    await _safe_edit(cb, await _build_welcome_text(db), reply_markup=admin_welcome_kb())
