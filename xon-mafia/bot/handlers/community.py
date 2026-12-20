from __future__ import annotations

import ast
import asyncio
import datetime as dt
import math
import operator
import re
import secrets
import string
import time
from html import escape
from typing import Dict, List, Optional, Set, Tuple

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database import Database

router = Router(name="community")

_ACTIVE_TIMERS: Set[asyncio.Task[None]] = set()
MAX_ACTIVE_TIMERS_PER_USER = 3
_USER_TIMER_COUNTS: Dict[int, int] = {}

# Anti-flood Obro' (Reputation) state — bounded in-memory caches
OBRO_PAIR_COOLDOWN_SEC = 30.0
OBRO_USER_COOLDOWN_SEC = 15.0
OBRO_DAILY_LIMIT = 15
OBRO_NOTICE_DELETE_SEC = 15.0
_obro_pair_cd: Dict[Tuple[int, int, int], float] = {}
_obro_user_cd: Dict[Tuple[int, int], float] = {}
_obro_daily_cnt: Dict[Tuple[int, int, str], int] = {}

_OBRO_RE = re.compile(
    r"^(?:\+{1,3}|\+1|rahmat!?|raxmat!?|spasibo!?|thx|thanks|obro|obro'|👍|🔥|❤️|👏)$",
    re.IGNORECASE,
)
_WHISPER_USER_RE = re.compile(r"^@[a-zA-Z0-9_]{3,32}$")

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
        InlineKeyboardButton(text="🔒 Shaxsiy xabar (Inline)", callback_data="tools:whisper"),
        InlineKeyboardButton(text="🌟 Obro' tizimi", callback_data="tools:obro"),
    )
    kb.row(
        InlineKeyboardButton(text="⚖️ Kg ↔ Gramm", callback_data="tools:weight"),
        InlineKeyboardButton(text="🧮 Kurs & Kalkulyator", callback_data="tools:calc"),
    )
    kb.row(
        InlineKeyboardButton(text="🎲 Random (1-100)", callback_data="tools:rand"),
        InlineKeyboardButton(text="🪙 Tanga tashlash", callback_data="tools:coin"),
    )
    kb.row(
        InlineKeyboardButton(text="🔐 Parol yaratish", callback_data="tools:pass"),
        InlineKeyboardButton(text="🆔 Mening ID & Chat", callback_data="tools:id"),
    )
    kb.row(
        InlineKeyboardButton(text="⏱️ Tezkor Taymer", callback_data="tools:timer"),
        InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def tools_whisper_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="✉️ Shaxsiy xabar yozish",
            switch_inline_query_current_chat="@username Maxfiy xabar",
        )
    )
    kb.row(InlineKeyboardButton(text="⬅️ Toollarga qaytish", callback_data="menu:tools"))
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


_WEIGHT_TOKEN_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)(\s*)(kilogramm?|kilo|kg|кг|gramm?|gr|гр|g|г)(?![a-zA-Zа-яА-ЯёЁўқғҳ0-9_])",
    re.IGNORECASE,
)


def _fmt_weight_num(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val)):,}"
    return f"{val:,.4f}".rstrip("0").rstrip(".")


