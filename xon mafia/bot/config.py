from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Set

from dotenv import load_dotenv

load_dotenv()


def _parse_admin_ids(raw: str) -> Set[int]:
    ids: Set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: Set[int] = field(default_factory=set)
    database_url: str = ""
    database_path: str = "xon_mafia.db"

    # Game timers (seconds)
    lobby_duration: int = 90
    night_duration: int = 40
    day_duration: int = 45
    vote_duration: int = 45
    lynch_duration: int = 30

    # Player limits
    min_players: int = 4
    max_players: int = 20

    # Economy constants
    starting_xon_coin: int = 500
    starting_olmos: int = 5

    # Exchange rates
    olmos_buy_price_coin: int = 250   # 250 Xon Coin -> 1 Olmos
    olmos_sell_price_coin: int = 200  # 1 Olmos -> 200 Xon Coin

    # Game rewards
    win_coin_reward: int = 250
    win_olmos_reward: int = 3
    participation_coin_reward: int = 70
    kill_coin_bonus: int = 40
    hero_block_coin_bonus: int = 35

    # Daily bonus
    daily_base_coin: int = 150
    daily_streak_step_coin: int = 35
    daily_7th_day_olmos: int = 5


def load_config() -> Config:
    db_url = (
        os.getenv("DATABASE_URL", "").strip()
        or os.getenv("NEON_DATABASE_URL", "").strip()
    )
    return Config(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        admin_ids=_parse_admin_ids(os.getenv("ADMIN_IDS", "")),
        database_url=db_url,
        database_path=os.getenv("DATABASE_PATH", "xon_mafia.db").strip() or "xon_mafia.db",
        lobby_duration=int(os.getenv("LOBBY_DURATION", "90")),
        night_duration=int(os.getenv("NIGHT_DURATION", "40")),
        day_duration=int(os.getenv("DAY_DURATION", "45")),
        vote_duration=int(os.getenv("VOTE_DURATION", "45")),
        lynch_duration=int(os.getenv("LYNCH_DURATION", "30")),
        min_players=int(os.getenv("MIN_PLAYERS", "4")),
        max_players=int(os.getenv("MAX_PLAYERS", "20")),
    )
