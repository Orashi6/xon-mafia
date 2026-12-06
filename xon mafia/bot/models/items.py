from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class ShopItem:
    id: str
    name: str
    emoji: str
    price_coin: int
    price_olmos: int
    description: str

    @property
    def label(self) -> str:
        return f"{self.emoji} {self.name}"

    @property
    def price_text(self) -> str:
        parts: List[str] = []
        if self.price_coin > 0:
            parts.append(f"{self.price_coin:,} 💵 Xon Coin")
        if self.price_olmos > 0:
            parts.append(f"{self.price_olmos:,} 💎 Olmos")
        return " + ".join(parts)


ITEMS: Dict[str, ShopItem] = {
    "shield": ShopItem(
        id="shield",
        name="Himoya",
        emoji="🛡️",
        price_coin=350,
        price_olmos=0,
        description="O'yinda 1 marta o'limli zarbadan to'liq saqlab qoladi (avtomatik ishlaydi).",
    ),
    "fake_docs": ShopItem(
        id="fake_docs",
        name="Soxta hujjat",
        emoji="📄",
        price_coin=400,
        price_olmos=0,
        description="Komissar tekshirganda 'Tinch aholi' bo'lib ko'rinasiz (1 marta).",
    ),
    "medkit": ShopItem(
        id="medkit",
        name="Dorixona",
        emoji="💊",
        price_coin=300,
        price_olmos=0,
        description="Tungi hujumdan tirik qolganingizda avtomatik +40 HP tiklaydi (1 marta).",
    ),
    "active_role": ShopItem(
        id="active_role",
        name="Aktiv rol",
        emoji="🎭",
        price_coin=0,
        price_olmos=12,
        description="Keyingi o'yinda oddiy tinch aholi bo'lmasdan maxsus rol olish imkoniyati.",
    ),
    "super_shield": ShopItem(
        id="super_shield",
        name="Super Himoya",
        emoji="⚜️",
        price_coin=0,
        price_olmos=15,
        description="O'yinda 2 marta o'limli zarbadan to'liq saqlab qoladi (Olmos eksluziv).",
    ),
    "double_reward": ShopItem(
        id="double_reward",
        name="2x Mukofot",
        emoji="⚡",
        price_coin=0,
        price_olmos=10,
        description="Keyingi o'yinda oladigan 💵 Xon Coin mukofotingizni 2 barobar ko'paytiradi.",
    ),
}


def get_item(item_id: str) -> Optional[ShopItem]:
    return ITEMS.get(item_id)


def list_items() -> List[ShopItem]:
    return list(ITEMS.values())