def convert_or_calc_weight(raw_text: str, *, default_unit: str = "") -> Optional[str]:
    """Convert or calculate weights in kg & grams (e.g. '1 kg', '500 g', '1 kg + 500 g', '1.5 kg * 2')."""
    raw = (raw_text or "").strip()
    if not raw or len(raw) > 100:
        return None
    clean_disp = raw.rstrip("=? \t").strip()
    if not clean_disp:
        return None

    norm = clean_disp.replace("×", "*").replace("÷", "/")
    has_kg = False
    has_gram = False
    token_count = 0

    def _sub_weight(m: re.Match[str]) -> str:
        nonlocal has_kg, has_gram, token_count
        num_str = m.group(1).replace(",", ".")
        ws = m.group(2)
        unit = m.group(3).lower()
        val = float(num_str)
        # Skip mobile network terms like 4g / 5g when bare 'g' has no space and val < 10
        if not ws and unit in ("g", "г") and val < 10:
            return m.group(0)
        token_count += 1
        if unit in ("kg", "kilo", "kilogram", "kilogramm", "кг"):
            has_kg = True
            return f"({num_str}*1000)"
        has_gram = True
        return f"({num_str})"

    replaced = _WEIGHT_TOKEN_RE.sub(_sub_weight, norm).replace(",", ".")
    if not has_kg and not has_gram:
        if default_unit == "kg" and re.fullmatch(r"[0-9.+\-*/() \t]+", replaced):
            try:
                base_val = safe_eval_math(replaced)
            except Exception:
                return None
            if base_val is None or math.isnan(base_val) or math.isinf(base_val) or base_val < 0 or base_val > 1e9:
                return None
            grams = base_val * 1000.0
            return f"⚖️ <b>{_fmt_weight_num(base_val)} kg</b> = <b>{_fmt_weight_num(grams)} g</b>"
        if default_unit == "gram" and re.fullmatch(r"[0-9.+\-*/() \t]+", replaced):
            try:
                base_val = safe_eval_math(replaced)
            except Exception:
                return None
            if base_val is None or math.isnan(base_val) or math.isinf(base_val) or base_val < 0 or base_val > 1e12:
                return None
            kg_v = base_val / 1000.0
            return f"⚖️ <b>{_fmt_weight_num(base_val)} g</b> = <b>{_fmt_weight_num(kg_v)} kg</b>"
        return None

    joined = re.sub(r"\)\s*\(", ")+(", replaced)
    if not re.fullmatch(r"[0-9.+\-*/() \t]+", joined):
        return None

    try:
        total_grams = safe_eval_math(joined)
    except Exception:
        return None
    if total_grams is None or math.isnan(total_grams) or math.isinf(total_grams) or total_grams < 0 or total_grams > 1e12:
        return None

    kg_val = total_grams / 1000.0
    if token_count == 1 and not any(op in joined.replace("*1000", "") for op in ("+", "-", "*", "/")):
        if has_kg and not has_gram:
            return f"⚖️ <b>{_fmt_weight_num(kg_val)} kg</b> = <b>{_fmt_weight_num(total_grams)} g</b>"
        if has_gram and not has_kg:
            return f"⚖️ <b>{_fmt_weight_num(total_grams)} g</b> = <b>{_fmt_weight_num(kg_val)} kg</b>"

    return (
        f"⚖️ <b>{escape(clean_disp)}</b> = "
        f"<b>{_fmt_weight_num(total_grams)} g</b> (<b>{_fmt_weight_num(kg_val)} kg</b>)"
    )


def parse_whisper_query(raw_query: str) -> Optional[Tuple[List[str], List[str], str]]:
    """Parse '@user maxfiy xabar' or 'maxfiy xabar @user' -> (norm_targets, display_targets, secret_text)."""
    tokens = (raw_query or "").strip().split()
    if not tokens:
        return None
    norm_targets: List[str] = []
    display_targets: List[str] = []
    msg_parts: List[str] = []
    seen: Set[str] = set()
    for tok in tokens:
        clean_tok = tok.rstrip(",:;")
        is_uname = bool(_WHISPER_USER_RE.match(clean_tok))
        is_uid = clean_tok.isdigit() and len(clean_tok) >= 5
        if is_uname or is_uid:
            norm = clean_tok.lstrip("@").lower()
            if norm not in seen and len(norm_targets) < 5:
                seen.add(norm)
                norm_targets.append(norm)
                display_targets.append(clean_tok if is_uname else f"ID:{clean_tok}")
        else:
            msg_parts.append(tok)
    secret_text = " ".join(msg_parts).strip()
    if not norm_targets or not secret_text:
        return None
    return norm_targets, display_targets, secret_text[:190]


