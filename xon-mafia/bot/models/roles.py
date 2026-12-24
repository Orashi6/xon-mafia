from __future__ import annotations

import random
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Set


class Faction(str, Enum):
    PEACEFUL = "peaceful"
    MAFIA = "mafia"
    NEUTRAL = "neutral"


class RoleId(str, Enum):
    CIVILIAN = "civilian"
    DOCTOR = "doctor"
    COMMISSAR = "commissar"
    LOVER = "lover"
    SNIPER = "sniper"
    DON = "don"
    MAFIA = "mafia"
    LAWYER = "lawyer"
    MANIAC = "maniac"
    KAMIKAZE = "kamikaze"
    SUICIDE = "suicide"
    BODYGUARD = "bodyguard"
    WIZARD = "wizard"
    JOURNALIST = "journalist"
    DUBLYOR = "dublyor"
    SERGEANT = "sergeant"
    JUDGE = "judge"
    MAYOR = "mayor"
    ANGEL = "angel"
    WATCHER = "watcher"


@dataclass(frozen=True)
class Role:
    id: RoleId
    name: str
    emoji: str
    faction: Faction
    can_deal_damage: bool
    base_damage: int
    base_hp: int
    description: str
    is_special: bool = True
    initial_ammo: int = 0  # >0 for limited-shot roles like Sniper

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"

    @property
    def faction_label(self) -> str:
        if self.faction == Faction.PEACEFUL:
            return "👨🏼 Tinch aholi"
        if self.faction == Faction.MAFIA:
            return "🤵🏼‍♂️ Mafiya"
        return "🔪 Neytral"


