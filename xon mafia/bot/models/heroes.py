from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Tuple


MAX_HERO_LEVEL = 10
MAX_DEFENSE_PCT = 85  # Cap so high-level heroes cannot become 100% invincible

# XP required to advance from current_level -> current_level + 1 (by playing games)
HERO_XP_THRESHOLDS: Dict[int, int] = {
    1: 100,
    2: 180,
    3: 280,
    4: 400,
    5: 550,
    6: 750,
    7: 1000,
    8: 1300,
    9: 1700,
}

# Base Olmos cost to instantly upgrade from current_level -> current_level + 1 (scales by level)
HERO_OLMOS_UPGRADE_COSTS: Dict[int, int] = {
    1: 15,
    2: 25,
    3: 40,
    4: 60,
    5: 85,
    6: 115,
    7: 150,
    8: 190,
    9: 240,
}


class HeroRarity(str, Enum):
    COMMON = "common"
    RARE = "rare"
    EPIC = "epic"
    LEGENDARY = "legendary"
    MYTHIC = "mythic"

    @property
    def label(self) -> str:
        mapping = {
            HeroRarity.COMMON: "⚪ Oddiy",
            HeroRarity.RARE: "🔵 Noyob",
            HeroRarity.EPIC: "🟣 Epik",
            HeroRarity.LEGENDARY: "🟡 Afsonaviy",
            HeroRarity.MYTHIC: "🔴 Mifik",
        }
        return mapping[self]

    @property
    def upgrade_multiplier(self) -> float:
        mapping = {
            HeroRarity.COMMON: 1.0,
            HeroRarity.RARE: 1.4,
            HeroRarity.EPIC: 1.9,
            HeroRarity.LEGENDARY: 2.5,
            HeroRarity.MYTHIC: 3.2,
        }
        return mapping[self]


@dataclass(frozen=True)
class Hero:
    id: str
    name: str
    emoji: str
    rarity: HeroRarity
    price_coin: int           # >0 if purchasable with Xon Coin
    price_olmos: int          # >0 if purchasable with Olmos
    base_damage_pct: int      # +% bonus damage at level 1 (for damage-dealing roles)
    damage_pct_per_level: int # additional +% per level
    base_defense_pct: int     # % incoming damage blocked at level 1 (for peaceful roles)
    defense_pct_per_level: int
    description: str

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"

    def damage_bonus_pct(self, level: int) -> int:
        lvl = max(1, min(level, MAX_HERO_LEVEL))
        return self.base_damage_pct + (lvl - 1) * self.damage_pct_per_level

    def defense_pct(self, level: int, active: bool = True) -> int:
        """Return defense percentage.

        Active defense (player activated hero shield at night) gives full %;
        passive defense gives half % in case the player didn't press the shield button.
        """
        lvl = max(1, min(level, MAX_HERO_LEVEL))
        raw = self.base_defense_pct + (lvl - 1) * self.defense_pct_per_level
        capped = min(MAX_DEFENSE_PCT, raw)
        return capped if active else max(10, capped // 2)

    @property
    def price_text(self) -> str:
        parts: List[str] = []
        if self.price_coin > 0:
            parts.append(f"{self.price_coin:,} 💵 Xon Coin")
        if self.price_olmos > 0:
            parts.append(f"{self.price_olmos:,} 💎 Olmos")
        return " + ".join(parts)


HEROES: Dict[str, Hero] = {
    "great_xon": Hero(
        id="great_xon",
        name="Buyuk Xon",
        emoji="👑",
        rarity=HeroRarity.MYTHIC,
        price_coin=0,
        price_olmos=180,
        base_damage_pct=20,
        damage_pct_per_level=8,
        base_defense_pct=45,
        defense_pct_per_level=5,
        description=(
            "Soya imperiyasining yagona afsonaviy hukmdori. "
            "Hujumchi rollarda 2-nishonga darajaga qarab faqat geroy % zarbasi beradi; "
            "tinch rollarda yengilmas qalqon bo'ladi."
        ),
    ),
}


def get_hero(hero_id: str) -> Optional[Hero]:
    return HEROES.get(hero_id)


def list_heroes() -> List[Hero]:
    return list(HEROES.values())


def get_xp_for_next_level(current_level: int) -> Optional[int]:
    """Return XP required to advance from current_level -> current_level + 1, or None at max."""
    if current_level >= MAX_HERO_LEVEL:
        return None
    return HERO_XP_THRESHOLDS.get(max(1, current_level), 1700)


def calculate_game_hero_xp(
    *,
    won: bool,
    kills: int = 0,
    damage_dealt: int = 0,
    damage_blocked: int = 0,
) -> int:
    """Compute Hero XP earned from finishing a game."""
    xp = 25  # base game participation XP
    if won:
        xp += 35
    xp += max(0, kills) * 15
    if damage_dealt > 0 or damage_blocked > 0:
        xp += 10
    return xp


def render_xp_bar(xp: int, req: int, width: int = 10) -> str:
    if req <= 0:
        return "█" * width
    filled = max(0, min(width, int(round((xp / req) * width))))
    return "█" * filled + "░" * (width - filled)


def get_upgrade_cost(
    hero: Hero,
    current_level: int,
    current_xp: int = 0,
) -> Optional[Tuple[int, int]]:
    """Return (coin_cost, olmos_cost) to instantly upgrade from current_level -> current_level + 1.

    Upgrading with Olmos scales purely with hero level, and is discounted proportionally
    by any XP already earned from playing games toward the next level.
    Returns None if already at MAX_HERO_LEVEL.
    """
    if current_level >= MAX_HERO_LEVEL:
        return None
    lvl = max(1, current_level)
    base_olmos = HERO_OLMOS_UPGRADE_COSTS.get(lvl, 240)
    req_xp = get_xp_for_next_level(lvl) or 100
    clamped_xp = max(0, min(current_xp, req_xp - 1))
    remaining_ratio = (req_xp - clamped_xp) / float(req_xp)
    olmos_cost = max(1, int(round(base_olmos * remaining_ratio)))
    return 0, olmos_cost
