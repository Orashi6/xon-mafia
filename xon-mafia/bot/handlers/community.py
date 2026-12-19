from __future__ import annotations

import ast
import asyncio
import operator
import secrets
import string
from html import escape
from typing import Dict, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database import Database

router = Router(name="community")

_ACTIVE_TIMERS: Set[asyncio.Task[None]] = set()
MAX_ACTIVE_TIMERS_PER_USER = 3
_USER_TIMER_COUNTS: Dict[int, int] = {}

_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def tools_hub_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🎲 Random (1-100)", callback_data="tools:rand"),
        InlineKeyboardButton(text="🪙 Tanga tashlash", callback_data="tools:coin"),
    )
    kb.row(
        InlineKeyboardButton(text="🔐 Parol yaratish", callback_data="tools:pass"),
        InlineKeyboardButton(text="🆔 Mening ID & Chat", callback_data="tools:id"),
    )
    kb.row(
        InlineKeyboardButton(text="🧮 Kurs & Kalkulyator", callback_data="tools:calc"),
        InlineKeyboardButton(text="⏱️ Tezkor Taymer", callback_data="tools:timer"),
    )
    kb.row(
        InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def tools_timer_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="⏱️ 1 daq", callback_data="tools:settimer:60"),
        InlineKeyboardButton(text="⏱️ 3 daq", callback_data="tools:settimer:180"),
    )
    kb.row(
        InlineKeyboardButton(text="⏱️ 5 daq", callback_data="tools:settimer:300"),
        InlineKeyboardButton(text="⏱️ 10 daq", callback_data="tools:settimer:600"),
    )
    kb.row(
        InlineKeyboardButton(text="⬅️ Toollarga qaytish", callback_data="menu:tools"),
    )
    return kb.as_markup()


def safe_eval_math(expr: str) -> Optional[float]:
    """Safely evaluate basic arithmetic expressions via AST without eval/exec."""
    clean = (expr or "").strip().replace(",", ".").replace("×", "*").replace("÷", "/")
    if not clean or len(clean) > 80:
        return None
    tree = ast.parse(clean, mode="eval")

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return _SAFE_UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 20:
                raise ValueError("Daraja juda katta")
            return _SAFE_BIN_OPS[type(node.op)](left, right)
        raise ValueError("Ruxsat etilmagan amal")

    return _eval(tree)


def generate_password(length: int = 16) -> str:
    n = max(8, min(32, int(length)))
    alphabet = string.ascii_letters + string.digits + "!@#$%&*-_"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _tools_home_text() -> str:
    return (
        "🧰 <b>FOYDALI TOOLLAR BO'LIMI</b>\n\n"
        "Quyidagi tezkor vositalardan foydalaning:\n"
        "• 🎲 <code>/rand [min] [max]</code> — tasodifiy son / qur'a\n"
        "• 🔐 <code>/pass [uzunlik]</code> — kuchli parol yaratish\n"
        "• 🧮 <code>/calc &lt;ifoda&gt;</code> — kalkulyator (masalan: <code>/calc 1250*4</code>)\n"
        "• ⏱️ <code>/timer &lt;daq/s&gt; [eslatma]</code> — tezkor eslatma taymeri\n"
        "• 📝 <code>/textstats [matn]</code> — matn statistikasi\n"
        "• 🆔 <b>ID & Chat</b> — o'zingiz yoki guruh/kanal ID sini aniqlash"
    )


async def _safe_edit_tool(cb: CallbackQuery, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    if cb.message is None:
        return
    if hasattr(cb.message, "edit_text"):
        try:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            return
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
    if hasattr(cb.message, "answer"):
        await cb.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)


@router.message(Command("tools", "tool"))
async def cmd_tools_hub(message: Message) -> None:
    await message.answer(_tools_home_text(), parse_mode="HTML", reply_markup=tools_hub_kb())


@router.callback_query(F.data == "menu:tools")
async def cb_tools_hub(cb: CallbackQuery) -> None:
    await _safe_edit_tool(cb, _tools_home_text(), reply_markup=tools_hub_kb())
    await cb.answer()