ROLES: Dict[RoleId, Role] = {
    RoleId.CIVILIAN: Role(
        id=RoleId.CIVILIAN,
        name="Tinch aholi",
        emoji="👨🏼",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Oddiy shahar fuqarosi. Kunduzi mafiyani topishga yordam bering. "
            "Agar Geroyingiz bo'lsa, kechasi 🛡️ himoyalanishingiz mumkin!"
        ),
        is_special=False,
    ),
    RoleId.DOCTOR: Role(
        id=RoleId.DOCTOR,
        name="Doktor",
        emoji="👨🏼‍⚕️",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Har kecha bir o'yinchini davolaysiz (o'limli zarbadan saqlaydi). "
            "Geroyingiz bo'lsa, o'zingizni ham 🛡️ himoya qila olasiz!"
        ),
    ),
    RoleId.COMMISSAR: Role(
        id=RoleId.COMMISSAR,
        name="Komissar",
        emoji="🕵🏼‍♂️",
        faction=Faction.PEACEFUL,
        can_deal_damage=True,
        base_damage=100,
        base_hp=100,
        description=(
            "Har kecha bir o'yinchini 🔍 tekshirish yoki 🔫 otish huquqiga egasiz. "
            "O'q uzganingizda Geroyingiz darajasiga qarab ⚔️ zarbangiz foizda kuchayadi!"
        ),
    ),
    RoleId.LOVER: Role(
        id=RoleId.LOVER,
        name="Mashuqa",
        emoji="💃🏼",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Har kecha bir o'yinchining oldiga borib, uning tungi harakatini bloklaysiz. "
            "Geroyingiz bo'lsa, o'zingizni 🛡️ himoya qila olasiz!"
        ),
    ),
    RoleId.SNIPER: Role(
        id=RoleId.SNIPER,
        name="Snayper",
        emoji="🎯",
        faction=Faction.PEACEFUL,
        can_deal_damage=True,
        base_damage=110,
        base_hp=100,
        description=(
            "Tinch aholi ovchisi (2 ta o'q). Kechasi shubhali o'yinchiga o'q uza olasiz. "
            "Geroyingiz bo'lsa, darajasiga qarab ⚔️ zarbangiz foizda kuchayadi!"
        ),
        initial_ammo=2,
    ),
    RoleId.DON: Role(
        id=RoleId.DON,
        name="Don",
        emoji="🤵🏼‍♂️",
        faction=Faction.MAFIA,
        can_deal_damage=True,
        base_damage=100,
        base_hp=100,
        description=(
            "Mafiya boshlig'i! Har kecha qurbonni tanlaysiz. "
            "Geroyingiz bo'lsa, darajasiga qarab ⚔️ zarbangiz foizda kuchayadi va himoyani yorib o'tadi!"
        ),
    ),
    RoleId.MAFIA: Role(
        id=RoleId.MAFIA,
        name="Mafiya",
        emoji="🤵🏻",
        faction=Faction.MAFIA,
        can_deal_damage=True,
        base_damage=85,
        base_hp=100,
        description=(
            "Mafiya a'zosi. Don bilan birga hujum qilasiz; Don o'lsa, hujumni siz boshqarasiz. "
            "Geroyingiz bo'lsa, darajasiga qarab ⚔️ zarbangiz kuchayadi!"
        ),
    ),
    RoleId.LAWYER: Role(
        id=RoleId.LAWYER,
        name="Advokat",
        emoji="👨🏼‍⚖️",
        faction=Faction.MAFIA,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Mafiya tarafdori. Har kecha bir o'yinchini Komissar tekshiruvidan himoya qilasiz. "
            "Damage bermaydigan rol bo'lgani uchun Geroyingiz sizni 🛡️ himoya qiladi!"
        ),
    ),
    RoleId.MANIAC: Role(
        id=RoleId.MANIAC,
        name="Manyak",
        emoji="🔪",
        faction=Faction.NEUTRAL,
        can_deal_damage=True,
        base_damage=100,
        base_hp=100,
        description=(
            "Yolg'iz qotil! Hamma dushman — oxirida yolg'iz qolsangiz yutasiz. "
            "Geroyingiz bo'lsa, darajasiga qarab ⚔️ zarbangiz foizda kuchayadi!"
        ),
    ),
    RoleId.KAMIKAZE: Role(
        id=RoleId.KAMIKAZE,
        name="Kamikadze",
        emoji="💣",
        faction=Faction.PEACEFUL,
        can_deal_damage=True,
        base_damage=120,
        base_hp=100,
        description=(
            "Tinch aholi portlovchisi. Kunduzi osilsangiz, sizga ovoz berganlardan birini "
            "o'zingiz bilan portlatasiz! Geroyingiz darajasiga qarab portlash zarbasi ⚔️ kuchayadi!"
        ),
    ),
    RoleId.SUICIDE: Role(
        id=RoleId.SUICIDE,
        name="Suidsid",
        emoji="🃏",
        faction=Faction.NEUTRAL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Ayyor o'yinchi! Maqsadingiz — kunduzi shahar sizni osishi. "
            "Osilsangiz o'yindan chiqasiz, lekin o'yin davom etadi va oxirida g'oliblar orasida bo'lasiz!"
        ),
    ),
    RoleId.BODYGUARD: Role(
        id=RoleId.BODYGUARD,
        name="Qorovul",
        emoji="🛡️",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Har kecha bir o'yinchini qo'riqlaysiz — unga hujum bo'lsa, zarbani o'zingizga olasiz. "
            "Geroyingiz bo'lsa, qalqon bilan zarbani kamaytira olasiz!"
        ),
    ),
    RoleId.WIZARD: Role(
        id=RoleId.WIZARD,
        name="Sehrgar",
        emoji="🧙🏼‍♂️",
        faction=Faction.MAFIA,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Mafiya sehrgari! Har kecha bir o'yinchini sehrlaysiz — uning geroy qalqoni o'sha tun "
            "ishlamaydi va Komissar tekshiruvida Mafiya bo'lib ko'rinadi."
        ),
    ),
    RoleId.JOURNALIST: Role(
        id=RoleId.JOURNALIST,
        name="Jurnalist",
        emoji="📰",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Har kecha 2 ta o'yinchini solishtirasiz — ular bir jamoadami yoki har xil jamoadami "
            "ekanini lichkada bilib olasiz! Geroyingiz bo'lsa, kechasi 🛡️ himoya olasiz."
        ),
    ),
    RoleId.DUBLYOR: Role(
        id=RoleId.DUBLYOR,
        name="Dublyor",
        emoji="🎭",
        faction=Faction.MAFIA,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Mafiya dublyori! Tunda tanlagan o'yinchining ishini o'g'irlaydi (uning harakati "
            "o'sha tun bloklanadi) va keyingi tunda uning o'rnidan 1 tun o'sha rol ishini bajaradi!"
        ),
    ),
    RoleId.SERGEANT: Role(
        id=RoleId.SERGEANT,
        name="Serjant",
        emoji="👮‍♂️",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Komissarning sodiq yordamchisi! Komissar tekshiruv natijalarini darhol ko'rasiz. "
            "Agar Komissar halok bo'lsa, avtomatik ravishda uning o'rnini egallaysiz!"
        ),
    ),
    RoleId.JUDGE: Role(
        id=RoleId.JUDGE,
        name="Sudya",
        emoji="⚖️",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Adolat posboni! O'yinda 1 marta kunduzgi osish hukmiga Veto qo'yib, "
            "ayblanuvchini o'limdan saqlab qola olasiz!"
        ),
    ),
    RoleId.MAYOR: Role(
        id=RoleId.MAYOR,
        name="Mer",
        emoji="🎖",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Yashirin shahar hokimi! Kunduzgi ovoz berishda sizning ovozingiz 2 ta hisoblanadi. "
            "Shaxsingiz sir qoladi!"
        ),
    ),
    RoleId.ANGEL: Role(
        id=RoleId.ANGEL,
        name="Farishta",
        emoji="👼",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Hayot baxsh etuvchi! O'yinda 1 marta tunda halok bo'lgan o'yinchini "
            "qayta tiriltirib o'yinga qaytara olasiz!"
        ),
    ),
    RoleId.WATCHER: Role(
        id=RoleId.WATCHER,
        name="Kuzatuvchi",
        emoji="🔎",
        faction=Faction.PEACEFUL,
        can_deal_damage=False,
        base_damage=0,
        base_hp=100,
        description=(
            "Tungi kuzatuvchi! Har kecha bir o'yinchini kuzatasiz va uning oldiga "
            "o'sha tun kimlar kelganini lichkada bilib olasiz!"
        ),
    ),
}

