from __future__ import annotations

from typing import Dict, List, Optional, Set, Tuple

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.database import (
    GroupSettings,
    OwnedHero,
    PromoCode,
    RequiredChannel,
    StarPackage,
    UserProfile,
    VIP_BADGES,
)
from bot.game.state import PlayerState
from bot.models.extras import list_gifts
from bot.models.heroes import Hero, get_upgrade_cost, list_heroes
from bot.models.items import list_items
from bot.models.roles import ROLE_SHOP_CATALOG, ROLES, TOGGLEABLE_ROLES, RoleId


GROUP_ADD_ADMIN_QUERY = "startgroup=true&admin=delete_messages+restrict_members+pin_messages+invite_users"


def main_menu_kb(
    bot_username: Optional[str] = None,
    *,
    is_admin: bool = False,
    miniapp_url: Optional[str] = None,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if miniapp_url and miniapp_url.startswith("https://"):
        kb.row(
            InlineKeyboardButton(
                text="📱 Xon Mafia Mini App",
                web_app=WebAppInfo(url=miniapp_url),
            )
        )
    kb.row(
        InlineKeyboardButton(text="👤 Profil", callback_data="menu:profile"),
        InlineKeyboardButton(text="🏆 Reyting", callback_data="menu:top:wins"),
    )
    kb.row(
        InlineKeyboardButton(text="🎯 Vazifalar", callback_data="menu:quests"),
        InlineKeyboardButton(text="🏘️ Top Guruhlar", callback_data="menu:topgroups"),
    )
    kb.row(
        InlineKeyboardButton(text="👑 Buyuk Xon", callback_data="menu:hero_shop"),
        InlineKeyboardButton(text="🛒 Buyumlar", callback_data="menu:item_shop"),
    )
    kb.row(
        InlineKeyboardButton(text="🎭 Rol do'koni", callback_data="menu:role_shop"),
        InlineKeyboardButton(text="📦 Sandiqlar", callback_data="menu:cases"),
    )
    kb.row(
        InlineKeyboardButton(text="💎 Olmos / VIP", callback_data="menu:buy_olmos"),
        InlineKeyboardButton(text="💱 Almashish", callback_data="menu:exchange"),
    )
    kb.row(
        InlineKeyboardButton(text="🤝 Referal", callback_data="menu:ref"),
        InlineKeyboardButton(text="🏷️ Promokod", callback_data="menu:promo"),
    )
    kb.row(
        InlineKeyboardButton(text="🏰 Klan", callback_data="menu:clan"),
        InlineKeyboardButton(text="🎭 Rollar", callback_data="chars:roles"),
    )
    kb.row(
        InlineKeyboardButton(text="🎁 Sovg'alar", callback_data="menu:gifts"),
        InlineKeyboardButton(text="🧰 Toollar", callback_data="menu:tools"),
    )
    kb.row(
        InlineKeyboardButton(text="📖 Qoidalar", callback_data="menu:rules"),
    )
    if is_admin:
        kb.row(
            InlineKeyboardButton(text="🛠️ Admin panel", callback_data="adm:home"),
        )
    if bot_username:
        kb.row(
            InlineKeyboardButton(
                text="➕ Guruhga qo'shish",
                url=f"https://t.me/{bot_username}?{GROUP_ADD_ADMIN_QUERY}",
            )
        )
    return kb.as_markup()


def back_home_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def format_price_pair(coin: int, olmos: int, *, short: bool = False) -> str:
    parts: List[str] = []
    if coin > 0:
        parts.append(f"{coin:,}💵" if short else f"{coin:,} 💵 Xon Coin")
    if olmos > 0:
        parts.append(f"{olmos:,}💎" if short else f"{olmos:,} 💎 Olmos")
    return " + ".join(parts) if parts else "0"


def hero_shop_kb(
    owned_ids: Set[str],
    hero_prices: Optional[Dict[str, Tuple[int, int]]] = None,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for hero in list_heroes():
        badge = "✅ " if hero.id in owned_ids else ""
        c, o = (hero_prices or {}).get(hero.id, (hero.price_coin, hero.price_olmos))
        price = format_price_pair(c, o, short=True)
        kb.row(
            InlineKeyboardButton(
                text=f"{badge}{hero.label} • {price}",
                callback_data=f"hshop:view:{hero.id}",
            )
        )
    kb.row(
        InlineKeyboardButton(text="⚔️ Mening geroylarim", callback_data="menu:my_heroes"),
        InlineKeyboardButton(text="⬅️ Menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def hero_detail_kb(
    hero: Hero,
    is_owned: bool,
    price_text: Optional[str] = None,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if is_owned:
        kb.row(
            InlineKeyboardButton(
                text="⚙️ Geroyni boshqarish (Daraja / Tanlash)",
                callback_data=f"myhero:view:{hero.id}",
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text=f"💳 Sotib olish ({price_text or hero.price_text})",
                callback_data=f"hshop:buy:{hero.id}",
            )
        )
    kb.row(
        InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def my_heroes_kb(owned_heroes: List[OwnedHero]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for item in owned_heroes:
        eq = "🟢 " if item.is_equipped else ""
        kb.row(
            InlineKeyboardButton(
                text=(
                    f"{eq}{item.hero.label} (Lv.{item.level}) "
                    f"⚔️+{item.damage_bonus_pct}% | 🛡️{item.defense_pct(True)}%"
                ),
                callback_data=f"myhero:view:{item.hero.id}",
            )
        )
    kb.row(
        InlineKeyboardButton(text="🦸 Geroylar do'koni", callback_data="menu:hero_shop"),
        InlineKeyboardButton(text="⬅️ Menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def my_hero_detail_kb(owned: OwnedHero) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if owned.is_equipped:
        kb.row(
            InlineKeyboardButton(
                text="🔴 Faol geroydan yechish",
                callback_data="myhero:unequip",
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text="🟢 Faol geroy qilib tanlash",
                callback_data=f"myhero:equip:{owned.hero.id}",
            )
        )

    upgrade = get_upgrade_cost(owned.hero, owned.level, current_xp=owned.xp)
    if upgrade is not None:
        c_cost, o_cost = upgrade
        cost_parts = []
        if c_cost > 0:
            cost_parts.append(f"{c_cost:,}💵")
        if o_cost > 0:
            cost_parts.append(f"{o_cost:,}💎")
        kb.row(
            InlineKeyboardButton(
                text=f"⬆️ Daraja oshirish -> Lv.{owned.level + 1} ({' + '.join(cost_parts)})",
                callback_data=f"myhero:upgrade:{owned.hero.id}",
            )
        )

    kb.row(
        InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def item_shop_kb(
    user_items: Dict[str, int],
    item_prices: Optional[Dict[str, Tuple[int, int]]] = None,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for item in list_items():
        qty = user_items.get(item.id, 0)
        c, o = (item_prices or {}).get(item.id, (item.price_coin, item.price_olmos))
        price = format_price_pair(c, o, short=True)
        kb.row(
            InlineKeyboardButton(
                text=f"{item.label} (bor: {qty}) • {price}",
                callback_data=f"ishop:buy:{item.id}",
            )
        )
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def exchange_kb(
    buy_price: int,
    sell_price: int,
    *,
    sell_enabled: bool = False,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text=f"💵 {buy_price:,} -> 1 💎", callback_data="ex:c2o:1"),
        InlineKeyboardButton(text=f"💵 {buy_price * 2:,} -> 2 💎", callback_data="ex:c2o:2"),
    )
    kb.row(
        InlineKeyboardButton(text=f"💵 {buy_price * 5:,} -> 5 💎", callback_data="ex:c2o:5"),
        InlineKeyboardButton(text=f"💵 {buy_price * 10:,} -> 10 💎", callback_data="ex:c2o:10"),
    )
    if sell_enabled:
        kb.row(
            InlineKeyboardButton(text=f"1 💎 -> 💵 {sell_price:,}", callback_data="ex:o2c:1"),
            InlineKeyboardButton(text=f"5 💎 -> 💵 {sell_price * 5:,}", callback_data="ex:o2c:5"),
        )
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def leaderboard_kb(active_metric: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    tabs = [
        ("🏆 G'alabalar", "wins"),
        ("🎖️ Ligalar (ELO)", "rating"),
        ("💵 Xon Coin", "xon_coin"),
        ("💎 Olmos", "olmos"),
        ("⚔️ Damage", "damage"),
    ]
    period_tabs = [
        ("📅 Bugun", "day1"),
        ("📆 Hafta", "day7"),
        ("🗓 Oy", "day30"),
    ]
    buttons = [
        InlineKeyboardButton(
            text=(f"• {label} •" if key == active_metric else label),
            callback_data=f"menu:top:{key}",
        )
        for label, key in tabs
    ]
    p_buttons = [
        InlineKeyboardButton(
            text=(f"• {label} •" if key == active_metric else label),
            callback_data=f"menu:top:{key}",
        )
        for label, key in period_tabs
    ]
    kb.row(buttons[0], buttons[1])
    kb.row(buttons[2], buttons[3])
    kb.row(buttons[4])
    kb.row(*p_buttons)
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def profile_kb(*, is_vip: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 Rollar statistikasi", callback_data="prof:rolestats"),
        InlineKeyboardButton(text="🎁 Sovg'alarim", callback_data="prof:gifts"),
    )
    kb.row(
        InlineKeyboardButton(text="🎖️ Ligalar", callback_data="prof:leagues"),
        InlineKeyboardButton(text="🎭 Rol do'koni", callback_data="menu:role_shop"),
    )
    if is_vip:
        kb.row(InlineKeyboardButton(text="✨ VIP nishon tanlash", callback_data="vip:badges"))
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def gift_shop_kb(
    gift_prices: Dict[str, Tuple[int, int]],
    *,
    target_user_id: Optional[int] = None,
    show_home: bool = True,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    btns: List[InlineKeyboardButton] = []
    for g in list_gifts():
        c, o = gift_prices.get(g.id, (g.price_coin, g.price_olmos))
        price = format_price_pair(c, o, short=True)
        cb_data = f"gift:send:{target_user_id}:{g.id}" if target_user_id else f"gift:info:{g.id}"
        btns.append(InlineKeyboardButton(text=f"{g.emoji} {g.name} · {price}", callback_data=cb_data))
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    if show_home:
        kb.row(
            InlineKeyboardButton(text="🎁 Mening sovg'alarim", callback_data="prof:gifts"),
            InlineKeyboardButton(text="⬅️ Menyu", callback_data="menu:home"),
        )
    return kb.as_markup()


def admin_gift_prices_kb(gift_prices: Dict[str, Tuple[int, int]]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for g in list_gifts():
        c, o = gift_prices.get(g.id, (g.price_coin, g.price_olmos))
        kb.row(
            InlineKeyboardButton(
                text=f"{g.label} · {format_price_pair(c, o, short=True)}",
                callback_data=f"adm:pgift:{g.id}",
            )
        )
    kb.row(InlineKeyboardButton(text="⬅️ Narxlar menyusi", callback_data="adm:prices"))
    return kb.as_markup()


def vip_badge_picker_kb(current_badge: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    btns = [
        InlineKeyboardButton(
            text=(f"✅ {b}" if b == current_badge else b),
            callback_data=f"vip:setbadge:{idx}",
        )
        for idx, b in enumerate(VIP_BADGES)
    ]
    for i in range(0, len(btns), 3):
        kb.row(*btns[i:i + 3])
    kb.row(InlineKeyboardButton(text="⬅️ Profil", callback_data="menu:profile"))
    return kb.as_markup()


def role_shop_kb(
    role_prices: Dict[str, Tuple[int, int]],
    queued_role: Optional[str] = None,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    btns: List[InlineKeyboardButton] = []
    for rid, default_p in ROLE_SHOP_CATALOG.items():
        role = ROLES[rid]
        c, o = role_prices.get(rid.value, default_p)
        mark = "✅ " if queued_role == rid.value else ""
        price = format_price_pair(c, o, short=True)
        btns.append(
            InlineKeyboardButton(
                text=f"{mark}{role.emoji} {role.name} · {price}",
                callback_data=f"rshop:buy:{rid.value}",
            )
        )
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


# ---------------- GAME KEYBOARDS ----------------

def lobby_kb(chat_id: int, bot_username: Optional[str] = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if bot_username:
        kb.row(
            InlineKeyboardButton(
                text="🎮 Qo'shilish",
                url=f"https://t.me/{bot_username}?start=join_{chat_id}",
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text="🎮 Qo'shilish",
                callback_data=f"game:join:{chat_id}",
            )
        )
    return kb.as_markup()


def play_again_kb(
    chat_id: int,
    *,
    bot_username: Optional[str] = None,
    share_text: Optional[str] = None,
    miniapp_enabled: bool = False,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    row1 = [
        InlineKeyboardButton(
            text="🔁 Yana o'ynash",
            callback_data=f"game:again:{chat_id}",
        )
    ]
    if share_text:
        row1.append(
            InlineKeyboardButton(
                text="📤 Natijani ulashish",
                switch_inline_query=share_text[:200],
            )
        )
    kb.row(*row1)
    if bot_username:
        row2 = [
            InlineKeyboardButton(
                text="➕ Guruhga qo'shish",
                url=f"https://t.me/{bot_username}?{GROUP_ADD_ADMIN_QUERY}",
            )
        ]
        if miniapp_enabled:
            row2.append(
                InlineKeyboardButton(
                    text="📱 Mini App",
                    url=f"https://t.me/{bot_username}?start=app",
                )
            )
        kb.row(*row2)
    return kb.as_markup()


def go_to_bot_kb(
    bot_username: Optional[str],
    text: str = "🤖 Botga o'tish",
) -> Optional[InlineKeyboardMarkup]:
    if not bot_username:
        return None
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=text,
            url=f"https://t.me/{bot_username.lstrip('@')}",
        )
    )
    return kb.as_markup()


def back_to_group_kb(group_url: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    if not group_url:
        return None
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="👥 Guruhga qaytish",
            url=group_url,
        )
    )
    return kb.as_markup()


def commissar_mode_kb(chat_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🔍 Tekshirish", callback_data=f"night:comm_mode:{chat_id}:0"),
        InlineKeyboardButton(text="🔫 Otish", callback_data=f"night:comm_mode:{chat_id}:1"),
    )
    kb.row(
        InlineKeyboardButton(text="⏭️ O'tkazib yuborish", callback_data=f"night:skip:{chat_id}:0"),
    )
    return kb.as_markup()


def night_targets_kb(
    chat_id: int,
    action: str,
    targets: List[PlayerState],
    *,
    allow_skip: bool = False,
    allow_back_comm: bool = False,
    show_hero_shield: bool = False,
    hero_shield_pct: int = 0,
    hero_shield_active: bool = False,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for p in targets:
        kb.row(
            InlineKeyboardButton(
                text=p.full_name,
                callback_data=f"night:{action}:{chat_id}:{p.user_id}",
            )
        )
    if show_hero_shield:
        shield_label = (
            f"✅ Geroy himoyasi faol ({hero_shield_pct}%)"
            if hero_shield_active
            else f"🛡️ Geroy himoyasi ({hero_shield_pct}%)"
        )
        kb.row(
            InlineKeyboardButton(
                text=shield_label,
                callback_data=f"night:shield:{chat_id}:0",
            )
        )
    if allow_back_comm:
        kb.row(
            InlineKeyboardButton(
                text="⬅️ Orqaga",
                callback_data=f"night:comm_back:{chat_id}:0",
            )
        )
    if allow_skip:
        kb.row(
            InlineKeyboardButton(
                text="⏭️ O'tkazib yuborish",
                callback_data=f"night:skip:{chat_id}:0",
            )
        )
    return kb.as_markup()


def night_shield_only_kb(chat_id: int, defense_pct: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"🛡️ Geroy himoyasi ({defense_pct}%)",
            callback_data=f"night:shield:{chat_id}:0",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="⏭️ O'tkazib yuborish",
            callback_data=f"night:skip:{chat_id}:0",
        )
    )
    return kb.as_markup()


def vote_targets_kb(chat_id: int, targets: List[PlayerState], day_number: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for p in targets:
        kb.row(
            InlineKeyboardButton(
                text=f"🗳️ {p.full_name}",
                callback_data=f"vote:{chat_id}:{day_number}:{p.user_id}",
            )
        )
    kb.row(
        InlineKeyboardButton(
            text="⏭️ Ovoz bermaslik",
            callback_data=f"vote:{chat_id}:{day_number}:0",
        )
    )
    return kb.as_markup()


def lynch_kb(
    chat_id: int,
    yes_count: int = 0,
    no_count: int = 0,
    day_number: int = 1,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"👍 Osilsin ({yes_count})",
            callback_data=f"lynch:{chat_id}:{day_number}:yes",
        ),
        InlineKeyboardButton(
            text=f"👎 Qolsin ({no_count})",
            callback_data=f"lynch:{chat_id}:{day_number}:no",
        ),
    )
    return kb.as_markup()


def judge_veto_kb(chat_id: int, day_number: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="⚖️ Hukmni bekor qilish (VETO)",
            callback_data=f"judge:veto:{chat_id}:{day_number}",
        )
    )
    return kb.as_markup()


# ---------------- ADMIN PANEL KEYBOARDS ----------------

def admin_home_kb(
    maintenance: bool = False,
    double_event: bool = False,
    *,
    is_owner: bool = True,
    miniapp_enabled: bool = True,
) -> InlineKeyboardMarkup:
    maint_label = "🔴 Texnik: ON" if maintenance else "🟢 Texnik: OFF"
    ev_label = "🔥 2x Event: ON" if double_event else "⚪ 2x Event: OFF"
    app_label = "📱 Mini App: ON" if miniapp_enabled else "📴 Mini App: OFF"
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 Statistika", callback_data="adm:stats"),
        InlineKeyboardButton(text="🖥️ Monitoring", callback_data="adm:monitor"),
    )
    kb.row(
        InlineKeyboardButton(text="👥 Userlar", callback_data="adm:users:0"),
        InlineKeyboardButton(text="📢 Broadcast", callback_data="adm:broadcast"),
    )
    kb.row(
        InlineKeyboardButton(text="💰 Barcha narxlar", callback_data="adm:prices"),
        InlineKeyboardButton(text="🖼️ Tun / Kun rasmi", callback_data="adm:media"),
    )
    kb.row(
        InlineKeyboardButton(text="🏷️ Promokodlar", callback_data="adm:promos"),
        InlineKeyboardButton(text="📣 Obuna kanallar", callback_data="adm:channels"),
    )
    kb.row(
        InlineKeyboardButton(text="🎁 Welcome", callback_data="adm:welcome"),
        InlineKeyboardButton(text="💱 Kurs & Limit", callback_data="adm:rates"),
    )
    kb.row(
        InlineKeyboardButton(text=ev_label, callback_data="adm:event2x"),
        InlineKeyboardButton(text=maint_label, callback_data="adm:maint"),
    )
    kb.row(
        InlineKeyboardButton(text="🧾 Audit bo'limi", callback_data="adm:audit"),
        InlineKeyboardButton(text="🎮 Faol o'yinlar", callback_data="adm:games"),
    )
    if is_owner:
        kb.row(
            InlineKeyboardButton(text=app_label, callback_data="adm:miniapp"),
            InlineKeyboardButton(text="🔗 Mini App URL", callback_data="adm:miniapp_url"),
        )
        kb.row(
            InlineKeyboardButton(text="👮 Sub-Adminlar", callback_data="adm:subadmins"),
            InlineKeyboardButton(text="📋 Audit guruhi", callback_data="adm:logchat"),
        )
        kb.row(
            InlineKeyboardButton(text="🗄️ DB & Zaxira", callback_data="adm:db"),
            InlineKeyboardButton(text="🏘️ Guruhlar stat", callback_data="adm:groups"),
        )
    else:
        kb.row(
            InlineKeyboardButton(text="🏘️ Guruhlar stat", callback_data="adm:groups"),
        )
    kb.row(
        InlineKeyboardButton(text="🔄 Yangilash", callback_data="adm:home"),
        InlineKeyboardButton(text="🏠 Menyu", callback_data="menu:home"),
    )
    return kb.as_markup()


def admin_groups_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🔄 Yangilash", callback_data="adm:groups"),
        InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_db_kb(active_role: str, has_backup: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if has_backup:
        kb.row(
            InlineKeyboardButton(text="⬆️ Primary → Zaxira", callback_data="adm:db_sync_p2b"),
            InlineKeyboardButton(text="⬇️ Zaxira → Primary", callback_data="adm:db_sync_b2p"),
        )
        p_txt = "• Primary faol" if active_role == "primary" else "🔵 Primary ga o'tish"
        b_txt = "• Zaxira faol" if active_role == "backup" else "🟢 Zaxira ga o'tish"
        kb.row(
            InlineKeyboardButton(text=p_txt, callback_data="adm:db_use_primary"),
            InlineKeyboardButton(text=b_txt, callback_data="adm:db_use_backup"),
        )
    kb.row(
        InlineKeyboardButton(text="🔍 Neon tekshirish", callback_data="adm:db_check_neon"),
        InlineKeyboardButton(text="🔄 Yangilash", callback_data="adm:db"),
    )
    kb.row(
        InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_broadcast_scope_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="👤 Faqat userlar", callback_data="adm:bcast_scope:users"),
        InlineKeyboardButton(text="👥 Faqat guruhlar", callback_data="adm:bcast_scope:groups"),
    )
    kb.row(
        InlineKeyboardButton(text="🌐 Hammaga (User + Guruh)", callback_data="adm:bcast_scope:all"),
    )
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_audit_kb(
    *,
    category: str = "all",
    page: int = 0,
    has_next: bool = False,
    mirror_on: bool = True,
    is_owner: bool = True,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    tabs = [
        ("all", "🌐 Barchasi"),
        ("admin", "🛠️ Admin/Bot"),
        ("group", "💬 Guruhlar"),
    ]
    kb.row(
        *[
            InlineKeyboardButton(
                text=f"• {lbl}" if category == key else lbl,
                callback_data=f"adm:audit:{key}:0",
            )
            for key, lbl in tabs
        ]
    )
    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"adm:audit:{category}:{page - 1}"))
    if has_next:
        nav_row.append(InlineKeyboardButton(text="➡️ Keyingi", callback_data=f"adm:audit:{category}:{page + 1}"))
    if nav_row:
        kb.row(*nav_row)
    if is_owner:
        mirror_lbl = "🪞 Guruh -> Audit: ON" if mirror_on else "🪞 Guruh -> Audit: OFF"
        kb.row(
            InlineKeyboardButton(text="📋 Audit guruhini ulash", callback_data="adm:logchat"),
            InlineKeyboardButton(text=mirror_lbl, callback_data=f"adm:audit_mirror:{category}:{page}"),
        )
    kb.row(
        InlineKeyboardButton(text="📥 Audit CSV", callback_data="adm:csv:audit"),
        InlineKeyboardButton(text="💎 Olmos CSV", callback_data="adm:csv:olmos"),
    )
    kb.row(
        InlineKeyboardButton(text="🔄 Yangilash", callback_data=f"adm:audit:{category}:{page}"),
        InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_monitor_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🔄 Yangilash", callback_data="adm:monitor"),
        InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_subadmins_kb(subadmins: List[Dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for sa in subadmins:
        kb.row(
            InlineKeyboardButton(
                text=f"🗑️ {sa['full_name']} ({sa['user_id']})",
                callback_data=f"adm:delsub:{sa['user_id']}",
            )
        )
    kb.row(InlineKeyboardButton(text="➕ Sub-Admin qo'shish", callback_data="adm:addsub"))
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_phase_media_kb(has_night: bool = False, has_day: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🌃 Tun rasmini qo'yish", callback_data="adm:media:set:night"),
        InlineKeyboardButton(text="🌅 Kun rasmini qo'yish", callback_data="adm:media:set:day"),
    )
    view_row: List[InlineKeyboardButton] = []
    if has_night:
        view_row.append(InlineKeyboardButton(text="👁️ Tunni ko'rish", callback_data="adm:media:view:night"))
    if has_day:
        view_row.append(InlineKeyboardButton(text="👁️ Kunni ko'rish", callback_data="adm:media:view:day"))
    if view_row:
        kb.row(*view_row)

    del_row: List[InlineKeyboardButton] = []
    if has_night:
        del_row.append(InlineKeyboardButton(text="🗑️ Tunni o'chirish", callback_data="adm:media:del:night"))
    if has_day:
        del_row.append(InlineKeyboardButton(text="🗑️ Kunni o'chirish", callback_data="adm:media:del:day"))
    if del_row:
        kb.row(*del_row)

    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_welcome_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="➕ +100 💵", callback_data="adm:wcoin:100"),
        InlineKeyboardButton(text="➕ +500 💵", callback_data="adm:wcoin:500"),
        InlineKeyboardButton(text="➖ -100 💵", callback_data="adm:wcoin:-100"),
    )
    kb.row(
        InlineKeyboardButton(text="➕ +1 💎", callback_data="adm:wolmos:1"),
        InlineKeyboardButton(text="➕ +5 💎", callback_data="adm:wolmos:5"),
        InlineKeyboardButton(text="➖ -1 💎", callback_data="adm:wolmos:-1"),
    )
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_users_kb(
    users: List[UserProfile],
    page: int,
    total: int,
    per_page: int = 8,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for u in users:
        icon = "🚫" if u.is_banned else "👤"
        kb.row(
            InlineKeyboardButton(
                text=f"{icon} {u.full_name} • {u.xon_coin:,}💵 {u.olmos:,}💎",
                callback_data=f"adm:user:{u.user_id}",
            )
        )
    nav_buttons: List[InlineKeyboardButton] = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"adm:users:{page - 1}")
        )
    if (page + 1) * per_page < total:
        nav_buttons.append(
            InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"adm:users:{page + 1}")
        )
    if nav_buttons:
        kb.row(*nav_buttons)
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_user_manage_kb(user: UserProfile, has_active_hero: bool) -> InlineKeyboardMarkup:
    uid = user.user_id
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="➕ +500 💵", callback_data=f"adm:coin:{uid}:500"),
        InlineKeyboardButton(text="➕ +5,000 💵", callback_data=f"adm:coin:{uid}:5000"),
        InlineKeyboardButton(text="➖ -500 💵", callback_data=f"adm:coin:{uid}:-500"),
    )
    kb.row(
        InlineKeyboardButton(text="➕ +10 💎", callback_data=f"adm:olmos:{uid}:10"),
        InlineKeyboardButton(text="➕ +50 💎", callback_data=f"adm:olmos:{uid}:50"),
        InlineKeyboardButton(text="➖ -10 💎", callback_data=f"adm:olmos:{uid}:-10"),
    )
    hero_row = [InlineKeyboardButton(text="🦸 Geroy berish", callback_data=f"adm:ghero:{uid}")]
    if has_active_hero:
        hero_row.append(
            InlineKeyboardButton(text="⬆️ Faol geroy +1 Lv", callback_data=f"adm:boost:{uid}")
        )
    kb.row(*hero_row)

    ban_text = "✅ Blokdan chiqarish" if user.is_banned else "🚫 Bloklash"
    kb.row(
        InlineKeyboardButton(text="🔄 Statni tozalash", callback_data=f"adm:reset:{uid}"),
        InlineKeyboardButton(text=ban_text, callback_data=f"adm:ban:{uid}"),
    )
    kb.row(
        InlineKeyboardButton(text="⬅️ Foydalanuvchilar", callback_data="adm:users:0"),
        InlineKeyboardButton(text="🏠 Admin", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_grant_hero_kb(user_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for hero in list_heroes():
        kb.row(
            InlineKeyboardButton(
                text=f"{hero.label} ({hero.rarity.label})",
                callback_data=f"adm:set_hero:{user_id}:{hero.id}",
            )
        )
    kb.row(InlineKeyboardButton(text="⬅️ Profilga qaytish", callback_data=f"adm:user:{user_id}"))
    return kb.as_markup()


# ---------------- CHARACTERS & ROLES ENCYCLOPEDIA ----------------

def characters_tabs_kb(active_tab: str = "roles", show_home: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    tabs = [
        ("🎭 Rollar", "roles"),
        ("🦸 Geroylar", "heroes"),
        ("📋 Taqsimot", "dist"),
    ]
    kb.row(
        *[
            InlineKeyboardButton(
                text=(f"• {label} •" if key == active_tab else label),
                callback_data=f"chars:{key}",
            )
            for label, key in tabs
        ]
    )
    if active_tab == "roles":
        role_buttons = [
            InlineKeyboardButton(
                text=role.label,
                callback_data=f"chars:role:{role.id.value}",
            )
            for role in ROLES.values()
        ]
        for idx in range(0, len(role_buttons), 2):
            kb.row(*role_buttons[idx:idx + 2])
    if show_home:
        kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def role_detail_kb(show_home: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="⬅️ Barcha rollar", callback_data="chars:roles"),
        InlineKeyboardButton(text="🦸 Geroylar", callback_data="chars:heroes"),
    )
    if show_home:
        kb.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


# ---------------- STARS SHOP, FORCE SUB & NEWS KEYBOARDS ----------------

def stars_shop_kb(packages: List[StarPackage], vip_price: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for pkg in packages:
        kb.row(
            InlineKeyboardButton(
                text=f"💎 {pkg.olmos:,} Olmos — ⭐ {pkg.stars:,} Stars",
                callback_data=f"stars:buy:{pkg.olmos}:{pkg.stars}",
            )
        )
    kb.row(
        InlineKeyboardButton(
            text=f"👑 VIP (30 kun) — {vip_price:,} 💎 Olmos",
            callback_data="vip:buy",
        )
    )
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def force_sub_kb(
    channels: List[RequiredChannel],
    pending_payload: str = "",
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for ch in channels:
        kb.row(InlineKeyboardButton(text=f"📢 {ch.title}", url=ch.invite_url))
    kb.row(
        InlineKeyboardButton(
            text="✅ Obunani tekshirish",
            callback_data=f"sub:check:{pending_payload[:32]}",
        )
    )
    return kb.as_markup()


def admin_cancel_input_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="❌ Bekor qilish", callback_data="adm:cancel"))
    return kb.as_markup()


def admin_stars_kb(packages: List[StarPackage], vip_price: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for pkg in packages:
        kb.row(
            InlineKeyboardButton(
                text=f"🗑️ {pkg.olmos:,} 💎 = {pkg.stars:,} ⭐",
                callback_data=f"adm:del_star:{pkg.olmos}",
            )
        )
    kb.row(
        InlineKeyboardButton(text="➕ Paket qo'shish/tahrirlash", callback_data="adm:add_star"),
        InlineKeyboardButton(text=f"👑 VIP narxi ({vip_price} 💎)", callback_data="adm:set_vip"),
    )
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_channels_kb(channels: List[RequiredChannel]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for ch in channels:
        kb.row(
            InlineKeyboardButton(
                text=f"❌ {ch.title} ({ch.channel_id})",
                callback_data=f"adm:del_ch:{ch.channel_id[:45]}",
            )
        )
    kb.row(InlineKeyboardButton(text="➕ Kanal qo'shish", callback_data="adm:add_ch"))
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


# ---------------- CASES, REFERRAL, GROUP SETTINGS & ADMIN EXTRAS ----------------

def cases_kb(normal_price: int, olmos_price: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"📦 Oddiy sandiq · {normal_price:,} 💵",
            callback_data="case:open:normal",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=f"💎 Olmos sandig'i · {olmos_price:,} 💎",
            callback_data="case:open:olmos",
        )
    )
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def referral_kb(share_url: Optional[str] = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if share_url:
        kb.row(InlineKeyboardButton(text="📤 Do'stlarga ulashish", url=share_url))
    kb.row(InlineKeyboardButton(text="⬅️ Asosiy menyu", callback_data="menu:home"))
    return kb.as_markup()


def group_settings_kb(gs: GroupSettings) -> InlineKeyboardMarkup:
    mode_labels = {
        "classic": "🎩 Rejim: Klassik",
        "fast": "⚡ Rejim: Tezkor",
        "mega": "🔥 Rejim: Mega (Rolsiz yo'q)",
        "zombie": "🧟 Rejim: Zombi",
        "para": "💞 Rejim: Para",
        "clan": "⚔️ Rejim: Klan",
    }
    mode_lbl = mode_labels.get(gs.mode, "🎩 Rejim: Klassik")
    night_lbl = "🔇 Tungi sukunat: ON" if gs.night_silence else "🔊 Tungi sukunat: OFF"
    dead_lbl = "🔇 O'liklar sukuti: ON" if gs.dead_silence else "🔊 O'liklar sukuti: OFF"
    spec_lbl = "🤐 Tomoshabin sukuti: ON" if gs.spectator_silence else "🗣️ Tomoshabin sukuti: OFF"
    welc_lbl = "👋 Welcome: ON" if gs.welcome_enabled else "👋 Welcome: OFF"
    link_lbl = "🔗 Anti-link: ON" if gs.anti_link else "🔗 Anti-link: OFF"
    flood_lbl = "🌊 Anti-flood: ON" if gs.anti_flood else "🌊 Anti-flood: OFF"
    admin_start_lbl = "👑 Faqat admin boshlaydi: ON" if gs.admin_only_start else "👑 Faqat admin boshlaydi: OFF"
    items_lbl = "🎒 Buyumlar: ON" if gs.allow_items else "🎒 Buyumlar: OFF"
    heroes_lbl = "👑 Geroylar: ON" if gs.allow_heroes else "👑 Geroylar: OFF"
    events_lbl = "🌪️ Tungi hodisalar: ON" if gs.random_events else "🌪️ Tungi hodisalar: OFF"
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=mode_lbl, callback_data=f"gset:{gs.chat_id}:mode"))
    kb.row(
        InlineKeyboardButton(text=admin_start_lbl, callback_data=f"gset:{gs.chat_id}:adminstart"),
        InlineKeyboardButton(text=events_lbl, callback_data=f"gset:{gs.chat_id}:events"),
    )
    kb.row(
        InlineKeyboardButton(text=items_lbl, callback_data=f"gset:{gs.chat_id}:items"),
        InlineKeyboardButton(text=heroes_lbl, callback_data=f"gset:{gs.chat_id}:heroes"),
    )
    kb.row(
        InlineKeyboardButton(text=night_lbl, callback_data=f"gset:{gs.chat_id}:night"),
        InlineKeyboardButton(text=dead_lbl, callback_data=f"gset:{gs.chat_id}:dead"),
    )
    kb.row(
        InlineKeyboardButton(text=spec_lbl, callback_data=f"gset:{gs.chat_id}:spec"),
        InlineKeyboardButton(text=welc_lbl, callback_data=f"gset:{gs.chat_id}:welc"),
    )
    kb.row(
        InlineKeyboardButton(text=link_lbl, callback_data=f"gset:{gs.chat_id}:link"),
        InlineKeyboardButton(text=flood_lbl, callback_data=f"gset:{gs.chat_id}:flood"),
    )
    kb.row(
        InlineKeyboardButton(text="⏱️ Taymerlar", callback_data=f"gset:{gs.chat_id}:timers"),
        InlineKeyboardButton(
            text=f"🎭 Rollar ({len(TOGGLEABLE_ROLES) - len(gs.disabled_roles)}/{len(TOGGLEABLE_ROLES)})",
            callback_data=f"gset:{gs.chat_id}:roles",
        ),
    )
    kb.row(
        InlineKeyboardButton(
            text=f"👥 Min. o'yinchi: {gs.min_players}",
            callback_data=f"gset:{gs.chat_id}:minp",
        ),
        InlineKeyboardButton(
            text="⚖️ Kg ↔ Gramm: ON" if gs.weight_converter else "⚖️ Kg ↔ Gramm: OFF",
            callback_data=f"gset:{gs.chat_id}:weight",
        ),
    )
    return kb.as_markup()


def group_timers_kb(gs: GroupSettings) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    l_lbl = f"{gs.lobby_time}s" if gs.lobby_time > 0 else "Standart"
    n_lbl = f"{gs.night_time}s" if gs.night_time > 0 else "Standart"
    d_lbl = f"{gs.day_time}s" if gs.day_time > 0 else "Standart"
    v_lbl = f"{gs.vote_time}s" if gs.vote_time > 0 else "Standart"
    kb.row(
        InlineKeyboardButton(text=f"📋 Lobbi: {l_lbl}", callback_data=f"gtimer:{gs.chat_id}:lobby"),
        InlineKeyboardButton(text=f"🌃 Tun: {n_lbl}", callback_data=f"gtimer:{gs.chat_id}:night"),
    )
    kb.row(
        InlineKeyboardButton(text=f"☀️ Muhokama: {d_lbl}", callback_data=f"gtimer:{gs.chat_id}:day"),
        InlineKeyboardButton(text=f"🗳️ Ovoz: {v_lbl}", callback_data=f"gtimer:{gs.chat_id}:vote"),
    )
    kb.row(InlineKeyboardButton(text="♻️ Standartga qaytarish", callback_data=f"gtimer:{gs.chat_id}:reset"))
    kb.row(InlineKeyboardButton(text="⬅️ Sozlamalar", callback_data=f"gset:{gs.chat_id}:back"))
    return kb.as_markup()


def group_roles_kb(gs: GroupSettings) -> InlineKeyboardMarkup:
    disabled_set = set(gs.disabled_roles)
    kb = InlineKeyboardBuilder()
    buttons: List[InlineKeyboardButton] = []
    for rid in TOGGLEABLE_ROLES:
        role = ROLES[rid]
        mark = "❌" if rid.value in disabled_set else "✅"
        buttons.append(
            InlineKeyboardButton(
                text=f"{mark} {role.emoji} {role.name}",
                callback_data=f"grole:{gs.chat_id}:{rid.value}",
            )
        )
    for idx in range(0, len(buttons), 2):
        kb.row(*buttons[idx:idx + 2])
    kb.row(InlineKeyboardButton(text="⬅️ Sozlamalar", callback_data=f"gset:{gs.chat_id}:back"))
    return kb.as_markup()


def admin_broadcast_confirm_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Ha, yuborish", callback_data="adm:bcast_go"),
        InlineKeyboardButton(text="❌ Bekor qilish", callback_data="adm:cancel"),
    )
    return kb.as_markup()


def admin_promos_kb(promos: List[PromoCode]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for p in promos[:8]:
        kb.row(
            InlineKeyboardButton(
                text=f"🗑️ {p.code} ({p.used_count}/{p.max_uses}) · {p.coin}💵 {p.olmos}💎",
                callback_data=f"adm:del_promo:{p.code}",
            )
        )
    kb.row(InlineKeyboardButton(text="➕ Promokod yaratish", callback_data="adm:add_promo"))
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_rates_kb(
    *,
    exchange_limit: int = 5,
    sell_enabled: bool = False,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📈 Kurs -50", callback_data="adm:rbuy:-50"),
        InlineKeyboardButton(text="📈 Kurs +50", callback_data="adm:rbuy:50"),
        InlineKeyboardButton(text="📈 +100", callback_data="adm:rbuy:100"),
    )
    kb.row(
        InlineKeyboardButton(text="⏳ Limit -1 💎", callback_data="adm:exlim:-1"),
        InlineKeyboardButton(text="⏳ Limit +1 💎", callback_data="adm:exlim:1"),
        InlineKeyboardButton(text="⏳ +5 💎", callback_data="adm:exlim:5"),
    )
    lim_btn_txt = "♾️ Cheksiz (0)" if exchange_limit > 0 else "🔒 5 💎/kun"
    lim_cb = "adm:exlim:zero" if exchange_limit > 0 else "adm:exlim:def5"
    sell_lbl = "🔓 Olmos sotish: ON" if sell_enabled else "🔒 Olmos sotish: OFF"
    kb.row(
        InlineKeyboardButton(text=lim_btn_txt, callback_data=lim_cb),
        InlineKeyboardButton(text=sell_lbl, callback_data="adm:toggle_sell"),
    )
    kb.row(
        InlineKeyboardButton(text="✏️ Aniq kurs", callback_data="adm:set_rates"),
        InlineKeyboardButton(text="✏️ Aniq limit", callback_data="adm:set_exlim"),
    )
    kb.row(
        InlineKeyboardButton(text="💸 O'tkazma limitlari", callback_data="adm:set_trlim"),
        InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"),
    )
    return kb.as_markup()


def admin_prices_hub_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🦸 Geroylar narxi", callback_data="adm:prices:heroes"),
        InlineKeyboardButton(text="🛒 Buyumlar narxi", callback_data="adm:prices:items"),
    )
    kb.row(
        InlineKeyboardButton(text="🎭 Rol do'koni narxi", callback_data="adm:prices:roles"),
        InlineKeyboardButton(text="🎁 Sovg'alar narxi", callback_data="adm:prices:gifts"),
    )
    kb.row(
        InlineKeyboardButton(text="📦 Sandiq & 🏰 Klan", callback_data="adm:prices:other"),
        InlineKeyboardButton(text="⭐ Stars & 👑 VIP", callback_data="adm:stars"),
    )
    kb.row(
        InlineKeyboardButton(text="💱 Almashish kursi", callback_data="adm:rates"),
        InlineKeyboardButton(text="♻️ Asl narxlar", callback_data="adm:prices:reset"),
    )
    kb.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    return kb.as_markup()


def admin_role_prices_kb(role_prices: Dict[str, Tuple[int, int]]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    btns: List[InlineKeyboardButton] = []
    for rid, default_p in ROLE_SHOP_CATALOG.items():
        role = ROLES[rid]
        c, o = role_prices.get(rid.value, default_p)
        btns.append(
            InlineKeyboardButton(
                text=f"{role.emoji} {role.name} · {format_price_pair(c, o, short=True)}",
                callback_data=f"adm:prole:{rid.value}",
            )
        )
    for i in range(0, len(btns), 2):
        kb.row(*btns[i:i + 2])
    kb.row(InlineKeyboardButton(text="⬅️ Narxlar menyusi", callback_data="adm:prices"))
    return kb.as_markup()


def admin_hero_prices_kb(hero_prices: Dict[str, Tuple[int, int]]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for hero in list_heroes():
        c, o = hero_prices.get(hero.id, (hero.price_coin, hero.price_olmos))
        kb.row(
            InlineKeyboardButton(
                text=f"{hero.label} · {format_price_pair(c, o, short=True)}",
                callback_data=f"adm:phero:{hero.id}",
            )
        )
    kb.row(InlineKeyboardButton(text="⬅️ Narxlar menyusi", callback_data="adm:prices"))
    return kb.as_markup()


def admin_item_prices_kb(item_prices: Dict[str, Tuple[int, int]]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for item in list_items():
        c, o = item_prices.get(item.id, (item.price_coin, item.price_olmos))
        kb.row(
            InlineKeyboardButton(
                text=f"{item.label} · {format_price_pair(c, o, short=True)}",
                callback_data=f"adm:pitem:{item.id}",
            )
        )
    kb.row(InlineKeyboardButton(text="⬅️ Narxlar menyusi", callback_data="adm:prices"))
    return kb.as_markup()


def admin_other_prices_kb(
    normal_case_coin: int,
    olmos_case: int,
    clan_price_text: str,
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"📦 Oddiy sandiq · {normal_case_coin:,} 💵",
            callback_data="adm:pcase:normal",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=f"💎 Olmos sandig'i · {olmos_case:,} 💎",
            callback_data="adm:pcase:olmos",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=f"🏰 Klan ochish · {clan_price_text}",
            callback_data="adm:pclan",
        )
    )
    kb.row(InlineKeyboardButton(text="⬅️ Narxlar menyusi", callback_data="adm:prices"))
    return kb.as_markup()
