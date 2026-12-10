from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class GiftItem:
    id: str
    name: str
    emoji: str
    price_coin: int
    price_olmos: int
    description: str

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"


GIFTS: Dict[str, GiftItem] = {
    "rose": GiftItem(
        id="rose",
        name="Atirgul",
        emoji="🌹",
        price_coin=150,
        price_olmos=0,
        description="Hurmat va mehr ramzi.",
    ),
    "coffee": GiftItem(
        id="coffee",
        name="Qora Qahva",
        emoji="☕",
        price_coin=200,
        price_olmos=0,
        description="Tungi navbatchilik uchun iliq qahva.",
    ),
    "mask": GiftItem(
        id="mask",
        name="Sirli Niqob",
        emoji="🎭",
        price_coin=400,
        price_olmos=0,
        description="Haqiqiy mafiya ustasiga munosib sovg'a.",
    ),
    "sword": GiftItem(
        id="sword",
        name="Xon Qilichi",
        emoji="⚔️",
        price_coin=700,
        price_olmos=0,
        description="Jasorat va g'alaba timsoli.",
    ),
    "ring": GiftItem(
        id="ring",
        name="Zumrad Uzuk",
        emoji="💍",
        price_coin=0,
        price_olmos=8,
        description="Noyob va qimmatbaho ehtirom belgisi.",
    ),
    "crown": GiftItem(
        id="crown",
        name="Buyuk Toj",
        emoji="👑",
        price_coin=0,
        price_olmos=20,
        description="Eng oliy martaba — afsonalar uchun toj!",
    ),
}


def get_gift(gift_id: str) -> Optional[GiftItem]:
    return GIFTS.get(gift_id)


def list_gifts() -> List[GiftItem]:
    return list(GIFTS.values())


@dataclass(frozen=True)
class League:
    id: str
    name: str
    emoji: str
    min_rating: int
    promo_coin: int
    promo_olmos: int

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"


LEAGUES: Tuple[League, ...] = (
    League("bronze", "Bronza", "🥉", 0, 0, 0),
    League("silver", "Kumush", "🥈", 1050, 150, 1),
    League("gold", "Oltin", "🥇", 1200, 300, 2),
    League("platinum", "Platin", "💎", 1400, 500, 4),
    League("legend", "Afsona", "🔥", 1650, 800, 7),
    League("great_xon", "Buyuk Xon", "👑", 2000, 1500, 15),
)

DEFAULT_RATING = 1000
MIN_RATING = 800


def get_league_for_rating(rating: int) -> League:
    best = LEAGUES[0]
    for lg in LEAGUES:
        if rating >= lg.min_rating:
            best = lg
    return best


def get_next_league(rating: int) -> Optional[League]:
    for lg in LEAGUES:
        if rating < lg.min_rating:
            return lg
    return None


def calculate_rating_delta(*, won: bool, kills: int = 0) -> int:
    if won:
        return 25 + max(0, kills) * 3
    return -max(6, 15 - max(0, kills) * 3)