@router.message(Command("rand", "roll"))
async def cmd_rand(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    low, high = 1, 100
    if len(parts) == 1 and parts[0].lstrip("-").isdigit():
        high = max(1, min(1_000_000, int(parts[0])))
    elif len(parts) >= 2 and parts[0].lstrip("-").isdigit() and parts[1].lstrip("-").isdigit():
        a, b = int(parts[0]), int(parts[1])
        low, high = min(a, b), max(a, b)
        high = min(high, low + 1_000_000)
    val = secrets.randbelow(high - low + 1) + low
    await message.answer(
        f"🎲 <b>Random ({low:,} – {high:,}):</b> <code>{val:,}</code>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "tools:rand")
async def cb_tools_rand(cb: CallbackQuery) -> None:
    val = secrets.randbelow(100) + 1
    await _safe_edit_tool(
        cb,
        f"🎲 <b>TASODIFIY SON (1 – 100)</b>\n\nNatija: <b>{val}</b>",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer(f"🎲 {val}")


@router.callback_query(F.data == "tools:coin")
async def cb_tools_coin(cb: CallbackQuery) -> None:
    side = "🦅 <b>GERB (Orqa)</b>" if secrets.randbelow(2) == 0 else "🪙 <b>RAQAM (Oldi)</b>"
    await _safe_edit_tool(
        cb,
        f"🪙 <b>TANGA TASHLANDI</b>\n\nNatija: {side}",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer("🪙 Tashlandi!")


@router.message(Command("pass", "password"))
async def cmd_password(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    length = int(raw) if raw.isdigit() else 16
    pwd = generate_password(length)
    await message.answer(
        f"🔐 <b>Kuchli parol ({len(pwd)} belgi):</b>\n<code>{escape(pwd)}</code>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "tools:pass")
async def cb_tools_pass(cb: CallbackQuery) -> None:
    pwd = generate_password(16)
    await _safe_edit_tool(
        cb,
        f"🔐 <b>KUCHLI PAROL (16 belgi)</b>\n\n<code>{escape(pwd)}</code>\n\n"
        "<i>Nusxalash uchun ustiga bosing.</i>",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer("🔐 Yangi parol!")


@router.callback_query(F.data == "tools:id")
async def cb_tools_id(cb: CallbackQuery) -> None:
    u = cb.from_user
    uname = f"@{escape(u.username)}" if u.username else "<i>yo'q</i>"
    chat_line = ""
    if cb.message is not None:
        chat_line = f"\n💬 Joriy chat ID: <code>{cb.message.chat.id}</code>"
    await _safe_edit_tool(
        cb,
        "🆔 <b>ID MA'LUMOTLARI</b>\n\n"
        f"👤 Ism: <b>{escape(u.full_name)}</b>\n"
        f"🌐 Username: {uname}\n"
        f"🪪 Sizning ID: <code>{u.id}</code>"
        f"{chat_line}\n\n"
        "<i>Guruh yoki kanal ID sini olish uchun guruhda <code>/id</code> yozing.</i>",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer()


@router.message(Command("calc"))
async def cmd_calc(message: Message, command: CommandObject, db: Database) -> None:
    expr = (command.args or "").strip()
    if not expr:
        buy_rate, _ = await db.get_exchange_rates()
        await message.answer(
            "🧮 <b>KALKULYATOR</b>\n\n"
            "Misol: <code>/calc (1500 + 500) * 3</code>\n"
            f"💱 Joriy kurs: <b>1 💎 Olmos = {buy_rate:,} 💵 Xon Coin</b>",
            parse_mode="HTML",
        )
        return
    try:
        res = safe_eval_math(expr)
    except Exception:
        res = None
    if res is None:
        await message.answer("❌ Noto'g'ri matematik ifoda. Misol: <code>/calc 250 * 4 + 100</code>", parse_mode="HTML")
        return
    res_str = f"{int(res):,}" if res.is_integer() else f"{res:,.4f}".rstrip("0").rstrip(".")
    await message.answer(
        f"🧮 <code>{escape(expr)}</code> = <b>{res_str}</b>",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "tools:calc")
async def cb_tools_calc(cb: CallbackQuery, db: Database) -> None:
    buy_rate, sell_rate = await db.get_exchange_rates()
    sell_on = await db.is_olmos_sell_enabled()
    sell_line = f"\n🔄 Sotish kursi: <b>1 💎 = {sell_rate:,} 💵</b>" if sell_on else ""
    await _safe_edit_tool(
        cb,
        "🧮 <b>KURS VA KALKULYATOR</b>\n\n"
        f"📈 Almashish: <b>1 💎 Olmos = {buy_rate:,} 💵 Xon Coin</b>\n"
        f"📊 5 💎 = <b>{buy_rate * 5:,} 💵</b> · 10 💎 = <b>{buy_rate * 10:,} 💵</b>"
        f"{sell_line}\n\n"
        "Hisoblash uchun yozing: <code>/calc 5000 / 250</code>",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer()


def _parse_timer_seconds(tok: str) -> Optional[int]:
    raw = (tok or "").strip().lower()
    if raw.isdigit():
        return max(5, min(3600, int(raw) * 60))
    for suffix, mult in (("s", 1), ("sek", 1), ("m", 60), ("daq", 60), ("min", 60)):
        if raw.endswith(suffix) and raw[:-len(suffix)].isdigit():
            return max(5, min(3600, int(raw[:-len(suffix)]) * mult))
    return None


async def _run_user_timer(bot, chat_id: int, user_id: int, full_name: str, seconds: int, note: str) -> None:
    try:
        await asyncio.sleep(seconds)
        if bot is not None:
            note_line = f"\n📝 Eslatma: <i>{escape(note)}</i>" if note else ""
            await bot.send_message(
                chat_id=chat_id,
                text=f"⏰ <a href=\"tg://user?id={user_id}\">{escape(full_name)}</a>, taymer tugadi!{note_line}",
                parse_mode="HTML",
            )
    except (asyncio.CancelledError, TelegramAPIError):
        pass
    finally:
        cur = _USER_TIMER_COUNTS.get(user_id, 0)
        if cur <= 1:
            _USER_TIMER_COUNTS.pop(user_id, None)
        else:
            _USER_TIMER_COUNTS[user_id] = cur - 1


def _schedule_timer(bot, chat_id: int, user_id: int, full_name: str, seconds: int, note: str) -> Tuple[bool, str]:
    cur = _USER_TIMER_COUNTS.get(user_id, 0)
    if cur >= MAX_ACTIVE_TIMERS_PER_USER:
        return False, f"⏳ Sizda allaqachon {MAX_ACTIVE_TIMERS_PER_USER} ta faol taymer bor."
    _USER_TIMER_COUNTS[user_id] = cur + 1
    task = asyncio.create_task(_run_user_timer(bot, chat_id, user_id, full_name, seconds, note))
    _ACTIVE_TIMERS.add(task)
    task.add_done_callback(_ACTIVE_TIMERS.discard)
    mins, secs = divmod(seconds, 60)
    lbl = f"{mins} daq {secs} son" if mins and secs else (f"{mins} daqiqa" if mins else f"{secs} soniya")
    return True, f"⏱️ Taymer qo'yildi: <b>{lbl}</b>"


@router.message(Command("timer"))
async def cmd_timer(message: Message, command: CommandObject) -> None:
    if message.from_user is None:
        return
    parts = (command.args or "").split(maxsplit=1)
    if not parts:
        await message.answer(
            "⏱️ <b>Taymer</b>\n\nMisol: <code>/timer 5m O'yin boshlanadi</code> yoki <code>/timer 30s</code>",
            parse_mode="HTML",
            reply_markup=tools_timer_kb(),
        )
        return
    seconds = _parse_timer_seconds(parts[0])
    if seconds is None:
        await message.answer("❌ Vaqt formati noto'g'ri. Misol: <code>/timer 5m</code> yoki <code>/timer 30s</code>", parse_mode="HTML")
        return
    note = parts[1].strip()[:120] if len(parts) > 1 else ""
    ok, msg = _schedule_timer(message.bot, message.chat.id, message.from_user.id, message.from_user.full_name, seconds, note)
    await message.answer(msg, parse_mode="HTML")


@router.callback_query(F.data == "tools:timer")
async def cb_tools_timer(cb: CallbackQuery) -> None:
    await _safe_edit_tool(
        cb,
        "⏱️ <b>TEZKOR TAYMER</b>\n\nVaqt tanlang — muddat tugagach eslatma yuboraman:",
        reply_markup=tools_timer_kb(),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("tools:settimer:"))
async def cb_tools_settimer(cb: CallbackQuery) -> None:
    if cb.message is None:
        await cb.answer()
        return
    raw_sec = (cb.data or "").split(":")[-1]
    seconds = int(raw_sec) if raw_sec.isdigit() else 60
    seconds = max(5, min(3600, seconds))
    ok, msg = _schedule_timer(cb.bot, cb.message.chat.id, cb.from_user.id, cb.from_user.full_name, seconds, "")
    await cb.answer(msg.replace("<b>", "").replace("</b>", ""), show_alert=not ok)


@router.message(Command("textstats"))
async def cmd_textstats(message: Message, command: CommandObject) -> None:
    body = (command.args or "").strip()
    if not body and message.reply_to_message:
        body = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
    if not body:
        await message.answer("📝 Xabarga reply qiling yoki <code>/textstats matn</code> yozing.", parse_mode="HTML")
        return
    chars_total = len(body)
    chars_no_space = len(body.replace(" ", "").replace("\n", ""))
    words = len(body.split())
    lines = len(body.splitlines())
    await message.answer(
        "📝 <b>MATN STATISTIKASI</b>\n\n"
        f"• Belgilar: <b>{chars_total:,}</b> (bo'sh joysiz: <b>{chars_no_space:,}</b>)\n"
        f"• So'zlar: <b>{words:,}</b>\n"
        f"• Qatorlar: <b>{lines:,}</b>",
        parse_mode="HTML",
    )
