from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Set

from dotenv import load_dotenv

load_dotenv()


def _parse_admin_ids(raw: str) -> Set[int]:
    return {int(match) for match in re.findall(r"\d+", raw or "")}


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: Set[int] = field(default_factory=set)
    database_url: str = ""
    backup_database_url: str = ""
    database_path: str = "xon_mafia.db"
    neon_api_key: str = ""
    neon_project_id: str = ""
    neon_compute_threshold_hours: float = 97.0
    neon_check_interval_seconds: int = 18000  # 5 hours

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

    # Exchange rates & Option B (Olmos-first) limits
    olmos_buy_price_coin: int = 500   # 500 Xon Coin -> 1 Olmos
    olmos_sell_price_coin: int = 250  # Only used if admin enables Olmos -> Coin selling
    daily_exchange_limit_olmos: int = 5  # Max Olmos a player can convert from Coin per 24h (0 = unlimited)
    olmos_sell_enabled: bool = False  # Option B: Olmos is primary currency (not sold back to Coin by default)

    # Game rewards
    win_coin_reward: int = 100
    win_olmos_reward: int = 1
    participation_coin_reward: int = 30
    kill_coin_bonus: int = 20
    hero_block_coin_bonus: int = 15

    # Daily bonus
    daily_base_coin: int = 150
    daily_streak_step_coin: int = 35
    daily_7th_day_olmos: int = 5


def load_config() -> Config:
    db_url = (
        os.getenv("DATABASE_URL", "").strip()
        or os.getenv("NEON_DATABASE_URL", "").strip()
    )
    backup_db_url = (
        os.getenv("SUPABASE_DATABASE_URL", "").strip()
        or os.getenv("BACKUP_DATABASE_URL", "").strip()
        or os.getenv("BACKUP_DATABASE_PATH", "").strip()
    )
    if backup_db_url and backup_db_url == db_url:
        backup_db_url = ""
    raw_admins = ",".join(
        filter(None, [os.getenv("ADMIN_IDS", ""), os.getenv("ADMIN_ID", "")])
    )
    return Config(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        admin_ids=_parse_admin_ids(raw_admins),
        database_url=db_url,
        backup_database_url=backup_db_url,
        database_path=os.getenv("DATABASE_PATH", "xon_mafia.db").strip() or "xon_mafia.db",
        neon_api_key=os.getenv("NEON_API_KEY", "").strip(),
        neon_project_id=os.getenv("NEON_PROJECT_ID", "").strip(),
        neon_compute_threshold_hours=float(os.getenv("NEON_COMPUTE_THRESHOLD_HOURS", "97") or "97"),
        neon_check_interval_seconds=max(60, int(os.getenv("NEON_CHECK_INTERVAL_SECONDS", "18000") or "18000")),
        lobby_duration=int(os.getenv("LOBBY_DURATION", "90")),
        night_duration=int(os.getenv("NIGHT_DURATION", "40")),
        day_duration=int(os.getenv("DAY_DURATION", "45")),
        vote_duration=int(os.getenv("VOTE_DURATION", "45")),
        lynch_duration=int(os.getenv("LYNCH_DURATION", "30")),
        min_players=int(os.getenv("MIN_PLAYERS", "4")),
        max_players=int(os.getenv("MAX_PLAYERS", "20")),
        win_coin_reward=int(os.getenv("WIN_COIN_REWARD", "100")),
        win_olmos_reward=int(os.getenv("WIN_OLMOS_REWARD", "1")),
        participation_coin_reward=int(os.getenv("PARTICIPATION_COIN_REWARD", "30")),
    )
