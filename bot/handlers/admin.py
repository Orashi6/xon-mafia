from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import platform
import resource
import sys
import time
from collections import deque
from html import escape
from typing import Deque, Dict, List, Optional, Tuple

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.config import Config
from bot.database import Database, UserProfile
from bot.game.engine import GameManager
from bot.keyboards.builders import (
    admin_audit_kb,
    admin_broadcast_confirm_kb,
    admin_broadcast_scope_kb,
    admin_cancel_input_kb,
    admin_channels_kb,
    admin_db_kb,
    admin_gift_prices_kb,
    admin_grant_hero_kb,
    admin_groups_kb,
    admin_hero_prices_kb,
    admin_home_kb,
    admin_item_prices_kb,
    admin_monitor_kb,
    admin_other_prices_kb,
    admin_phase_media_kb,
    admin_prices_hub_kb,
    admin_promos_kb,
    admin_rates_kb,
    admin_role_prices_kb,
    admin_stars_kb,
    admin_subadmins_kb,
    admin_user_manage_kb,
    admin_users_kb,
    admin_welcome_kb,
    format_price_pair,
)
from bot.models.extras import get_gift
from bot.models.heroes import get_hero, list_heroes
from bot.models.items import get_item
from bot.models.roles import ROLE_SHOP_CATALOG, ROLES, RoleId
from bot.utils.neon_monitor import check_neon_and_protect, get_neon_monitor_state

router = Router(name="admin")

USERS_PER_PAGE = 8
_BOT_STARTED_AT = time.monotonic()
_RECENT_ERROR_LOGS: Deque[str] = deque(maxlen=15)
_pending_admin_action: Dict[int, str] = {}
_pending_broadcast: Dict[int, Tuple[int, int, str]] = {}  # admin_id -> (src_chat_id, src_msg_id, scope)


class _RecentErrorHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING:
            try:
                ts = time.strftime("%H:%M:%S")
                msg = f"[{ts}] {record.levelname}: {record.getMessage()}"[:180]
                _RECENT_ERROR_LOGS.append(msg)
            except Exception:
                pass


logging.getLogger().addHandler(_RecentErrorHandler())


def _is_owner_id(user_id: int, config: Config) -> bool:
    return user_id in config.admin_ids


def _is_admin_id(user_id: int, config: Config) -> bool:
    return user_id in config.admin_ids


async def _has_admin_access(user_id: int, db: Database, config: Config) -> bool:
    return (user_id in config.admin_ids) or await db.is_sub_admin(user_id)


def _is_admin(message: Message, config: Config) -> bool:
    return message.from_user is not None and _is_admin_id(message.from_user.id, config)


async def _notify_log_chat(bot: Optional[Bot], db: Database, text: str) -> None:
    if bot is None:
        return
    log_cid = await db.get_admin_log_chat()
    if log_cid is None:
        return
    try:
        await bot.send_message(log_cid, text, parse_mode="HTML")
    except TelegramAPIError:
        pass


async def _admin_home_markup(db: Database, user_id: int, config: Config):
    maint, ev2x, mini_on = await asyncio.gather(
        db.is_maintenance(),
        db.is_double_event(),
        db.is_miniapp_enabled(),
    )
    return admin_home_kb(
        maint,
        ev2x,
        is_owner=_is_owner_id(user_id, config),
        miniapp_enabled=mini_on,
    )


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
            logging.warning("_safe_edit edit_text failed (%s), falling back to send: %s", cb.data, exc)
    try:
        if hasattr(cb.message, "answer"):
            await cb.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        elif cb.bot is not None:
            await cb.bot.send_message(cb.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramAPIError as exc2:
        logging.warning("_safe_edit fallback send failed (%s): %s", cb.data, exc2)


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
    maint = await db.is_maintenance()
    ev2x = await db.is_double_event()
    mini_on = await db.is_miniapp_enabled()
    mini_url = await db.get_miniapp_url()
    maint_str = "🔴 YONIQ" if maint else "🟢 O'chiq"
    ev_str = "🔥 2X YONIQ" if ev2x else "⚪ Oddiy"
    mini_str = "🟢 ON" if mini_on else "🔴 OFF"
    url_hint = f" · <code>{escape(mini_url[:36])}</code>" if mini_url else ""
    return (
        "🛠️ <b>ADMIN PANEL</b>\n\n"
        f"🗄️ Baza: <b>{db.backend_label}</b> · Holat: {maint_str} · Event: <b>{ev_str}</b>\n"
        f"📱 Mini App: <b>{mini_str}</b>{url_hint}\n"
        f"👥 Userlar: <b>{stats['total_users']:,}</b> · 👑 VIP: <b>{stats['vip_users']}</b> · 🚫 {stats['banned_users']}\n"
        f"💵 Xon Coin: <b>{stats['total_coin']:,}</b> · 💎 Olmos: <b>{stats['total_olmos']:,}</b>\n"
        f"⭐ Stars: <b>{stats['total_stars_earned']:,} ⭐</b> ({stats['star_payments_count']} to'lov)\n"
        f"🎁 Welcome: <b>{w_coin:,} 💵 + {w_olmos:,} 💎</b> · 📣 Kanallar: <b>{stats['required_channels_count']}</b>\n"
        f"🎮 Faol o'yinlar: <b>{len(game_manager.games)}</b>"
    )


async def build_server_monitor_text(db: Database, game_manager: GameManager) -> str:
    uptime_s = max(0, int(time.monotonic() - _BOT_STARTED_AT))
    h, rem = divmod(uptime_s, 3600)
    m, s = divmod(rem, 60)
    ru = resource.getrusage(resource.RUSAGE_SELF)
    # macOS reports ru_maxrss in bytes, Linux in kilobytes
    ram_mb = (ru.ru_maxrss / (1024 * 1024)) if sys.platform == "darwin" else (ru.ru_maxrss / 1024)
    try:
        load1, load5, _ = os.getloadavg()
        cpu_str = f"{load1:.2f} / {load5:.2f}"
    except (AttributeError, OSError):
        cpu_str = "N/A"
    ping_ms = await db.ping_ms()
    active_players = sum(len(g.players) for g in game_manager.games.values())
    try:
        tasks_cnt = len(asyncio.all_tasks())
    except RuntimeError:
        tasks_cnt = 0

    err_block = (
        "\n".join(f"  • <code>{escape(line)}</code>" for line in list(_RECENT_ERROR_LOGS)[-5:])
        if _RECENT_ERROR_LOGS
        else "  <i>✅ So'nggi xatoliklar yo'q</i>"
    )
    return (
        "🖥️ <b>SERVER VA BOT MONITORINGI</b>\n\n"
        f"⏱️ Uptime: <b>{h}s {m}d {s}son</b>  ·  PID: <code>{os.getpid()}</code>\n"
        f"💾 RAM: <b>{ram_mb:.1f} MB</b>  ·  ⚙️ CPU Load: <b>{cpu_str}</b>\n"
        f"🗄️ DB Ping: <b>{ping_ms:.1f} ms</b>  ·  🐍 Python: <b>{platform.python_version()}</b>\n"
        f"🔄 Asyncio Tasks: <b>{tasks_cnt}</b>\n"
        f"🎮 Faol o'yinlar: <b>{len(game_manager.games)}</b>  ·  👥 O'yinchilar: <b>{active_players}</b>"
        "\n\n"
        "📋 <b>Oxirgi ogohlantirish / xatolar:</b>\n"
        f"{err_block}"
    )


def build_csv_bytes(rows: List[Dict], fieldnames: List[str]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


async def _build_promos_admin_text(db: Database) -> str:
    promos = await db.list_promos()
    lines = [f"🏷️ <b>PROMOKODLAR ({len(promos)} ta)</b>", ""]
    if not promos:
        lines.append("<i>Faol promokodlar yo'q.</i>")
    else:
        for p in promos[:8]:
            lines.append(
                f"• <code>{escape(p.code)}</code> — {p.coin:,}💵 · {p.olmos:,}💎 "
                f"({p.used_count}/{p.max_uses})"
            )
    lines.extend(
        [
            "",
            "O'chirish uchun ustiga bosing.",
            "Buyruq: <code>/add_promo KOD coin olmos limit</code>",
        ]
    )
    return "\n".join(lines)


async def _build_rates_admin_text(db: Database) -> str:
    buy_p, sell_p = await db.get_exchange_rates()
    ex_lim = await db.get_exchange_daily_limit()
    sell_on = await db.is_olmos_sell_enabled()
    c_lim, o_lim = await db.get_transfer_limits()
    lim_str = f"<b>{ex_lim:,} 💎 / kun</b>" if ex_lim > 0 else "<b>♾️ Cheksiz</b>"
    sell_str = f"🔓 <b>YONIQ</b> (1 💎 = {sell_p:,} 💵)" if sell_on else "🔒 <b>O'CHIQ</b> (Olmos asosiy valyuta)"
    tr_c = f"{c_lim:,} 💵" if c_lim > 0 else "♾️"
    tr_o = f"{o_lim:,} 💎" if o_lim > 0 else "♾️"
    return (
        "💱 <b>KURS VA IQTISODIYOT LIMITLARI</b>\n\n"
        f"📈 Almashish kursi: <b>{buy_p:,} 💵 Xon Coin = 1 💎 Olmos</b>\n"
        f"⏳ Kunlik almashish limiti: {lim_str}\n"
        f"🔄 Olmosni Coin'ga sotish: {sell_str}\n"
        f"💸 Kunlik o'tkazma limiti: <b>{tr_c}</b> · <b>{tr_o}</b>\n\n"
        "Buyruqlar: <code>/set_rate &lt;sotib&gt; &lt;sotish&gt;</code> · "
        "<code>/set_exchange_limit &lt;son&gt;</code> · <code>/set_transfer_limit &lt;coin&gt; &lt;olmos&gt;</code>"
    )


async def _admin_rates_markup(db: Database):
    ex_lim = await db.get_exchange_daily_limit()
    sell_on = await db.is_olmos_sell_enabled()
    return admin_rates_kb(exchange_limit=ex_lim, sell_enabled=sell_on)


AUDIT_PAGE_SIZE = 10


async def _build_audit_text(db: Database, *, category: str = "all", page: int = 0) -> Tuple[str, bool, bool]:
    """Return (formatted_html, has_next, mirror_on) for the redesigned Audit Center."""
    cat = category if category in ("all", "admin", "group") else "all"
    offset = max(0, page) * AUDIT_PAGE_SIZE
    total, logs, audit_cid, mirror_on = await asyncio.gather(
        db.count_audit_logs(category=cat),
        db.get_audit_logs(limit=AUDIT_PAGE_SIZE + 1, category=cat, offset=offset),
        db.get_admin_log_chat(),
        db.is_audit_mirror_enabled(),
    )
    has_next = len(logs) > AUDIT_PAGE_SIZE
    logs = logs[:AUDIT_PAGE_SIZE]
    audit_status = f"✅ Ulangan (<code>{audit_cid}</code>)" if audit_cid is not None else "❌ Ulanmagan"
    mirror_status = "🟢 Yoniq" if mirror_on else "🔴 O'chiq"
    cat_labels = {"all": "🌐 Barchasi", "admin": "🛠️ Admin va Bot", "group": "💬 Guruhlar (/setlog)"}
    total_pages = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)

    lines = [
        "🧾 <b>AUDIT MARKAZI</b>",
        "",
        f"📋 Audit guruhi: {audit_status}",
        f"🪞 Guruh hodisalarini Audit'ga uzatish: {mirror_status}",
        f"📂 Filtr: <b>{cat_labels[cat]}</b> · Sahifa: <b>{page + 1}/{total_pages}</b> ({total} ta yozuv)",
        "",
    ]
    if not logs:
        lines.append("<i>Bu bo'limda hozircha yozuvlar yo'q.</i>")
    else:
        for entry in logs:
            ts = entry.created_at[5:16].replace("T", " ")
            icon = "💬" if entry.category == "group" else ("🤖" if entry.category == "bot" else "🛠️")
            tgt = f" → <code>{escape(entry.target)}</code>" if entry.target else ""
            det = f" · <i>{escape(entry.details)}</i>" if entry.details else ""
            lines.append(f"{icon} <code>{ts}</code> | <b>{escape(entry.action)}</b>{tgt}{det}")
    return "\n".join(lines), has_next, mirror_on


async def _apply_audit_log_chat(bot: Optional[Bot], db: Database, actor_id: int, raw: str) -> Tuple[bool, str]:
    tok = (raw or "").strip().split()[0] if (raw or "").strip() else ""
    if not tok:
        return False, "❌ Guruh/kanal ID (<code>-100...</code>) yoki <code>@username</code> yuboring (yoki <code>off</code>)."
    if tok.lower() in ("off", "clear", "0", "del", "ochir"):
        await db.set_admin_log_chat(None)
        await db.log_admin_action(actor_id, "set_audit_chat", "OFF")
        return True, "🗑️ Audit guruhi o'chirildi."

    target_id: Optional[int] = None
    if tok.lstrip("-").isdigit():
        target_id = int(tok)
    elif tok.startswith("@") and bot is not None:
        try:
            ch = await bot.get_chat(tok)
            target_id = ch.id
        except TelegramAPIError:
            target_id = None

    if target_id is None:
        return False, "❌ Noto'g'ri chat ID yoki @username. Guruh ichida <code>/id</code> yozib <code>-100...</code> ID ni oling."
    if target_id > 0:
        return (
            False,
            "❌ Bu guruh ID si emas (musbat raqam). Telegram guruh/kanal ID si har doim <code>-100...</code> bilan boshlanadi.\n"
            "<i>Log guruh ichida <code>/id</code> yozib to'g'ri ID ni oling.</i>",
        )

    if bot is not None:
        try:
            await bot.send_message(
                target_id,
                "🧾 <b>AUDIT GURUH TIZIMI ULANDI!</b>\n"
                f"👮 Uladi: <code>{actor_id}</code>\n"
                "<i>Endi botdagi barcha o'zgarishlar hamda guruhlardagi kirish/chiqish, warn, mute, ban va sozlamalar shu yerga tushadi.</i>",
                parse_mode="HTML",
            )
        except TelegramAPIError:
            return (
                False,
                "❌ Ushbu Audit guruhiga xabar yuborib bo'lmadi.\n"
                "<i>Botni o'sha guruh/kanalga qo'shib admin qiling va qayta urinib ko'ring.</i>",
            )

    await db.set_admin_log_chat(target_id)
    await db.log_admin_action(actor_id, "set_audit_chat", str(target_id))
    return True, f"✅ Audit guruhi ulandi va tekshirildi: <code>{target_id}</code>"


async def _build_stars_admin_text(db: Database) -> str:
    packages = await db.get_star_packages()
    vip_price = await db.get_vip_price()
    lines = [
        "⭐ <b>STARS NARXLARI VA VIP SOZLAMALARI</b>",
        "",
        "<b>Joriy Olmos paketlari:</b>",
    ]
    for p in packages:
        lines.append(f"• 💎 <b>{p.olmos:,} Olmos</b> = ⭐ <b>{p.stars:,} Stars</b>")
    lines.extend(
        [
            "",
            f"👑 <b>VIP (30 kun):</b> <b>{vip_price:,} 💎 Olmos</b>",
            "",
            "Paketni o'chirish uchun ustiga bosing.",
            "Buyruqlar: <code>/set_stars &lt;olmos&gt; &lt;stars&gt;</code> · <code>/set_vip_price &lt;olmos&gt;</code>",
        ]
    )
    return "\n".join(lines)


async def _build_channels_admin_text(db: Database) -> str:
    channels = await db.list_required_channels()
    lines = ["📣 <b>MAJBURIY OBUNA KANALLARI</b>", ""]
    if not channels:
        lines.append("<i>Hozircha majburiy kanal qo'shilmagan.</i>")
    else:
        for idx, ch in enumerate(channels, start=1):
            lines.append(f"{idx}. <b>{escape(ch.title)}</b> (<code>{escape(ch.channel_id)}</code>)")
    lines.extend(
        [
            "",
            "⚠️ Botni kanalga <b>admin</b> qilib qo'shishni unutmang!",
            "Buyruq: <code>/add_channel @kanal_username</code>",
        ]
    )
    return "\n".join(lines)


async def _run_broadcast(
    bot: Bot,
    db: Database,
    *,
    source_chat_id: Optional[int] = None,
    source_message_id: Optional[int] = None,
    text: Optional[str] = None,
    scope: str = "users",
) -> Tuple[int, int]:
    targets: List[int] = []
    if scope in ("users", "all"):
        targets.extend(await db.get_all_user_ids())
    if scope in ("groups", "all"):
        targets.extend(await db.get_all_group_chat_ids())
    # Deduplicate while preserving order
    unique_targets = list(dict.fromkeys(targets))
    sent = 0
    failed = 0

    async def _deliver(chat_id: int) -> None:
        if source_chat_id is not None and source_message_id is not None:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=source_chat_id,
                message_id=source_message_id,
            )
        elif text is not None:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")

    for target_cid in unique_targets:
        try:
            await _deliver(target_cid)
            sent += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(min(float(exc.retry_after) + 0.5, 30.0))
            try:
                await _deliver(target_cid)
                sent += 1
            except TelegramAPIError:
                failed += 1
        except TelegramAPIError:
            failed += 1
        await asyncio.sleep(0.04)
    return sent, failed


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
        f"👑 VIP foydalanuvchilar: <b>{stats['vip_users']:,}</b>\n"
        f"🚫 Bloklanganlar: <b>{stats['banned_users']:,}</b>\n"
        f"🎮 Hozir faol o'yinlar: <b>{len(game_manager.games)}</b>\n\n"
        f"💰 <b>Iqtisodiyot:</b>\n"
        f"• Jami 💵 Xon Coin: <b>{stats['total_coin']:,}</b>\n"
        f"• Jami 💎 Olmos: <b>{stats['total_olmos']:,}</b>\n"
        f"• ⭐ Stars tushumi: <b>{stats['total_stars_earned']:,} ⭐</b> ({stats['star_payments_count']} to'lov)\n"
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

