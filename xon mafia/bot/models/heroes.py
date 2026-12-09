from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Tuple


MAX_HERO_LEVEL = 10
MAX_DEFENSE_PCT = 85  # Cap so high-level heroes cannot become 100% invincible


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
        base_damage_pct=45,
        damage_pct_per_level=11,
        base_defense_pct=45,
        defense_pct_per_level=5,
        description="Soya imperiyasining yagona afsonaviy hukmdori — hujumda halokatli kuch, himoyada yengilmas qalqon.",
    ),
}


def get_hero(hero_id: str) -> Optional[Hero]:
    return HEROES.get(hero_id)


def list_heroes() -> List[Hero]:
    return list(HEROES.values())


def get_upgrade_cost(hero: Hero, current_level: int) -> Optional[Tuple[int, int]]:
    """Return (coin_cost, olmos_cost) to upgrade from current_level -> current_level + 1.

    Returns None if already at MAX_HERO_LEVEL.
    Levels 1->5 cost Xon Coin; levels 5->10 cost Xon Coin + Olmos.
    """
    if current_level >= MAX_HERO_LEVEL:
        return None
    next_level = current_level + 1
    mult = hero.rarity.upgrade_multiplier
    coin_cost = int(round((350 * next_level * mult) / 50.0) * 50)
    olmos_cost = 0
    if next_level >= 6:
        olmos_cost = max(3, int(round((next_level - 4) * 3 * mult)))
    return coin_cost, olmos_cost
