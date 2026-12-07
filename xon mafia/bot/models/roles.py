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
            "Agar osilsangiz, darhol yolg'iz o'zingiz g'alaba qozonasiz!"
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
}


def get_role(role_id: RoleId) -> Role:
    return ROLES[role_id]


def build_role_pool(
    player_count: int,
    disabled_roles: Optional[Set[RoleId]] = None,
) -> List[RoleId]:
    """Build a balanced list of Mafia roles for 4..20 players, skipping group-disabled roles."""
    if player_count < 4:
        raise ValueError("Kamida 4 ta o'yinchi kerak.")

    disabled = (disabled_roles or set()) - CORE_REQUIRED_ROLES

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
    if player_count >= 17:
        candidates.append(RoleId.MAFIA)

    pool = [r for r in candidates if r not in disabled]

    while len(pool) < player_count:
        pool.append(RoleId.CIVILIAN)

    return pool[:player_count]


def distribute_roles(
    player_ids: List[int],
    active_role_boost_ids: set[int] | None = None,
    disabled_roles: Optional[Set[RoleId]] = None,
) -> Dict[int, RoleId]:
    """Assign roles to players, prioritizing special roles for active_role item holders."""
    pool = build_role_pool(len(player_ids), disabled_roles=disabled_roles)
    special_roles = [r for r in pool if ROLES[r].is_special]
    civilian_roles = [r for r in pool if not ROLES[r].is_special]

    random.shuffle(special_roles)
    random.shuffle(civilian_roles)

    boost_set = set(active_role_boost_ids or ())
    boosted_players = [pid for pid in player_ids if pid in boost_set]
    normal_players = [pid for pid in player_ids if pid not in boost_set]
    random.shuffle(boosted_players)
    random.shuffle(normal_players)

    assignments: Dict[int, RoleId] = {}
    ordered_players = boosted_players + normal_players
    ordered_roles = special_roles + civilian_roles

    # For normal players, shuffle remaining roles so distribution is fair
    remaining_roles = ordered_roles[len(boosted_players):]
    random.shuffle(remaining_roles)
    final_roles = ordered_roles[:len(boosted_players)] + remaining_roles

    for pid, role_id in zip(ordered_players, final_roles):
        assignments[pid] = role_id

    return assignments