@router.message(Command("admin"), F.chat.type == "private")
async def cmd_admin(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if message.from_user is None:
        return
    if not await _has_admin_access(message.from_user.id, db, config):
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
    kb = await _admin_home_markup(db, message.from_user.id, config)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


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
    await db.log_admin_action(message.from_user.id, "give_coin", str(updated.user_id), f"{amount:+,}")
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
    await db.log_admin_action(message.from_user.id, "give_olmos", str(updated.user_id), f"{amount:+,}")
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
    await db.log_admin_action(message.from_user.id, "set_coin", str(updated.user_id), f"{updated.xon_coin:,}")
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
    await db.log_admin_action(message.from_user.id, "set_olmos", str(updated.user_id), f"{updated.olmos:,}")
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
    ok_h, msg = await db.grant_hero(target.user_id, hero_id, level=level)
    if ok_h:
        await db.log_admin_action(message.from_user.id, "give_hero", str(target.user_id), f"{hero_id} Lv.{level}")
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("ban", "unban"), F.chat.type == "private")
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
    await db.log_admin_action(message.from_user.id, "ban" if ban_flag else "unban", str(updated.user_id))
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
    await db.log_admin_action(message.from_user.id, "set_welcome", details=f"{w_coin}c/{w_olmos}o")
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
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    text = await _build_admin_home_text(db, game_manager)
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "adm:stats")
async def cb_admin_stats(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    text = await _build_admin_stats_text(db, game_manager)
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data == "adm:monitor")
async def cb_admin_monitor(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    text = await build_server_monitor_text(db, game_manager)
    await _safe_edit(cb, text, reply_markup=admin_monitor_kb())
    await cb.answer()


@router.callback_query(F.data == "adm:event2x")
async def cb_admin_toggle_2x(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    cur = await db.is_double_event()
    new_val = await db.set_double_event(not cur)
    await db.log_admin_action(cb.from_user.id, "double_event", details="ON" if new_val else "OFF")
    await _notify_log_chat(
        cb.bot,
        db,
        f"🔥 <b>2X EVENT {'YOQILDI' if new_val else 'O‘CHIRILDI'}</b> · Admin: <code>{cb.from_user.id}</code>",
    )
    await cb.answer(
        "🔥 2x Event YOQILDI! Barcha o'yinlarda 2 barobar Xon Coin mukofoti."
        if new_val
        else "⚪ 2x Event O'CHIRILDI.",
        show_alert=True,
    )
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(cb, await _build_admin_home_text(db, game_manager), reply_markup=kb)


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


async def _build_overall_group_stats_text(db: Database, game_manager: GameManager) -> str:
    gs = await db.get_overall_group_stats(limit=10)
    mode_labels = {
        "classic": "🎩 Klassik",
        "fast": "⚡ Tezkor",
        "mega": "🔥 Mega",
        "zombie": "🧟 Zombi",
        "para": "💞 Para",
        "clan": "⚔️ Klan",
    }
    modes_str = (
        " · ".join(f"{mode_labels.get(k, k)}: <b>{v}</b>" for k, v in gs["modes"].items())
        if gs["modes"]
        else "<i>ma'lumot yo'q</i>"
    )
    lines = [
        "🏘️ <b>GURUHLARDAGI UMUMIY STATISTIKA</b>\n",
        f"💬 Jami guruhlar: <b>{gs['total_groups']:,}</b>  ·  Faol (o'yin bo'lgan): <b>{gs['active_groups']:,}</b>",
        f"👑 VIP guruhlar: <b>{gs['vip_groups']:,}</b>  ·  🎮 Hozir jonli o'yin: <b>{len(game_manager.games)}</b>",
        f"🕹️ Jami o'ynalgan o'yinlar: <b>{gs['total_games']:,}</b>",
        f"👥 Guruhlardagi a'zolar: <b>{gs['total_members']:,}</b>  ·  ✍️ Xabarlar: <b>{gs['total_messages']:,}</b>",
        f"🔗 Anti-link: <b>{gs['antilink_groups']}</b>  ·  🌊 Anti-flood: <b>{gs['antiflood_groups']}</b>",
        f"🎁 Guruh referallari: <b>{gs['ref_groups_rewarded']:,}/{gs['ref_groups_total']:,}</b> (+10 💎 berilgan)",
        f"\n🎭 <b>Rejimlar taqsimoti:</b>\n   {modes_str}",
        "\n🏆 <b>TOP-10 FAOL GURUHLAR:</b>",
    ]
    if not gs["top_groups"]:
        lines.append("<i>Hozircha guruhlar statistikasi bo'sh.</i>")
    else:
        for idx, g in enumerate(gs["top_groups"], start=1):
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
            vip_tag = " 👑" if g["is_vip"] else ""
            m_lbl = mode_labels.get(g["mode"], g["mode"])
            lines.append(
                f"{medal} <b>{escape(g['title'])}</b>{vip_tag} — 🎮 <b>{g['games_count']}</b> o'yin · 👥 {g['members_count']} · <i>{m_lbl}</i>"
            )
    return "\n".join(lines)


@router.callback_query(F.data == "adm:groups")
async def cb_admin_groups(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    await _safe_edit(cb, await _build_overall_group_stats_text(db, game_manager), reply_markup=admin_groups_kb())
    await cb.answer()


@router.message(Command("groupstats"), F.chat.type == "private")
async def cmd_admin_group_stats(
    message: Message,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if message.from_user is None or not await _has_admin_access(message.from_user.id, db, config):
        return
    await message.answer(
        await _build_overall_group_stats_text(db, game_manager),
        reply_markup=admin_groups_kb(),
        parse_mode="HTML",
    )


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
    await db.log_admin_action(cb.from_user.id, "coin_delta", str(uid), f"{delta:+,}")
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
    await db.log_admin_action(cb.from_user.id, "olmos_delta", str(uid), f"{delta:+,}")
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
    await db.log_admin_action(cb.from_user.id, "reset_stats", str(uid))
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
    await db.log_admin_action(cb.from_user.id, "ban" if new_state else "unban", str(uid))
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


# ---------------- BROADCAST, STARS, CHANNELS & NEWS COMMANDS ----------------

async def _save_channel_from_args(bot: Optional[Bot], db: Database, args_text: str) -> Tuple[bool, str]:
    parts = args_text.strip().split()
    if not parts:
        return False, "Format: <code>@kanal_username</code> yoki <code>-1001234567890 https://t.me/+havola</code>"

    raw_id = parts[0].strip()
    custom_url = parts[1].strip() if len(parts) >= 2 else ""

    if raw_id.startswith("https://t.me/") or raw_id.startswith("t.me/"):
        slug = raw_id.rstrip("/").split("/")[-1]
        raw_id = f"@{slug}" if not slug.startswith("+") else raw_id

    if not raw_id.startswith("@") and not raw_id.lstrip("-").isdigit():
        raw_id = f"@{raw_id}"

    title = raw_id
    invite_url = custom_url
    if not invite_url and raw_id.startswith("@"):
        invite_url = f"https://t.me/{raw_id.lstrip('@')}"

    if bot is not None:
        chat_ref = int(raw_id) if raw_id.lstrip("-").isdigit() else raw_id
        try:
            chat = await bot.get_chat(chat_ref)
            if getattr(chat, "title", None):
                title = str(chat.title)
            if not invite_url and getattr(chat, "username", None):
                invite_url = f"https://t.me/{chat.username}"
            if not invite_url and getattr(chat, "invite_link", None):
                invite_url = str(chat.invite_link)
        except TelegramAPIError:
            pass

    if not invite_url:
        return (
            False,
            "❌ Yopiq kanal uchun taklif havolasini ham kiriting:\n"
            "<code>-1001234567890 https://t.me/+...</code>",
        )

    await db.add_required_channel(raw_id, title, invite_url)
    return True, f"✅ Majburiy kanal qo'shildi: <b>{escape(title)}</b> ({escape(raw_id)})"


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config) or message.bot is None:
        return

    text_arg = (command.args or "").strip()
    if message.reply_to_message is not None:
        status_msg = await message.answer("📢 Broadcast boshlandi...")
        sent, failed = await _run_broadcast(
            message.bot,
            db,
            source_chat_id=message.chat.id,
            source_message_id=message.reply_to_message.message_id,
        )
        await status_msg.edit_text(
            f"✅ <b>Broadcast yakunlandi!</b>\n"
            f"📨 Yuborildi: <b>{sent:,}</b>\n❌ Yetib bormadi: <b>{failed:,}</b>",
            parse_mode="HTML",
        )
        return

    if text_arg:
        status_msg = await message.answer("📢 Broadcast boshlandi...")
        sent, failed = await _run_broadcast(message.bot, db, text=text_arg)
        await status_msg.edit_text(
            f"✅ <b>Broadcast yakunlandi!</b>\n"
            f"📨 Yuborildi: <b>{sent:,}</b>\n❌ Yetib bormadi: <b>{failed:,}</b>",
            parse_mode="HTML",
        )
        return

    await message.answer(
        "📢 <b>Broadcast formati:</b>\n"
        "• <code>/broadcast Xabar matni</code>\n"
        "• Yoki istalgan xabarga (rasm/video/matn) reply qilib <code>/broadcast</code> yozing\n"
        "• Yoki <code>/admin</code> → <b>📢 Broadcast</b> tugmasini bosing.",
        parse_mode="HTML",
    )


@router.message(Command("set_stars"))
async def cmd_set_stars(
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
            "Format: <code>/set_stars &lt;olmos&gt; &lt;stars&gt;</code>\n"
            "Misol: <code>/set_stars 100 120</code>",
            parse_mode="HTML",
        )
        return
    olmos, stars = int(parts[0]), int(parts[1])
    if olmos <= 0 or stars <= 0:
        await message.answer("❌ Ikkala qiymat ham 0 dan katta bo'lishi kerak.")
        return
    packages = await db.set_star_package(olmos, stars)
    await db.log_admin_action(message.from_user.id, "set_stars", details=f"{olmos}o={stars}stars")
    vip_price = await db.get_vip_price()
    await message.answer(
        f"✅ Paket saqlandi: <b>{olmos:,} 💎 = {stars:,} ⭐</b>\n\n" + await _build_stars_admin_text(db),
        parse_mode="HTML",
        reply_markup=admin_stars_kb(packages, vip_price),
    )


@router.message(Command("del_stars"))
async def cmd_del_stars(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Format: <code>/del_stars &lt;olmos_miqdori&gt;</code>", parse_mode="HTML")
        return
    packages = await db.delete_star_package(int(raw))
    await db.log_admin_action(message.from_user.id, "del_stars", details=raw)
    vip_price = await db.get_vip_price()
    await message.answer(
        await _build_stars_admin_text(db),
        parse_mode="HTML",
        reply_markup=admin_stars_kb(packages, vip_price),
    )


@router.message(Command("set_vip_price"))
async def cmd_set_vip_price(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("Format: <code>/set_vip_price &lt;olmos&gt;</code>", parse_mode="HTML")
        return
    new_price = await db.set_vip_price(int(raw))
    await db.log_admin_action(message.from_user.id, "set_vip_price", details=str(new_price))
    packages = await db.get_star_packages()
    await message.answer(
        f"✅ VIP (30 kun) narxi <b>{new_price:,} 💎 Olmos</b> etib belgilandi!",
        parse_mode="HTML",
        reply_markup=admin_stars_kb(packages, new_price),
    )


@router.message(Command("add_channel"))
async def cmd_add_channel(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    ok, msg = await _save_channel_from_args(message.bot, db, command.args or "")
    if ok:
        await db.log_admin_action(message.from_user.id, "add_channel", (command.args or "").strip())
    channels = await db.list_required_channels()
    await message.answer(msg, parse_mode="HTML", reply_markup=admin_channels_kb(channels) if ok else None)


@router.message(Command("del_channel"))
async def cmd_del_channel(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return
    raw = (command.args or "").strip()
    if not raw:
        await message.answer("Format: <code>/del_channel @kanal_username</code>", parse_mode="HTML")
        return
    removed = await db.remove_required_channel(raw)
    if removed:
        await db.log_admin_action(message.from_user.id, "del_channel", raw)
    channels = await db.list_required_channels()
    msg = "✅ Kanal o'chirildi." if removed else "❌ Bunday kanal topilmadi."
    await message.answer(msg, reply_markup=admin_channels_kb(channels))


# ---------------- ADMIN CALLBACKS: BROADCAST / STARS / CHANNELS ----------------

@router.callback_query(F.data == "adm:cancel")
async def cb_admin_cancel(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action.pop(cb.from_user.id, None)
    _pending_broadcast.pop(cb.from_user.id, None)
    await cb.answer("Bekor qilindi.")
    maint = await db.is_maintenance()
    await _safe_edit(cb, await _build_admin_home_text(db, game_manager), reply_markup=admin_home_kb(maint))


@router.callback_query(F.data == "adm:broadcast")
async def cb_admin_broadcast(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    u_cnt = len(await db.get_all_user_ids())
    g_cnt = len(await db.get_all_group_chat_ids())
    await _safe_edit(
        cb,
        "📢 <b>BROADCAST · AUDITORIYANI TANLANG</b>\n\n"
        f"👤 Foydalanuvchilar: <b>{u_cnt:,}</b>\n"
        f"👥 Guruhlar: <b>{g_cnt:,}</b>\n\n"
        "Xabar kimlarga yuborilsin?",
        reply_markup=admin_broadcast_scope_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:bcast_scope:"))
async def cb_admin_broadcast_scope(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    scope = (cb.data or "").split(":")[-1]
    if scope not in ("users", "groups", "all"):
        scope = "users"
    _pending_admin_action[cb.from_user.id] = f"broadcast:{scope}"
    labels = {
        "users": "👤 Faqat foydalanuvchilar",
        "groups": "👥 Faqat guruhlar",
        "all": "🌐 Barcha foydalanuvchi va guruhlar",
    }
    await _safe_edit(
        cb,
        f"📢 <b>BROADCAST ({labels[scope]})</b>\n\n"
        "Yubormoqchi bo'lgan xabaringizni shu yerga yuboring "
        "(matn, rasm, video yoki boshqa media bo'lishi mumkin):",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:stars")
async def cb_admin_stars(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    packages = await db.get_star_packages()
    vip_price = await db.get_vip_price()
    await _safe_edit(
        cb,
        await _build_stars_admin_text(db),
        reply_markup=admin_stars_kb(packages, vip_price),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:add_star")
async def cb_admin_add_star(cb: CallbackQuery, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "add_star"
    await _safe_edit(
        cb,
        "⭐ <b>YANGI PAKET QO'SHISH / TAHRIRLASH</b>\n\n"
        "Format: <code>olmos stars</code>\n"
        "Misol: <code>100 120</code> (100 💎 Olmos = 120 ⭐ Stars)",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:del_star:"))
async def cb_admin_del_star(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    raw = (cb.data or "adm:del_star:0").split(":")[2]
    if raw.isdigit():
        await db.delete_star_package(int(raw))
    packages = await db.get_star_packages()
    vip_price = await db.get_vip_price()
    await cb.answer("🗑️ Paket o'chirildi (kamida 1 ta paket qoladi).")
    await _safe_edit(
        cb,
        await _build_stars_admin_text(db),
        reply_markup=admin_stars_kb(packages, vip_price),
    )


@router.callback_query(F.data == "adm:set_vip")
async def cb_admin_set_vip(cb: CallbackQuery, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "set_vip"
    await _safe_edit(
        cb,
        "👑 <b>VIP (30 KUN) NARXINI BELGILASH</b>\n\n"
        "Yangi narxni 💎 Olmos sonida yuboring (masalan: <code>60</code>):",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:channels")
async def cb_admin_channels(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    channels = await db.list_required_channels()
    await _safe_edit(
        cb,
        await _build_channels_admin_text(db),
        reply_markup=admin_channels_kb(channels),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:add_ch")
async def cb_admin_add_ch(cb: CallbackQuery, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "add_ch"
    await _safe_edit(
        cb,
        "📣 <b>MAJBURIY KANAL QO'SHISH</b>\n\n"
        "Kanal username ini yuboring: <code>@kanal_username</code>\n"
        "Yoki yopiq kanal: <code>-1001234567890 https://t.me/+havola</code>\n\n"
        "⚠️ Avval botni shu kanalga <b>admin</b> qilib qo'shing.",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:del_ch:"))
async def cb_admin_del_ch(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    channel_id = (cb.data or "adm:del_ch:")[len("adm:del_ch:"):]
    await db.remove_required_channel(channel_id)
    channels = await db.list_required_channels()
    await cb.answer("✅ Kanal o'chirildi.")
    await _safe_edit(
        cb,
        await _build_channels_admin_text(db),
        reply_markup=admin_channels_kb(channels),
    )


@router.message(
    F.chat.type == "private",
    lambda m: m.from_user is not None
    and m.from_user.id in _pending_admin_action
    and not (m.text or "").startswith("/"),
)
async def on_admin_pending_input(message: Message, db: Database, config: Config) -> None:
    if message.from_user is None or not await _has_admin_access(message.from_user.id, db, config):
        return
    action = _pending_admin_action.pop(message.from_user.id, None)
    if action is None:
        return

    if action == "broadcast" or action.startswith("broadcast:"):
        if message.bot is None:
            return
        scope = action.split(":", 1)[1] if ":" in action else "users"
        _pending_broadcast[message.from_user.id] = (message.chat.id, message.message_id, scope)
        u_cnt = len(await db.get_all_user_ids()) if scope in ("users", "all") else 0
        g_cnt = len(await db.get_all_group_chat_ids()) if scope in ("groups", "all") else 0
        total_targets = u_cnt + g_cnt
        scope_lbl = {"users": "foydalanuvchiga", "groups": "guruhga", "all": "foydalanuvchi va guruhga"}.get(scope, "qabul qiluvchiga")
        await message.answer(
            f"📢 <b>BROADCAST TASDIQLASH</b>\n\n"
            f"Yuqoridagi xabar <b>{total_targets:,} ta</b> {scope_lbl} yuborilsinmi?",
            parse_mode="HTML",
            reply_markup=admin_broadcast_confirm_kb(),
        )
        return

    if action in ("set_media:night", "set_media:day"):
        phase = action.split(":", 1)[1]
        extracted = extract_phase_media(message)
        if extracted is None:
            _pending_admin_action[message.from_user.id] = action
            await message.answer(
                "❌ Iltimos, <b>rasm</b>, <b>GIF</b> yoki <b>qisqa video</b> yuboring.",
                parse_mode="HTML",
                reply_markup=admin_cancel_input_kb(),
            )
            return
        mtype, fid = extracted
        await db.set_phase_media(phase, mtype, fid)
        await db.log_admin_action(message.from_user.id, f"set_media_{phase}", details=mtype)
        media_map = await db.get_all_phase_media()
        label = "🌃 Tun" if phase == "night" else "🌅 Kun"
        await message.answer(
            f"✅ <b>{label}</b> rasmi saqlandi!\n\n" + await _build_phase_media_admin_text(db),
            parse_mode="HTML",
            reply_markup=admin_phase_media_kb(
                has_night=media_map["night"] is not None,
                has_day=media_map["day"] is not None,
            ),
        )
        return

    raw = (message.text or "").strip()

    if action == "add_promo":
        parts = raw.split()
        if len(parts) != 4 or not all(p.isdigit() for p in parts[1:]):
            await message.answer(
                "❌ Format: <code>KOD coin olmos limit</code>\nMisol: <code>XON2026 300 3 50</code>",
                parse_mode="HTML",
            )
            return
        ok, msg = await db.create_promo(parts[0], int(parts[1]), int(parts[2]), int(parts[3]))
        if ok:
            await db.log_admin_action(message.from_user.id, "add_promo", parts[0].upper(), f"{parts[1]}c/{parts[2]}o/{parts[3]}")
        promos = await db.list_promos()
        await message.answer(msg, parse_mode="HTML", reply_markup=admin_promos_kb(promos))
        return

    if action == "add_star":
        parts = raw.split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit() or int(parts[0]) <= 0 or int(parts[1]) <= 0:
            await message.answer("❌ Noto'g'ri format. Misol: <code>100 120</code>", parse_mode="HTML")
            return
        packages = await db.set_star_package(int(parts[0]), int(parts[1]))
        vip_price = await db.get_vip_price()
        await message.answer(
            f"✅ Paket saqlandi: <b>{int(parts[0]):,} 💎 = {int(parts[1]):,} ⭐</b>\n\n"
            + await _build_stars_admin_text(db),
            parse_mode="HTML",
            reply_markup=admin_stars_kb(packages, vip_price),
        )
        return

    if action == "set_vip":
        if not raw.isdigit() or int(raw) <= 0:
            await message.answer("❌ Musbat son kiriting. Misol: <code>60</code>", parse_mode="HTML")
            return
        new_price = await db.set_vip_price(int(raw))
        packages = await db.get_star_packages()
        await message.answer(
            f"✅ VIP (30 kun) narxi: <b>{new_price:,} 💎 Olmos</b>",
            parse_mode="HTML",
            reply_markup=admin_stars_kb(packages, new_price),
        )
        return

    if action == "add_ch":
        _, msg = await _save_channel_from_args(message.bot, db, raw)
        channels = await db.list_required_channels()
        await message.answer(msg, parse_mode="HTML", reply_markup=admin_channels_kb(channels))
        return

    if action == "set_rates":
        parts = raw.split()
        if len(parts) == 1 and parts[0].isdigit():
            b, sl = await db.set_exchange_rates(buy_price=int(parts[0]))
        elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            b, sl = await db.set_exchange_rates(buy_price=int(parts[0]), sell_price=int(parts[1]))
        else:
            await message.answer("❌ Format: <code>500</code> yoki <code>500 250</code>", parse_mode="HTML")
            return
        await db.log_admin_action(message.from_user.id, "set_rates", details=f"buy={b}, sell={sl}")
        await message.answer(
            "✅ Kurs yangilandi!\n\n" + await _build_rates_admin_text(db),
            parse_mode="HTML",
            reply_markup=await _admin_rates_markup(db),
        )
        return

    if action == "set_exlim":
        clean_num = raw.replace(",", "").replace("_", "")
        if not clean_num.isdigit():
            await message.answer("❌ 0 (cheksiz) yoki musbat son kiriting (masalan: <code>5</code>).", parse_mode="HTML")
            return
        new_lim = await db.set_exchange_daily_limit(int(clean_num))
        await db.log_admin_action(message.from_user.id, "set_exchange_limit", details=str(new_lim))
        await message.answer(
            "✅ Kunlik almashish limiti yangilandi!\n\n" + await _build_rates_admin_text(db),
            parse_mode="HTML",
            reply_markup=await _admin_rates_markup(db),
        )
        return

    if action == "set_trlim":
        parts = raw.split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            await message.answer(
                "❌ Format: <code>coin_limit olmos_limit</code> (0 = cheksiz)\nMisol: <code>5000 50</code>",
                parse_mode="HTML",
            )
            return
        c_lim, o_lim = await db.set_transfer_limits(coin_limit=int(parts[0]), olmos_limit=int(parts[1]))
        await db.log_admin_action(message.from_user.id, "set_transfer_limit", details=f"{c_lim}c/{o_lim}o")
        await message.answer(
            "✅ Kunlik o'tkazma limitlari yangilandi!\n\n" + await _build_rates_admin_text(db),
            parse_mode="HTML",
            reply_markup=await _admin_rates_markup(db),
        )
        return

    if action.startswith("phero:"):
        hero_id = action.split(":", 1)[1]
        hero = get_hero(hero_id)
        if hero is None:
            await message.answer("❌ Geroy topilmadi.")
            return
        cur_c, cur_o = await db.get_hero_price(hero_id)
        parsed = parse_price_input(raw, default_is_olmos=(cur_o > 0 and cur_c == 0))
        if parsed is None:
            await message.answer(
                "❌ Format: <code>1500</code>, <code>1500 coin</code>, <code>50 olmos</code> yoki <code>1000 10</code>",
                parse_mode="HTML",
            )
            return
        new_c, new_o = await db.set_hero_price(hero_id, coin=parsed[0], olmos=parsed[1])
        await db.log_admin_action(message.from_user.id, "set_hero_price", hero_id, f"{new_c}c/{new_o}o")
        hero_prices = await db.get_all_hero_prices()
        await message.answer(
            f"✅ <b>{hero.label}</b> yangi narxi: <b>{format_price_pair(new_c, new_o)}</b>",
            parse_mode="HTML",
            reply_markup=admin_hero_prices_kb(hero_prices),
        )
        return

    if action.startswith("pitem:"):
        item_id = action.split(":", 1)[1]
        item = get_item(item_id)
        if item is None:
            await message.answer("❌ Buyum topilmadi.")
            return
        cur_c, cur_o = await db.get_item_price(item_id)
        parsed = parse_price_input(raw, default_is_olmos=(cur_o > 0 and cur_c == 0))
        if parsed is None:
            await message.answer(
                "❌ Format: <code>500</code>, <code>500 coin</code>, <code>12 olmos</code> yoki <code>300 5</code>",
                parse_mode="HTML",
            )
            return
        new_c, new_o = await db.set_item_price(item_id, coin=parsed[0], olmos=parsed[1])
        await db.log_admin_action(message.from_user.id, "set_item_price", item_id, f"{new_c}c/{new_o}o")
        item_prices = await db.get_all_item_prices()
        await message.answer(
            f"✅ <b>{item.label}</b> yangi narxi: <b>{format_price_pair(new_c, new_o)}</b>",
            parse_mode="HTML",
            reply_markup=admin_item_prices_kb(item_prices),
        )
        return

    if action in ("pcase:normal", "pcase:olmos", "pclan"):
        if action == "pclan":
            cc, co = await db.get_clan_create_price_pair()
            parsed = parse_price_input(raw, default_is_olmos=(co > 0 and cc == 0))
            if parsed is None:
                await message.answer(
                    "❌ Format: <code>15</code>, <code>15 olmos</code> yoki <code>1000 coin</code>",
                    parse_mode="HTML",
                )
                return
            await db.set_clan_create_price(coin=parsed[0], olmos=parsed[1])
            await db.log_admin_action(message.from_user.id, "set_clan_price", details=f"{parsed[0]}c/{parsed[1]}o")
            confirm = f"✅ Klan ochish narxi: <b>{format_price_pair(parsed[0], parsed[1])}</b>"
        else:
            clean_num = raw.replace(",", "").replace("_", "")
            if not clean_num.isdigit() or int(clean_num) <= 0:
                await message.answer("❌ Musbat son kiriting (masalan: <code>500</code>).", parse_mode="HTML")
                return
            val = int(clean_num)
            if action == "pcase:normal":
                await db.set_case_prices(normal_coin=val)
                await db.log_admin_action(message.from_user.id, "set_case_normal", details=f"{val} coin")
                confirm = f"✅ Oddiy sandiq narxi: <b>{val:,} 💵 Xon Coin</b>"
            else:
                await db.set_case_prices(olmos_case=val)
                await db.log_admin_action(message.from_user.id, "set_case_olmos", details=f"{val} olmos")
                confirm = f"✅ Olmos sandig'i narxi: <b>{val:,} 💎 Olmos</b>"

        nc, oc = await db.get_case_prices()
        cc2, co2 = await db.get_clan_create_price_pair()
        await message.answer(
            confirm,
            parse_mode="HTML",
            reply_markup=admin_other_prices_kb(nc, oc, format_price_pair(cc2, co2, short=True)),
        )
        return

    if action.startswith("prole:"):
        role_val = action.split(":", 1)[1]
        try:
            rid = RoleId(role_val)
            role = ROLES[rid]
        except (ValueError, KeyError):
            await message.answer("❌ Rol topilmadi.")
            return
        cur_c, cur_o = await db.get_role_price(role_val)
        parsed = parse_price_input(raw, default_is_olmos=(cur_o > 0 and cur_c == 0))
        if parsed is None:
            await message.answer(
                "❌ Format: <code>800</code>, <code>800 coin</code>, <code>15 olmos</code> yoki <code>500 5</code>",
                parse_mode="HTML",
            )
            return
        new_c, new_o = await db.set_role_price(role_val, coin=parsed[0], olmos=parsed[1])
        await db.log_admin_action(message.from_user.id, "set_role_price", role_val, f"{new_c}c/{new_o}o")
        role_prices = await db.get_all_role_prices()
        await message.answer(
            f"✅ <b>{role.label}</b> yangi narxi: <b>{format_price_pair(new_c, new_o)}</b>",
            parse_mode="HTML",
            reply_markup=admin_role_prices_kb(role_prices),
        )
        return

    if action.startswith("pgift:"):
        gid = action.split(":", 1)[1]
        gift = get_gift(gid)
        if gift is None:
            await message.answer("❌ Sovg'a topilmadi.")
            return
        cur_c, cur_o = await db.get_gift_price(gid)
        parsed = parse_price_input(raw, default_is_olmos=(cur_o > 0 and cur_c == 0))
        if parsed is None:
            await message.answer(
                "❌ Format: <code>300</code>, <code>300 coin</code>, <code>10 olmos</code> yoki <code>200 5</code>",
                parse_mode="HTML",
            )
            return
        new_c, new_o = await db.set_gift_price(gid, coin=parsed[0], olmos=parsed[1])
        await db.log_admin_action(message.from_user.id, "set_gift_price", gid, f"{new_c}c/{new_o}o")
        gift_prices = await db.get_all_gift_prices()
        await message.answer(
            f"✅ <b>{gift.label}</b> yangi narxi: <b>{format_price_pair(new_c, new_o)}</b>",
            parse_mode="HTML",
            reply_markup=admin_gift_prices_kb(gift_prices),
        )
        return

    if action == "add_subadmin":
        if not _is_owner_id(message.from_user.id, config):
            await message.answer("❌ Faqat asosiy egasi Sub-Admin qo'sha oladi.")
            return
        target = await _resolve_target_user(message, db, raw)
        if target is None:
            if raw.isdigit():
                await db.add_sub_admin(int(raw), message.from_user.id)
                await db.log_admin_action(message.from_user.id, "add_subadmin", raw)
                subs = await db.list_sub_admins()
                await message.answer(
                    f"✅ <code>{raw}</code> Sub-Admin qilib tayinlandi!",
                    parse_mode="HTML",
                    reply_markup=admin_subadmins_kb(subs),
                )
                return
            await message.answer("❌ Foydalanuvchi topilmadi. ID yoki @username kiriting.")
            return
        await db.add_sub_admin(target.user_id, message.from_user.id)
        await db.log_admin_action(message.from_user.id, "add_subadmin", str(target.user_id), target.full_name)
        subs = await db.list_sub_admins()
        await message.answer(
            f"✅ <b>{escape(target.full_name)}</b> (<code>{target.user_id}</code>) Sub-Admin qilib tayinlandi!",
            parse_mode="HTML",
            reply_markup=admin_subadmins_kb(subs),
        )
        return

    if action == "set_logchat":
        if not _is_owner_id(message.from_user.id, config):
            await message.answer("❌ Faqat asosiy egasi sozlay oladi.")
            return
        ok, res_msg = await _apply_audit_log_chat(message.bot, db, message.from_user.id, raw)
        if not ok:
            _pending_admin_action[message.from_user.id] = "set_logchat"
            await message.answer(res_msg, parse_mode="HTML", reply_markup=admin_cancel_input_kb())
            return
        kb = await _admin_home_markup(db, message.from_user.id, config)
        await message.answer(res_msg, parse_mode="HTML", reply_markup=kb)
        return

    if action == "set_miniapp_url":
        if not _is_owner_id(message.from_user.id, config):
            await message.answer("❌ Faqat asosiy egasi sozlay oladi.")
            return
        if raw.lower() in ("off", "clear", "0", "del", "auto"):
            await db.set_miniapp_url("")
            await db.log_admin_action(message.from_user.id, "set_miniapp_url", details="auto/clear")
            kb = await _admin_home_markup(db, message.from_user.id, config)
            await message.answer("🔄 Mini App URL tozalandi (env dagi avtomatik URL ishlatiladi).", reply_markup=kb)
            return
        if not raw.startswith("https://"):
            _pending_admin_action[message.from_user.id] = "set_miniapp_url"
            await message.answer(
                "❌ URL <code>https://</code> bilan boshlanishi shart (masalan: <code>https://xon-mafia.onrender.com/app</code>).",
                parse_mode="HTML",
                reply_markup=admin_cancel_input_kb(),
            )
            return
        saved_url = await db.set_miniapp_url(raw)
        await db.log_admin_action(message.from_user.id, "set_miniapp_url", details=saved_url[:100])
        kb = await _admin_home_markup(db, message.from_user.id, config)
        await message.answer(f"✅ Mini App URL saqlandi:\n<code>{escape(saved_url)}</code>", parse_mode="HTML", reply_markup=kb)
        return


# ---------------- MAINTENANCE, AUDIT LOG, PROMOS & BROADCAST CONFIRM ----------------

@router.message(Command("maintenance"))
async def cmd_maintenance(message: Message, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    cur = await db.is_maintenance()
    new_val = await db.set_maintenance(not cur)
    await db.log_admin_action(message.from_user.id, "maintenance", details="ON" if new_val else "OFF")
    status = "🔴 Texnik ishlar rejimi YOQILDI (yangi o'yinlar to'xtatildi)." if new_val else "🟢 Texnik ishlar rejimi O'CHIRILDI."
    await message.answer(status)


@router.message(Command("add_promo"))
async def cmd_add_promo(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    parts = (command.args or "").split()
    if len(parts) != 4 or not all(p.isdigit() for p in parts[1:]):
        await message.answer(
            "Format: <code>/add_promo KOD coin olmos limit</code>\n"
            "Misol: <code>/add_promo XON2026 300 3 50</code>",
            parse_mode="HTML",
        )
        return
    ok, msg = await db.create_promo(parts[0], int(parts[1]), int(parts[2]), int(parts[3]))
    if ok:
        await db.log_admin_action(message.from_user.id, "add_promo", parts[0].upper(), f"{parts[1]}c/{parts[2]}o/{parts[3]}")
    promos = await db.list_promos()
    await message.answer(msg, parse_mode="HTML", reply_markup=admin_promos_kb(promos))


@router.message(Command("del_promo"))
async def cmd_del_promo(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    code = (command.args or "").strip().upper()
    if not code:
        await message.answer("Format: <code>/del_promo KOD</code>", parse_mode="HTML")
        return
    removed = await db.delete_promo(code)
    if removed:
        await db.log_admin_action(message.from_user.id, "del_promo", code)
    promos = await db.list_promos()
    await message.answer(
        "✅ Promokod o'chirildi." if removed else "❌ Topilmadi.",
        reply_markup=admin_promos_kb(promos),
    )


@router.callback_query(F.data == "adm:bcast_go")
async def cb_admin_broadcast_confirm(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config) or cb.bot is None:
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    pending = _pending_broadcast.pop(cb.from_user.id, None)
    if pending is None:
        await cb.answer("⏳ Tasdiqlash muddati tugagan.", show_alert=True)
        return
    src_chat_id, src_msg_id, scope = pending
    await cb.answer("📢 Yuborilmoqda...")
    await _safe_edit(cb, "📢 <b>Broadcast ketmoqda...</b>")
    sent, failed = await _run_broadcast(
        cb.bot,
        db,
        source_chat_id=src_chat_id,
        source_message_id=src_msg_id,
        scope=scope,
    )
    await db.log_admin_action(cb.from_user.id, "broadcast", scope, f"sent={sent}, failed={failed}")
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(
        cb,
        f"✅ <b>Broadcast yakunlandi!</b> ({scope})\n📨 Yuborildi: <b>{sent:,}</b> · ❌ Xato: <b>{failed:,}</b>",
        reply_markup=kb,
    )


@router.callback_query(F.data == "adm:maint")
async def cb_admin_maintenance(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    cur = await db.is_maintenance()
    new_val = await db.set_maintenance(not cur)
    await db.log_admin_action(cb.from_user.id, "maintenance", details="ON" if new_val else "OFF")
    await cb.answer("🔴 Texnik rejim YOQILDI" if new_val else "🟢 Texnik rejim O'CHIRILDI", show_alert=True)
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(cb, await _build_admin_home_text(db, game_manager), reply_markup=kb)


@router.message(Command("set_audit_chat", "setaudit"))
async def cmd_set_audit_chat(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config) or message.from_user is None:
        return
    if not (command.args or "").strip():
        cur = await db.get_admin_log_chat()
        cur_str = f"<code>{cur}</code>" if cur is not None else "<i>ulanmagan</i>"
        await message.answer(
            f"🧾 <b>Audit guruhi:</b> {cur_str}\n\n"
            "Ulash: <code>/set_audit_chat -1001234567890</code> yoki <code>/set_audit_chat @kanal</code>\n"
            "Uzish: <code>/set_audit_chat off</code>",
            parse_mode="HTML",
        )
        return
    _, res_msg = await _apply_audit_log_chat(message.bot, db, message.from_user.id, command.args or "")
    await message.answer(res_msg, parse_mode="HTML")


@router.callback_query(F.data == "adm:audit")
@router.callback_query(F.data.startswith("adm:audit:"))
async def cb_admin_audit(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    category = parts[2] if len(parts) >= 3 and parts[2] in ("all", "admin", "group") else "all"
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
    text, has_next, mirror_on = await _build_audit_text(db, category=category, page=page)
    await _safe_edit(
        cb,
        text,
        reply_markup=admin_audit_kb(
            category=category,
            page=page,
            has_next=has_next,
            mirror_on=mirror_on,
            is_owner=_is_owner_id(cb.from_user.id, config),
        ),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:audit_mirror:"))
async def cb_admin_audit_mirror(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi o'zgartira oladi!", show_alert=True)
        return
    parts = (cb.data or "").split(":")
    category = parts[2] if len(parts) >= 3 and parts[2] in ("all", "admin", "group") else "all"
    page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
    cur = await db.is_audit_mirror_enabled()
    new_val = await db.set_audit_mirror_enabled(not cur)
    await db.log_admin_action(cb.from_user.id, "audit_mirror_groups", details="ON" if new_val else "OFF")
    text, has_next, mirror_on = await _build_audit_text(db, category=category, page=page)
    await _safe_edit(
        cb,
        text,
        reply_markup=admin_audit_kb(
            category=category,
            page=page,
            has_next=has_next,
            mirror_on=mirror_on,
            is_owner=True,
        ),
    )
    await cb.answer("🪞 Guruh loglarini Audit'ga uzatish YOQILDI" if new_val else "🪞 Guruh loglarini Audit'ga uzatish O'CHIRILDI")


@router.callback_query(F.data.in_({"adm:csv:audit", "adm:csv:olmos"}))
async def cb_admin_csv_export(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config) or cb.bot is None or cb.message is None:
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    kind = (cb.data or "").split(":")[-1]
    if kind == "audit":
        rows = await db.get_audit_csv_rows(limit=500)
        data = build_csv_bytes(rows, ["id", "category", "chat_id", "admin_id", "action", "target", "details", "created_at"])
        fname = "xon_mafia_audit_logs.csv"
        caption = f"🧾 Audit Markazi Loglari ({len(rows)} yozuv)"
    else:
        rows = await db.get_olmos_tx_csv_rows(limit=500)
        data = build_csv_bytes(rows, ["id", "user_id", "full_name", "currency", "amount", "reason", "created_at"])
        fname = "xon_mafia_olmos_audit.csv"
        caption = f"💎 Olmos Tranzaksiyalari ({len(rows)} yozuv)"
    doc = BufferedInputFile(data, filename=fname)
    try:
        await cb.bot.send_document(cb.message.chat.id, document=doc, caption=caption)
        await cb.answer("📥 CSV fayl yuborildi!")
    except TelegramAPIError:
        await cb.answer("❌ Fayl yuborishda xatolik.", show_alert=True)


@router.callback_query(F.data == "adm:subadmins")
async def cb_admin_subadmins(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi boshqara oladi!", show_alert=True)
        return
    subs = await db.list_sub_admins()
    lines = [f"👮 <b>SUB-ADMINLAR ({len(subs)} ta)</b>", ""]
    if not subs:
        lines.append("<i>Hozircha Sub-Admin tayinlanmagan.</i>")
    else:
        for s in subs:
            un = f" (@{escape(s['username'])})" if s.get("username") else ""
            lines.append(f"• <b>{escape(s['full_name'])}</b>{un} — <code>{s['user_id']}</code>")
    lines.append("\n<i>O'chirish uchun ustiga bosing.</i>")
    await _safe_edit(cb, "\n".join(lines), reply_markup=admin_subadmins_kb(subs))
    await cb.answer()


@router.callback_query(F.data == "adm:addsub")
async def cb_admin_add_sub(cb: CallbackQuery, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi qo'sha oladi!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "add_subadmin"
    await _safe_edit(
        cb,
        "👮 <b>SUB-ADMIN QO'SHISH</b>\n\n"
        "Foydalanuvchining <b>Telegram ID</b> sini yoki <b>@username</b> ini yuboring:",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:delsub:"))
async def cb_admin_del_sub(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi o'chira oladi!", show_alert=True)
        return
    raw = (cb.data or "").split(":")[-1]
    if raw.isdigit():
        await db.remove_sub_admin(int(raw))
        await db.log_admin_action(cb.from_user.id, "del_subadmin", raw)
    await cb.answer("🗑️ Sub-Admin olib tashlandi.")
    await cb_admin_subadmins(cb, db, config)


@router.callback_query(F.data == "adm:miniapp")
async def cb_admin_toggle_miniapp(
    cb: CallbackQuery,
    db: Database,
    game_manager: GameManager,
    config: Config,
) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi boshqara oladi!", show_alert=True)
        return
    cur = await db.is_miniapp_enabled()
    new_val = await db.set_miniapp_enabled(not cur)
    await db.log_admin_action(cb.from_user.id, "miniapp_toggle", details="ON" if new_val else "OFF")
    await cb.answer("📱 Mini App YOQILDI" if new_val else "📴 Mini App O'CHIRILDI", show_alert=True)
    kb = await _admin_home_markup(db, cb.from_user.id, config)
    await _safe_edit(cb, await _build_admin_home_text(db, game_manager), reply_markup=kb)


@router.callback_query(F.data == "adm:miniapp_url")
async def cb_admin_miniapp_url(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi sozlay oladi!", show_alert=True)
        return
    cur_url = await db.get_miniapp_url()
    _pending_admin_action[cb.from_user.id] = "set_miniapp_url"
    cur_str = f"<code>{escape(cur_url)}</code>" if cur_url else "<i>O'rnatilmagan</i>"
    await _safe_edit(
        cb,
        "🔗 <b>MINI APP URL SOZLASH</b>\n\n"
        f"Joriy URL: {cur_str}\n\n"
        "Render yoki boshqa HTTPS manzilingizni yuboring:\n"
        "<code>https://sizning-servis.onrender.com/app</code>\n\n"
        "<i>Avtomatik env URL ga qaytarish uchun <code>auto</code> yozing.</i>",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.message(Command("miniapp"))
async def cmd_admin_miniapp(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config) or message.from_user is None:
        return
    arg = (command.args or "").strip()
    if not arg:
        on = await db.is_miniapp_enabled()
        url = await db.get_miniapp_url()
        await message.answer(
            f"📱 <b>Mini App holati:</b> {'🟢 ON' if on else '🔴 OFF'}\n"
            f"🔗 URL: <code>{escape(url or 'ulanmagan')}</code>\n\n"
            "• <code>/miniapp on</code> · <code>/miniapp off</code>\n"
            "• <code>/miniapp https://.../app</code>",
            parse_mode="HTML",
        )
        return
    low = arg.lower()
    if low in ("on", "1", "yoq"):
        await db.set_miniapp_enabled(True)
        await db.log_admin_action(message.from_user.id, "miniapp_toggle", details="ON")
        await message.answer("📱 Mini App <b>YOQILDI</b>!", parse_mode="HTML")
        return
    if low in ("off", "0", "ochir"):
        await db.set_miniapp_enabled(False)
        await db.log_admin_action(message.from_user.id, "miniapp_toggle", details="OFF")
        await message.answer("📴 Mini App <b>O'CHIRILDI</b>!", parse_mode="HTML")
        return
    if arg.startswith("https://"):
        saved = await db.set_miniapp_url(arg)
        await db.log_admin_action(message.from_user.id, "set_miniapp_url", details=saved[:100])
        await message.answer(f"✅ Mini App URL saqlandi:\n<code>{escape(saved)}</code>", parse_mode="HTML")
        return
    await message.answer("❌ Noto'g'ri format. <code>/miniapp on</code>, <code>/miniapp off</code> yoki <code>https://...</code> yozing.", parse_mode="HTML")


@router.callback_query(F.data == "adm:logchat")
async def cb_admin_logchat(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy bot egasi sozlay oladi!", show_alert=True)
        return
    cur = await db.get_admin_log_chat()
    _pending_admin_action[cb.from_user.id] = "set_logchat"
    cur_str = f"<code>{cur}</code>" if cur is not None else "<i>O'rnatilmagan</i>"
    await _safe_edit(
        cb,
        "📋 <b>AUDIT LOG GURUHI</b>\n\n"
        f"Joriy Audit chat ID: {cur_str}\n\n"
        "Guruh yoki kanal ID sini (<code>-100...</code>) yoki <code>@username</code> yuboring\n"
        "yoki o'chirish uchun <code>off</code> yozing:\n"
        "<i>Bot o'sha chatda admin bo'lishi shart. ID olish uchun guruhda <code>/id</code> yozing.</i>",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:prices:roles")
async def cb_admin_prices_roles(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    role_prices = await db.get_all_role_prices()
    await _safe_edit(
        cb,
        "🎭 <b>ROL DO'KONI NARXLARI</b>\n\nNarxini o'zgartirmoqchi bo'lgan rolni bosing:",
        reply_markup=admin_role_prices_kb(role_prices),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:prole:"))
async def cb_admin_edit_role_price(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    role_val = (cb.data or "").split(":")[2]
    try:
        rid = RoleId(role_val)
        role = ROLES[rid]
    except (ValueError, KeyError):
        await cb.answer("❌ Rol topilmadi.", show_alert=True)
        return
    cur_c, cur_o = await db.get_role_price(role_val)
    _pending_admin_action[cb.from_user.id] = f"prole:{role_val}"
    await _safe_edit(
        cb,
        f"🎭 <b>{role.label}</b> — joriy narxi: <b>{format_price_pair(cur_c, cur_o)}</b>\n\n"
        "Yangi narxni yuboring:\n"
        "• <code>800</code> — joriy valyutada\n"
        "• <code>800 coin</code> — faqat Xon Coin da\n"
        "• <code>15 olmos</code> — faqat Olmos da",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:prices:gifts")
async def cb_admin_prices_gifts(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    gift_prices = await db.get_all_gift_prices()
    await _safe_edit(
        cb,
        "🎁 <b>SOVG'ALAR NARXLARI</b>\n\nNarxini o'zgartirmoqchi bo'lgan sovg'ani bosing:",
        reply_markup=admin_gift_prices_kb(gift_prices),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:pgift:"))
async def cb_admin_edit_gift_price(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    gid = (cb.data or "").split(":")[2]
    gift = get_gift(gid)
    if gift is None:
        await cb.answer("❌ Sovg'a topilmadi.", show_alert=True)
        return
    cur_c, cur_o = await db.get_gift_price(gid)
    _pending_admin_action[cb.from_user.id] = f"pgift:{gid}"
    await _safe_edit(
        cb,
        f"🎁 <b>{gift.label}</b> — joriy narxi: <b>{format_price_pair(cur_c, cur_o)}</b>\n\n"
        "Yangi narxni yuboring:\n"
        "• <code>300</code> — joriy valyutada\n"
        "• <code>300 coin</code> — faqat Xon Coin da\n"
        "• <code>10 olmos</code> — faqat Olmos da",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:promos")
async def cb_admin_promos(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    promos = await db.list_promos()
    await _safe_edit(cb, await _build_promos_admin_text(db), reply_markup=admin_promos_kb(promos))
    await cb.answer()


@router.callback_query(F.data == "adm:add_promo")
async def cb_admin_add_promo(cb: CallbackQuery, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "add_promo"
    await _safe_edit(
        cb,
        "🏷️ <b>PROMOKOD YARATISH</b>\n\n"
        "Format: <code>KOD coin olmos limit</code>\n"
        "Misol: <code>XON2026 300 3 50</code>",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:del_promo:"))
async def cb_admin_del_promo(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    code = (cb.data or "adm:del_promo:")[len("adm:del_promo:"):]
    if await db.delete_promo(code):
        await db.log_admin_action(cb.from_user.id, "del_promo", code)
    promos = await db.list_promos()
    await cb.answer("🗑️ Promokod o'chirildi.")
    await _safe_edit(cb, await _build_promos_admin_text(db), reply_markup=admin_promos_kb(promos))


# ---------------- EXCHANGE RATES ADMIN CONTROLS ----------------

@router.message(Command("set_rate", "set_rates"))
async def cmd_set_rates(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if message.from_user is None or not await _has_admin_access(message.from_user.id, db, config):
        return
    parts = (command.args or "").split()
    if len(parts) == 1 and parts[0].isdigit():
        b, sl = await db.set_exchange_rates(buy_price=int(parts[0]))
    elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        b, sl = await db.set_exchange_rates(buy_price=int(parts[0]), sell_price=int(parts[1]))
    else:
        await message.answer(
            "Format: <code>/set_rate &lt;sotib_olish&gt; [sotish]</code>\n"
            "Misol: <code>/set_rate 500 250</code>",
            parse_mode="HTML",
        )
        return
    await db.log_admin_action(message.from_user.id, "set_rates", details=f"buy={b}, sell={sl}")
    await message.answer(
        "✅ Kurs yangilandi!\n\n" + await _build_rates_admin_text(db),
        parse_mode="HTML",
        reply_markup=await _admin_rates_markup(db),
    )


@router.message(Command("set_exchange_limit"))
async def cmd_set_exchange_limit(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if message.from_user is None or not await _has_admin_access(message.from_user.id, db, config):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer(
            "Format: <code>/set_exchange_limit &lt;kunlik_olmos&gt;</code> (0 = cheksiz)\n"
            "Misol: <code>/set_exchange_limit 5</code>",
            parse_mode="HTML",
        )
        return
    val = await db.set_exchange_daily_limit(int(raw))
    await db.log_admin_action(message.from_user.id, "set_exchange_limit", details=str(val))
    await message.answer(
        "✅ Kunlik almashish limiti saqlandi!\n\n" + await _build_rates_admin_text(db),
        parse_mode="HTML",
        reply_markup=await _admin_rates_markup(db),
    )


@router.message(Command("set_transfer_limit"))
async def cmd_set_transfer_limit(
    message: Message,
    command: CommandObject,
    db: Database,
    config: Config,
) -> None:
    if message.from_user is None or not await _has_admin_access(message.from_user.id, db, config):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer(
            "Format: <code>/set_transfer_limit &lt;coin&gt; &lt;olmos&gt;</code> (0 = cheksiz)\n"
            "Misol: <code>/set_transfer_limit 5000 50</code>",
            parse_mode="HTML",
        )
        return
    c_lim, o_lim = await db.set_transfer_limits(coin_limit=int(parts[0]), olmos_limit=int(parts[1]))
    await db.log_admin_action(message.from_user.id, "set_transfer_limit", details=f"{c_lim}c/{o_lim}o")
    await message.answer(
        "✅ Kunlik o'tkazma limitlari saqlandi!\n\n" + await _build_rates_admin_text(db),
        parse_mode="HTML",
        reply_markup=await _admin_rates_markup(db),
    )


@router.callback_query(F.data == "adm:rates")
async def cb_admin_rates(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    await _safe_edit(cb, await _build_rates_admin_text(db), reply_markup=await _admin_rates_markup(db))
    await cb.answer()


@router.callback_query(F.data.startswith("adm:rbuy:"))
async def cb_admin_rate_buy(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    delta = int((cb.data or "adm:rbuy:0").split(":")[2])
    cur_buy, _ = await db.get_exchange_rates()
    new_buy, new_sell = await db.set_exchange_rates(buy_price=max(10, cur_buy + delta))
    await db.log_admin_action(cb.from_user.id, "set_rates", details=f"buy={new_buy}, sell={new_sell}")
    await cb.answer(f"📈 Kurs: {new_buy:,} 💵 = 1 💎")
    await _safe_edit(cb, await _build_rates_admin_text(db), reply_markup=await _admin_rates_markup(db))


@router.callback_query(F.data.startswith("adm:rsell:"))
async def cb_admin_rate_sell(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    delta = int((cb.data or "adm:rsell:0").split(":")[2])
    _, cur_sell = await db.get_exchange_rates()
    new_buy, new_sell = await db.set_exchange_rates(sell_price=max(10, cur_sell + delta))
    await db.log_admin_action(cb.from_user.id, "set_rates", details=f"buy={new_buy}, sell={new_sell}")
    await cb.answer(f"📉 Sotish kursi: {new_sell:,} 💵")
    await _safe_edit(cb, await _build_rates_admin_text(db), reply_markup=await _admin_rates_markup(db))


@router.callback_query(F.data.startswith("adm:exlim:"))
async def cb_admin_exchange_limit(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    tok = (cb.data or "adm:exlim:0").split(":")[2]
    cur_lim = await db.get_exchange_daily_limit()
    if tok == "zero":
        new_lim = await db.set_exchange_daily_limit(0)
    elif tok == "def5":
        new_lim = await db.set_exchange_daily_limit(5)
    else:
        delta = int(tok)
        new_lim = await db.set_exchange_daily_limit(max(0, cur_lim + delta))
    await db.log_admin_action(cb.from_user.id, "set_exchange_limit", details=str(new_lim))
    lbl = f"{new_lim:,} 💎/kun" if new_lim > 0 else "♾️ Cheksiz"
    await cb.answer(f"⏳ Kunlik limit: {lbl}")
    await _safe_edit(cb, await _build_rates_admin_text(db), reply_markup=await _admin_rates_markup(db))


@router.callback_query(F.data == "adm:toggle_sell")
async def cb_admin_toggle_sell(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    cur = await db.is_olmos_sell_enabled()
    new_val = await db.set_olmos_sell_enabled(not cur)
    await db.log_admin_action(cb.from_user.id, "toggle_olmos_sell", details="ON" if new_val else "OFF")
    await cb.answer("🔓 Olmos sotish YOQILDI" if new_val else "🔒 Olmos sotish O'CHIRILDI", show_alert=True)
    await _safe_edit(cb, await _build_rates_admin_text(db), reply_markup=await _admin_rates_markup(db))


@router.callback_query(F.data == "adm:set_rates")
async def cb_admin_set_rates_prompt(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "set_rates"
    await _safe_edit(
        cb,
        "💱 <b>ANIQ KURS KIRITISH</b>\n\n"
        "Format: <code>sotib_olish</code> yoki <code>sotib_olish sotish</code>\n"
        "Misol: <code>500</code> (500 💵 = 1 💎)",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:set_exlim")
async def cb_admin_set_exlim_prompt(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "set_exlim"
    await _safe_edit(
        cb,
        "⏳ <b>KUNLIK ALMASHISH LIMITI</b>\n\n"
        "Bir foydalanuvchi 24 soat ichida Xon Coin dan nechta 💎 Olmos ola olishini kiriting "
        "(<code>0</code> = cheksiz):\nMisol: <code>5</code>",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:set_trlim")
async def cb_admin_set_trlim_prompt(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not await _has_admin_access(cb.from_user.id, db, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    _pending_admin_action[cb.from_user.id] = "set_trlim"
    await _safe_edit(
        cb,
        "💸 <b>KUNLIK O'TKAZMA LIMITLARI (/money va /give)</b>\n\n"
        "Format: <code>coin_limit olmos_limit</code> (<code>0</code> = cheksiz)\n"
        "Misol: <code>5000 50</code>",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


# ---------------- ADMIN UNIFIED PRICES MANAGER ----------------

def parse_price_input(raw: str, *, default_is_olmos: bool = False) -> Optional[Tuple[int, int]]:
    """Parse admin price input into (coin, olmos).

    Supported formats:
      - '1500' -> keeps item's current currency (coin or olmos)
      - '1500 coin' / '1500 💵' -> (1500, 0)
      - '50 olmos' / '50 💎' -> (0, 50)
      - '1000 10' -> (1000, 10)
    """
    tokens = (raw or "").strip().split()
    if not tokens or len(tokens) > 2:
        return None
    n1_str = tokens[0].replace(",", "").replace("_", "")
    if not n1_str.isdigit():
        return None
    n1 = int(n1_str)

    if len(tokens) == 1:
        if n1 <= 0:
            return None
        return (0, n1) if default_is_olmos else (n1, 0)

    t2 = tokens[1].lower()
    if t2 in ("coin", "xon", "xon_coin", "pul", "💵"):
        return (n1, 0) if n1 > 0 else None
    if t2 in ("olmos", "diamond", "diamonds", "💎", "ol"):
        return (0, n1) if n1 > 0 else None
    n2_str = t2.replace(",", "").replace("_", "")
    if n2_str.isdigit():
        n2 = int(n2_str)
        if n1 == 0 and n2 == 0:
            return None
        return (n1, n2)
    return None


@router.callback_query(F.data == "adm:prices")
async def cb_admin_prices_hub(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    nc, oc = await db.get_case_prices()
    cc, co = await db.get_clan_create_price_pair()
    vip = await db.get_vip_price()
    buy_r, _ = await db.get_exchange_rates()
    ex_lim = await db.get_exchange_daily_limit()
    lim_txt = f"{ex_lim} 💎/kun" if ex_lim > 0 else "♾️"
    text = (
        "💰 <b>BARCHA NARXLAR BOSHQARUVI</b>\n\n"
        f"• 📦 Oddiy sandiq: <b>{nc:,} 💵</b> · 💎 Olmos sandig'i: <b>{oc:,} 💎</b>\n"
        f"• 🏰 Klan ochish: <b>{format_price_pair(cc, co)}</b>\n"
        f"• 👑 VIP (30 kun): <b>{vip:,} 💎</b>\n"
        f"• 💱 Kurs: <b>{buy_r:,} 💵 = 1 💎</b> · ⏳ Limit: <b>{lim_txt}</b>\n\n"
        "👇 Tahrirlash uchun bo'limni tanlang:"
    )
    await _safe_edit(cb, text, reply_markup=admin_prices_hub_kb())
    await cb.answer()


@router.callback_query(F.data == "adm:prices:heroes")
async def cb_admin_prices_heroes(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    hero_prices = await db.get_all_hero_prices()
    await _safe_edit(
        cb,
        "🦸 <b>GEROYLAR NARXLARI</b>\n\nNarxini o'zgartirmoqchi bo'lgan geroyni bosing:",
        reply_markup=admin_hero_prices_kb(hero_prices),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:prices:items")
async def cb_admin_prices_items(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    item_prices = await db.get_all_item_prices()
    await _safe_edit(
        cb,
        "🛒 <b>BUYUMLAR NARXLARI</b>\n\nNarxini o'zgartirmoqchi bo'lgan buyumni bosing:",
        reply_markup=admin_item_prices_kb(item_prices),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:prices:other")
async def cb_admin_prices_other(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    nc, oc = await db.get_case_prices()
    cc, co = await db.get_clan_create_price_pair()
    await _safe_edit(
        cb,
        "📦 <b>SANDIQLAR VA KLAN NARXLARI</b>\n\nO'zgartirish uchun kerakli tugmani bosing:",
        reply_markup=admin_other_prices_kb(nc, oc, format_price_pair(cc, co, short=True)),
    )
    await cb.answer()


@router.callback_query(F.data == "adm:prices:reset")
async def cb_admin_prices_reset(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    await db.reset_all_custom_prices()
    await db.log_admin_action(cb.from_user.id, "reset_prices")
    await cb.answer("♻️ Barcha narxlar asl holatiga qaytarildi!", show_alert=True)
    await cb_admin_prices_hub(cb, db, config)


@router.callback_query(F.data.startswith("adm:phero:"))
async def cb_admin_edit_hero_price(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    hero_id = (cb.data or "").split(":")[2]
    hero = get_hero(hero_id)
    if hero is None:
        await cb.answer("❌ Geroy topilmadi.", show_alert=True)
        return
    cur_c, cur_o = await db.get_hero_price(hero_id)
    _pending_admin_action[cb.from_user.id] = f"phero:{hero_id}"
    await _safe_edit(
        cb,
        f"🦸 <b>{hero.label}</b> — joriy narxi: <b>{format_price_pair(cur_c, cur_o)}</b>\n\n"
        "Yangi narxni yuboring:\n"
        "• <code>1500</code> — joriy valyutada\n"
        "• <code>1500 coin</code> — faqat Xon Coin da\n"
        "• <code>50 olmos</code> — faqat Olmos da",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adm:pitem:"))
async def cb_admin_edit_item_price(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    item_id = (cb.data or "").split(":")[2]
    item = get_item(item_id)
    if item is None:
        await cb.answer("❌ Buyum topilmadi.", show_alert=True)
        return
    cur_c, cur_o = await db.get_item_price(item_id)
    _pending_admin_action[cb.from_user.id] = f"pitem:{item_id}"
    await _safe_edit(
        cb,
        f"🛒 <b>{item.label}</b> — joriy narxi: <b>{format_price_pair(cur_c, cur_o)}</b>\n\n"
        "Yangi narxni yuboring:\n"
        "• <code>500</code> — joriy valyutada\n"
        "• <code>500 coin</code> — faqat Xon Coin da\n"
        "• <code>12 olmos</code> — faqat Olmos da",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.in_({"adm:pcase:normal", "adm:pcase:olmos", "adm:pclan"}))
async def cb_admin_edit_other_price(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    key = (cb.data or "")[len("adm:"):]
    nc, oc = await db.get_case_prices()
    cp = await db.get_clan_create_price()
    _pending_admin_action[cb.from_user.id] = key
    if key == "pcase:normal":
        prompt = f"📦 <b>Oddiy sandiq</b> (hozir: {nc:,} 💵)\n\nYangi narxni 💵 Xon Coin da yuboring:"
    elif key == "pcase:olmos":
        prompt = f"💎 <b>Olmos sandig'i</b> (hozir: {oc:,} 💎)\n\nYangi narxni 💎 Olmos da yuboring:"
    else:
        cc, co = await db.get_clan_create_price_pair()
        prompt = (
            f"🏰 <b>Klan ochish</b> (hozir: {format_price_pair(cc, co)})\n\n"
            "Yangi narxni yuboring (masalan: <code>15 olmos</code> yoki <code>1000 coin</code>):"
        )
    await _safe_edit(cb, prompt, reply_markup=admin_cancel_input_kb())
    await cb.answer()


# ---------------- NIGHT / DAY PHASE MEDIA MANAGER ----------------

_MEDIA_TYPE_LABELS = {
    "photo": "🖼️ Rasm",
    "animation": "🎞️ GIF",
    "video": "🎬 Video",
}


def extract_phase_media(message: Message) -> Optional[Tuple[str, str]]:
    """Extract (media_type, file_id) from a message (or its replied message) for Night/Day media."""
    candidates = [message]
    if message.reply_to_message is not None:
        candidates.append(message.reply_to_message)
    for msg in candidates:
        if msg.photo:
            return "photo", msg.photo[-1].file_id
        if msg.animation:
            return "animation", msg.animation.file_id
        if msg.video:
            return "video", msg.video.file_id
    return None


async def _build_phase_media_admin_text(db: Database) -> str:
    media_map = await db.get_all_phase_media()
    n_val = media_map["night"]
    d_val = media_map["day"]
    n_status = f"✅ {_MEDIA_TYPE_LABELS.get(n_val[0], n_val[0])}" if n_val else "⚪ O'rnatilmagan"
    d_status = f"✅ {_MEDIA_TYPE_LABELS.get(d_val[0], d_val[0])}" if d_val else "⚪ O'rnatilmagan"
    return (
        "🖼️ <b>TUN VA KUN RASMLARI</b>\n\n"
        f"🌃 <b>Tun rasmi:</b> {n_status}\n"
        f"🌅 <b>Kun rasmi:</b> {d_status}\n\n"
        "<i>Tun kirganda va tong otganda ushbu rasm / GIF / video xabar bilan birga guruhga yuboriladi.</i>\n"
        "Guruhlarda alohida rasm qo'yish: rasmga reply qilib <code>/setnight</code> yoki <code>/setday</code>"
    )


@router.callback_query(F.data == "adm:media")
async def cb_admin_phase_media(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    media_map = await db.get_all_phase_media()
    await _safe_edit(
        cb,
        await _build_phase_media_admin_text(db),
        reply_markup=admin_phase_media_kb(
            has_night=media_map["night"] is not None,
            has_day=media_map["day"] is not None,
        ),
    )
    await cb.answer()


@router.callback_query(F.data.in_({"adm:media:set:night", "adm:media:set:day"}))
async def cb_admin_phase_media_set(cb: CallbackQuery, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    phase = (cb.data or "").split(":")[-1]
    _pending_admin_action[cb.from_user.id] = f"set_media:{phase}"
    label = "🌃 TUN" if phase == "night" else "🌅 KUN (TONG)"
    await _safe_edit(
        cb,
        f"🖼️ <b>{label} RASMINI O'RNATISH</b>\n\n"
        "Shu chatga <b>rasm</b>, <b>GIF</b> yoki <b>qisqa video</b> yuboring.",
        reply_markup=admin_cancel_input_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.in_({"adm:media:view:night", "adm:media:view:day"}))
async def cb_admin_phase_media_view(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config) or cb.bot is None or cb.message is None:
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    phase = (cb.data or "").split(":")[-1]
    media = await db.get_phase_media(phase)
    if media is None:
        await cb.answer("⚪ Hali o'rnatilmagan.", show_alert=True)
        return
    mtype, fid = media
    sample = (
        "🌃 <b>1-TUN KIRIB KELDI</b>  ·  ⏳ 45s\n\n<i>Ko'chalar jimjit... Shahar uyquga ketdi.</i>"
        if phase == "night"
        else "🌅 <b>1-TONG OTDI</b>\n\n<i>Quyosh chiqdi, shahar uyg'onmoqda...</i>"
    )
    try:
        if mtype == "photo":
            await cb.bot.send_photo(cb.message.chat.id, photo=fid, caption=sample, parse_mode="HTML")
        elif mtype == "animation":
            await cb.bot.send_animation(cb.message.chat.id, animation=fid, caption=sample, parse_mode="HTML")
        else:
            await cb.bot.send_video(cb.message.chat.id, video=fid, caption=sample, parse_mode="HTML")
    except TelegramAPIError:
        await cb.answer("❌ Media yuborishda xatolik.", show_alert=True)
        return
    await cb.answer()


@router.callback_query(F.data.in_({"adm:media:del:night", "adm:media:del:day"}))
async def cb_admin_phase_media_del(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_admin_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat adminlar uchun!", show_alert=True)
        return
    phase = (cb.data or "").split(":")[-1]
    await db.clear_phase_media(phase)
    await db.log_admin_action(cb.from_user.id, f"del_media_{phase}")
    media_map = await db.get_all_phase_media()
    await cb.answer("🗑️ O'chirildi.")
    await _safe_edit(
        cb,
        await _build_phase_media_admin_text(db),
        reply_markup=admin_phase_media_kb(
            has_night=media_map["night"] is not None,
            has_day=media_map["day"] is not None,
        ),
    )


@router.message(Command("set_night_media", "set_day_media"))
async def cmd_admin_set_phase_media(message: Message, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    cmd = ((message.text or message.caption or "").split()[0].lstrip("/").split("@")[0]).lower()
    phase = "night" if "night" in cmd else "day"
    extracted = extract_phase_media(message)
    if extracted is None:
        await message.answer(
            f"🖼️ Rasm, GIF yoki videoga reply qilib <code>/{cmd}</code> yozing.",
            parse_mode="HTML",
        )
        return
    mtype, fid = extracted
    await db.set_phase_media(phase, mtype, fid)
    await db.log_admin_action(message.from_user.id, f"set_media_{phase}", details=mtype)
    label = "🌃 Tun" if phase == "night" else "🌅 Kun"
    await message.answer(f"✅ Global <b>{label}</b> rasmi saqlandi!", parse_mode="HTML")


@router.message(Command("del_night_media", "del_day_media"))
async def cmd_admin_del_phase_media(message: Message, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    cmd = ((message.text or "").split()[0].lstrip("/").split("@")[0]).lower()
    phase = "night" if "night" in cmd else "day"
    removed = await db.clear_phase_media(phase)
    label = "🌃 Tun" if phase == "night" else "🌅 Kun"
    await message.answer(
        f"🗑️ Global <b>{label}</b> rasmi o'chirildi." if removed else f"⚪ {label} rasmi o'rnatilmagan edi.",
        parse_mode="HTML",
    )


async def _build_db_status_text(db: Database, config: Optional[Config] = None) -> Tuple[str, str, bool]:
    st = await db.get_db_status()
    p = st["primary"]
    b = st["backup"]
    ns = get_neon_monitor_state()
    thr = float(getattr(config, "neon_compute_threshold_hours", 97.0) or 97.0) if config else 97.0
    interval_h = max(1, round((getattr(config, "neon_check_interval_seconds", 18000) or 18000) / 3600)) if config else 5
    active_lbl = "🔵 Primary" if st["active_role"] == "primary" else "🟢 Zaxira (Failover)"
    p_state = "🟢 Online" if p["online"] else "🔴 Offline"
    b_state = ("🟢 Online" if b["online"] else "🔴 Offline") if b["configured"] else "⚪ Ulanmagan"

    lines = [
        "🗄️ <b>MA'LUMOTLAR BAZASI VA SUPABASE ZAXIRA</b>\n",
        f"⚡ Faol baza: <b>{active_lbl}</b>",
        f"🔵 <b>Primary:</b> {p_state} · <code>{escape(p['masked'])}</code> · User: <b>{p['users']:,}</b>",
    ]
    if p["error"]:
        lines.append(f"   ⚠️ <i>{escape(p['error'][:120])}</i>")

    if b["configured"]:
        lines.append(
            f"🟢 <b>Zaxira (Supabase):</b> {b_state} · <code>{escape(b['masked'])}</code> · User: <b>{b['users']:,}</b>"
        )
        if b["error"]:
            lines.append(f"   ⚠️ <i>{escape(b['error'][:120])}</i>")
        resync_note = " ⚠️ <i>(Qayta sinxronlash tavsiya etiladi)</i>" if st["needs_resync"] else ""
        lines.append(
            f"\n🔄 Replikatsiya paketlari: <b>{st['replicated_batches']:,}</b> · Xatolar: <b>{st['replication_errors']}</b>{resync_note}"
        )
        if st["last_sync_info"]:
            lines.append(f"🕒 Oxirgi sinxronlash: <b>{escape(st['last_sync_info'])}</b> ({st['last_sync_at'][:19]} UTC)")
        if st["failover_count"]:
            lines.append(f"🛡️ Failover soni: <b>{st['failover_count']}</b> ({escape(st['last_failover_reason'][:90])})")
    else:
        lines.append(
            "\nℹ️ Zaxira ulanmagan. Render Environment Variables ga <code>SUPABASE_DATABASE_URL</code> kiriting."
        )

    cu_txt = f"<b>{ns.last_compute_hours:.2f} / 100 soat</b>" if ns.last_compute_hours is not None else "<i>o'lchanmagan</i>"
    last_chk = ns.last_check_at or "hali yo'q"
    lines.append(
        f"\n⏱️ <b>Neon Monitor (har {interval_h} soat):</b> Compute: {cu_txt} · Chegara: <b>{thr:.0f}h</b>\n"
        f"🔎 Oxirgi tekshiruv: <code>{escape(last_chk)}</code>"
    )
    if ns.last_message:
        lines.append(f"   📌 <i>{escape(ns.last_message[:140])}</i>")
    return "\n".join(lines), st["active_role"], bool(b["configured"])


@router.callback_query(F.data == "adm:db")
async def cb_admin_db_home(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy admin uchun!", show_alert=True)
        return
    txt, role, has_b = await _build_db_status_text(db, config)
    await _safe_edit(cb, txt, reply_markup=admin_db_kb(role, has_b))
    await cb.answer()


@router.callback_query(F.data == "adm:db_check_neon")
async def cb_admin_db_check_neon(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy admin uchun!", show_alert=True)
        return
    await cb.answer("🔍 Neon tekshirilmoqda...", show_alert=False)
    res = await check_neon_and_protect(cb.bot, db, config, force_notify=True)
    txt, role, has_b = await _build_db_status_text(db, config)
    status_line = res.get("message") or "Tekshiruv tugadi."
    await _safe_edit(cb, f"🔍 <b>{escape(str(status_line))}</b>\n\n{txt}", reply_markup=admin_db_kb(role, has_b))


@router.callback_query(F.data.in_({"adm:db_sync_p2b", "adm:db_sync_b2p"}))
async def cb_admin_db_sync(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy admin uchun!", show_alert=True)
        return
    direction = "primary_to_backup" if cb.data == "adm:db_sync_p2b" else "backup_to_primary"
    await cb.answer("🔄 Sinxronlanmoqda...", show_alert=False)
    ok, msg = await db.sync_databases(direction)
    await db.log_admin_action(cb.from_user.id, f"db_sync_{direction}", details=msg[:120])
    txt, role, has_b = await _build_db_status_text(db, config)
    await _safe_edit(cb, f"{msg}\n\n{txt}", reply_markup=admin_db_kb(role, has_b))


@router.callback_query(F.data.in_({"adm:db_use_primary", "adm:db_use_backup"}))
async def cb_admin_db_switch(cb: CallbackQuery, db: Database, config: Config) -> None:
    if not _is_owner_id(cb.from_user.id, config):
        await cb.answer("❌ Faqat asosiy admin uchun!", show_alert=True)
        return
    target = "primary" if cb.data == "adm:db_use_primary" else "backup"
    ok, msg = await db.switch_active_db(target)
    await db.log_admin_action(cb.from_user.id, f"db_switch_{target}", details=msg[:120])
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=not ok)
    txt, role, has_b = await _build_db_status_text(db, config)
    await _safe_edit(cb, f"{msg}\n\n{txt}", reply_markup=admin_db_kb(role, has_b))


@router.message(Command("syncdb"), F.chat.type == "private")
async def cmd_sync_db(message: Message, command: CommandObject, db: Database, config: Config) -> None:
    if not _is_admin(message, config):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("backup", "b2p", "restore"):
        ok, msg = await db.sync_databases("backup_to_primary")
        await message.answer(msg, parse_mode="HTML")
        return
    if arg in ("sync", "p2b", "push"):
        ok, msg = await db.sync_databases("primary_to_backup")
        await message.answer(msg, parse_mode="HTML")
        return
    if arg in ("check", "neon"):
        res = await check_neon_and_protect(message.bot, db, config, force_notify=True)
        await message.answer(f"🔍 <b>Neon tekshiruvi:</b> {escape(str(res.get('message', '')))}", parse_mode="HTML")
        return
    txt, role, has_b = await _build_db_status_text(db, config)
    await message.answer(txt, reply_markup=admin_db_kb(role, has_b), parse_mode="HTML")