CORE_REQUIRED_ROLES: Set[RoleId] = {RoleId.DON, RoleId.CIVILIAN}
TOGGLEABLE_ROLES: List[RoleId] = [r for r in ROLES.keys() if r not in CORE_REQUIRED_ROLES]
ACTIONABLE_STEAL_ROLES: Set[RoleId] = {
    RoleId.DON,
    RoleId.MAFIA,
    RoleId.MANIAC,
    RoleId.SNIPER,
    RoleId.DOCTOR,
    RoleId.COMMISSAR,
    RoleId.LOVER,
    RoleId.LAWYER,
    RoleId.BODYGUARD,
    RoleId.WIZARD,
    RoleId.JOURNALIST,
    RoleId.WATCHER,
}

# Buyable roles for next game in Role Shop: role_id -> default (coin_price, olmos_price)
# Option B Economy: all Role Shop roles are priced in primary currency (Olmos)
ROLE_SHOP_CATALOG: Dict[RoleId, tuple[int, int]] = {
    RoleId.DON: (0, 20),
    RoleId.COMMISSAR: (0, 18),
    RoleId.MANIAC: (0, 18),
    RoleId.ANGEL: (0, 20),
    RoleId.DUBLYOR: (0, 16),
    RoleId.SNIPER: (0, 15),
    RoleId.JUDGE: (0, 15),
    RoleId.DOCTOR: (0, 12),
    RoleId.MAYOR: (0, 12),
    RoleId.WATCHER: (0, 10),
    RoleId.SERGEANT: (0, 10),
    RoleId.BODYGUARD: (0, 10),
    RoleId.JOURNALIST: (0, 10),
    RoleId.LOVER: (0, 8),
    RoleId.LAWYER: (0, 8),
}