def _can_give_obro(chat_id: int, giver_id: int, receiver_id: int, now: Optional[float] = None) -> bool:
    """Enforce strict silent anti-flood limits for Obro' (reputation)."""
    if giver_id == receiver_id:
        return False
    ts = time.monotonic() if now is None else now
    if len(_obro_user_cd) > 2000:
        cutoff = ts - 120.0
        for k in [k for k, v in _obro_user_cd.items() if v < cutoff]:
            _obro_user_cd.pop(k, None)
        for k in [k for k, v in _obro_pair_cd.items() if v < cutoff]:
            _obro_pair_cd.pop(k, None)

    u_key = (chat_id, giver_id)
    last_u = _obro_user_cd.get(u_key)
    if last_u is not None and (ts - last_u) < OBRO_USER_COOLDOWN_SEC:
        return False

    p_key = (chat_id, giver_id, receiver_id)
    last_p = _obro_pair_cd.get(p_key)
    if last_p is not None and (ts - last_p) < OBRO_PAIR_COOLDOWN_SEC:
        return False

    today_key = dt.datetime.now(dt.timezone(dt.timedelta(hours=5))).strftime("%Y-%m-%d")
    d_key = (chat_id, giver_id, today_key)
    if len(_obro_daily_cnt) > 2000:
        for k in [k for k in _obro_daily_cnt if k[2] != today_key]:
            _obro_daily_cnt.pop(k, None)
    cur_daily = _obro_daily_cnt.get(d_key, 0)
    if cur_daily >= OBRO_DAILY_LIMIT:
        return False

    _obro_user_cd[u_key] = ts
    _obro_pair_cd[p_key] = ts
    _obro_daily_cnt[d_key] = cur_daily + 1
    return True


async def _delete_later(msg: Message, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
        await msg.delete()
    except (asyncio.CancelledError, TelegramAPIError):
        pass


def _tools_home_text() -> str:
    return (
        "🧰 <b>FOYDALI TOOLLAR BO'LIMI</b>\n\n"
        "• 🔒 <b>Shaxsiy xabar (Inline):</b> Istalgan chatda <code>@bot_nomi @user Maxfiy gap</code> yozing\n"
        "• 🌟 <b>Obro' tizimi:</b> Guruhda reply qilib <code>+</code>, <code>rahmat</code> yoki <code>/obro</code> yozing · <code>/topobro</code>\n"
        "• 🎲 <code>/rand [min] [max]</code> — tasodifiy son / qur'a\n"
        "• 🔐 <code>/pass [uzunlik]</code> — kuchli parol yaratish\n"
        "• ⚖️ <code>/kg</code> · <code>/gram</code> — kg ↔ gramm hisoblagich (guruhda <code>1 kg</code>, <code>500 g</code>, <code>1 kg + 500 g</code>)\n"
        "• 🧮 <code>/calc &lt;ifoda&gt;</code> — kalkulyator va kurs\n"
        "• ⏱️ <code>/timer &lt;vaqt&gt; [eslatma]</code> — tezkor eslatma\n"
        "• 📝 <code>/textstats [matn]</code> — matn statistikasi"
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


@router.callback_query(F.data == "tools:weight")
async def cb_tools_weight(cb: CallbackQuery) -> None:
    await _safe_edit_tool(
        cb,
        "⚖️ <b>KG ↔ GRAMM HISOBLAGICH</b>\n\n"
        "Guruhda yoki shu yerda to'g'ridan-to'g'ri yozishingiz mumkin:\n"
        "• <code>1 kg</code> → <b>1,000 g</b>\n"
        "• <code>2.5 kg</code> → <b>2,500 g</b>\n"
        "• <code>500 g</code> (yoki <code>500 gr</code>) → <b>0.5 kg</b>\n"
        "• <code>1 kg + 500 g</code> → <b>1,500 g (1.5 kg)</b>\n"
        "• <code>2 kg * 3</code> yoki <code>/kg 1.5</code> · <code>/gram 750</code>\n\n"
        "<i>Guruh adminlari <code>/settings</code> orqali buni o'chirib/yoqib qo'yishi mumkin.</i>",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer()


@router.message(Command("kg", "gram", "gr"))
async def cmd_weight_convert(message: Message, command: CommandObject) -> None:
    cmd_name = (command.command or "kg").lower()
    default_unit = "kg" if cmd_name == "kg" else "gram"
    expr = (command.args or "").strip()
    if not expr:
        await message.answer(
            "⚖️ <b>Kg ↔ Gramm hisoblagich</b>\n\n"
            "Misollar:\n"
            "• <code>/kg 2.5</code> → <b>2,500 g</b>\n"
            "• <code>/gram 750</code> → <b>0.75 kg</b>\n"
            "• <code>/kg 1 kg + 500 g</code> → <b>1,500 g (1.5 kg)</b>",
            parse_mode="HTML",
        )
        return
    res = convert_or_calc_weight(expr, default_unit=default_unit)
    if res is None:
        await message.answer("❌ Noto'g'ri og'irlik ifodasi. Misol: <code>/kg 1.5</code> yoki <code>/kg 1 kg + 500 g</code>", parse_mode="HTML")
        return
    await message.answer(res, parse_mode="HTML")


@router.callback_query(F.data == "tools:whisper")
async def cb_tools_whisper(cb: CallbackQuery) -> None:
    bot_uname = ""
    if cb.bot is not None:
        try:
            bot_uname = (await cb.bot.get_me()).username or ""
        except TelegramAPIError:
            pass
    at_bot = f"@{bot_uname}" if bot_uname else "@bot"
    await _safe_edit_tool(
        cb,
        "🔒 <b>SHAXSIY XABAR (INLINE WHISPER)</b>\n\n"
        "Guruh ichida hamma oldida faqat <b>1 ta odam</b> o'qiy oladigan maxfiy xabar yuborish uchun "
        "istalgan chatga shunday yozing:\n"
        f"<code>{escape(at_bot)} @username Maxfiy xabar</code>\n\n"
        "<i>Xabar tugmasi chiqadi — uni faqat siz va belgilangan foydalanuvchi o'qiy oladi.</i>",
        reply_markup=tools_whisper_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "tools:obro")
async def cb_tools_obro(cb: CallbackQuery, db: Database) -> None:
    extra = ""
    if cb.message is not None and cb.message.chat.type in ("group", "supergroup"):
        top = await db.get_top_group_karma(cb.message.chat.id, limit=5)
        if top:
            extra = "\n\n🏆 <b>Shu guruhdagi Top-5 obro':</b>\n" + "\n".join(
                f"{i}. <b>{escape(r['full_name'])}</b> — 🌟 {r['karma']}"
                for i, r in enumerate(top, start=1)
            )
    await _safe_edit_tool(
        cb,
        "🌟 <b>OBRO' TIZIMI (FLUUDSIZ)</b>\n\n"
        "Guruhda foydali yordam bergan odamning xabariga <b>reply</b> qilib yozing:\n"
        "<code>+</code>, <code>rahmat</code>, <code>👍</code> yoki <code>/obro</code>\n\n"
        f"🛡️ <b>Anti-flood himoya:</b> har {int(OBRO_USER_COOLDOWN_SEC)}s da 1 marta, bir odamga {int(OBRO_PAIR_COOLDOWN_SEC)}s oraliq, "
        f"kuniga maks. {OBRO_DAILY_LIMIT} ta."
        f"{extra}",
        reply_markup=tools_hub_kb(),
    )
    await cb.answer()


# ---------------- INLINE WHISPER (@bot @user secret) ----------------

@router.inline_query()
async def on_inline_whisper_query(inline_query: InlineQuery, db: Database) -> None:
    parsed = parse_whisper_query(inline_query.query)
    if parsed is None:
        help_res = InlineQueryResultArticle(
            id="wh_help",
            title="🔒 Shaxsiy xabar yuborish",
            description="Format: @username Maxfiy xabaringiz (yoki ID Maxfiy xabar)",
            input_message_content=InputTextMessageContent(
                message_text=(
                    "🔒 <b>Shaxsiy xabar yuborish uchun:</b>\n"
                    "<code>@bot_nomi @username Maxfiy xabar</code>"
                ),
                parse_mode="HTML",
            ),
        )
        await inline_query.answer([help_res], cache_time=1, is_personal=True)
        return

    norm_targets, display_targets, secret_text = parsed
    token = secrets.token_urlsafe(6)
    sender = inline_query.from_user
    await db.save_whisper(token, sender.id, sender.full_name, norm_targets, secret_text)

    targets_lbl = escape(", ".join(display_targets))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔒 Xabarni o'qish", callback_data=f"wh:{token}")]]
    )
    article = InlineQueryResultArticle(
        id=f"wh_{token}",
        title=f"🔒 Shaxsiy xabar → {', '.join(display_targets)}",
        description=secret_text[:60],
        input_message_content=InputTextMessageContent(
            message_text=(
                f"🔒 <b>{escape(sender.full_name)}</b> → <b>{targets_lbl}</b> uchun shaxsiy xabar.\n"
                "<i>Faqat belgilangan foydalanuvchi o'qiy oladi.</i>"
            ),
            parse_mode="HTML",
        ),
        reply_markup=kb,
    )
    await inline_query.answer([article], cache_time=1, is_personal=True)


@router.callback_query(F.data.startswith("wh:"))
async def cb_read_whisper(cb: CallbackQuery, db: Database) -> None:
    token = (cb.data or "").split(":", 1)[1] if ":" in (cb.data or "") else ""
    if not token:
        await cb.answer("❌ Xabar topilmadi.", show_alert=True)
        return
    whisper = await db.get_whisper(token)
    if whisper is None:
        await cb.answer("⏳ Bu shaxsiy xabar o'chirilgan yoki muddati tugagan.", show_alert=True)
        return

    uid = cb.from_user.id
    uname = (cb.from_user.username or "").lstrip("@").lower()
    targets: List[str] = whisper["targets"]
    is_allowed = (
        uid == whisper["sender_id"]
        or str(uid) in targets
        or (uname and uname in targets)
    )
    if not is_allowed:
        await cb.answer("🔒 Bu shaxsiy xabar siz uchun emas!", show_alert=True)
        return

    popup = f"🔓 {whisper['sender_name']}:\n{whisper['secret_text']}"[:195]
    await cb.answer(popup, show_alert=True)


# ---------------- OBRO' / REPUTATION (ANTI-FLOOD) ----------------

async def _process_obro_give(message: Message, db: Database) -> None:
    if message.from_user is None or message.from_user.is_bot:
        return
    if message.reply_to_message is None or message.reply_to_message.from_user is None:
        return
    target = message.reply_to_message.from_user
    if target.is_bot or target.id == message.from_user.id:
        return
    if not _can_give_obro(message.chat.id, message.from_user.id, target.id):
        # Silent return on flood/cooldown so the group chat stays clean!
        return

    total_obro = await db.add_group_karma(message.chat.id, target.id, target.full_name, delta=1)
    giver_link = f'<a href="tg://user?id={message.from_user.id}">{escape(message.from_user.full_name)}</a>'
    target_link = f'<a href="tg://user?id={target.id}">{escape(target.full_name)}</a>'
    sent = await message.answer(
        f"🌟 {giver_link} → {target_link}ga <b>+1 obro'</b> berdi (Jami: <b>{total_obro}</b>)",
        parse_mode="HTML",
    )
    if sent is not None and hasattr(sent, "delete"):
        task = asyncio.create_task(_delete_later(sent, OBRO_NOTICE_DELETE_SEC))
        _ACTIVE_TIMERS.add(task)
        task.add_done_callback(_ACTIVE_TIMERS.discard)


@router.message(Command("obro"))
async def cmd_obro(message: Message, db: Database) -> None:
    if message.from_user is None:
        return
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("🌟 Obro' tizimi guruhlarda ishlaydi. Guruhda birovga reply qilib <code>+</code> yoki <code>/obro</code> yozing.", parse_mode="HTML")
        return
    if message.reply_to_message and message.reply_to_message.from_user:
        await _process_obro_give(message, db)
        return
    my_obro = await db.get_group_karma(message.chat.id, message.from_user.id)
    await message.answer(
        f"🌟 <b>{escape(message.from_user.full_name)}</b>, shu guruhdagi obro'yingiz: <b>{my_obro}</b>\n"
        "<i>Boshqalarga obro' berish uchun xabariga reply qilib <code>+</code> yoki <code>rahmat</code> yozing.</i>",
        parse_mode="HTML",
    )


@router.message(Command("topobro"))
async def cmd_top_obro(message: Message, db: Database) -> None:
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("🏆 Bu buyruq guruh ichida ishlaydi.")
        return
    top = await db.get_top_group_karma(message.chat.id, limit=10)
    if not top:
        await message.answer("🌟 Bu guruhda hali obro' ballari yig'ilmagan. Xabarlarga reply qilib <code>+</code> yozing!", parse_mode="HTML")
        return
    lines = ["🏆 <b>GURUH OBRO' REYTINGI (TOP 10)</b>", ""]
    for idx, row in enumerate(top, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
        lines.append(f"{medal} <b>{escape(row['full_name'])}</b> — 🌟 <b>{row['karma']}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.reply_to_message,
    F.text.regexp(_OBRO_RE),
)
async def on_group_obro_reply(message: Message, db: Database) -> None:
    await _process_obro_give(message, db)


# ---------------- OTHER UTILITIES (RAND, PASS, CALC, TIMER, TEXTSTATS) ----------------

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