def get_role(role_id: RoleId) -> Role:
    return ROLES[role_id]


def build_role_pool(
    player_count: int,
    disabled_roles: Optional[Set[RoleId]] = None,
    *,
    mega_mode: bool = False,
) -> List[RoleId]:
    """Build a balanced list of Mafia roles for 4..20+ players.

    When mega_mode=True, EVERY player gets a special/active role and ZERO Civilians are assigned.
    """
    if player_count < 4:
        raise ValueError("Kamida 4 ta o'yinchi kerak.")

    disabled = (disabled_roles or set()) - CORE_REQUIRED_ROLES

    if mega_mode:
        # Mega Mode: zero civilians! Every single player gets a real role.
        mega_order: List[RoleId] = [
            RoleId.DON,
            RoleId.DOCTOR,
            RoleId.COMMISSAR,
            RoleId.MANIAC,
            RoleId.MAFIA,
            RoleId.LOVER,
            RoleId.SERGEANT,
            RoleId.WATCHER,
            RoleId.MAYOR,
            RoleId.JUDGE,
            RoleId.ANGEL,
            RoleId.SNIPER,
            RoleId.BODYGUARD,
            RoleId.LAWYER,
            RoleId.DUBLYOR,
            RoleId.WIZARD,
            RoleId.JOURNALIST,
            RoleId.KAMIKAZE,
            RoleId.SUICIDE,
            RoleId.MAFIA,
        ]
        pool = [r for r in mega_order if r not in disabled]
        if RoleId.DON not in pool:
            pool.insert(0, RoleId.DON)
        fallback_cycle = [
            r for r in (
                RoleId.MAFIA,
                RoleId.DOCTOR,
                RoleId.BODYGUARD,
                RoleId.WATCHER,
                RoleId.LOVER,
                RoleId.SERGEANT,
                RoleId.MAYOR,
                RoleId.SNIPER,
                RoleId.MANIAC,
            )
            if r not in disabled
        ] or [RoleId.DON]
        idx = 0
        while len(pool) < player_count:
            pool.append(fallback_cycle[idx % len(fallback_cycle)])
            idx += 1
        return pool[:player_count]

    candidates: List[RoleId] = [RoleId.DON, RoleId.DOCTOR, RoleId.COMMISSAR]

    if player_count >= 5:
        candidates.append(RoleId.MAFIA)
    if player_count >= 6:
        candidates.append(RoleId.LOVER)
    if player_count >= 7:
        candidates.append(RoleId.MANIAC)
    if player_count >= 8:
        candidates.append(RoleId.SNIPER)
    if player_count >= 9:
        candidates.append(RoleId.BODYGUARD)
    if player_count >= 10:
        candidates.append(RoleId.LAWYER)
    if player_count >= 11:
        candidates.append(RoleId.SUICIDE)
    if player_count >= 12:
        candidates.append(RoleId.WIZARD)
    if player_count >= 13:
        candidates.append(RoleId.KAMIKAZE)
    if player_count >= 14:
        candidates.append(RoleId.JOURNALIST)
    if player_count >= 15:
        candidates.append(RoleId.DUBLYOR)
    if player_count >= 16:
        candidates.append(RoleId.SERGEANT)
    if player_count >= 17:
        candidates.append(RoleId.WATCHER)
    if player_count >= 18:
        candidates.append(RoleId.MAYOR)
    if player_count >= 19:
        candidates.append(RoleId.JUDGE)
    if player_count >= 20:
        candidates.append(RoleId.ANGEL)

    # Also allow the 5 new roles to appear occasionally in mid-size games (7-15 players)
    # by swapping into extra civilian slots when available (keeps Don/Doc/Comm/Mafia intact)
    pool = [r for r in candidates if r not in disabled]
    if 7 <= player_count <= 15:
        extra_new = [
            r for r in (RoleId.SERGEANT, RoleId.WATCHER, RoleId.MAYOR, RoleId.JUDGE, RoleId.ANGEL)
            if r not in disabled and r not in pool
        ]
        # Fill up to half of remaining civilian slots with new roles so classic still has civilians
        civ_slots = max(0, player_count - len(pool))
        inject_count = min(len(extra_new), civ_slots // 2)
        if inject_count > 0:
            pool.extend(random.sample(extra_new, inject_count))

    while len(pool) < player_count:
        pool.append(RoleId.CIVILIAN)

    return pool[:player_count]


def distribute_roles(
    player_ids: List[int],
    active_role_boost_ids: set[int] | None = None,
    disabled_roles: Optional[Set[RoleId]] = None,
    *,
    mega_mode: bool = False,
    forced_roles: Optional[Dict[int, RoleId]] = None,
) -> Dict[int, RoleId]:
    """Assign roles to players, honoring Role Shop forced roles, active_role boosts, and Mega Mode."""
    pool = build_role_pool(len(player_ids), disabled_roles=disabled_roles, mega_mode=mega_mode)
    disabled_eff = (disabled_roles or set()) - CORE_REQUIRED_ROLES

    assignments: Dict[int, RoleId] = {}
    remaining_pool = list(pool)
    unassigned_ids = list(player_ids)

    # 1. Honor bought/forced roles first (if role is enabled and not already taken by another buyer)
    if forced_roles:
        buyer_ids = [pid for pid in unassigned_ids if pid in forced_roles]
        random.shuffle(buyer_ids)
        used_forced: Set[RoleId] = set()
        for pid in buyer_ids:
            wanted = forced_roles[pid]
            if wanted in disabled_eff or wanted in used_forced:
                continue
            if mega_mode and wanted == RoleId.CIVILIAN:
                continue
            if wanted in remaining_pool:
                remaining_pool.remove(wanted)
                assignments[pid] = wanted
                unassigned_ids.remove(pid)
                used_forced.add(wanted)
            else:
                # Replace a non-essential role (prefer Civilian, else a non-Don special)
                replace_idx: Optional[int] = None
                if RoleId.CIVILIAN in remaining_pool:
                    replace_idx = remaining_pool.index(RoleId.CIVILIAN)
                else:
                    for idx_r, r_cand in enumerate(remaining_pool):
                        if r_cand not in (RoleId.DON, RoleId.DOCTOR, RoleId.COMMISSAR):
                            replace_idx = idx_r
                            break
                if replace_idx is not None:
                    remaining_pool.pop(replace_idx)
                    assignments[pid] = wanted
                    unassigned_ids.remove(pid)
                    used_forced.add(wanted)

    special_roles = [r for r in remaining_pool if ROLES[r].is_special]
    civilian_roles = [r for r in remaining_pool if not ROLES[r].is_special]

    random.shuffle(special_roles)
    random.shuffle(civilian_roles)

    boost_set = set(active_role_boost_ids or ())
    boosted_players = [pid for pid in unassigned_ids if pid in boost_set]
    normal_players = [pid for pid in unassigned_ids if pid not in boost_set]
    random.shuffle(boosted_players)
    random.shuffle(normal_players)

    ordered_players = boosted_players + normal_players
    ordered_roles = special_roles + civilian_roles

    # For normal players, shuffle remaining roles so distribution is fair
    tail_roles = ordered_roles[len(boosted_players):]
    random.shuffle(tail_roles)
    final_roles = ordered_roles[:len(boosted_players)] + tail_roles

    for pid, role_id in zip(ordered_players, final_roles):
        assignments[pid] = role_id

    return assignments
