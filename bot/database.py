from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import random
import re
import ssl
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from html import escape
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Set, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bot.config import Config
from bot.models.extras import (
    DEFAULT_RATING,
    LEAGUES,
    MIN_RATING,
    League,
    calculate_rating_delta,
    get_gift,
    get_league_for_rating,
    list_gifts,
)
from bot.models.heroes import (
    MAX_HERO_LEVEL,
    Hero,
    calculate_game_hero_xp,
    get_hero,
    get_upgrade_cost,
    get_xp_for_next_level,
)
from bot.models.items import get_item

logger = logging.getLogger(__name__)


def is_postgres_dsn(target: str) -> bool:
    lower = (target or "").strip().lower()
    return lower.startswith("postgresql://") or lower.startswith("postgres://")


def convert_placeholders(sql: str) -> str:
    """Convert SQLite-style '?' placeholders into PostgreSQL '$1, $2, ...'."""
    parts = sql.split("?")
    if len(parts) == 1:
        return sql
    out: List[str] = [parts[0]]
    for idx, chunk in enumerate(parts[1:], start=1):
        out.append(f"${idx}")
        out.append(chunk)
    return "".join(out)


def prepare_neon_dsn(raw_dsn: str) -> Tuple[str, Union[str, ssl.SSLContext, bool]]:
    """Normalize a Neon / Supabase PostgreSQL URL for asyncpg.

    - Converts postgres:// -> postgresql://
    - Strips query parameters unsupported by asyncpg (e.g. channel_binding, pgbouncer)
    - Extracts sslmode and returns the matching asyncpg ssl argument
    """
    dsn = raw_dsn.strip()
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://"):]

    parsed = urlsplit(dsn)
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)

    sslmode: Optional[str] = None
    filtered_pairs: List[Tuple[str, str]] = []
    for k, v in query_pairs:
        lk = k.lower()
        if lk == "sslmode":
            sslmode = v.lower()
        elif lk in ("channel_binding", "pgbouncer"):
            # Neon/Supabase URLs often include channel_binding or pgbouncer=true, which asyncpg rejects
            continue
        else:
            filtered_pairs.append((k, v))

    clean_dsn = urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(filtered_pairs),
            parsed.fragment,
        )
    )

    if sslmode == "disable":
        ssl_opt: Union[str, ssl.SSLContext, bool] = False
    elif sslmode in ("verify-ca", "verify-full"):
        ssl_opt = ssl.create_default_context()
    else:
        # Default for Neon & Supabase (sslmode=require or omitted): TLS encryption enabled
        ssl_opt = "require"

    return clean_dsn, ssl_opt


prepare_postgres_dsn = prepare_neon_dsn


@dataclass
class UserProfile:
    user_id: int
    username: Optional[str]
    full_name: str
    xon_coin: int
    olmos: int
    active_hero_id: Optional[str]
    games_played: int
    wins: int
    kills: int
    total_damage_dealt: int
    total_damage_blocked: int
    daily_streak: int
    last_daily_at: Optional[str]
    is_banned: bool = False
    vip_until: Optional[str] = None
    referred_by: Optional[int] = None
    referral_rewarded: bool = False
    created_at: str = ""
    queued_role: Optional[str] = None
    vip_badge: str = "👑"
    last_words: str = ""
    rating: int = DEFAULT_RATING
    highest_league: str = "bronze"

    @property
    def league(self) -> League:
        return get_league_for_rating(self.rating)

    @property
    def is_vip(self) -> bool:
        if not self.vip_until:
            return False
        try:
            expiry = dt.datetime.fromisoformat(self.vip_until)
            return expiry > dt.datetime.now(dt.timezone.utc)
        except ValueError:
            return False


@dataclass(frozen=True)
class StarPackage:
    olmos: int
    stars: int


@dataclass(frozen=True)
class RequiredChannel:
    channel_id: str
    title: str
    invite_url: str


@dataclass(frozen=True)
class PromoCode:
    code: str
    coin: int
    olmos: int
    max_uses: int
    used_count: int
    created_at: str


VALID_GAME_MODES = ("classic", "fast", "mega", "zombie", "para", "clan")
VIP_BADGES: Tuple[str, ...] = ("👑", "⚡", "🔥", "💎", "🦅", "🦁", "🌟", "☠️", "🎭")
CLAN_MAX_LEVEL = 10


def clan_xp_for_next_level(level: int) -> Optional[int]:
    if level >= CLAN_MAX_LEVEL:
        return None
    return 100 * max(1, level)


def clan_max_members_for_level(level: int) -> int:
    return CLAN_MAX_MEMBERS + (max(1, level) - 1) * 5


@dataclass(frozen=True)
class GroupSettings:
    chat_id: int
    mode: str = "classic"  # "classic" | "fast" | "mega" | "zombie" | "para" | "clan"
    night_silence: bool = True
    dead_silence: bool = True
    spectator_silence: bool = True
    welcome_enabled: bool = True
    anti_link: bool = False
    anti_flood: bool = False
    admin_only_start: bool = False
    min_players: int = 4
    disabled_roles: Tuple[str, ...] = ()
    lobby_time: int = 0
    night_time: int = 0
    day_time: int = 0
    vote_time: int = 0
    allow_items: bool = True
    allow_heroes: bool = True
    random_events: bool = True
    log_chat_id: int = 0
    weight_converter: bool = True
    chat_title: str = ""
    games_count: int = 0
    vip_until: Optional[str] = None

    @property
    def is_vip(self) -> bool:
        if not self.vip_until:
            return False
        try:
            until_dt = dt.datetime.fromisoformat(self.vip_until)
            if until_dt.tzinfo is None:
                until_dt = until_dt.replace(tzinfo=dt.timezone.utc)
            return until_dt > dt.datetime.now(dt.timezone.utc)
        except ValueError:
            return False


DAILY_QUEST_DEFS: Tuple[Dict[str, Any], ...] = (
    {"id": "play_2", "title": "Bugun 2 ta o'yin o'ynang", "target": 2, "coin": 150, "olmos": 1},
    {"id": "win_1", "title": "Bugun 1 marta g'olib bo'ling", "target": 1, "coin": 250, "olmos": 2},
    {"id": "kill_1", "title": "Bugun kamida 1 raqibni yo'qoting", "target": 1, "coin": 200, "olmos": 1},
)
GROUP_REF_REWARD_OLMOS = 10
GROUP_VIP_PRICE_OLMOS = 25
REF_MILESTONE_GAMES = 2
REF_MILESTONE_OLMOS = 2


@dataclass(frozen=True)
class AuditEntry:
    id: int
    admin_id: int
    action: str
    target: str
    details: str
    created_at: str
    category: str = "admin"
    chat_id: int = 0


@dataclass(frozen=True)
class ClanInfo:
    id: int
    name: str
    tag: str
    leader_id: int
    score: int = 0
    wins: int = 0
    games_played: int = 0
    member_count: int = 1
    created_at: str = ""
    level: int = 1
    xp: int = 0
    treasury_coin: int = 0
    treasury_olmos: int = 0
    is_open: bool = True

    @property
    def max_members(self) -> int:
        return clan_max_members_for_level(self.level)

    @property
    def next_level_xp(self) -> Optional[int]:
        return clan_xp_for_next_level(self.level)


@dataclass(frozen=True)
class ClanWarInfo:
    id: int
    challenger_clan_id: int
    target_clan_id: int
    challenger_tag: str
    challenger_name: str
    target_tag: str
    target_name: str
    currency: str
    stake: int
    challenger_score: int
    target_score: int
    status: str  # "pending" | "active" | "finished" | "declined"
    winner_clan_id: Optional[int]
    started_at: str
    ends_at: str
    created_at: str


DEFAULT_STAR_PACKAGES: List[Tuple[int, int]] = [
    (10, 15),
    (30, 40),
    (75, 90),
    (200, 220),
    (500, 500),
]
DEFAULT_VIP_PRICE_OLMOS = 60
REFERRAL_REWARD_COIN = 200
REFERRAL_REWARD_OLMOS = 2
MIN_GAMES_FOR_TRANSFER = 1
MAX_DAILY_COIN_TRANSFER = 5000
MAX_DAILY_OLMOS_TRANSFER = 50
NORMAL_CASE_PRICE_COIN = 400
OLMOS_CASE_PRICE_OLMOS = 20
CLAN_CREATE_PRICE_COIN = 0
CLAN_CREATE_PRICE_OLMOS = 15
CLAN_MAX_MEMBERS = 15


@dataclass
class OwnedHero:
    hero: Hero
    level: int
    is_equipped: bool = False
    xp: int = 0

    @property
    def damage_bonus_pct(self) -> int:
        return self.hero.damage_bonus_pct(self.level)

    @property
    def next_level_xp(self) -> Optional[int]:
        return get_xp_for_next_level(self.level)

    def defense_pct(self, active: bool = True) -> int:
        return self.hero.defense_pct(self.level, active=active)


SYNC_TABLE_ORDER: Tuple[str, ...] = (
    "bot_settings",
    "required_channels",
    "group_settings",
    "group_rules",
    "user_afk",
    "whispers",
    "sub_admins",
    "group_referrals",
    "users",
    "promo_codes",
    "clans",
    "user_heroes",
    "user_items",
    "transactions",
    "star_payments",
    "promo_redemptions",
    "admin_audit_logs",
    "group_members",
    "group_warns",
    "group_stats",
    "group_moderators",
    "group_member_tags",
    "group_activity",
    "group_notes",
    "clan_members",
    "user_pairs",
    "clan_requests",
    "activity_logs",
    "user_gifts",
    "user_role_stats",
    "clan_wars",
    "user_quests",
)
SERIAL_ID_TABLES: Tuple[str, ...] = (
    "transactions",
    "star_payments",
    "admin_audit_logs",
    "clans",
    "activity_logs",
    "user_gifts",
    "clan_wars",
)


@dataclass
class _DbEndpoint:
    role: str  # "primary" | "backup"
    target: str
    backend: str  # "postgres" | "sqlite"
    pool: Any = None
    sqlite_conn: Any = None
    sqlite_write_lock: Optional[asyncio.Lock] = None
    online: bool = False
    last_error: str = ""


def _mask_dsn(target: str) -> str:
    t = (target or "").strip()
    if not is_postgres_dsn(t):
        return t or "sqlite"
    try:
        p = urlsplit(t)
        host = p.hostname or "postgres"
        port = f":{p.port}" if p.port else ""
        return f"postgres://{host}{port}{p.path}"
    except Exception:
        return "postgres://***"


def _is_failover_exception(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, TimeoutError, asyncio.TimeoutError)):
        return True
    cls_name = type(exc).__name__
    if cls_name in (
        "InsufficientResourcesError",
        "PostgresConnectionError",
        "CannotConnectNowError",
        "TooManyConnectionsError",
        "ConnectionDoesNotExistError",
        "ConnectionRejectionError",
        "InterfaceError",
        "InternalClientError",
    ):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "exceeded the quota",
            "insufficient",
            "connection is closed",
            "connection reset",
            "too many connections",
            "cannot connect",
            "timed out",
            "timeout",
            "connection refused",
        )
    )


class _Session:
    """Uniform async query wrapper for both PostgreSQL (asyncpg) and SQLite (aiosqlite)."""

    def __init__(
        self,
        backend: str,
        conn: Any,
        recorded_writes: Optional[List[Tuple[str, Tuple[Any, ...]]]] = None,
        cache_flags: Optional[Set[str]] = None,
    ) -> None:
        self.backend = backend
        self.conn = conn
        self._recorded_writes = recorded_writes
        self._cache_flags = cache_flags

    async def execute(self, sql: str, *params: Any) -> None:
        if self.backend == "postgres":
            await self.conn.execute(convert_placeholders(sql), *params)
        else:
            await self.conn.execute(sql, params)
        if self._recorded_writes is not None:
            self._recorded_writes.append((sql, params))
        if self._cache_flags is not None:
            sl = sql.lower()
            if "users" in sl:
                self._cache_flags.add("users")
            if any(t in sl for t in ("user_heroes", "user_items", "transactions", "star_payments", "required_channels")):
                self._cache_flags.add("stats")
            if "group_settings" in sl or "group_members" in sl or "group_referrals" in sl or "group_stats" in sl or "group_activity" in sl:
                self._cache_flags.add("groups")

    async def executemany(self, sql: str, seq_of_params: List[Tuple[Any, ...]]) -> None:
        if not seq_of_params:
            return
        if self.backend == "postgres":
            await self.conn.executemany(convert_placeholders(sql), seq_of_params)
        else:
            await self.conn.executemany(sql, seq_of_params)
        if self._recorded_writes is not None:
            for params in seq_of_params:
                self._recorded_writes.append((sql, tuple(params)))

    async def fetchone(self, sql: str, *params: Any) -> Optional[Mapping[str, Any]]:
        if self.backend == "postgres":
            row = await self.conn.fetchrow(convert_placeholders(sql), *params)
            return dict(row) if row is not None else None
        cursor = await self.conn.execute(sql, params)
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def fetchall(self, sql: str, *params: Any) -> List[Mapping[str, Any]]:
        if self.backend == "postgres":
            rows = await self.conn.fetch(convert_placeholders(sql), *params)
            return [dict(r) for r in rows]
        cursor = await self.conn.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


POSTGRES_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        username TEXT,
        full_name TEXT NOT NULL,
        xon_coin BIGINT NOT NULL DEFAULT 0,
        olmos BIGINT NOT NULL DEFAULT 0,
        active_hero_id TEXT,
        games_played INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        kills INTEGER NOT NULL DEFAULT 0,
        total_damage_dealt BIGINT NOT NULL DEFAULT 0,
        total_damage_blocked BIGINT NOT NULL DEFAULT 0,
        daily_streak INTEGER NOT NULL DEFAULT 0,
        last_daily_at TEXT,
        is_banned INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_heroes (
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        hero_id TEXT NOT NULL,
        level INTEGER NOT NULL DEFAULT 1,
        xp INTEGER NOT NULL DEFAULT 0,
        acquired_at TEXT NOT NULL,
        PRIMARY KEY (user_id, hero_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_items (
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        item_id TEXT NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, item_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        currency TEXT NOT NULL,
        amount BIGINT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS required_channels (
        channel_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        invite_url TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS star_payments (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        olmos INTEGER NOT NULL,
        stars INTEGER NOT NULL,
        charge_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS promo_codes (
        code TEXT PRIMARY KEY,
        coin INTEGER NOT NULL DEFAULT 0,
        olmos INTEGER NOT NULL DEFAULT 0,
        max_uses INTEGER NOT NULL DEFAULT 1,
        used_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS promo_redemptions (
        code TEXT NOT NULL REFERENCES promo_codes(code) ON DELETE CASCADE,
        user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        redeemed_at TEXT NOT NULL,
        PRIMARY KEY (code, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_settings (
        chat_id BIGINT PRIMARY KEY,
        mode TEXT NOT NULL DEFAULT 'classic',
        night_silence INTEGER NOT NULL DEFAULT 1,
        dead_silence INTEGER NOT NULL DEFAULT 1,
        min_players INTEGER NOT NULL DEFAULT 4
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_audit_logs (
        id BIGSERIAL PRIMARY KEY,
        admin_id BIGINT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL DEFAULT '',
        details TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_members (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        username TEXT,
        last_seen_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_warns (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        last_reason TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_stats (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        games_played INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        kills INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_moderators (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        added_by BIGINT NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_member_tags (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        tag TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_rules (
        chat_id BIGINT PRIMARY KEY,
        rules_text TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_activity (
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        total_messages INTEGER NOT NULL DEFAULT 0,
        day_key TEXT NOT NULL DEFAULT '',
        day_messages INTEGER NOT NULL DEFAULT 0,
        karma INTEGER NOT NULL DEFAULT 0,
        last_msg_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_afk (
        user_id BIGINT PRIMARY KEY,
        full_name TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        since_ts BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_notes (
        chat_id BIGINT NOT NULL,
        note_key TEXT NOT NULL,
        content TEXT NOT NULL,
        updated_by BIGINT NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (chat_id, note_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS whispers (
        token TEXT PRIMARY KEY,
        sender_id BIGINT NOT NULL,
        sender_name TEXT NOT NULL,
        targets TEXT NOT NULL,
        secret_text TEXT NOT NULL,
        created_ts BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS clans (
        id BIGSERIAL PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        tag TEXT NOT NULL UNIQUE,
        leader_id BIGINT NOT NULL,
        score INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        games_played INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS clan_members (
        user_id BIGINT PRIMARY KEY,
        clan_id BIGINT NOT NULL REFERENCES clans(id) ON DELETE CASCADE,
        role TEXT NOT NULL DEFAULT 'member',
        joined_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_pairs (
        user1_id BIGINT NOT NULL,
        user2_id BIGINT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user1_id, user2_id)
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_pairs_u1 ON user_pairs (user1_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_pairs_u2 ON user_pairs (user2_id)",
    "CREATE INDEX IF NOT EXISTS idx_clan_members_clan ON clan_members (clan_id)",
    "CREATE INDEX IF NOT EXISTS idx_clans_score ON clans (score DESC, wins DESC)",
    "CREATE INDEX IF NOT EXISTS idx_group_members_chat_seen ON group_members (chat_id, last_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_group_members_chat_username ON group_members (chat_id, LOWER(username))",
    "CREATE INDEX IF NOT EXISTS idx_group_stats_rank ON group_stats (chat_id, wins DESC, games_played DESC)",
    "CREATE INDEX IF NOT EXISTS idx_users_username_lower ON users (LOWER(username))",
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions (user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_star_payments_charge_id ON star_payments (charge_id) WHERE charge_id <> ''",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS vip_until TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS spectator_silence INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS welcome_enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS anti_link INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS anti_flood INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS disabled_roles TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS admin_only_start INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_members ADD COLUMN IF NOT EXISTS first_seen_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE user_heroes ADD COLUMN IF NOT EXISTS xp INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS queued_role TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS vip_badge TEXT NOT NULL DEFAULT '👑'",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_words TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS lobby_time INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS night_time INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS day_time INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS vote_time INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS allow_items INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS allow_heroes INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS log_chat_id BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS weight_converter INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE admin_audit_logs ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'admin'",
    "ALTER TABLE admin_audit_logs ADD COLUMN IF NOT EXISTS chat_id BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE clans ADD COLUMN IF NOT EXISTS level INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE clans ADD COLUMN IF NOT EXISTS xp INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE clans ADD COLUMN IF NOT EXISTS treasury_coin BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE clans ADD COLUMN IF NOT EXISTS treasury_olmos BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE clans ADD COLUMN IF NOT EXISTS is_open INTEGER NOT NULL DEFAULT 1",
    """
    CREATE TABLE IF NOT EXISTS clan_requests (
        clan_id BIGINT NOT NULL REFERENCES clans(id) ON DELETE CASCADE,
        user_id BIGINT NOT NULL,
        full_name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (clan_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS activity_logs (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        chat_id BIGINT NOT NULL,
        points INTEGER NOT NULL DEFAULT 0,
        won INTEGER NOT NULL DEFAULT 0,
        kills INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_activity_logs_time ON activity_logs (created_at DESC, user_id)",
    """
    CREATE TABLE IF NOT EXISTS sub_admins (
        user_id BIGINT PRIMARY KEY,
        added_by BIGINT NOT NULL DEFAULT 0,
        permissions TEXT NOT NULL DEFAULT 'all',
        created_at TEXT NOT NULL
    )
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS rating INTEGER NOT NULL DEFAULT 1000",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS highest_league TEXT NOT NULL DEFAULT 'bronze'",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS random_events INTEGER NOT NULL DEFAULT 1",
    """
    CREATE TABLE IF NOT EXISTS user_gifts (
        id BIGSERIAL PRIMARY KEY,
        sender_id BIGINT NOT NULL,
        receiver_id BIGINT NOT NULL,
        gift_id TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_gifts_receiver ON user_gifts (receiver_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS user_role_stats (
        user_id BIGINT NOT NULL,
        role_id TEXT NOT NULL,
        games_played INTEGER NOT NULL DEFAULT 0,
        wins INTEGER NOT NULL DEFAULT 0,
        kills INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, role_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS clan_wars (
        id BIGSERIAL PRIMARY KEY,
        challenger_clan_id BIGINT NOT NULL REFERENCES clans(id) ON DELETE CASCADE,
        target_clan_id BIGINT NOT NULL REFERENCES clans(id) ON DELETE CASCADE,
        currency TEXT NOT NULL DEFAULT 'xon_coin',
        stake BIGINT NOT NULL DEFAULT 0,
        challenger_score INTEGER NOT NULL DEFAULT 0,
        target_score INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        winner_clan_id BIGINT,
        started_at TEXT NOT NULL DEFAULT '',
        ends_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_clan_wars_status ON clan_wars (status, ends_at)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_milestone INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS chat_title TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS games_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS vip_until TEXT",
    """
    CREATE TABLE IF NOT EXISTS user_quests (
        user_id BIGINT NOT NULL,
        day_key TEXT NOT NULL,
        quest_id TEXT NOT NULL,
        progress INTEGER NOT NULL DEFAULT 0,
        target INTEGER NOT NULL DEFAULT 1,
        claimed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day_key, quest_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS group_referrals (
        chat_id BIGINT PRIMARY KEY,
        inviter_id BIGINT NOT NULL,
        chat_title TEXT NOT NULL DEFAULT '',
        rewarded INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
]

SQLITE_SCHEMA_SCRIPT = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT NOT NULL,
    xon_coin INTEGER NOT NULL DEFAULT 0,
    olmos INTEGER NOT NULL DEFAULT 0,
    active_hero_id TEXT,
    games_played INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    kills INTEGER NOT NULL DEFAULT 0,
    total_damage_dealt INTEGER NOT NULL DEFAULT 0,
    total_damage_blocked INTEGER NOT NULL DEFAULT 0,
    daily_streak INTEGER NOT NULL DEFAULT 0,
    last_daily_at TEXT,
    is_banned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_heroes (
    user_id INTEGER NOT NULL,
    hero_id TEXT NOT NULL,
    level INTEGER NOT NULL DEFAULT 1,
    xp INTEGER NOT NULL DEFAULT 0,
    acquired_at TEXT NOT NULL,
    PRIMARY KEY (user_id, hero_id),
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_items (
    user_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, item_id),
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    currency TEXT NOT NULL,
    amount INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS required_channels (
    channel_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    invite_url TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS star_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    olmos INTEGER NOT NULL,
    stars INTEGER NOT NULL,
    charge_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS promo_codes (
    code TEXT PRIMARY KEY,
    coin INTEGER NOT NULL DEFAULT 0,
    olmos INTEGER NOT NULL DEFAULT 0,
    max_uses INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS promo_redemptions (
    code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    redeemed_at TEXT NOT NULL,
    PRIMARY KEY (code, user_id),
    FOREIGN KEY (code) REFERENCES promo_codes(code) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS group_settings (
    chat_id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'classic',
    night_silence INTEGER NOT NULL DEFAULT 1,
    dead_silence INTEGER NOT NULL DEFAULT 1,
    min_players INTEGER NOT NULL DEFAULT 4
);

CREATE TABLE IF NOT EXISTS admin_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'admin',
    chat_id INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS group_members (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    username TEXT,
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_warns (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_stats (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    games_played INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    kills INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_moderators (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    added_by INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_member_tags (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    tag TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_rules (
    chat_id INTEGER PRIMARY KEY,
    rules_text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_activity (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    total_messages INTEGER NOT NULL DEFAULT 0,
    day_key TEXT NOT NULL DEFAULT '',
    day_messages INTEGER NOT NULL DEFAULT 0,
    karma INTEGER NOT NULL DEFAULT 0,
    last_msg_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS user_afk (
    user_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    since_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS group_notes (
    chat_id INTEGER NOT NULL,
    note_key TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_by INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, note_key)
);

CREATE TABLE IF NOT EXISTS whispers (
    token TEXT PRIMARY KEY,
    sender_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL,
    targets TEXT NOT NULL,
    secret_text TEXT NOT NULL,
    created_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS clans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    tag TEXT NOT NULL UNIQUE,
    leader_id INTEGER NOT NULL,
    score INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    games_played INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clan_members (
    user_id INTEGER PRIMARY KEY,
    clan_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    joined_at TEXT NOT NULL,
    FOREIGN KEY (clan_id) REFERENCES clans(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_pairs (
    user1_id INTEGER NOT NULL,
    user2_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user1_id, user2_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_user_pairs_u1 ON user_pairs (user1_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_pairs_u2 ON user_pairs (user2_id);
CREATE INDEX IF NOT EXISTS idx_clan_members_clan ON clan_members (clan_id);
CREATE INDEX IF NOT EXISTS idx_clans_score ON clans (score DESC, wins DESC);

CREATE INDEX IF NOT EXISTS idx_group_members_chat_seen ON group_members (chat_id, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_group_members_chat_username ON group_members (chat_id, LOWER(username));
CREATE INDEX IF NOT EXISTS idx_group_stats_rank ON group_stats (chat_id, wins DESC, games_played DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_star_payments_charge_id ON star_payments (charge_id) WHERE charge_id <> '';

CREATE TABLE IF NOT EXISTS clan_requests (
    clan_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    full_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (clan_id, user_id),
    FOREIGN KEY (clan_id) REFERENCES clans(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    points INTEGER NOT NULL DEFAULT 0,
    won INTEGER NOT NULL DEFAULT 0,
    kills INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activity_logs_time ON activity_logs (created_at DESC, user_id);

CREATE TABLE IF NOT EXISTS sub_admins (
    user_id INTEGER PRIMARY KEY,
    added_by INTEGER NOT NULL DEFAULT 0,
    permissions TEXT NOT NULL DEFAULT 'all',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    gift_id TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_gifts_receiver ON user_gifts (receiver_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_role_stats (
    user_id INTEGER NOT NULL,
    role_id TEXT NOT NULL,
    games_played INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    kills INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, role_id)
);

CREATE TABLE IF NOT EXISTS clan_wars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    challenger_clan_id INTEGER NOT NULL,
    target_clan_id INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'xon_coin',
    stake INTEGER NOT NULL DEFAULT 0,
    challenger_score INTEGER NOT NULL DEFAULT 0,
    target_score INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    winner_clan_id INTEGER,
    started_at TEXT NOT NULL DEFAULT '',
    ends_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (challenger_clan_id) REFERENCES clans(id) ON DELETE CASCADE,
    FOREIGN KEY (target_clan_id) REFERENCES clans(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_clan_wars_status ON clan_wars (status, ends_at);

CREATE TABLE IF NOT EXISTS user_quests (
    user_id INTEGER NOT NULL,
    day_key TEXT NOT NULL,
    quest_id TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    target INTEGER NOT NULL DEFAULT 1,
    claimed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day_key, quest_id)
);

CREATE TABLE IF NOT EXISTS group_referrals (
    chat_id INTEGER PRIMARY KEY,
    inviter_id INTEGER NOT NULL,
    chat_title TEXT NOT NULL DEFAULT '',
    rewarded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


class Database:
    """Async database supporting Neon PostgreSQL (asyncpg), Supabase failover/sync, and SQLite (aiosqlite).

    Pass a primary DSN/path plus an optional backup DSN/path (e.g. Supabase PostgreSQL).
    When backup is configured:
    - Real-time committed writes replicate asynchronously to backup.
    - If primary fails at startup or runtime (e.g. Neon quota exceeded), operations failover to backup.
    - Bidirectional full-table snapshot sync (`sync_databases`) keeps both endpoints aligned.
    """

    def __init__(
        self,
        dsn_or_path: str,
        config: Config,
        backup_dsn_or_path: Optional[str] = None,
    ) -> None:
        self.config = config
        primary_target = (dsn_or_path or "").strip()
        raw_backup = (
            getattr(config, "backup_database_url", "")
            if backup_dsn_or_path is None
            else (backup_dsn_or_path or "")
        ).strip()
        if raw_backup == primary_target:
            raw_backup = ""

        self._primary = _DbEndpoint(
            role="primary",
            target=primary_target,
            backend="postgres" if is_postgres_dsn(primary_target) else "sqlite",
        )
        self._backup: Optional[_DbEndpoint] = (
            _DbEndpoint(
                role="backup",
                target=raw_backup,
                backend="postgres" if is_postgres_dsn(raw_backup) else "sqlite",
            )
            if raw_backup
            else None
        )
        self._active_role: str = "primary"
        self._failover_count: int = 0
        self._last_failover_reason: str = ""
        self._last_sync_at: str = ""
        self._last_sync_info: str = ""
        self._replicated_batches: int = 0
        self._replication_errors: int = 0
        self._needs_resync: bool = False
        self._rep_queue: Optional[asyncio.Queue] = None
        self._rep_task: Optional[asyncio.Task] = None
        self._sync_lock: Optional[asyncio.Lock] = None
        self._failover_lock: Optional[asyncio.Lock] = None

        # Compat attributes mirrored to currently active endpoint
        self.target: str = primary_target
        self.backend: str = self._primary.backend
        self._pool: Any = None
        self._sqlite_conn: Any = None

        # Lightweight in-memory read caches (invalidated on writes) to eliminate round-trips
        self._known_users: Dict[int, Tuple[str, Optional[str]]] = {}
        self._cache_users: Dict[int, Tuple[float, UserProfile]] = {}
        self._cache_bot_stats: Optional[Tuple[float, Dict[str, Any]]] = None
        self._cache_leaderboards: Dict[Tuple[str, int], Tuple[float, List[UserProfile]]] = {}
        self._cache_top_groups: Dict[int, Tuple[float, List[Dict[str, Any]]]] = {}
        self._cache_overall_group_stats: Optional[Tuple[float, Dict[str, Any]]] = None
        self._cache_channels: Optional[List[RequiredChannel]] = None
        self._cache_maintenance: Optional[bool] = None
        self._cache_double_event: Optional[bool] = None
        self._cache_sub_admins: Optional[Set[int]] = None
        self._cache_admin_log_chat: Optional[Tuple[bool, Optional[int]]] = None
        self._cache_audit_mirror: Optional[bool] = None
        self._cache_miniapp_enabled: Optional[bool] = None
        self._cache_miniapp_url: Optional[str] = None
        self._cache_welcome: Optional[Tuple[int, int]] = None
        self._cache_star_packages: Optional[List[StarPackage]] = None
        self._cache_vip_price: Optional[int] = None
        self._cache_exchange_rates: Optional[Tuple[int, int]] = None
        self._cache_exchange_limit: Optional[int] = None
        self._cache_olmos_sell_enabled: Optional[bool] = None
        self._cache_transfer_limits: Optional[Tuple[int, int]] = None
        self._cache_custom_prices: Optional[Dict[str, Any]] = None
        self._cache_phase_media: Optional[Dict[str, Tuple[str, str]]] = None
        self._cache_group_phase_media: Dict[int, Dict[str, Tuple[str, str]]] = {}
        self._cache_group_settings: Dict[int, GroupSettings] = {}
        self._cache_group_moders: Dict[int, set[int]] = {}
        self._seen_group_members: set[tuple[int, int]] = set()
        self._sqlite_write_lock: Optional[asyncio.Lock] = None
        self._pending_activity: Dict[Tuple[int, int], Tuple[str, str, int]] = {}
        self._activity_last_flush: float = 0.0
        self._log_bot: Any = None

    def set_log_bot(self, bot: Any) -> None:
        self._log_bot = bot

    def _active_endpoint(self) -> _DbEndpoint:
        if self._active_role == "backup" and self._backup is not None:
            return self._backup
        return self._primary

    def _sync_compat_attrs(self) -> None:
        ep = self._active_endpoint()
        self.target = ep.target
        self.backend = ep.backend
        self._pool = ep.pool
        self._sqlite_conn = ep.sqlite_conn

    def _clear_read_caches(self) -> None:
        self._known_users.clear()
        self._cache_users.clear()
        self._cache_bot_stats = None
        self._cache_leaderboards.clear()
        self._cache_top_groups.clear()
        self._cache_overall_group_stats = None
        self._cache_channels = None
        self._cache_maintenance = None
        self._cache_double_event = None
        self._cache_sub_admins = None
        self._cache_admin_log_chat = None
        self._cache_audit_mirror = None
        self._cache_miniapp_enabled = None
        self._cache_miniapp_url = None
        self._cache_welcome = None
        self._cache_star_packages = None
        self._cache_vip_price = None
        self._cache_exchange_rates = None
        self._cache_exchange_limit = None
        self._cache_olmos_sell_enabled = None
        self._cache_transfer_limits = None
        self._cache_custom_prices = None
        self._cache_phase_media = None
        self._cache_group_phase_media.clear()
        self._cache_group_settings.clear()
        self._cache_group_moders.clear()
        self._seen_group_members.clear()

    @property
    def has_backup(self) -> bool:
        return self._backup is not None

    @property
    def active_role(self) -> str:
        return self._active_role

    @property
    def backend_label(self) -> str:
        ep = self._active_endpoint()
        if ep.backend == "postgres":
            base = "PostgreSQL (asyncpg)"
        else:
            base = f"SQLite ({ep.target})"
        if self._backup is None:
            return "Neon PostgreSQL (asyncpg)" if ep.backend == "postgres" else base
        if self._active_role == "backup":
            return f"Zaxira DB ({base}) [FAILOVER]"
        b_lbl = "Supabase/PG" if self._backup.backend == "postgres" else "SQLite"
        state = "Online" if self._backup.online else "Offline"
        return f"Primary ({base}) + Zaxira {b_lbl} ({state})"

    @staticmethod
    async def _migrate_sqlite_schema(conn: Any) -> None:
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.executescript(SQLITE_SCHEMA_SCRIPT)
        cur = await conn.execute("PRAGMA table_info(users)")
        cols = {r["name"] for r in await cur.fetchall()}
        for col_name, col_def in (
            ("is_banned", "INTEGER NOT NULL DEFAULT 0"),
            ("vip_until", "TEXT"),
            ("referred_by", "INTEGER"),
            ("referral_rewarded", "INTEGER NOT NULL DEFAULT 0"),
            ("queued_role", "TEXT"),
            ("vip_badge", "TEXT NOT NULL DEFAULT '👑'"),
            ("last_words", "TEXT NOT NULL DEFAULT ''"),
            ("rating", "INTEGER NOT NULL DEFAULT 1000"),
            ("highest_league", "TEXT NOT NULL DEFAULT 'bronze'"),
            ("referral_milestone", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in cols:
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")
        cur_gs = await conn.execute("PRAGMA table_info(group_settings)")
        gs_cols = {r["name"] for r in await cur_gs.fetchall()}
        for col_name, col_def in (
            ("spectator_silence", "INTEGER NOT NULL DEFAULT 1"),
            ("welcome_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("anti_link", "INTEGER NOT NULL DEFAULT 0"),
            ("anti_flood", "INTEGER NOT NULL DEFAULT 0"),
            ("disabled_roles", "TEXT NOT NULL DEFAULT '[]'"),
            ("admin_only_start", "INTEGER NOT NULL DEFAULT 0"),
            ("lobby_time", "INTEGER NOT NULL DEFAULT 0"),
            ("night_time", "INTEGER NOT NULL DEFAULT 0"),
            ("day_time", "INTEGER NOT NULL DEFAULT 0"),
            ("vote_time", "INTEGER NOT NULL DEFAULT 0"),
            ("allow_items", "INTEGER NOT NULL DEFAULT 1"),
            ("allow_heroes", "INTEGER NOT NULL DEFAULT 1"),
            ("random_events", "INTEGER NOT NULL DEFAULT 1"),
            ("log_chat_id", "INTEGER NOT NULL DEFAULT 0"),
            ("weight_converter", "INTEGER NOT NULL DEFAULT 1"),
            ("chat_title", "TEXT NOT NULL DEFAULT ''"),
            ("games_count", "INTEGER NOT NULL DEFAULT 0"),
            ("vip_until", "TEXT"),
        ):
            if col_name not in gs_cols:
                await conn.execute(f"ALTER TABLE group_settings ADD COLUMN {col_name} {col_def}")
        cur_cl = await conn.execute("PRAGMA table_info(clans)")
        cl_cols = {r["name"] for r in await cur_cl.fetchall()}
        for col_name, col_def in (
            ("level", "INTEGER NOT NULL DEFAULT 1"),
            ("xp", "INTEGER NOT NULL DEFAULT 0"),
            ("treasury_coin", "INTEGER NOT NULL DEFAULT 0"),
            ("treasury_olmos", "INTEGER NOT NULL DEFAULT 0"),
            ("is_open", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if col_name not in cl_cols:
                await conn.execute(f"ALTER TABLE clans ADD COLUMN {col_name} {col_def}")
        cur_gm = await conn.execute("PRAGMA table_info(group_members)")
        gm_cols = {r["name"] for r in await cur_gm.fetchall()}
        if "first_seen_at" not in gm_cols:
            await conn.execute("ALTER TABLE group_members ADD COLUMN first_seen_at TEXT NOT NULL DEFAULT ''")
        cur_uh = await conn.execute("PRAGMA table_info(user_heroes)")
        uh_cols = {r["name"] for r in await cur_uh.fetchall()}
        if "xp" not in uh_cols:
            await conn.execute("ALTER TABLE user_heroes ADD COLUMN xp INTEGER NOT NULL DEFAULT 0")
        cur_au = await conn.execute("PRAGMA table_info(admin_audit_logs)")
        au_cols = {r["name"] for r in await cur_au.fetchall()}
        if "category" not in au_cols:
            await conn.execute("ALTER TABLE admin_audit_logs ADD COLUMN category TEXT NOT NULL DEFAULT 'admin'")
        if "chat_id" not in au_cols:
            await conn.execute("ALTER TABLE admin_audit_logs ADD COLUMN chat_id INTEGER NOT NULL DEFAULT 0")
        await conn.commit()

    async def _init_endpoint(self, ep: _DbEndpoint) -> None:
        if ep.online and ((ep.backend == "postgres" and ep.pool is not None) or (ep.backend == "sqlite" and ep.sqlite_conn is not None)):
            return
        try:
            if ep.backend == "postgres":
                import asyncpg

                clean_dsn, ssl_opt = prepare_neon_dsn(ep.target)
                ep.pool = await asyncpg.create_pool(
                    dsn=clean_dsn,
                    ssl=ssl_opt,
                    min_size=0,
                    max_size=8,
                    command_timeout=30,
                    max_inactive_connection_lifetime=45,
                    statement_cache_size=0,  # Required for Neon & Supabase PgBouncer poolers
                )
                async with ep.pool.acquire() as conn:
                    for stmt in POSTGRES_SCHEMA_STATEMENTS:
                        await conn.execute(stmt)
            else:
                import aiosqlite

                ep.sqlite_conn = await aiosqlite.connect(ep.target)
                ep.sqlite_conn.row_factory = aiosqlite.Row
                if ep.sqlite_write_lock is None:
                    ep.sqlite_write_lock = asyncio.Lock()
                await self._migrate_sqlite_schema(ep.sqlite_conn)
            ep.online = True
            ep.last_error = ""
        except Exception as exc:
            await self._close_endpoint(ep)
            ep.last_error = str(exc)[:220]
            raise

    @staticmethod
    async def _close_endpoint(ep: _DbEndpoint) -> None:
        ep.online = False
        if ep.pool is not None:
            try:
                await ep.pool.close()
            except Exception:
                pass
            ep.pool = None
        if ep.sqlite_conn is not None:
            try:
                await ep.sqlite_conn.close()
            except Exception:
                pass
            ep.sqlite_conn = None

    async def init(self) -> None:
        primary_exc: Optional[BaseException] = None
        try:
            await self._init_endpoint(self._primary)
            self._active_role = "primary"
            logger.info("Asosiy DB ulandi (%s): %s", self._primary.backend, _mask_dsn(self._primary.target))
        except Exception as exc:
            primary_exc = exc
            if self._backup is None:
                raise
            logger.warning(
                "Asosiy DB ulanmadi (%s). Zaxira DB ga o'tilmoqda...",
                str(exc)[:180],
            )
            await self._init_endpoint(self._backup)
            self._active_role = "backup"
            self._failover_count += 1
            self._last_failover_reason = str(exc)[:180]
            logger.warning("Zaxira DB faol (Failover): %s", _mask_dsn(self._backup.target))

        if self._active_role == "primary" and self._backup is not None:
            try:
                await self._init_endpoint(self._backup)
                logger.info("Zaxira DB ulandi (%s): %s", self._backup.backend, _mask_dsn(self._backup.target))
                p_users = await self._count_endpoint_users(self._primary)
                b_users = await self._count_endpoint_users(self._backup)
                if b_users == 0 and p_users > 0:
                    ok, info = await self.sync_databases("primary_to_backup")
                    logger.info("Dastlabki Zaxira DB sinxronizatsiyasi (%s): %s", ok, info)
                elif p_users == 0 and b_users > 0:
                    ok, info = await self.sync_databases("backup_to_primary")
                    logger.info("Zaxira DB dan asosiy DB tiklandi (%s): %s", ok, info)
                self._ensure_replication_worker()
            except Exception as exc:
                logger.warning("Zaxira DB tayyorlashda xato (bot asosiy DB bilan ishlayveradi): %s", exc)

        self._sync_compat_attrs()
        if primary_exc is not None and self._active_role == "primary":
            raise primary_exc

    async def _count_endpoint_users(self, ep: _DbEndpoint) -> int:
        async with self._endpoint_session(ep, write=False) as s:
            row = await s.fetchone("SELECT COUNT(*) AS c FROM users")
            return int(row["c"]) if row else 0

    def _ensure_replication_worker(self) -> None:
        if self._backup is None:
            return
        if self._rep_queue is None:
            self._rep_queue = asyncio.Queue(maxsize=250)
        if self._rep_task is None or self._rep_task.done():
            self._rep_task = asyncio.create_task(self._replication_loop(), name="db-backup-replication")

    async def _replication_loop(self) -> None:
        assert self._rep_queue is not None
        while True:
            item = await self._rep_queue.get()
            try:
                if item is None:
                    return
                if self._backup is None or not self._backup.online or self._active_role != "primary":
                    continue
                await self._replay_writes_on_endpoint(self._backup, item)
            finally:
                self._rep_queue.task_done()

    async def _replay_writes_on_endpoint(
        self,
        ep: _DbEndpoint,
        writes: List[Tuple[str, Tuple[Any, ...]]],
    ) -> None:
        if not writes:
            return
        for attempt in range(2):
            try:
                async with self._endpoint_session(ep, write=True) as s:
                    for sql, params in writes:
                        await s.execute(sql, *params)
                self._replicated_batches += 1
                return
            except Exception as exc:
                if attempt == 0 and _is_failover_exception(exc):
                    await asyncio.sleep(0.35)
                    continue
                self._replication_errors += 1
                self._needs_resync = True
                ep.last_error = str(exc)[:220]
                logger.warning("Zaxira DB ga yozishni replikatsiya qilishda xato: %s", exc)
                return

    async def flush_replication(self, timeout: float = 5.0) -> None:
        if self._rep_queue is None or self._rep_task is None or self._rep_task.done():
            return
        try:
            await asyncio.wait_for(self._rep_queue.join(), timeout=timeout)
        except Exception as exc:
            logger.debug("Replication flush timeout/error: %s", exc)

    async def _failover_to_backup(self, reason: str) -> bool:
        if self._backup is None:
            return False
        if self._failover_lock is None:
            self._failover_lock = asyncio.Lock()
        async with self._failover_lock:
            if self._active_role == "backup" and self._backup.online:
                return True
            try:
                if not self._backup.online:
                    await self._init_endpoint(self._backup)
                self._active_role = "backup"
                self._primary.online = False
                self._primary.last_error = reason[:220]
                self._failover_count += 1
                self._last_failover_reason = reason[:180]
                self._clear_read_caches()
                self._sync_compat_attrs()
                logger.warning("Avtomatik FAILOVER -> Zaxira DB faollashdi: %s", reason[:180])
                return True
            except Exception as bexc:
                self._backup.last_error = str(bexc)[:220]
                logger.error("Zaxira DB ga o'tib bo'lmadi: %s", bexc)
                return False

    async def close(self) -> None:
        try:
            await self.flush_group_activity(force=True)
        except Exception:
            pass
        await self.flush_replication(timeout=3.0)
        if self._rep_task is not None and not self._rep_task.done() and self._rep_queue is not None:
            try:
                self._rep_queue.put_nowait(None)
                await asyncio.wait_for(self._rep_task, timeout=2.0)
            except Exception:
                self._rep_task.cancel()
        self._rep_task = None
        await self._close_endpoint(self._primary)
        if self._backup is not None:
            await self._close_endpoint(self._backup)
        self._sync_compat_attrs()

    def _invalidate_ttl_caches(self, flags: Set[str]) -> None:
        if "users" in flags:
            self._cache_users.clear()
            self._cache_leaderboards.clear()
            self._cache_bot_stats = None
        if "stats" in flags:
            self._cache_bot_stats = None
        if "groups" in flags:
            self._cache_top_groups.clear()
            self._cache_overall_group_stats = None

    @asynccontextmanager
    async def _endpoint_session(
        self,
        ep: _DbEndpoint,
        write: bool = False,
        record_writes: Optional[List[Tuple[str, Tuple[Any, ...]]]] = None,
        cache_flags: Optional[Set[str]] = None,
    ) -> AsyncIterator[_Session]:
        if ep.backend == "postgres":
            if ep.pool is None:
                raise RuntimeError(f"{ep.role} database is not initialized.")
            acq_ctx = ep.pool.acquire()
            try:
                conn = await acq_ctx.__aenter__()
            except Exception:
                # Auto-suspend / cold-start guard: retry acquire once
                acq_ctx = ep.pool.acquire()
                conn = await acq_ctx.__aenter__()
            exc_info: Tuple[Any, Any, Any] = (None, None, None)
            try:
                if write:
                    async with conn.transaction():
                        yield _Session("postgres", conn, recorded_writes=record_writes, cache_flags=cache_flags)
                else:
                    yield _Session("postgres", conn, recorded_writes=None)
            except BaseException as exc:
                exc_info = (type(exc), exc, exc.__traceback__)
                raise
            finally:
                await acq_ctx.__aexit__(*exc_info)
        else:
            if ep.sqlite_conn is None:
                raise RuntimeError(f"{ep.role} SQLite database is not initialized.")
            if write:
                if ep.sqlite_write_lock is None:
                    ep.sqlite_write_lock = asyncio.Lock()
                async with ep.sqlite_write_lock:
                    session = _Session("sqlite", ep.sqlite_conn, recorded_writes=record_writes, cache_flags=cache_flags)
                    try:
                        yield session
                        await ep.sqlite_conn.commit()
                    except Exception:
                        await ep.sqlite_conn.rollback()
                        raise
            else:
                yield _Session("sqlite", ep.sqlite_conn, recorded_writes=None)

    @asynccontextmanager
    async def _session(self, write: bool = False) -> AsyncIterator[_Session]:
        ep = self._active_endpoint()
        if not ep.online and ep.role == "primary" and self._backup is not None:
            if await self._failover_to_backup(ep.last_error or "Primary offline"):
                ep = self._active_endpoint()

        if ep.backend == "postgres":
            if ep.pool is None:
                if ep.role == "primary" and self._backup is not None and await self._failover_to_backup("Primary pool None"):
                    ep = self._active_endpoint()
                else:
                    raise RuntimeError("Database is not initialized. Call await db.init() first.")

        record_buf: Optional[List[Tuple[str, Tuple[Any, ...]]]] = (
            [] if (write and ep.role == "primary" and self._backup is not None and self._backup.online) else None
        )
        cache_flags: Optional[Set[str]] = set() if write else None

        # Acquire connection with transparent primary->backup failover before yielding
        if ep.backend == "postgres":
            acq_ctx = ep.pool.acquire()
            conn = None
            try:
                conn = await acq_ctx.__aenter__()
            except Exception as exc:
                if _is_failover_exception(exc):
                    try:
                        acq_ctx = ep.pool.acquire()
                        conn = await acq_ctx.__aenter__()
                    except Exception as exc2:
                        if ep.role == "primary" and self._backup is not None and _is_failover_exception(exc2):
                            if await self._failover_to_backup(str(exc2)):
                                backup_ep = self._active_endpoint()
                                async with self._endpoint_session(backup_ep, write=write, cache_flags=cache_flags) as bs:
                                    yield bs
                                if cache_flags:
                                    self._invalidate_ttl_caches(cache_flags)
                                return
                        raise exc2
                else:
                    raise

            exc_info: Tuple[Any, Any, Any] = (None, None, None)
            try:
                if write:
                    async with conn.transaction():
                        yield _Session("postgres", conn, recorded_writes=record_buf, cache_flags=cache_flags)
                else:
                    yield _Session("postgres", conn, recorded_writes=None)
            except BaseException as exc:
                exc_info = (type(exc), exc, exc.__traceback__)
                if ep.role == "primary" and self._backup is not None and _is_failover_exception(exc):
                    await self._failover_to_backup(str(exc))
                raise
            finally:
                await acq_ctx.__aexit__(*exc_info)
        else:
            if ep.sqlite_conn is None:
                raise RuntimeError("Database is not initialized. Call await db.init() first.")
            try:
                async with self._endpoint_session(
                    ep, write=write, record_writes=record_buf, cache_flags=cache_flags
                ) as s:
                    yield s
            except BaseException as exc:
                if ep.role == "primary" and self._backup is not None and _is_failover_exception(exc):
                    await self._failover_to_backup(str(exc))
                raise

        if cache_flags:
            self._invalidate_ttl_caches(cache_flags)

        # Committed successfully on primary -> enqueue async replication to backup
        if record_buf and self._active_role == "primary" and self._backup is not None and self._backup.online:
            self._ensure_replication_worker()
            assert self._rep_queue is not None
            try:
                self._rep_queue.put_nowait(record_buf)
            except asyncio.QueueFull:
                self._needs_resync = True
                self._replication_errors += 1

    @staticmethod
    async def _get_table_columns(s: _Session, table: str) -> List[str]:
        if s.backend == "postgres":
            rows = await s.fetchall(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = ?
                ORDER BY ordinal_position
                """,
                table,
            )
            return [str(r["column_name"]) for r in rows]
        rows = await s.fetchall(f"PRAGMA table_info({table})")
        return [str(r["name"]) for r in rows]

    async def sync_databases(self, direction: str = "primary_to_backup") -> Tuple[bool, str]:
        """Full atomic snapshot synchronization between Primary and Backup (Supabase)."""
        if self._backup is None:
            return False, "❌ Zaxira DB (SUPABASE_DATABASE_URL / BACKUP_DATABASE_URL) ulanmagan."
        if direction not in ("primary_to_backup", "backup_to_primary"):
            return False, "❌ Noto'g'ri sinxronlash yo'nalishi."

        if self._sync_lock is None:
            self._sync_lock = asyncio.Lock()

        async with self._sync_lock:
            await self.flush_replication(timeout=5.0)
            src = self._primary if direction == "primary_to_backup" else self._backup
            dst = self._backup if direction == "primary_to_backup" else self._primary

            for ep in (src, dst):
                if not ep.online:
                    try:
                        await self._init_endpoint(ep)
                    except Exception as exc:
                        return False, f"❌ {ep.role.upper()} DB ulanmadi: {str(exc)[:140]}"

            snapshot: Dict[str, Tuple[List[str], List[Dict[str, Any]]]] = {}
            async with self._endpoint_session(src, write=False) as ss:
                for tbl in SYNC_TABLE_ORDER:
                    src_cols = await self._get_table_columns(ss, tbl)
                    rows = await ss.fetchall(f"SELECT {', '.join(src_cols)} FROM {tbl}") if src_cols else []
                    snapshot[tbl] = (src_cols, [dict(r) for r in rows])

            total_rows = 0
            try:
                async with self._endpoint_session(dst, write=True) as ds:
                    for tbl in reversed(SYNC_TABLE_ORDER):
                        await ds.execute(f"DELETE FROM {tbl}")
                    for tbl in SYNC_TABLE_ORDER:
                        src_cols, rows = snapshot[tbl]
                        if not rows:
                            continue
                        dst_cols = set(await self._get_table_columns(ds, tbl))
                        cols = [c for c in src_cols if c in dst_cols]
                        if not cols:
                            continue
                        placeholders = ", ".join(["?"] * len(cols))
                        ins_sql = f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({placeholders})"
                        tuples = [tuple(r.get(c) for c in cols) for r in rows]
                        if ds.backend == "postgres":
                            await ds.conn.executemany(convert_placeholders(ins_sql), tuples)
                        else:
                            await ds.conn.executemany(ins_sql, tuples)
                        total_rows += len(tuples)

                    if ds.backend == "postgres":
                        for stbl in SERIAL_ID_TABLES:
                            await ds.execute(
                                f"""
                                SELECT setval(
                                    pg_get_serial_sequence(?, 'id'),
                                    COALESCE((SELECT MAX(id) FROM {stbl}), 1),
                                    EXISTS (SELECT 1 FROM {stbl})
                                )
                                """,
                                stbl,
                            )
            except Exception as exc:
                dst.last_error = str(exc)[:220]
                return False, f"❌ Sinxronlashda xato: {str(exc)[:160]}"

            self._needs_resync = False
            self._last_sync_at = self._now_iso()
            arrow = "Primary → Zaxira" if direction == "primary_to_backup" else "Zaxira → Primary"
            self._last_sync_info = f"{arrow}: {total_rows:,} qator"
            if dst.role == self._active_role:
                self._clear_read_caches()
            self._sync_compat_attrs()
            return True, f"✅ {arrow} sinxronlandi! ({len(SYNC_TABLE_ORDER)} jadval, <b>{total_rows:,}</b> qator)"

    async def switch_active_db(self, target_role: str) -> Tuple[bool, str]:
        """Manually switch active DB between 'primary' and 'backup' after verifying connectivity."""
        if target_role not in ("primary", "backup"):
            return False, "❌ Noto'g'ri DB turi."
        if target_role == "backup" and self._backup is None:
            return False, "❌ Zaxira DB ulanmagan."
        ep = self._primary if target_role == "primary" else self._backup
        assert ep is not None
        try:
            if not ep.online:
                await self._init_endpoint(ep)
            async with self._endpoint_session(ep, write=False) as s:
                await s.fetchone("SELECT 1 AS ok")
        except Exception as exc:
            ep.online = False
            ep.last_error = str(exc)[:220]
            return False, f"❌ {target_role.upper()} DB ga ulanib bo'lmadi: {str(exc)[:140]}"

        self._active_role = target_role
        self._clear_read_caches()
        self._sync_compat_attrs()
        if target_role == "primary" and self._backup is not None and self._backup.online:
            self._ensure_replication_worker()
        lbl = "Asosiy DB (Primary)" if target_role == "primary" else "Zaxira DB (Supabase)"
        return True, f"✅ Faol baza almashtirildi: <b>{lbl}</b>"

    async def get_db_status(self) -> Dict[str, Any]:
        async def _probe(ep: Optional[_DbEndpoint]) -> Dict[str, Any]:
            if ep is None:
                return {"configured": False, "online": False, "users": 0, "masked": "", "backend": "-", "error": ""}
            users_cnt = 0
            online = ep.online
            err = ep.last_error
            try:
                if not ep.online:
                    await self._init_endpoint(ep)
                    online = True
                users_cnt = await self._count_endpoint_users(ep)
                err = ""
            except Exception as exc:
                online = False
                err = str(exc)[:160]
                ep.online = False
                ep.last_error = err
            return {
                "configured": True,
                "online": online,
                "users": users_cnt,
                "masked": _mask_dsn(ep.target),
                "backend": ep.backend,
                "error": err,
            }

        p_info = await _probe(self._primary)
        b_info = await _probe(self._backup)
        return {
            "active_role": self._active_role,
            "primary": p_info,
            "backup": b_info,
            "replicated_batches": self._replicated_batches,
            "replication_errors": self._replication_errors,
            "needs_resync": self._needs_resync,
            "failover_count": self._failover_count,
            "last_failover_reason": self._last_failover_reason,
            "last_sync_at": self._last_sync_at,
            "last_sync_info": self._last_sync_info,
        }

    @staticmethod
    def _now_iso() -> str:
        return dt.datetime.now(dt.timezone.utc).isoformat()

    @staticmethod
    def _row_to_profile(row: Mapping[str, Any]) -> UserProfile:
        return UserProfile(
            user_id=int(row["user_id"]),
            username=row["username"],
            full_name=row["full_name"],
            xon_coin=int(row["xon_coin"]),
            olmos=int(row["olmos"]),
            active_hero_id=row["active_hero_id"],
            games_played=int(row["games_played"]),
            wins=int(row["wins"]),
            kills=int(row["kills"]),
            total_damage_dealt=int(row["total_damage_dealt"]),
            total_damage_blocked=int(row["total_damage_blocked"]),
            daily_streak=int(row["daily_streak"]),
            last_daily_at=row["last_daily_at"],
            is_banned=bool(row.get("is_banned", 0)),
            vip_until=row.get("vip_until"),
            referred_by=int(row["referred_by"]) if row.get("referred_by") is not None else None,
            referral_rewarded=bool(row.get("referral_rewarded", 0)),
            created_at=str(row.get("created_at") or ""),
            queued_role=row.get("queued_role"),
            vip_badge=str(row.get("vip_badge") or "👑"),
            last_words=str(row.get("last_words") or ""),
            rating=int(row.get("rating", DEFAULT_RATING) or DEFAULT_RATING),
            highest_league=str(row.get("highest_league") or "bronze"),
        )

    async def _log_tx(
        self,
        session: _Session,
        user_id: int,
        currency: str,
        amount: int,
        reason: str,
    ) -> None:
        if amount == 0:
            return
        await session.execute(
            """
            INSERT INTO transactions (user_id, currency, amount, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            user_id,
            currency,
            amount,
            reason,
            self._now_iso(),
        )

    # ---------------- BOT SETTINGS (WELCOME BONUS) ----------------

    async def _read_welcome_bonus(self, s: _Session) -> Tuple[int, int]:
        rows = await s.fetchall(
            "SELECT key, value FROM bot_settings WHERE key IN ('welcome_coin', 'welcome_olmos')"
        )
        mapping = {str(r["key"]): str(r["value"]) for r in rows}
        coin = int(mapping["welcome_coin"]) if mapping.get("welcome_coin", "").isdigit() else self.config.starting_xon_coin
        olmos = int(mapping["welcome_olmos"]) if mapping.get("welcome_olmos", "").isdigit() else self.config.starting_olmos
        return coin, olmos

    async def get_welcome_bonus(self) -> Tuple[int, int]:
        if self._cache_welcome is not None:
            return self._cache_welcome
        async with self._session() as s:
            val = await self._read_welcome_bonus(s)
        self._cache_welcome = val
        return val

    async def set_welcome_bonus(
        self,
        *,
        coin: Optional[int] = None,
        olmos: Optional[int] = None,
    ) -> Tuple[int, int]:
        async with self._session(write=True) as s:
            cur_coin, cur_olmos = await self._read_welcome_bonus(s)
            new_coin = max(0, coin) if coin is not None else cur_coin
            new_olmos = max(0, olmos) if olmos is not None else cur_olmos
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "welcome_coin",
                str(new_coin),
            )
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "welcome_olmos",
                str(new_olmos),
            )
            self._cache_welcome = (new_coin, new_olmos)
            return new_coin, new_olmos

    # ---------------- USERS & ECONOMY ----------------

    async def ensure_user_with_status(
        self,
        user_id: int,
        full_name: str,
        username: Optional[str] = None,
    ) -> Tuple[UserProfile, bool, Tuple[int, int]]:
        clean_name = (full_name or f"Player {user_id}").strip()[:64]
        clean_user = username.lstrip("@") if username else None

        # Fast path: returning user with unchanged name/username -> single read query, no write tx!
        if self._known_users.get(user_id) == (clean_name, clean_user):
            existing = await self.get_user(user_id)
            if existing is not None:
                return existing, False, (0, 0)

        is_new = False
        welcome_granted = (0, 0)

        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            if row is None:
                is_new = True
                w_coin, w_olmos = await self._read_welcome_bonus(s)
                welcome_granted = (w_coin, w_olmos)
                now = self._now_iso()
                await s.execute(
                    """
                    INSERT INTO users (user_id, username, full_name, xon_coin, olmos, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    user_id,
                    clean_user,
                    clean_name,
                    w_coin,
                    w_olmos,
                    now,
                )
                await self._log_tx(s, user_id, "xon_coin", w_coin, "welcome_bonus")
                await self._log_tx(s, user_id, "olmos", w_olmos, "welcome_bonus")
                fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            elif row["full_name"] != clean_name or row["username"] != clean_user:
                await s.execute(
                    "UPDATE users SET full_name = ?, username = ? WHERE user_id = ?",
                    clean_name,
                    clean_user,
                    user_id,
                )
                fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            else:
                fresh = row

        assert fresh is not None
        if len(self._known_users) > 5000:
            self._known_users.clear()
        self._known_users[user_id] = (clean_name, clean_user)
        return self._row_to_profile(fresh), is_new, welcome_granted

    async def ensure_user(
        self,
        user_id: int,
        full_name: str,
        username: Optional[str] = None,
    ) -> UserProfile:
        profile, _, _ = await self.ensure_user_with_status(user_id, full_name, username)
        return profile

    async def get_user(self, user_id: int) -> Optional[UserProfile]:
        now = time.monotonic()
        cached = self._cache_users.get(user_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        async with self._session() as s:
            row = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            prof = self._row_to_profile(row) if row else None
        if prof is not None:
            if len(self._cache_users) > 5000:
                self._cache_users.clear()
            self._cache_users[user_id] = (now + 60.0, prof)
        return prof

    async def find_user_by_username(self, username: str) -> Optional[UserProfile]:
        clean = username.lstrip("@").lower()
        async with self._session() as s:
            row = await s.fetchone("SELECT * FROM users WHERE LOWER(username) = ?", clean)
            return self._row_to_profile(row) if row else None

    async def find_user(self, ref: str) -> Optional[UserProfile]:
        """Find a user by numeric user_id or @username."""
        clean = (ref or "").strip()
        if not clean:
            return None
        if clean.isdigit():
            return await self.get_user(int(clean))
        return await self.find_user_by_username(clean)

    async def add_balance(
        self,
        user_id: int,
        coin: int = 0,
        olmos: int = 0,
        reason: str = "adjustment",
    ) -> Optional[UserProfile]:
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            if row is None:
                return None
            old_coin = int(row["xon_coin"])
            old_olmos = int(row["olmos"])
            new_coin = max(0, old_coin + coin)
            new_olmos = max(0, old_olmos + olmos)
            await s.execute(
                "UPDATE users SET xon_coin = ?, olmos = ? WHERE user_id = ?",
                new_coin,
                new_olmos,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", new_coin - old_coin, reason)
            await self._log_tx(s, user_id, "olmos", new_olmos - old_olmos, reason)
            fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            return self._row_to_profile(fresh) if fresh else None

    async def transfer_currency(
        self,
        sender_id: int,
        receiver_id: int,
        currency: str,
        amount: int,
        *,
        enforce_limits: bool = False,
    ) -> Tuple[bool, str]:
        if sender_id == receiver_id:
            return False, "O'zingizga pul o'tkaza olmaysiz."
        if amount <= 0:
            return False, "Miqdor 0 dan katta bo'lishi kerak."
        if currency not in ("xon_coin", "olmos"):
            return False, "Noto'g'ri valyuta turi."

        async with self._session(write=True) as s:
            sender = await s.fetchone("SELECT * FROM users WHERE user_id = ?", sender_id)
            receiver = await s.fetchone("SELECT * FROM users WHERE user_id = ?", receiver_id)
            if sender is None or receiver is None:
                return False, "Foydalanuvchi bazada topilmadi (avval botga /start bosishi kerak)."

            if enforce_limits:
                if int(sender["games_played"]) < MIN_GAMES_FOR_TRANSFER:
                    return (
                        False,
                        f"Pul o'tkazish uchun kamida {MIN_GAMES_FOR_TRANSFER} ta o'yin o'ynashingiz kerak.",
                    )
                since_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat()
                lim_row = await s.fetchone(
                    """
                    SELECT COALESCE(SUM(-amount), 0) AS sent_24h
                    FROM transactions
                    WHERE user_id = ? AND currency = ? AND amount < 0
                      AND reason LIKE 'transfer_to:%' AND created_at >= ?
                    """,
                    sender_id,
                    currency,
                    since_iso,
                )
                sent_24h = int(lim_row["sent_24h"]) if lim_row else 0
                coin_cap, olmos_cap = await self.get_transfer_limits()
                daily_cap = coin_cap if currency == "xon_coin" else olmos_cap
                if daily_cap > 0 and sent_24h + amount > daily_cap:
                    label = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                    return (
                        False,
                        f"Kunlik o'tkazma limiti ({daily_cap:,} {label}) oshib ketdi.",
                    )

            sender_balance = int(sender[currency])
            if sender_balance < amount:
                label = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                return False, f"Hisobingizda yetarli {label} yo'q."

            if currency == "xon_coin":
                await s.execute("UPDATE users SET xon_coin = xon_coin - ? WHERE user_id = ?", amount, sender_id)
                await s.execute("UPDATE users SET xon_coin = xon_coin + ? WHERE user_id = ?", amount, receiver_id)
            else:
                await s.execute("UPDATE users SET olmos = olmos - ? WHERE user_id = ?", amount, sender_id)
                await s.execute("UPDATE users SET olmos = olmos + ? WHERE user_id = ?", amount, receiver_id)

            await self._log_tx(s, sender_id, currency, -amount, f"transfer_to:{receiver_id}")
            await self._log_tx(s, receiver_id, currency, amount, f"transfer_from:{sender_id}")
            return True, "O'tkazma muvaffaqiyatli amalga oshirildi!"

    async def debit_balance(
        self,
        user_id: int,
        currency: str,
        amount: int,
        reason: str = "debit",
    ) -> Tuple[bool, str]:
        """Atomically verify and deduct xon_coin or olmos without exposing balance."""
        if currency not in ("xon_coin", "olmos") or amount <= 0:
            return False, "Noto'g'ri miqdor yoki valyuta."
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT xon_coin, olmos FROM users WHERE user_id = ?",
                user_id,
            )
            if row is None:
                return False, "Profil topilmadi. Avval botda /start bosing."
            bal = int(row[currency])
            if bal < amount:
                label = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                return False, f"Hisobingizda yetarli {label} yo'q."
            if currency == "xon_coin":
                await s.execute("UPDATE users SET xon_coin = xon_coin - ? WHERE user_id = ?", amount, user_id)
            else:
                await s.execute("UPDATE users SET olmos = olmos - ? WHERE user_id = ?", amount, user_id)
            await self._log_tx(s, user_id, currency, -amount, reason)
            return True, "OK"

    async def get_exchange_rates(self) -> Tuple[int, int]:
        """Return (olmos_buy_price_coin, olmos_sell_price_coin)."""
        if self._cache_exchange_rates is not None:
            return self._cache_exchange_rates
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT key, value FROM bot_settings WHERE key IN ('exchange_buy_coin', 'exchange_sell_coin')"
            )
        mapping = {str(r["key"]): str(r["value"]) for r in rows}
        buy_p = (
            int(mapping["exchange_buy_coin"])
            if mapping.get("exchange_buy_coin", "").isdigit() and int(mapping["exchange_buy_coin"]) > 0
            else self.config.olmos_buy_price_coin
        )
        sell_p = (
            int(mapping["exchange_sell_coin"])
            if mapping.get("exchange_sell_coin", "").isdigit() and int(mapping["exchange_sell_coin"]) > 0
            else self.config.olmos_sell_price_coin
        )
        self._cache_exchange_rates = (buy_p, sell_p)
        return buy_p, sell_p

    async def set_exchange_rates(
        self,
        *,
        buy_price: Optional[int] = None,
        sell_price: Optional[int] = None,
    ) -> Tuple[int, int]:
        cur_buy, cur_sell = await self.get_exchange_rates()
        new_buy = max(10, buy_price) if buy_price is not None else cur_buy
        new_sell = max(10, sell_price) if sell_price is not None else cur_sell
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "exchange_buy_coin",
                str(new_buy),
            )
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "exchange_sell_coin",
                str(new_sell),
            )
        self._cache_exchange_rates = (new_buy, new_sell)
        return new_buy, new_sell

    async def get_exchange_daily_limit(self) -> int:
        """Max Olmos a player can convert from Coin per 24h (0 = unlimited)."""
        if self._cache_exchange_limit is not None:
            return self._cache_exchange_limit
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "exchange_daily_limit_olmos")
        if row and str(row["value"]).isdigit():
            val = max(0, int(row["value"]))
        else:
            val = max(0, int(self.config.daily_exchange_limit_olmos))
        self._cache_exchange_limit = val
        return val

    async def set_exchange_daily_limit(self, limit: int) -> int:
        val = max(0, int(limit))
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "exchange_daily_limit_olmos",
                str(val),
            )
        self._cache_exchange_limit = val
        return val

    async def get_user_daily_exchanged_olmos(self, user_id: int) -> int:
        since_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat()
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT COALESCE(SUM(amount), 0) AS total_ex
                FROM transactions
                WHERE user_id = ? AND currency = 'olmos' AND amount > 0
                  AND reason = 'exchange_from_coin' AND created_at >= ?
                """,
                user_id,
                since_iso,
            )
        return int(row["total_ex"]) if row else 0

    async def is_olmos_sell_enabled(self) -> bool:
        if self._cache_olmos_sell_enabled is not None:
            return self._cache_olmos_sell_enabled
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "olmos_sell_enabled")
        if row is not None:
            val = str(row["value"]) == "1"
        else:
            val = bool(self.config.olmos_sell_enabled)
        self._cache_olmos_sell_enabled = val
        return val

    async def set_olmos_sell_enabled(self, enabled: bool) -> bool:
        val = bool(enabled)
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "olmos_sell_enabled",
                "1" if val else "0",
            )
        self._cache_olmos_sell_enabled = val
        return val

    async def get_transfer_limits(self) -> Tuple[int, int]:
        """Return (daily_coin_transfer_limit, daily_olmos_transfer_limit). 0 = unlimited."""
        if self._cache_transfer_limits is not None:
            return self._cache_transfer_limits
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT key, value FROM bot_settings WHERE key IN ('transfer_limit_coin', 'transfer_limit_olmos')"
            )
        mapping = {str(r["key"]): str(r["value"]) for r in rows}
        c_lim = int(mapping["transfer_limit_coin"]) if mapping.get("transfer_limit_coin", "").isdigit() else MAX_DAILY_COIN_TRANSFER
        o_lim = int(mapping["transfer_limit_olmos"]) if mapping.get("transfer_limit_olmos", "").isdigit() else MAX_DAILY_OLMOS_TRANSFER
        self._cache_transfer_limits = (max(0, c_lim), max(0, o_lim))
        return self._cache_transfer_limits

    async def set_transfer_limits(
        self,
        *,
        coin_limit: Optional[int] = None,
        olmos_limit: Optional[int] = None,
    ) -> Tuple[int, int]:
        cur_c, cur_o = await self.get_transfer_limits()
        new_c = max(0, int(coin_limit)) if coin_limit is not None else cur_c
        new_o = max(0, int(olmos_limit)) if olmos_limit is not None else cur_o
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "transfer_limit_coin",
                str(new_c),
            )
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "transfer_limit_olmos",
                str(new_o),
            )
        self._cache_transfer_limits = (new_c, new_o)
        return new_c, new_o

    async def exchange_coin_to_olmos(self, user_id: int, olmos_amount: int) -> Tuple[bool, str]:
        if olmos_amount <= 0:
            return False, "Miqdor musbat bo'lishi kerak."
        buy_price, _ = await self.get_exchange_rates()
        daily_limit = await self.get_exchange_daily_limit()
        cost_coin = olmos_amount * buy_price
        since_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat()
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT xon_coin FROM users WHERE user_id = ?", user_id)
            if row is None:
                return False, "Profil topilmadi."
            if daily_limit > 0:
                ex_row = await s.fetchone(
                    """
                    SELECT COALESCE(SUM(amount), 0) AS used_24h
                    FROM transactions
                    WHERE user_id = ? AND currency = 'olmos' AND amount > 0
                      AND reason = 'exchange_from_coin' AND created_at >= ?
                    """,
                    user_id,
                    since_iso,
                )
                used_24h = int(ex_row["used_24h"]) if ex_row else 0
                if used_24h + olmos_amount > daily_limit:
                    rem = max(0, daily_limit - used_24h)
                    return (
                        False,
                        f"⏳ Kunlik almashish limiti: {daily_limit:,} 💎/kun "
                        f"(bugun: {used_24h:,} 💎 · qolgan: {rem:,} 💎).",
                    )
            bal = int(row["xon_coin"])
            if bal < cost_coin:
                return (
                    False,
                    f"Yetarli 💵 Xon Coin yo'q! Kerak: {cost_coin:,}, sizda: {bal:,}.",
                )
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos + ? WHERE user_id = ?",
                cost_coin,
                olmos_amount,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", -cost_coin, "exchange_to_olmos")
            await self._log_tx(s, user_id, "olmos", olmos_amount, "exchange_from_coin")
            return (
                True,
                f"✅ {cost_coin:,} 💵 Xon Coin -> {olmos_amount:,} 💎 Olmos ga almashtirildi!",
            )

    async def exchange_olmos_to_coin(self, user_id: int, olmos_amount: int) -> Tuple[bool, str]:
        if olmos_amount <= 0:
            return False, "Miqdor musbat bo'lishi kerak."
        if not await self.is_olmos_sell_enabled():
            return (
                False,
                "💎 Olmos — asosiy valyuta! Olmosni Xon Coin'ga sotish o'chirilgan.",
            )
        _, sell_price = await self.get_exchange_rates()
        gain_coin = olmos_amount * sell_price
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT olmos FROM users WHERE user_id = ?", user_id)
            if row is None:
                return False, "Profil topilmadi."
            bal = int(row["olmos"])
            if bal < olmos_amount:
                return (
                    False,
                    f"Yetarli 💎 Olmos yo'q! Kerak: {olmos_amount:,}, sizda: {bal:,}.",
                )
            await s.execute(
                "UPDATE users SET olmos = olmos - ?, xon_coin = xon_coin + ? WHERE user_id = ?",
                olmos_amount,
                gain_coin,
                user_id,
            )
            await self._log_tx(s, user_id, "olmos", -olmos_amount, "exchange_to_coin")
            await self._log_tx(s, user_id, "xon_coin", gain_coin, "exchange_from_olmos")
            return (
                True,
                f"✅ {olmos_amount:,} 💎 Olmos -> {gain_coin:,} 💵 Xon Coin ga almashtirildi!",
            )

    async def claim_daily_bonus(self, user_id: int) -> Tuple[bool, str]:
        now = dt.datetime.now(dt.timezone.utc)
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT daily_streak, last_daily_at, vip_until FROM users WHERE user_id = ?",
                user_id,
            )
            if row is None:
                return False, "Profil topilmadi."

            new_streak = 1
            if row["last_daily_at"]:
                last_dt = dt.datetime.fromisoformat(row["last_daily_at"])
                elapsed = now - last_dt
                if elapsed < dt.timedelta(hours=24):
                    remaining = dt.timedelta(hours=24) - elapsed
                    hours = remaining.seconds // 3600
                    minutes = (remaining.seconds % 3600) // 60
                    return (
                        False,
                        f"⏳ Kunlik bonusni allaqachon olgansiz! Keyingi bonus: {hours} soat {minutes} daqiqadan so'ng.",
                    )
                if elapsed <= dt.timedelta(hours=48):
                    new_streak = (int(row["daily_streak"]) % 7) + 1
                else:
                    new_streak = 1

            coin_reward = self.config.daily_base_coin + (new_streak - 1) * self.config.daily_streak_step_coin
            olmos_reward = self.config.daily_7th_day_olmos if new_streak == 7 else 1

            is_vip = False
            if row["vip_until"]:
                try:
                    is_vip = dt.datetime.fromisoformat(row["vip_until"]) > now
                except ValueError:
                    is_vip = False
            if is_vip:
                coin_reward = int(round(coin_reward * 1.5))

            await s.execute(
                """
                UPDATE users
                SET xon_coin = xon_coin + ?,
                    olmos = olmos + ?,
                    daily_streak = ?,
                    last_daily_at = ?
                WHERE user_id = ?
                """,
                coin_reward,
                olmos_reward,
                new_streak,
                now.isoformat(),
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", coin_reward, f"daily_bonus_day_{new_streak}")
            await self._log_tx(s, user_id, "olmos", olmos_reward, f"daily_bonus_day_{new_streak}")

            extra = " 🔥 7-kunlik super mukofot!" if new_streak == 7 else ""
            return (
                True,
                f"🎁 Kunlik bonus olindi ({new_streak}/7-kun)!{extra}\n"
                f"+{coin_reward:,} 💵 Xon Coin\n+{olmos_reward:,} 💎 Olmos",
            )

    # ---------------- HEROES ----------------

    async def get_user_heroes(self, user_id: int) -> List[OwnedHero]:
        async with self._session() as s:
            user_row = await s.fetchone(
                "SELECT active_hero_id FROM users WHERE user_id = ?",
                user_id,
            )
            active_id = user_row["active_hero_id"] if user_row else None
            rows = await s.fetchall(
                "SELECT hero_id, level, xp FROM user_heroes WHERE user_id = ? ORDER BY level DESC, acquired_at ASC",
                user_id,
            )
        result: List[OwnedHero] = []
        for row in rows:
            hero = get_hero(row["hero_id"])
            if hero:
                result.append(
                    OwnedHero(
                        hero=hero,
                        level=int(row["level"]),
                        is_equipped=(hero.id == active_id),
                        xp=int(row.get("xp", 0) or 0),
                    )
                )
        return result

    async def get_owned_hero(self, user_id: int, hero_id: str) -> Optional[OwnedHero]:
        hero = get_hero(hero_id)
        if hero is None:
            return None
        async with self._session() as s:
            user_row = await s.fetchone(
                "SELECT active_hero_id FROM users WHERE user_id = ?",
                user_id,
            )
            if user_row is None:
                return None
            row = await s.fetchone(
                "SELECT level, xp FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if row is None:
                return None
            return OwnedHero(
                hero=hero,
                level=int(row["level"]),
                is_equipped=(user_row["active_hero_id"] == hero_id),
                xp=int(row.get("xp", 0) or 0),
            )

    async def get_active_hero(self, user_id: int) -> Optional[OwnedHero]:
        user = await self.get_user(user_id)
        if user is None or not user.active_hero_id:
            return None
        return await self.get_owned_hero(user_id, user.active_hero_id)

    async def buy_hero(self, user_id: int, hero_id: str) -> Tuple[bool, str]:
        hero = get_hero(hero_id)
        if hero is None:
            return False, "Bunday geroy topilmadi."

        async with self._session(write=True) as s:
            user = await s.fetchone(
                "SELECT xon_coin, olmos, active_hero_id FROM users WHERE user_id = ?",
                user_id,
            )
            if user is None:
                return False, "Profil topilmadi."

            existing = await s.fetchone(
                "SELECT level FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if existing is not None:
                return False, f"Sizda {hero.label} allaqachon bor (Daraja {existing['level']})."

            coin_bal = int(user["xon_coin"])
            olmos_bal = int(user["olmos"])
            price_coin, price_olmos = await self.get_hero_price(hero_id)
            if coin_bal < price_coin:
                return (
                    False,
                    f"Yetarli 💵 Xon Coin yo'q! Narxi: {price_coin:,}, sizda: {coin_bal:,}.",
                )
            if olmos_bal < price_olmos:
                return (
                    False,
                    f"Yetarli 💎 Olmos yo'q! Narxi: {price_olmos:,}, sizda: {olmos_bal:,}.",
                )

            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ? WHERE user_id = ?",
                price_coin,
                price_olmos,
                user_id,
            )
            await s.execute(
                """
                INSERT INTO user_heroes (user_id, hero_id, level, acquired_at)
                VALUES (?, ?, 1, ?)
                """,
                user_id,
                hero_id,
                self._now_iso(),
            )
            if not user["active_hero_id"] or get_hero(str(user["active_hero_id"])) is None:
                await s.execute(
                    "UPDATE users SET active_hero_id = ? WHERE user_id = ?",
                    hero_id,
                    user_id,
                )
            await self._log_tx(s, user_id, "xon_coin", -price_coin, f"buy_hero:{hero_id}")
            await self._log_tx(s, user_id, "olmos", -price_olmos, f"buy_hero:{hero_id}")
            return True, f"🎉 Tabriklaymiz! {hero.label} (Lv.1) sotib olindi!"

    async def grant_hero(self, user_id: int, hero_id: str, level: int = 1) -> Tuple[bool, str]:
        hero = get_hero(hero_id)
        if hero is None:
            return False, "Bunday hero_id mavjud emas."
        clamped_lvl = max(1, min(level, MAX_HERO_LEVEL))

        async with self._session(write=True) as s:
            user = await s.fetchone("SELECT active_hero_id FROM users WHERE user_id = ?", user_id)
            if user is None:
                return False, "Foydalanuvchi bazada topilmadi."
            await s.execute(
                """
                INSERT INTO user_heroes (user_id, hero_id, level, acquired_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, hero_id) DO UPDATE SET level = EXCLUDED.level
                """,
                user_id,
                hero_id,
                clamped_lvl,
                self._now_iso(),
            )
            if not user["active_hero_id"] or get_hero(str(user["active_hero_id"])) is None:
                await s.execute(
                    "UPDATE users SET active_hero_id = ? WHERE user_id = ?",
                    hero_id,
                    user_id,
                )
            return True, f"✅ {hero.label} (Lv.{clamped_lvl}) foydalanuvchiga berildi."

    async def upgrade_hero(self, user_id: int, hero_id: str) -> Tuple[bool, str]:
        hero = get_hero(hero_id)
        if hero is None:
            return False, "Bunday geroy topilmadi."

        async with self._session(write=True) as s:
            owned = await s.fetchone(
                "SELECT level, xp FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if owned is None:
                return False, "Sizda bu geroy yo'q."
            current_level = int(owned["level"])
            current_xp = int(owned.get("xp", 0) or 0)
            cost = get_upgrade_cost(hero, current_level, current_xp=current_xp)
            if cost is None:
                return False, f"{hero.label} allaqachon maksimal darajada (Lv.{MAX_HERO_LEVEL})!"

            coin_cost, olmos_cost = cost
            user = await s.fetchone("SELECT xon_coin, olmos FROM users WHERE user_id = ?", user_id)
            assert user is not None
            coin_bal = int(user["xon_coin"])
            olmos_bal = int(user["olmos"])
            if coin_bal < coin_cost:
                return (
                    False,
                    f"Daraja oshirish uchun yetarli 💵 Xon Coin yo'q! Kerak: {coin_cost:,}, sizda: {coin_bal:,}.",
                )
            if olmos_bal < olmos_cost:
                return (
                    False,
                    f"Daraja oshirish uchun yetarli 💎 Olmos yo'q! Kerak: {olmos_cost:,}, sizda: {olmos_bal:,}.",
                )

            new_level = current_level + 1
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ? WHERE user_id = ?",
                coin_cost,
                olmos_cost,
                user_id,
            )
            await s.execute(
                "UPDATE user_heroes SET level = ?, xp = 0 WHERE user_id = ? AND hero_id = ?",
                new_level,
                user_id,
                hero_id,
            )
            await self._log_tx(s, user_id, "xon_coin", -coin_cost, f"upgrade_hero:{hero_id}:lv{new_level}")
            await self._log_tx(s, user_id, "olmos", -olmos_cost, f"upgrade_hero:{hero_id}:lv{new_level}")

        dmg = hero.damage_bonus_pct(new_level)
        dfn = hero.defense_pct(new_level, active=True)
        return (
            True,
            f"⬆️ {hero.label} Lv.{new_level} ga ko'tarildi!\n"
            f"⚔️ Geroy zarbasi (2-nishon): {dmg}%\n🛡️ Himoya kuchi: {dfn}%",
        )

    @staticmethod
    def _apply_hero_xp_progression(level: int, xp: int, xp_gain: int) -> Tuple[int, int, Optional[int], bool]:
        """Advance hero level/xp by `xp_gain`, returning (new_level, new_xp, next_req, leveled_up)."""
        cur_lvl = max(1, min(level, MAX_HERO_LEVEL))
        if cur_lvl >= MAX_HERO_LEVEL:
            return MAX_HERO_LEVEL, 0, None, False
        cur_xp = max(0, xp) + max(0, xp_gain)
        leveled_up = False
        while cur_lvl < MAX_HERO_LEVEL:
            req = get_xp_for_next_level(cur_lvl)
            if req is None or cur_xp < req:
                break
            cur_xp -= req
            cur_lvl += 1
            leveled_up = True
        if cur_lvl >= MAX_HERO_LEVEL:
            return MAX_HERO_LEVEL, 0, None, leveled_up
        return cur_lvl, cur_xp, get_xp_for_next_level(cur_lvl), leveled_up

    async def add_hero_xp(
        self,
        user_id: int,
        hero_id: str,
        xp_gain: int,
    ) -> Optional[Tuple[int, int, int, Optional[int], bool]]:
        """Award XP to a user's hero and auto-level up if threshold is reached.

        Returns (xp_gained, new_level, new_xp, next_req, leveled_up) or None if hero not owned.
        """
        if xp_gain <= 0 or get_hero(hero_id) is None:
            return None
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT level, xp FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if row is None:
                return None
            cur_lvl = int(row["level"])
            cur_xp = int(row.get("xp", 0) or 0)
            new_lvl, new_xp, next_req, leveled = self._apply_hero_xp_progression(cur_lvl, cur_xp, xp_gain)
            await s.execute(
                "UPDATE user_heroes SET level = ?, xp = ? WHERE user_id = ? AND hero_id = ?",
                new_lvl,
                new_xp,
                user_id,
                hero_id,
            )
            return xp_gain, new_lvl, new_xp, next_req, leveled

    async def equip_hero(self, user_id: int, hero_id: str) -> Tuple[bool, str]:
        owned = await self.get_owned_hero(user_id, hero_id)
        if owned is None:
            return False, "Avval bu geroyni sotib oling."
        async with self._session(write=True) as s:
            await s.execute(
                "UPDATE users SET active_hero_id = ? WHERE user_id = ?",
                hero_id,
                user_id,
            )
        return True, f"✅ {owned.hero.label} (Lv.{owned.level}) faol geroy sifatida tanlandi!"

    async def unequip_hero(self, user_id: int) -> None:
        async with self._session(write=True) as s:
            await s.execute(
                "UPDATE users SET active_hero_id = NULL WHERE user_id = ?",
                user_id,
            )

    # ---------------- ITEMS ----------------

    async def get_user_items(self, user_id: int) -> Dict[str, int]:
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT item_id, quantity FROM user_items WHERE user_id = ? AND quantity > 0",
                user_id,
            )
        return {row["item_id"]: int(row["quantity"]) for row in rows}

    async def buy_item(self, user_id: int, item_id: str, qty: int = 1) -> Tuple[bool, str]:
        if qty <= 0:
            return False, "Miqdor musbat bo'lishi kerak."
        item = get_item(item_id)
        if item is None:
            return False, "Bunday buyum topilmadi."

        p_coin, p_olmos = await self.get_item_price(item_id)
        total_coin = p_coin * qty
        total_olmos = p_olmos * qty

        async with self._session(write=True) as s:
            user = await s.fetchone("SELECT xon_coin, olmos FROM users WHERE user_id = ?", user_id)
            if user is None:
                return False, "Profil topilmadi."
            coin_bal = int(user["xon_coin"])
            olmos_bal = int(user["olmos"])
            if coin_bal < total_coin:
                return (
                    False,
                    f"Yetarli 💵 Xon Coin yo'q! Kerak: {total_coin:,}, sizda: {coin_bal:,}.",
                )
            if olmos_bal < total_olmos:
                return (
                    False,
                    f"Yetarli 💎 Olmos yo'q! Kerak: {total_olmos:,}, sizda: {olmos_bal:,}.",
                )

            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ? WHERE user_id = ?",
                total_coin,
                total_olmos,
                user_id,
            )
            await s.execute(
                """
                INSERT INTO user_items (user_id, item_id, quantity)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = user_items.quantity + EXCLUDED.quantity
                """,
                user_id,
                item_id,
                qty,
            )
            await self._log_tx(s, user_id, "xon_coin", -total_coin, f"buy_item:{item_id}x{qty}")
            await self._log_tx(s, user_id, "olmos", -total_olmos, f"buy_item:{item_id}x{qty}")
            return True, f"✅ {item.label} (x{qty}) sotib olindi!"

    async def consume_item(self, user_id: int, item_id: str) -> bool:
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT quantity FROM user_items WHERE user_id = ? AND item_id = ?",
                user_id,
                item_id,
            )
            if row is None or int(row["quantity"]) <= 0:
                return False
            await s.execute(
                "UPDATE user_items SET quantity = quantity - 1 WHERE user_id = ? AND item_id = ?",
                user_id,
                item_id,
            )
            return True

    # ---------------- STATS & LEADERBOARD ----------------

    async def record_game_result(
        self,
        user_id: int,
        won: bool,
        kills: int,
        damage_dealt: int,
        damage_blocked: int,
        reward_coin: int,
        reward_olmos: int,
    ) -> Optional[Tuple[int, int, int]]:
        """Record game stats/rewards. If this user's referrer earns a referral bonus, returns (referrer_id, coin, olmos)."""
        ref_payout: Optional[Tuple[int, int, int]] = None
        async with self._session(write=True) as s:
            await s.execute(
                """
                UPDATE users
                SET games_played = games_played + 1,
                    wins = wins + ?,
                    kills = kills + ?,
                    total_damage_dealt = total_damage_dealt + ?,
                    total_damage_blocked = total_damage_blocked + ?,
                    xon_coin = xon_coin + ?,
                    olmos = olmos + ?
                WHERE user_id = ?
                """,
                1 if won else 0,
                kills,
                damage_dealt,
                damage_blocked,
                reward_coin,
                reward_olmos,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", reward_coin, "game_reward")
            await self._log_tx(s, user_id, "olmos", reward_olmos, "game_reward")

            # Anti-farm referral reward: paid only after invited friend finishes their 1st game!
            urow = await s.fetchone(
                "SELECT referred_by, referral_rewarded FROM users WHERE user_id = ?",
                user_id,
            )
            if urow and urow["referred_by"] is not None and int(urow["referral_rewarded"]) == 0:
                ref_id = int(urow["referred_by"])
                ref_exists = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", ref_id)
                if ref_exists is not None:
                    await s.execute(
                        "UPDATE users SET referral_rewarded = 1 WHERE user_id = ?",
                        user_id,
                    )
                    await s.execute(
                        "UPDATE users SET xon_coin = xon_coin + ?, olmos = olmos + ? WHERE user_id = ?",
                        REFERRAL_REWARD_COIN,
                        REFERRAL_REWARD_OLMOS,
                        ref_id,
                    )
                    await self._log_tx(s, ref_id, "xon_coin", REFERRAL_REWARD_COIN, f"referral:{user_id}")
                    await self._log_tx(s, ref_id, "olmos", REFERRAL_REWARD_OLMOS, f"referral:{user_id}")
                    ref_payout = (ref_id, REFERRAL_REWARD_COIN, REFERRAL_REWARD_OLMOS)
        return ref_payout

    async def get_leaderboard(self, metric: str = "wins", limit: int = 10) -> List[UserProfile]:
        now = time.monotonic()
        ck = (metric, limit)
        cached = self._cache_leaderboards.get(ck)
        if cached is not None and cached[0] > now:
            return list(cached[1])
        allowed = {
            "wins": "wins DESC, games_played DESC",
            "xon_coin": "xon_coin DESC",
            "olmos": "olmos DESC",
            "damage": "total_damage_dealt DESC",
            "rating": "rating DESC, wins DESC",
        }
        order_by = allowed.get(metric, "wins DESC")
        async with self._session() as s:
            rows = await s.fetchall(
                f"SELECT * FROM users ORDER BY {order_by} LIMIT ?",
                limit,
            )
        res = [self._row_to_profile(r) for r in rows]
        if len(self._cache_leaderboards) > 40:
            self._cache_leaderboards.clear()
        self._cache_leaderboards[ck] = (now + 60.0, res)
        return list(res)

    async def get_bot_stats(self) -> Dict[str, Any]:
        now = time.monotonic()
        if self._cache_bot_stats is not None and self._cache_bot_stats[0] > now:
            return dict(self._cache_bot_stats[1])
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT
                    COUNT(*) AS total_users,
                    COALESCE(SUM(CASE WHEN is_banned = 1 THEN 1 ELSE 0 END), 0) AS banned_users,
                    COALESCE(SUM(xon_coin), 0) AS total_coin,
                    COALESCE(SUM(olmos), 0) AS total_olmos,
                    COALESCE(SUM(games_played), 0) AS total_player_games,
                    COALESCE(SUM(wins), 0) AS total_wins,
                    COALESCE(SUM(kills), 0) AS total_kills,
                    COALESCE(SUM(total_damage_dealt), 0) AS total_damage_dealt
                FROM users
                """
            )
            row_h = await s.fetchone("SELECT COUNT(*) AS total_heroes FROM user_heroes")
            row_i = await s.fetchone("SELECT COALESCE(SUM(quantity), 0) AS total_items FROM user_items")
            row_t = await s.fetchone("SELECT COUNT(*) AS total_transactions FROM transactions")
            row_s = await s.fetchone(
                "SELECT COUNT(*) AS pay_cnt, COALESCE(SUM(stars), 0) AS total_stars FROM star_payments"
            )
            row_c = await s.fetchone("SELECT COUNT(*) AS channels_cnt FROM required_channels")
            vip_rows = await s.fetchall("SELECT vip_until FROM users WHERE vip_until IS NOT NULL")
        now_utc = dt.datetime.now(dt.timezone.utc)
        vip_count = 0
        for vr in vip_rows:
            try:
                if dt.datetime.fromisoformat(vr["vip_until"]) > now_utc:
                    vip_count += 1
            except (TypeError, ValueError):
                pass
        assert (
            row is not None
            and row_h is not None
            and row_i is not None
            and row_t is not None
            and row_s is not None
            and row_c is not None
        )
        res_stats = {
            "total_users": int(row["total_users"]),
            "banned_users": int(row["banned_users"]),
            "vip_users": vip_count,
            "total_coin": int(row["total_coin"]),
            "total_olmos": int(row["total_olmos"]),
            "total_player_games": int(row["total_player_games"]),
            "total_wins": int(row["total_wins"]),
            "total_kills": int(row["total_kills"]),
            "total_damage_dealt": int(row["total_damage_dealt"]),
            "total_heroes_owned": int(row_h["total_heroes"]),
            "total_items_owned": int(row_i["total_items"]),
            "total_transactions": int(row_t["total_transactions"]),
            "star_payments_count": int(row_s["pay_cnt"]),
            "total_stars_earned": int(row_s["total_stars"]),
            "required_channels_count": int(row_c["channels_cnt"]),
        }
        self._cache_bot_stats = (time.monotonic() + 45.0, res_stats)
        return dict(res_stats)

    # ---------------- ADMIN USER MANAGEMENT ----------------

    async def list_users(self, offset: int = 0, limit: int = 8) -> Tuple[List[UserProfile], int]:
        async with self._session() as s:
            cnt = await s.fetchone("SELECT COUNT(*) AS total FROM users")
            rows = await s.fetchall(
                "SELECT * FROM users ORDER BY wins DESC, xon_coin DESC, user_id ASC LIMIT ? OFFSET ?",
                limit,
                offset,
            )
        total = int(cnt["total"]) if cnt else 0
        return [self._row_to_profile(r) for r in rows], total

    async def search_users(self, query: str, limit: int = 8) -> List[UserProfile]:
        q = query.strip().lstrip("@")
        if not q:
            return []
        async with self._session() as s:
            if q.isdigit():
                row = await s.fetchone("SELECT * FROM users WHERE user_id = ?", int(q))
                return [self._row_to_profile(row)] if row else []
            pattern = f"%{q.lower()}%"
            rows = await s.fetchall(
                """
                SELECT * FROM users
                WHERE LOWER(COALESCE(username, '')) LIKE ? OR LOWER(full_name) LIKE ?
                ORDER BY wins DESC, user_id ASC
                LIMIT ?
                """,
                pattern,
                pattern,
                limit,
            )
        return [self._row_to_profile(r) for r in rows]

    async def set_balance(
        self,
        user_id: int,
        *,
        coin: Optional[int] = None,
        olmos: Optional[int] = None,
        reason: str = "admin_set",
    ) -> Optional[UserProfile]:
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            if row is None:
                return None
            old_coin = int(row["xon_coin"])
            old_olmos = int(row["olmos"])
            new_coin = max(0, coin) if coin is not None else old_coin
            new_olmos = max(0, olmos) if olmos is not None else old_olmos
            await s.execute(
                "UPDATE users SET xon_coin = ?, olmos = ? WHERE user_id = ?",
                new_coin,
                new_olmos,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", new_coin - old_coin, reason)
            await self._log_tx(s, user_id, "olmos", new_olmos - old_olmos, reason)
            fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            return self._row_to_profile(fresh) if fresh else None

    async def set_banned(self, user_id: int, banned: bool) -> Optional[UserProfile]:
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", user_id)
            if row is None:
                return None
            await s.execute(
                "UPDATE users SET is_banned = ? WHERE user_id = ?",
                1 if banned else 0,
                user_id,
            )
            fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            return self._row_to_profile(fresh) if fresh else None

    async def reset_user_stats(self, user_id: int) -> Optional[UserProfile]:
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", user_id)
            if row is None:
                return None
            await s.execute(
                """
                UPDATE users
                SET games_played = 0,
                    wins = 0,
                    kills = 0,
                    total_damage_dealt = 0,
                    total_damage_blocked = 0
                WHERE user_id = ?
                """,
                user_id,
            )
            fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            return self._row_to_profile(fresh) if fresh else None

    async def boost_active_hero_level(self, user_id: int, delta: int = 1) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            user = await s.fetchone("SELECT active_hero_id FROM users WHERE user_id = ?", user_id)
            if user is None or not user["active_hero_id"]:
                return False, "Foydalanuvchida faol geroy yo'q."
            hero_id = user["active_hero_id"]
            hero = get_hero(hero_id)
            if hero is None:
                return False, "Geroy topilmadi."
            owned = await s.fetchone(
                "SELECT level FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if owned is None:
                return False, "Foydalanuvchida bu geroy topilmadi."
            old_lvl = int(owned["level"])
            new_lvl = max(1, min(MAX_HERO_LEVEL, old_lvl + delta))
            if new_lvl == old_lvl:
                return False, f"{hero.label} allaqachon Lv.{old_lvl} (chegara)."
            await s.execute(
                "UPDATE user_heroes SET level = ? WHERE user_id = ? AND hero_id = ?",
                new_lvl,
                user_id,
                hero_id,
            )
            return True, f"✅ {hero.label}: Lv.{old_lvl} -> Lv.{new_lvl}!"

    async def get_recent_transactions(self, user_id: int, limit: int = 5) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT currency, amount, reason, created_at
                FROM transactions
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                user_id,
                limit,
            )
        return [dict(r) for r in rows]


    async def get_all_user_ids(self) -> List[int]:
        async with self._session() as s:
            rows = await s.fetchall("SELECT user_id FROM users WHERE is_banned = 0 ORDER BY user_id ASC")
        return [int(r["user_id"]) for r in rows]

    # ---------------- TELEGRAM STARS PACKAGES & PAYMENTS ----------------

    async def _read_star_packages(self, s: _Session) -> List[StarPackage]:
        row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "star_packages")
        if row and row["value"]:
            try:
                raw = json.loads(row["value"])
                pkgs = [
                    StarPackage(olmos=int(item["olmos"]), stars=int(item["stars"]))
                    for item in raw
                    if int(item.get("olmos", 0)) > 0 and int(item.get("stars", 0)) > 0
                ]
                if pkgs:
                    return sorted(pkgs, key=lambda p: p.olmos)
            except (ValueError, TypeError, KeyError):
                pass
        return [StarPackage(olmos=o, stars=st) for o, st in DEFAULT_STAR_PACKAGES]

    async def get_star_packages(self) -> List[StarPackage]:
        if self._cache_star_packages is not None:
            return list(self._cache_star_packages)
        async with self._session() as s:
            pkgs = await self._read_star_packages(s)
        self._cache_star_packages = pkgs
        return list(pkgs)

    async def set_star_package(self, olmos: int, stars: int) -> List[StarPackage]:
        if olmos <= 0 or stars <= 0:
            raise ValueError("Olmos va Stars soni 0 dan katta bo'lishi kerak.")
        async with self._session(write=True) as s:
            current = await self._read_star_packages(s)
            by_olmos = {p.olmos: p.stars for p in current}
            by_olmos[olmos] = stars
            updated = [StarPackage(olmos=o, stars=st) for o, st in sorted(by_olmos.items())]
            payload = json.dumps([{"olmos": p.olmos, "stars": p.stars} for p in updated])
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "star_packages",
                payload,
            )
            self._cache_star_packages = updated
            return list(updated)

    async def delete_star_package(self, olmos: int) -> List[StarPackage]:
        async with self._session(write=True) as s:
            current = await self._read_star_packages(s)
            updated = [p for p in current if p.olmos != olmos]
            if not updated:
                return current
            payload = json.dumps([{"olmos": p.olmos, "stars": p.stars} for p in updated])
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "star_packages",
                payload,
            )
            self._cache_star_packages = updated
            return list(updated)

    async def record_star_payment(
        self,
        user_id: int,
        olmos: int,
        stars: int,
        charge_id: str = "",
    ) -> Optional[UserProfile]:
        """Idempotently credit Olmos for a Telegram Stars payment (deduped by charge_id)."""
        clean_charge = (charge_id or "").strip()
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", user_id)
            if row is None:
                return None
            if clean_charge:
                dup = await s.fetchone(
                    "SELECT id FROM star_payments WHERE charge_id = ?",
                    clean_charge,
                )
                if dup is not None:
                    fresh_dup = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
                    return self._row_to_profile(fresh_dup) if fresh_dup else None

            await s.execute(
                "UPDATE users SET olmos = olmos + ? WHERE user_id = ?",
                olmos,
                user_id,
            )
            await s.execute(
                """
                INSERT INTO star_payments (user_id, olmos, stars, charge_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                user_id,
                olmos,
                stars,
                clean_charge,
                self._now_iso(),
            )
            await self._log_tx(s, user_id, "olmos", olmos, f"stars_buy:{stars}xtr")
            fresh = await s.fetchone("SELECT * FROM users WHERE user_id = ?", user_id)
            return self._row_to_profile(fresh) if fresh else None

    # ---------------- VIP STATUS ----------------

    async def get_vip_price(self) -> int:
        if self._cache_vip_price is not None:
            return self._cache_vip_price
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "vip_price_olmos")
        val = int(row["value"]) if (row and str(row["value"]).isdigit()) else DEFAULT_VIP_PRICE_OLMOS
        self._cache_vip_price = val
        return val

    async def set_vip_price(self, olmos: int) -> int:
        price = max(1, olmos)
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "vip_price_olmos",
                str(price),
            )
        self._cache_vip_price = price
        return price

    async def buy_vip(self, user_id: int, days: int = 30) -> Tuple[bool, str]:
        price = await self.get_vip_price()
        now = dt.datetime.now(dt.timezone.utc)
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT olmos, vip_until FROM users WHERE user_id = ?", user_id)
            if row is None:
                return False, "Profil topilmadi."
            bal = int(row["olmos"])
            if bal < price:
                return (
                    False,
                    f"Yetarli 💎 Olmos yo'q! VIP narxi: {price:,} 💎, sizda: {bal:,} 💎.\n"
                    "⭐ Telegram Stars orqali Olmos sotib olishingiz mumkin.",
                )

            base_dt = now
            if row["vip_until"]:
                try:
                    existing_dt = dt.datetime.fromisoformat(row["vip_until"])
                    if existing_dt > now:
                        base_dt = existing_dt
                except ValueError:
                    pass
            new_until = base_dt + dt.timedelta(days=days)

            await s.execute(
                "UPDATE users SET olmos = olmos - ?, vip_until = ? WHERE user_id = ?",
                price,
                new_until.isoformat(),
                user_id,
            )
            await self._log_tx(s, user_id, "olmos", -price, f"buy_vip:{days}d")
            date_str = new_until.strftime("%Y-%m-%d")
            return True, f"👑 VIP maqomi faollashtirildi! Amal qilish muddati: <b>{date_str}</b> gacha."

    # ---------------- FORCE SUBSCRIBE CHANNELS ----------------

    async def add_required_channel(self, channel_id: str, title: str, invite_url: str) -> None:
        clean_id = channel_id.strip()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO required_channels (channel_id, title, invite_url, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET title = EXCLUDED.title, invite_url = EXCLUDED.invite_url
                """,
                clean_id,
                title.strip()[:80] or clean_id,
                invite_url.strip(),
                self._now_iso(),
            )
        self._cache_channels = None

    async def remove_required_channel(self, channel_id: str) -> bool:
        clean_id = channel_id.strip()
        async with self._session(write=True) as s:
            existing = await s.fetchone(
                "SELECT channel_id FROM required_channels WHERE channel_id = ?",
                clean_id,
            )
            if existing is None:
                return False
            await s.execute("DELETE FROM required_channels WHERE channel_id = ?", clean_id)
        self._cache_channels = None
        return True

    async def list_required_channels(self) -> List[RequiredChannel]:
        if self._cache_channels is not None:
            return list(self._cache_channels)
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT channel_id, title, invite_url FROM required_channels ORDER BY created_at ASC"
            )
        channels = [
            RequiredChannel(
                channel_id=str(r["channel_id"]),
                title=str(r["title"]),
                invite_url=str(r["invite_url"]),
            )
            for r in rows
        ]
        self._cache_channels = channels
        return list(channels)


    # ---------------- MAINTENANCE MODE ----------------

    async def is_maintenance(self) -> bool:
        if self._cache_maintenance is not None:
            return self._cache_maintenance
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "maintenance_mode")
        val = bool(row and str(row["value"]) == "1")
        self._cache_maintenance = val
        return val

    async def set_maintenance(self, enabled: bool) -> bool:
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "maintenance_mode",
                "1" if enabled else "0",
            )
        self._cache_maintenance = enabled
        return enabled

    # ---------------- NIGHT / DAY PHASE MEDIA ----------------

    @staticmethod
    def _parse_phase_media_json(raw: Optional[str]) -> Dict[str, Tuple[str, str]]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        result: Dict[str, Tuple[str, str]] = {}
        for phase in ("night", "day"):
            entry = data.get(phase)
            if isinstance(entry, dict):
                mtype = str(entry.get("type") or "")
                fid = str(entry.get("file_id") or "")
                if mtype in ("photo", "animation", "video") and fid:
                    result[phase] = (mtype, fid)
        return result

    async def _load_phase_media_map(self, chat_id: Optional[int] = None) -> Dict[str, Tuple[str, str]]:
        if chat_id is None:
            if self._cache_phase_media is not None:
                return dict(self._cache_phase_media)
            key = "phase_media"
        else:
            cached = self._cache_group_phase_media.get(chat_id)
            if cached is not None:
                return dict(cached)
            key = f"gmedia:{chat_id}"

        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", key)
        parsed = self._parse_phase_media_json(str(row["value"]) if row else None)
        if chat_id is None:
            self._cache_phase_media = dict(parsed)
        else:
            if len(self._cache_group_phase_media) > 500:
                self._cache_group_phase_media.clear()
            self._cache_group_phase_media[chat_id] = dict(parsed)
        return dict(parsed)

    async def get_phase_media(
        self,
        phase: str,
        chat_id: Optional[int] = None,
    ) -> Optional[Tuple[str, str]]:
        """Return (media_type, file_id) for 'night' or 'day'. Checks per-group override first, then global default."""
        clean_phase = phase.strip().lower()
        if clean_phase not in ("night", "day"):
            return None
        if chat_id is not None:
            grp_map = await self._load_phase_media_map(chat_id)
            if clean_phase in grp_map:
                return grp_map[clean_phase]
        global_map = await self._load_phase_media_map(None)
        return global_map.get(clean_phase)

    async def get_all_phase_media(
        self,
        chat_id: Optional[int] = None,
    ) -> Dict[str, Optional[Tuple[str, str]]]:
        """Return {'night': ..., 'day': ...} for the requested scope (global if chat_id is None)."""
        data = await self._load_phase_media_map(chat_id)
        return {"night": data.get("night"), "day": data.get("day")}

    async def set_phase_media(
        self,
        phase: str,
        media_type: str,
        file_id: str,
        chat_id: Optional[int] = None,
    ) -> None:
        clean_phase = phase.strip().lower()
        if clean_phase not in ("night", "day"):
            raise ValueError("Phase must be 'night' or 'day'")
        if media_type not in ("photo", "animation", "video"):
            raise ValueError("Unsupported media_type")
        cur = await self._load_phase_media_map(chat_id)
        cur[clean_phase] = (media_type, file_id)
        payload = json.dumps({k: {"type": v[0], "file_id": v[1]} for k, v in cur.items()})
        key = "phase_media" if chat_id is None else f"gmedia:{chat_id}"
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                key,
                payload,
            )
        if chat_id is None:
            self._cache_phase_media = dict(cur)
        else:
            self._cache_group_phase_media[chat_id] = dict(cur)

    async def clear_phase_media(self, phase: str, chat_id: Optional[int] = None) -> bool:
        clean_phase = phase.strip().lower()
        if clean_phase not in ("night", "day"):
            return False
        cur = await self._load_phase_media_map(chat_id)
        if clean_phase not in cur:
            return False
        cur.pop(clean_phase, None)
        payload = json.dumps({k: {"type": v[0], "file_id": v[1]} for k, v in cur.items()})
        key = "phase_media" if chat_id is None else f"gmedia:{chat_id}"
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                key,
                payload,
            )
        if chat_id is None:
            self._cache_phase_media = dict(cur)
        else:
            self._cache_group_phase_media[chat_id] = dict(cur)
        return True

    # ---------------- ADMIN AUDIT LOG ----------------

    async def log_admin_action(
        self,
        admin_id: int,
        action: str,
        target: str = "",
        details: str = "",
        *,
        category: str = "admin",
        chat_id: int = 0,
    ) -> None:
        clean_action = action.strip()[:64]
        clean_target = str(target).strip()[:80]
        clean_details = details.strip()[:220]
        clean_cat = category if category in ("admin", "bot", "group") else "admin"
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO admin_audit_logs (admin_id, action, target, details, created_at, category, chat_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                admin_id,
                clean_action,
                clean_target,
                clean_details,
                now_iso,
                clean_cat,
                int(chat_id),
            )
        if self._log_bot is not None and clean_cat != "group":
            log_cid = await self.get_admin_log_chat()
            if log_cid is not None:
                badge = "🤖 <b>BOT O'ZGARISH LOGI</b>" if clean_cat == "bot" else "🛠️ <b>ADMIN AUDIT LOG</b>"
                actor_lbl = "👤 Foydalanuvchi" if clean_cat == "bot" else "👮 Admin"
                tgt_line = f"\n🎯 Nishon: <code>{escape(clean_target)}</code>" if clean_target else ""
                det_line = f"\n📝 Tafsilot: <i>{escape(clean_details)}</i>" if clean_details else ""
                uz_now = dt.datetime.now(dt.timezone(dt.timedelta(hours=5))).strftime("%d/%m/%y · %H:%M")
                try:
                    await self._log_bot.send_message(
                        log_cid,
                        (
                            f"{badge}\n"
                            f"{actor_lbl}: <code>{admin_id}</code>\n"
                            f"⚡ Amal: <b>{escape(clean_action)}</b>"
                            f"{tgt_line}{det_line}\n"
                            f"🕒 <i>{uz_now}</i>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning("log_admin_action forward failed log_chat=%s: %s", log_cid, exc)

    def _audit_where_clause(self, category: str) -> str:
        if category == "admin":
            return "WHERE category IN ('admin', 'bot')"
        if category == "group":
            return "WHERE category = 'group'"
        if category == "bot":
            return "WHERE category = 'bot'"
        return ""

    async def count_audit_logs(self, *, category: str = "all") -> int:
        where = self._audit_where_clause(category)
        async with self._session() as s:
            row = await s.fetchone(f"SELECT COUNT(*) AS cnt FROM admin_audit_logs {where}")
        return int(row["cnt"]) if row else 0

    async def get_audit_logs(
        self,
        limit: int = 12,
        *,
        category: str = "all",
        offset: int = 0,
    ) -> List[AuditEntry]:
        where = self._audit_where_clause(category)
        async with self._session() as s:
            rows = await s.fetchall(
                f"""
                SELECT id, admin_id, action, target, details, created_at,
                       COALESCE(category, 'admin') AS category,
                       COALESCE(chat_id, 0) AS chat_id
                FROM admin_audit_logs
                {where}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                max(1, int(limit)),
                max(0, int(offset)),
            )
        return [
            AuditEntry(
                id=int(r["id"]),
                admin_id=int(r["admin_id"]),
                action=str(r["action"]),
                target=str(r["target"]),
                details=str(r["details"]),
                created_at=str(r["created_at"]),
                category=str(r.get("category") or "admin"),
                chat_id=int(r.get("chat_id") or 0),
            )
            for r in rows
        ]

    # ---------------- PROMOCODES ----------------

    async def create_promo(
        self,
        code: str,
        coin: int = 0,
        olmos: int = 0,
        max_uses: int = 10,
    ) -> Tuple[bool, str]:
        clean = code.strip().upper()
        if not clean or len(clean) > 32 or " " in clean:
            return False, "Kod bo'sh joylarsiz va 32 belgidan oshmasligi kerak."
        if coin <= 0 and olmos <= 0:
            return False, "Kamida Xon Coin yoki Olmos 0 dan katta bo'lishi kerak."
        if max_uses <= 0:
            return False, "Limit 1 dan katta bo'lishi kerak."

        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO promo_codes (code, coin, olmos, max_uses, used_count, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(code) DO UPDATE SET
                    coin = EXCLUDED.coin,
                    olmos = EXCLUDED.olmos,
                    max_uses = EXCLUDED.max_uses
                """,
                clean,
                max(0, coin),
                max(0, olmos),
                max_uses,
                self._now_iso(),
            )
        return True, f"✅ Promokod yaratildi: <code>{clean}</code> ({coin:,} 💵 · {olmos:,} 💎 · limit: {max_uses})"

    async def delete_promo(self, code: str) -> bool:
        clean = code.strip().upper()
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT code FROM promo_codes WHERE code = ?", clean)
            if row is None:
                return False
            await s.execute("DELETE FROM promo_codes WHERE code = ?", clean)
            return True

    async def list_promos(self) -> List[PromoCode]:
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT code, coin, olmos, max_uses, used_count, created_at FROM promo_codes ORDER BY created_at DESC"
            )
        return [
            PromoCode(
                code=str(r["code"]),
                coin=int(r["coin"]),
                olmos=int(r["olmos"]),
                max_uses=int(r["max_uses"]),
                used_count=int(r["used_count"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    async def redeem_promo(self, user_id: int, code: str) -> Tuple[bool, str]:
        clean = code.strip().upper()
        if not clean:
            return False, "Promokod kiriting."

        async with self._session(write=True) as s:
            promo = await s.fetchone(
                "SELECT code, coin, olmos, max_uses, used_count FROM promo_codes WHERE code = ?",
                clean,
            )
            if promo is None:
                return False, "❌ Bunday promokod topilmadi."
            if int(promo["used_count"]) >= int(promo["max_uses"]):
                return False, "⏳ Bu promokodning limiti tugagan."

            already = await s.fetchone(
                "SELECT code FROM promo_redemptions WHERE code = ? AND user_id = ?",
                clean,
                user_id,
            )
            if already is not None:
                return False, "⚠️ Siz bu promokoddan allaqachon foydalangansiz."

            coin = int(promo["coin"])
            olmos = int(promo["olmos"])
            await s.execute(
                "INSERT INTO promo_redemptions (code, user_id, redeemed_at) VALUES (?, ?, ?)",
                clean,
                user_id,
                self._now_iso(),
            )
            await s.execute(
                "UPDATE promo_codes SET used_count = used_count + 1 WHERE code = ?",
                clean,
            )
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin + ?, olmos = olmos + ? WHERE user_id = ?",
                coin,
                olmos,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", coin, f"promo:{clean}")
            await self._log_tx(s, user_id, "olmos", olmos, f"promo:{clean}")

            parts = []
            if coin > 0:
                parts.append(f"+{coin:,} 💵 Xon Coin")
            if olmos > 0:
                parts.append(f"+{olmos:,} 💎 Olmos")
            return True, f"🎉 Promokod faollashtirildi!\n{' · '.join(parts)}"

    # ---------------- REFERRALS ----------------

    async def set_referrer(self, user_id: int, referrer_id: int) -> bool:
        if user_id == referrer_id:
            return False
        async with self._session(write=True) as s:
            u = await s.fetchone("SELECT referred_by FROM users WHERE user_id = ?", user_id)
            ref = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", referrer_id)
            if u is None or ref is None or u["referred_by"] is not None:
                return False
            await s.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                referrer_id,
                user_id,
            )
            return True

    async def get_referral_stats(self, user_id: int) -> Tuple[int, int]:
        """Return (total_invited, rewarded_count)."""
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN referral_rewarded = 1 THEN 1 ELSE 0 END), 0) AS rewarded
                FROM users
                WHERE referred_by = ?
                """,
                user_id,
            )
        if row is None:
            return 0, 0
        return int(row["total"]), int(row["rewarded"])

    # ---------------- GROUP SETTINGS ----------------

    async def get_group_settings(self, chat_id: int) -> GroupSettings:
        cached = self._cache_group_settings.get(chat_id)
        if cached is not None:
            return cached
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT chat_id, mode, night_silence, dead_silence, spectator_silence,
                       welcome_enabled, anti_link, anti_flood, admin_only_start, min_players, disabled_roles,
                       lobby_time, night_time, day_time, vote_time, allow_items, allow_heroes, random_events,
                       log_chat_id, weight_converter, chat_title, games_count, vip_until
                FROM group_settings WHERE chat_id = ?
                """,
                chat_id,
            )
        if row is None:
            gs = GroupSettings(chat_id=chat_id, min_players=self.config.min_players)
        else:
            raw_mode = str(row["mode"])
            raw_disabled = row.get("disabled_roles") or "[]"
            try:
                parsed_dis = json.loads(raw_disabled)
                disabled_tuple = tuple(sorted({str(x) for x in parsed_dis if isinstance(x, str)})) if isinstance(parsed_dis, list) else ()
            except (ValueError, TypeError):
                disabled_tuple = ()
            gs = GroupSettings(
                chat_id=int(row["chat_id"]),
                mode=(raw_mode if raw_mode in VALID_GAME_MODES else "classic"),
                night_silence=bool(int(row["night_silence"])),
                dead_silence=bool(int(row["dead_silence"])),
                spectator_silence=bool(int(row.get("spectator_silence", 1))),
                welcome_enabled=bool(int(row.get("welcome_enabled", 1))),
                anti_link=bool(int(row.get("anti_link", 0))),
                anti_flood=bool(int(row.get("anti_flood", 0))),
                admin_only_start=bool(int(row.get("admin_only_start", 0))),
                min_players=max(4, min(10, int(row["min_players"]))),
                disabled_roles=disabled_tuple,
                lobby_time=max(0, int(row.get("lobby_time", 0) or 0)),
                night_time=max(0, int(row.get("night_time", 0) or 0)),
                day_time=max(0, int(row.get("day_time", 0) or 0)),
                vote_time=max(0, int(row.get("vote_time", 0) or 0)),
                allow_items=bool(int(row.get("allow_items", 1))),
                allow_heroes=bool(int(row.get("allow_heroes", 1))),
                random_events=bool(int(row.get("random_events", 1))),
                log_chat_id=int(row.get("log_chat_id", 0) or 0),
                weight_converter=bool(int(row.get("weight_converter", 1))),
                chat_title=str(row.get("chat_title") or ""),
                games_count=int(row.get("games_count", 0) or 0),
                vip_until=row.get("vip_until"),
            )
        if len(self._cache_group_settings) > 500:
            self._cache_group_settings.clear()
        self._cache_group_settings[chat_id] = gs
        return gs

    async def update_group_settings(
        self,
        chat_id: int,
        *,
        mode: Optional[str] = None,
        night_silence: Optional[bool] = None,
        dead_silence: Optional[bool] = None,
        spectator_silence: Optional[bool] = None,
        welcome_enabled: Optional[bool] = None,
        anti_link: Optional[bool] = None,
        anti_flood: Optional[bool] = None,
        admin_only_start: Optional[bool] = None,
        min_players: Optional[int] = None,
        disabled_roles: Optional[List[str]] = None,
        lobby_time: Optional[int] = None,
        night_time: Optional[int] = None,
        day_time: Optional[int] = None,
        vote_time: Optional[int] = None,
        allow_items: Optional[bool] = None,
        allow_heroes: Optional[bool] = None,
        random_events: Optional[bool] = None,
        log_chat_id: Optional[int] = None,
        weight_converter: Optional[bool] = None,
    ) -> GroupSettings:
        cur = await self.get_group_settings(chat_id)
        new_mode = mode if mode in VALID_GAME_MODES else cur.mode
        new_night = cur.night_silence if night_silence is None else night_silence
        new_dead = cur.dead_silence if dead_silence is None else dead_silence
        new_spec = cur.spectator_silence if spectator_silence is None else spectator_silence
        new_welc = cur.welcome_enabled if welcome_enabled is None else welcome_enabled
        new_link = cur.anti_link if anti_link is None else anti_link
        new_flood = cur.anti_flood if anti_flood is None else anti_flood
        new_admin_start = cur.admin_only_start if admin_only_start is None else admin_only_start
        new_min = max(4, min(10, min_players)) if min_players is not None else cur.min_players
        new_dis = (
            tuple(sorted({str(x) for x in disabled_roles if str(x) not in ("don", "civilian")}))
            if disabled_roles is not None
            else cur.disabled_roles
        )
        new_lobby_t = cur.lobby_time if lobby_time is None else max(0, min(300, int(lobby_time)))
        new_night_t = cur.night_time if night_time is None else max(0, min(180, int(night_time)))
        new_day_t = cur.day_time if day_time is None else max(0, min(300, int(day_time)))
        new_vote_t = cur.vote_time if vote_time is None else max(0, min(180, int(vote_time)))
        new_allow_items = cur.allow_items if allow_items is None else bool(allow_items)
        new_allow_heroes = cur.allow_heroes if allow_heroes is None else bool(allow_heroes)
        new_rand_ev = cur.random_events if random_events is None else bool(random_events)
        new_log_cid = cur.log_chat_id if log_chat_id is None else int(log_chat_id)
        new_weight = cur.weight_converter if weight_converter is None else bool(weight_converter)

        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_settings (
                    chat_id, mode, night_silence, dead_silence, spectator_silence,
                    welcome_enabled, anti_link, anti_flood, admin_only_start, min_players, disabled_roles,
                    lobby_time, night_time, day_time, vote_time, allow_items, allow_heroes, random_events,
                    log_chat_id, weight_converter
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    mode = EXCLUDED.mode,
                    night_silence = EXCLUDED.night_silence,
                    dead_silence = EXCLUDED.dead_silence,
                    spectator_silence = EXCLUDED.spectator_silence,
                    welcome_enabled = EXCLUDED.welcome_enabled,
                    anti_link = EXCLUDED.anti_link,
                    anti_flood = EXCLUDED.anti_flood,
                    admin_only_start = EXCLUDED.admin_only_start,
                    min_players = EXCLUDED.min_players,
                    disabled_roles = EXCLUDED.disabled_roles,
                    lobby_time = EXCLUDED.lobby_time,
                    night_time = EXCLUDED.night_time,
                    day_time = EXCLUDED.day_time,
                    vote_time = EXCLUDED.vote_time,
                    allow_items = EXCLUDED.allow_items,
                    allow_heroes = EXCLUDED.allow_heroes,
                    random_events = EXCLUDED.random_events,
                    log_chat_id = EXCLUDED.log_chat_id,
                    weight_converter = EXCLUDED.weight_converter
                """,
                chat_id,
                new_mode,
                1 if new_night else 0,
                1 if new_dead else 0,
                1 if new_spec else 0,
                1 if new_welc else 0,
                1 if new_link else 0,
                1 if new_flood else 0,
                1 if new_admin_start else 0,
                new_min,
                json.dumps(list(new_dis)),
                new_lobby_t,
                new_night_t,
                new_day_t,
                new_vote_t,
                1 if new_allow_items else 0,
                1 if new_allow_heroes else 0,
                1 if new_rand_ev else 0,
                new_log_cid,
                1 if new_weight else 0,
            )
        gs = GroupSettings(
            chat_id=chat_id,
            mode=new_mode,
            night_silence=new_night,
            dead_silence=new_dead,
            spectator_silence=new_spec,
            welcome_enabled=new_welc,
            anti_link=new_link,
            anti_flood=new_flood,
            admin_only_start=new_admin_start,
            min_players=new_min,
            disabled_roles=new_dis,
            lobby_time=new_lobby_t,
            night_time=new_night_t,
            day_time=new_day_t,
            vote_time=new_vote_t,
            allow_items=new_allow_items,
            allow_heroes=new_allow_heroes,
            random_events=new_rand_ev,
            log_chat_id=new_log_cid,
            weight_converter=new_weight,
            chat_title=cur.chat_title,
            games_count=cur.games_count,
            vip_until=cur.vip_until,
        )
        self._cache_group_settings[chat_id] = gs
        return gs

    async def set_group_log_chat(self, chat_id: int, log_chat_id: int) -> GroupSettings:
        return await self.update_group_settings(chat_id, log_chat_id=int(log_chat_id))

    async def toggle_group_role(self, chat_id: int, role_value: str) -> GroupSettings:
        cur = await self.get_group_settings(chat_id)
        if role_value in ("don", "civilian"):
            return cur
        dis = set(cur.disabled_roles)
        if role_value in dis:
            dis.remove(role_value)
        else:
            dis.add(role_value)
        return await self.update_group_settings(chat_id, disabled_roles=list(dis))

    # ---------------- CASES (GACHA) ----------------

    async def open_case(self, user_id: int, case_type: str) -> Tuple[bool, str]:
        """Open a 'normal' (400 Xon Coin) or 'olmos' (20 Olmos) case atomically."""
        if case_type not in ("normal", "olmos"):
            return False, "Noto'g'ri sandiq turi."

        normal_price, olmos_price = await self.get_case_prices()

        async with self._session(write=True) as s:
            user = await s.fetchone(
                "SELECT xon_coin, olmos, active_hero_id FROM users WHERE user_id = ?",
                user_id,
            )
            if user is None:
                return False, "Profil topilmadi."

            if case_type == "normal":
                if int(user["xon_coin"]) < normal_price:
                    return (
                        False,
                        f"Yetarli 💵 Xon Coin yo'q! Kerak: {normal_price:,}, sizda: {int(user['xon_coin']):,}.",
                    )
                await s.execute(
                    "UPDATE users SET xon_coin = xon_coin - ? WHERE user_id = ?",
                    normal_price,
                    user_id,
                )
                await self._log_tx(s, user_id, "xon_coin", -normal_price, "case:normal")

                roll = random.random()
                if roll < 0.35:
                    prize_coin = random.choice([200, 350, 500, 750])
                    await s.execute(
                        "UPDATE users SET xon_coin = xon_coin + ? WHERE user_id = ?",
                        prize_coin,
                        user_id,
                    )
                    await self._log_tx(s, user_id, "xon_coin", prize_coin, "case_prize:coin")
                    return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n🎉 Yutuq: <b>+{prize_coin:,} 💵 Xon Coin</b>"
                if roll < 0.65:
                    item_id = random.choice(["shield", "fake_docs", "medkit"])
                    meta = get_item(item_id)
                    await s.execute(
                        """
                        INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, 1)
                        ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = user_items.quantity + 1
                        """,
                        user_id,
                        item_id,
                    )
                    label = meta.label if meta else item_id
                    return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n🎉 Yutuq: <b>{label} (x1)</b>"
                if roll < 0.88:
                    prize_olmos = random.choice([2, 3, 5])
                    await s.execute(
                        "UPDATE users SET olmos = olmos + ? WHERE user_id = ?",
                        prize_olmos,
                        user_id,
                    )
                    await self._log_tx(s, user_id, "olmos", prize_olmos, "case_prize:olmos")
                    return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n🎉 Yutuq: <b>+{prize_olmos} 💎 Olmos</b>"
                hero_id = "great_xon"
                hero = get_hero(hero_id)
                assert hero is not None
                existing = await s.fetchone(
                    "SELECT level FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                    user_id,
                    hero_id,
                )
                if existing is None:
                    await s.execute(
                        "INSERT INTO user_heroes (user_id, hero_id, level, acquired_at) VALUES (?, ?, 1, ?)",
                        user_id,
                        hero_id,
                        self._now_iso(),
                    )
                    if not user["active_hero_id"] or get_hero(str(user["active_hero_id"])) is None:
                        await s.execute(
                            "UPDATE users SET active_hero_id = ? WHERE user_id = ?",
                            hero_id,
                            user_id,
                        )
                    return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n🌟 SUPER YUTUQ: <b>{hero.label} (Lv.1)</b>!"
                lvl = int(existing["level"])
                if lvl < MAX_HERO_LEVEL:
                    await s.execute(
                        "UPDATE user_heroes SET level = level + 1 WHERE user_id = ? AND hero_id = ?",
                        user_id,
                        hero_id,
                    )
                    return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n⬆️ <b>{hero.label}</b> Lv.{lvl + 1} ga ko'tarildi!"
                await s.execute("UPDATE users SET olmos = olmos + 10 WHERE user_id = ?", user_id)
                await self._log_tx(s, user_id, "olmos", 10, "case_prize:dup_hero")
                return True, f"📦 <b>Oddiy sandiq ochildi!</b>\n\n💎 {hero.label} max darajada -> <b>+10 💎 Olmos</b>!"

            # Premium Olmos Case
            if int(user["olmos"]) < olmos_price:
                return (
                    False,
                    f"Yetarli 💎 Olmos yo'q! Kerak: {olmos_price:,}, sizda: {int(user['olmos']):,}.",
                )
            await s.execute(
                "UPDATE users SET olmos = olmos - ? WHERE user_id = ?",
                olmos_price,
                user_id,
            )
            await self._log_tx(s, user_id, "olmos", -olmos_price, "case:olmos")

            roll = random.random()
            if roll < 0.35:
                item_id = random.choice(["super_shield", "double_reward", "active_role"])
                meta = get_item(item_id)
                await s.execute(
                    """
                    INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, 2)
                    ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = user_items.quantity + 2
                    """,
                    user_id,
                    item_id,
                )
                label = meta.label if meta else item_id
                return True, f"💎 <b>Olmos sandig'i ochildi!</b>\n\n🎉 Yutuq: <b>{label} (x2)</b>"
            if roll < 0.65:
                jackpot = random.choice([25, 35, 50, 80])
                await s.execute(
                    "UPDATE users SET olmos = olmos + ? WHERE user_id = ?",
                    jackpot,
                    user_id,
                )
                await self._log_tx(s, user_id, "olmos", jackpot, "case_prize:jackpot")
                return True, f"💎 <b>Olmos sandig'i ochildi!</b>\n\n🔥 JACKPOT: <b>+{jackpot} 💎 Olmos</b>!"
            hero_id = "great_xon"
            hero = get_hero(hero_id)
            assert hero is not None
            existing = await s.fetchone(
                "SELECT level FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                user_id,
                hero_id,
            )
            if existing is None:
                await s.execute(
                    "INSERT INTO user_heroes (user_id, hero_id, level, acquired_at) VALUES (?, ?, 1, ?)",
                    user_id,
                    hero_id,
                    self._now_iso(),
                )
                if not user["active_hero_id"] or get_hero(str(user["active_hero_id"])) is None:
                    await s.execute(
                        "UPDATE users SET active_hero_id = ? WHERE user_id = ?",
                        hero_id,
                        user_id,
                    )
                return True, f"💎 <b>Olmos sandig'i ochildi!</b>\n\n👑 AFSONAVIY YUTUQ: <b>{hero.label} (Lv.1)</b>!"
            lvl = int(existing["level"])
            if lvl < MAX_HERO_LEVEL:
                await s.execute(
                    "UPDATE user_heroes SET level = level + 1 WHERE user_id = ? AND hero_id = ?",
                    user_id,
                    hero_id,
                )
                return True, f"💎 <b>Olmos sandig'i ochildi!</b>\n\n⬆️ <b>{hero.label}</b> Lv.{lvl + 1} ga ko'tarildi!"
            await s.execute("UPDATE users SET olmos = olmos + 45 WHERE user_id = ?", user_id)
            await self._log_tx(s, user_id, "olmos", 45, "case_prize:dup_epic_hero")
            return True, f"💎 <b>Olmos sandig'i ochildi!</b>\n\n💎 {hero.label} max darajada -> <b>+45 💎 Olmos</b>!"


    # ---------------- GROUP MEMBERS (FOR /tag / @all) ----------------

    async def record_group_member(
        self,
        chat_id: int,
        user_id: int,
        full_name: str,
        username: Optional[str] = None,
        *,
        force: bool = False,
    ) -> None:
        key = (chat_id, user_id)
        if not force and key in self._seen_group_members:
            return
        clean_name = (full_name or f"Player {user_id}").strip()[:64]
        clean_user = username.lstrip("@") if username else None
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_members (chat_id, user_id, full_name, username, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    username = EXCLUDED.username,
                    first_seen_at = CASE
                        WHEN group_members.first_seen_at = '' THEN EXCLUDED.first_seen_at
                        ELSE group_members.first_seen_at
                    END,
                    last_seen_at = EXCLUDED.last_seen_at
                """,
                chat_id,
                user_id,
                clean_name,
                clean_user,
                now_iso,
                now_iso,
            )
        if len(self._seen_group_members) > 10000:
            self._seen_group_members.clear()
        self._seen_group_members.add(key)

    async def get_group_member_record(self, chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT user_id, full_name, username, first_seen_at, last_seen_at
                FROM group_members
                WHERE chat_id = ? AND user_id = ?
                """,
                chat_id,
                user_id,
            )
        if row is None:
            return None
        return {
            "user_id": int(row["user_id"]),
            "full_name": str(row["full_name"]),
            "username": row["username"],
            "first_seen_at": str(row.get("first_seen_at") or row["last_seen_at"] or ""),
            "last_seen_at": str(row["last_seen_at"] or ""),
        }

    async def get_group_user_stats(self, chat_id: int, user_id: int) -> Optional[Dict[str, int]]:
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT games_played, wins, kills
                FROM group_stats
                WHERE chat_id = ? AND user_id = ?
                """,
                chat_id,
                user_id,
            )
        if row is None:
            return None
        return {
            "games_played": int(row["games_played"]),
            "wins": int(row["wins"]),
            "kills": int(row["kills"]),
        }

    async def find_group_member(self, chat_id: int, ref: str) -> Optional[Tuple[int, str]]:
        """Find a group member by numeric user_id or @username."""
        clean = (ref or "").strip()
        if not clean:
            return None
        async with self._session() as s:
            if clean.isdigit():
                row = await s.fetchone(
                    "SELECT user_id, full_name FROM group_members WHERE chat_id = ? AND user_id = ?",
                    chat_id,
                    int(clean),
                )
            else:
                uname = clean.lstrip("@").lower()
                row = await s.fetchone(
                    "SELECT user_id, full_name FROM group_members WHERE chat_id = ? AND LOWER(COALESCE(username, '')) = ?",
                    chat_id,
                    uname,
                )
        if row is None:
            return None
        return int(row["user_id"]), str(row["full_name"])

    async def get_group_members(self, chat_id: int, limit: int = 100) -> List[Tuple[int, str]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT user_id, full_name
                FROM group_members
                WHERE chat_id = ?
                ORDER BY last_seen_at DESC
                LIMIT ?
                """,
                chat_id,
                limit,
            )
        return [(int(r["user_id"]), str(r["full_name"])) for r in rows]

    # ---------------- GROUP WARNS (.warn / .unwarn / .warns) ----------------

    async def add_warn(self, chat_id: int, user_id: int, reason: str = "") -> int:
        clean_reason = (reason or "").strip()[:160]
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_warns (chat_id, user_id, count, last_reason, updated_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    count = group_warns.count + 1,
                    last_reason = EXCLUDED.last_reason,
                    updated_at = EXCLUDED.updated_at
                """,
                chat_id,
                user_id,
                clean_reason,
                now_iso,
            )
            row = await s.fetchone(
                "SELECT count FROM group_warns WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        return int(row["count"]) if row else 1

    async def remove_warn(self, chat_id: int, user_id: int) -> int:
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT count FROM group_warns WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
            current = int(row["count"]) if row else 0
            new_count = max(0, current - 1)
            if row is not None:
                await s.execute(
                    "UPDATE group_warns SET count = ?, updated_at = ? WHERE chat_id = ? AND user_id = ?",
                    new_count,
                    now_iso,
                    chat_id,
                    user_id,
                )
        return new_count

    async def reset_warns(self, chat_id: int, user_id: int) -> None:
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            await s.execute(
                "UPDATE group_warns SET count = 0, last_reason = '', updated_at = ? WHERE chat_id = ? AND user_id = ?",
                now_iso,
                chat_id,
                user_id,
            )

    async def get_warns(self, chat_id: int, user_id: int) -> int:
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT count FROM group_warns WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        return int(row["count"]) if row else 0

    # ---------------- GROUP LEADERBOARD (/gtop) ----------------

    async def record_group_game_result(
        self,
        chat_id: int,
        user_id: int,
        full_name: str,
        *,
        won: bool,
        kills: int = 0,
    ) -> None:
        clean_name = (full_name or f"Player {user_id}").strip()[:64]
        win_inc = 1 if won else 0
        kill_inc = max(0, int(kills))
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_stats (chat_id, user_id, full_name, games_played, wins, kills)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    games_played = group_stats.games_played + 1,
                    wins = group_stats.wins + EXCLUDED.wins,
                    kills = group_stats.kills + EXCLUDED.kills
                """,
                chat_id,
                user_id,
                clean_name,
                win_inc,
                kill_inc,
            )

    async def get_group_leaderboard(self, chat_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT user_id, full_name, games_played, wins, kills
                FROM group_stats
                WHERE chat_id = ?
                ORDER BY wins DESC, games_played DESC, kills DESC
                LIMIT ?
                """,
                chat_id,
                limit,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "full_name": str(r["full_name"]),
                "games_played": int(r["games_played"]),
                "wins": int(r["wins"]),
                "kills": int(r["kills"]),
            }
            for r in rows
        ]

    # ---------------- GROUP MODERATORS (.moder / .unmoder / .moders) ----------------

    async def add_group_moder(
        self,
        chat_id: int,
        user_id: int,
        full_name: str,
        added_by: int = 0,
    ) -> None:
        clean_name = (full_name or f"User {user_id}").strip()[:64]
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_moderators (chat_id, user_id, full_name, added_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    added_by = EXCLUDED.added_by
                """,
                chat_id,
                user_id,
                clean_name,
                added_by,
                self._now_iso(),
            )
        cached = self._cache_group_moders.get(chat_id)
        if cached is not None:
            cached.add(user_id)

    async def remove_group_moder(self, chat_id: int, user_id: int) -> bool:
        async with self._session(write=True) as s:
            existing = await s.fetchone(
                "SELECT user_id FROM group_moderators WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
            if existing is None:
                return False
            await s.execute(
                "DELETE FROM group_moderators WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        cached = self._cache_group_moders.get(chat_id)
        if cached is not None:
            cached.discard(user_id)
        return True

    async def get_group_moder_ids(self, chat_id: int) -> set[int]:
        cached = self._cache_group_moders.get(chat_id)
        if cached is not None:
            return set(cached)
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT user_id FROM group_moderators WHERE chat_id = ?",
                chat_id,
            )
        ids = {int(r["user_id"]) for r in rows}
        if len(self._cache_group_moders) > 500:
            self._cache_group_moders.clear()
        self._cache_group_moders[chat_id] = ids
        return set(ids)

    async def is_group_moder(self, chat_id: int, user_id: int) -> bool:
        return user_id in await self.get_group_moder_ids(chat_id)

    async def list_group_moders(self, chat_id: int) -> List[Tuple[int, str]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT user_id, full_name
                FROM group_moderators
                WHERE chat_id = ?
                ORDER BY created_at ASC
                """,
                chat_id,
            )
        return [(int(r["user_id"]), str(r["full_name"])) for r in rows]

    # ---------------- GROUP MEMBER TAGS & GROUP RULES ----------------

    async def set_group_member_tag(self, chat_id: int, user_id: int, tag: str) -> None:
        clean = (tag or "").strip()[:16]
        async with self._session(write=True) as s:
            if not clean:
                await s.execute(
                    "DELETE FROM group_member_tags WHERE chat_id = ? AND user_id = ?",
                    chat_id,
                    user_id,
                )
            else:
                await s.execute(
                    """
                    INSERT INTO group_member_tags (chat_id, user_id, tag, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                        tag = EXCLUDED.tag,
                        updated_at = EXCLUDED.updated_at
                    """,
                    chat_id,
                    user_id,
                    clean,
                    self._now_iso(),
                )

    async def get_group_member_tag(self, chat_id: int, user_id: int) -> Optional[str]:
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT tag FROM group_member_tags WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        return str(row["tag"]) if row and row.get("tag") else None

    async def set_group_rules(self, chat_id: int, rules_text: str) -> None:
        clean = (rules_text or "").strip()[:3000]
        async with self._session(write=True) as s:
            if not clean:
                await s.execute("DELETE FROM group_rules WHERE chat_id = ?", chat_id)
            else:
                await s.execute(
                    """
                    INSERT INTO group_rules (chat_id, rules_text, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        rules_text = EXCLUDED.rules_text,
                        updated_at = EXCLUDED.updated_at
                    """,
                    chat_id,
                    clean,
                    self._now_iso(),
                )

    async def get_group_rules(self, chat_id: int) -> Optional[str]:
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT rules_text FROM group_rules WHERE chat_id = ?",
                chat_id,
            )
        return str(row["rules_text"]) if row and row.get("rules_text") else None

    # ---------------- GROUP ACTIVITY, KARMA, AFK & SAVED NOTES ----------------

    @staticmethod
    def _today_uz_key() -> str:
        return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5)).strftime("%Y-%m-%d")

    def queue_group_activity(self, chat_id: int, user_id: int, full_name: str) -> None:
        clean_name = (full_name or str(user_id)).strip()[:64]
        today = self._today_uz_key()
        key = (chat_id, user_id)
        prev = self._pending_activity.get(key)
        if prev is not None and prev[1] == today:
            self._pending_activity[key] = (clean_name, today, prev[2] + 1)
        else:
            self._pending_activity[key] = (clean_name, today, 1)

    async def flush_group_activity(self, *, force: bool = False) -> None:
        if not self._pending_activity:
            return
        now = time.monotonic()
        if not force and len(self._pending_activity) < 100 and (now - self._activity_last_flush) < 120.0:
            return
        batch = self._pending_activity
        self._pending_activity = {}
        self._activity_last_flush = now
        now_iso = self._now_iso()
        upsert_sql = """
            INSERT INTO group_activity (chat_id, user_id, full_name, total_messages, day_key, day_messages, karma, last_msg_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                full_name = EXCLUDED.full_name,
                total_messages = group_activity.total_messages + EXCLUDED.total_messages,
                day_messages = CASE
                    WHEN group_activity.day_key = EXCLUDED.day_key THEN group_activity.day_messages + EXCLUDED.day_messages
                    ELSE EXCLUDED.day_messages
                END,
                day_key = EXCLUDED.day_key,
                last_msg_at = EXCLUDED.last_msg_at
        """
        async with self._session(write=True) as s:
            rows_args = [
                (chat_id, user_id, clean_name, delta, today, delta, now_iso)
                for (chat_id, user_id), (clean_name, today, delta) in batch.items()
            ]
            await s.executemany(upsert_sql, rows_args)

    async def record_group_activity(self, chat_id: int, user_id: int, full_name: str) -> None:
        self.queue_group_activity(chat_id, user_id, full_name)
        await self.flush_group_activity(force=False)

    async def get_top_group_activity(
        self,
        chat_id: int,
        *,
        period: str = "total",
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        await self.flush_group_activity(force=True)
        async with self._session() as s:
            if period == "day":
                today = self._today_uz_key()
                rows = await s.fetchall(
                    """
                    SELECT user_id, full_name, day_messages AS cnt, total_messages, karma
                    FROM group_activity
                    WHERE chat_id = ? AND day_key = ? AND day_messages > 0
                    ORDER BY day_messages DESC, total_messages DESC
                    LIMIT ?
                    """,
                    chat_id,
                    today,
                    limit,
                )
            else:
                rows = await s.fetchall(
                    """
                    SELECT user_id, full_name, total_messages AS cnt, total_messages, karma
                    FROM group_activity
                    WHERE chat_id = ? AND total_messages > 0
                    ORDER BY total_messages DESC, karma DESC
                    LIMIT ?
                    """,
                    chat_id,
                    limit,
                )
        return [
            {
                "user_id": int(r["user_id"]),
                "full_name": str(r["full_name"]),
                "count": int(r["cnt"]),
                "total": int(r["total_messages"]),
                "karma": int(r["karma"]),
            }
            for r in rows
        ]

    async def add_group_karma(
        self,
        chat_id: int,
        user_id: int,
        full_name: str,
        delta: int = 1,
    ) -> int:
        clean_name = (full_name or str(user_id)).strip()[:64]
        today = self._today_uz_key()
        now_iso = self._now_iso()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_activity (chat_id, user_id, full_name, total_messages, day_key, day_messages, karma, last_msg_at)
                VALUES (?, ?, ?, 0, ?, 0, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    karma = group_activity.karma + EXCLUDED.karma
                """,
                chat_id,
                user_id,
                clean_name,
                today,
                delta,
                now_iso,
            )
            row = await s.fetchone(
                "SELECT karma FROM group_activity WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        return int(row["karma"]) if row else delta

    async def get_group_karma(self, chat_id: int, user_id: int) -> int:
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT karma FROM group_activity WHERE chat_id = ? AND user_id = ?",
                chat_id,
                user_id,
            )
        return int(row["karma"]) if row else 0

    async def get_top_group_karma(self, chat_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT user_id, full_name, karma, total_messages
                FROM group_activity
                WHERE chat_id = ? AND karma > 0
                ORDER BY karma DESC, total_messages DESC
                LIMIT ?
                """,
                chat_id,
                limit,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "full_name": str(r["full_name"]),
                "karma": int(r["karma"]),
                "messages": int(r["total_messages"]),
            }
            for r in rows
        ]

    async def set_user_afk(self, user_id: int, full_name: str, reason: str = "") -> int:
        clean_name = (full_name or str(user_id)).strip()[:64]
        clean_reason = (reason or "").strip()[:140]
        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO user_afk (user_id, full_name, reason, since_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    reason = EXCLUDED.reason,
                    since_ts = EXCLUDED.since_ts
                """,
                user_id,
                clean_name,
                clean_reason,
                now_ts,
            )
        if not hasattr(self, "_cache_afk"):
            self._cache_afk: Dict[int, Dict[str, Any]] = {}
            self._cache_afk_loaded = False
        self._cache_afk[user_id] = {"user_id": user_id, "full_name": clean_name, "reason": clean_reason, "since_ts": now_ts}
        return now_ts

    async def _ensure_afk_cache(self) -> Dict[int, Dict[str, Any]]:
        if not getattr(self, "_cache_afk_loaded", False):
            async with self._session() as s:
                rows = await s.fetchall("SELECT user_id, full_name, reason, since_ts FROM user_afk")
            self._cache_afk = {
                int(r["user_id"]): {
                    "user_id": int(r["user_id"]),
                    "full_name": str(r["full_name"]),
                    "reason": str(r["reason"] or ""),
                    "since_ts": int(r["since_ts"]),
                }
                for r in rows
            }
            self._cache_afk_loaded = True
        return self._cache_afk

    async def has_any_afk_users(self) -> bool:
        cache = await self._ensure_afk_cache()
        return bool(cache)

    async def get_user_afk(self, user_id: int) -> Optional[Dict[str, Any]]:
        cache = await self._ensure_afk_cache()
        return cache.get(user_id)

    async def clear_user_afk(self, user_id: int) -> Optional[Dict[str, Any]]:
        cache = await self._ensure_afk_cache()
        prev = cache.pop(user_id, None)
        if prev is None:
            return None
        async with self._session(write=True) as s:
            await s.execute("DELETE FROM user_afk WHERE user_id = ?", user_id)
        return prev

    async def save_group_note(self, chat_id: int, key: str, content: str, updated_by: int = 0) -> str:
        clean_key = re.sub(r"[^a-zA-Z0-9_'\-]", "", (key or "").strip().lstrip("#").lower())[:32]
        clean_content = (content or "").strip()[:3000]
        if not clean_key or not clean_content:
            return ""
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_notes (chat_id, note_key, content, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, note_key) DO UPDATE SET
                    content = EXCLUDED.content,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                """,
                chat_id,
                clean_key,
                clean_content,
                updated_by,
                self._now_iso(),
            )
        return clean_key

    async def get_group_note(self, chat_id: int, key: str) -> Optional[str]:
        clean_key = (key or "").strip().lstrip("#").lower()
        if not clean_key:
            return None
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT content FROM group_notes WHERE chat_id = ? AND note_key = ?",
                chat_id,
                clean_key,
            )
        return str(row["content"]) if row and row.get("content") else None

    async def delete_group_note(self, chat_id: int, key: str) -> bool:
        clean_key = (key or "").strip().lstrip("#").lower()
        if not clean_key:
            return False
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT note_key FROM group_notes WHERE chat_id = ? AND note_key = ?",
                chat_id,
                clean_key,
            )
            if row is None:
                return False
            await s.execute(
                "DELETE FROM group_notes WHERE chat_id = ? AND note_key = ?",
                chat_id,
                clean_key,
            )
        return True

    async def list_group_notes(self, chat_id: int) -> List[str]:
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT note_key FROM group_notes WHERE chat_id = ? ORDER BY note_key ASC",
                chat_id,
            )
        return [str(r["note_key"]) for r in rows]

    async def save_whisper(
        self,
        token: str,
        sender_id: int,
        sender_name: str,
        targets: List[str],
        secret_text: str,
    ) -> None:
        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        targets_str = ",".join(t.strip().lstrip("@").lower() for t in targets if t.strip())
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO whispers (token, sender_id, sender_name, targets, secret_text, created_ts)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    targets = EXCLUDED.targets,
                    secret_text = EXCLUDED.secret_text,
                    created_ts = EXCLUDED.created_ts
                """,
                token,
                sender_id,
                (sender_name or str(sender_id))[:48],
                targets_str,
                secret_text[:190],
                now_ts,
            )
            if random.random() < 0.05:
                cutoff = now_ts - (7 * 86400)
                await s.execute("DELETE FROM whispers WHERE created_ts < ?", cutoff)

    async def get_whisper(self, token: str) -> Optional[Dict[str, Any]]:
        async with self._session() as s:
            row = await s.fetchone(
                "SELECT token, sender_id, sender_name, targets, secret_text, created_ts FROM whispers WHERE token = ?",
                token,
            )
        if row is None:
            return None
        targets_list = [t for t in str(row["targets"] or "").split(",") if t]
        return {
            "token": str(row["token"]),
            "sender_id": int(row["sender_id"]),
            "sender_name": str(row["sender_name"]),
            "targets": targets_list,
            "secret_text": str(row["secret_text"]),
            "created_ts": int(row["created_ts"]),
        }

    # ---------------- CLANS / MAFIA FAMILIES (/clan, /clantop) ----------------

    async def create_clan(
        self,
        leader_id: int,
        tag: str,
        name: str,
    ) -> Tuple[bool, str]:
        clean_tag = "".join(ch for ch in (tag or "").strip().upper() if ch.isalnum())
        clean_name = " ".join((name or "").strip().split())
        if len(clean_tag) < 2 or len(clean_tag) > 5:
            return False, "❌ Klan tegi 2–5 ta harf yoki raqamdan iborat bo'lishi kerak (masalan: <code>XON</code>)."
        if len(clean_name) < 3 or len(clean_name) > 24:
            return False, "❌ Klan nomi 3–24 belgidan iborat bo'lishi kerak."

        clan_coin, clan_olmos = await self.get_clan_create_price_pair()
        async with self._session(write=True) as s:
            already = await s.fetchone(
                "SELECT clan_id FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if already is not None:
                return False, "❌ Siz allaqachon boshqa klandasiz. Avval <code>/clan leave</code> bilan chiqing."

            user = await s.fetchone("SELECT xon_coin, olmos FROM users WHERE user_id = ?", leader_id)
            if user is None:
                return False, "❌ Profil topilmadi. Avval /start bosing."
            if int(user["xon_coin"]) < clan_coin:
                return (
                    False,
                    f"❌ Klan ochish narxi: <b>{clan_coin:,} 💵 Xon Coin</b>. Hisobingizda yetarli mablag' yo'q.",
                )
            if int(user["olmos"]) < clan_olmos:
                return (
                    False,
                    f"❌ Klan ochish narxi: <b>{clan_olmos:,} 💎 Olmos</b>. Hisobingizda yetarli Olmos yo'q.",
                )

            dup = await s.fetchone(
                "SELECT id FROM clans WHERE LOWER(tag) = ? OR LOWER(name) = ?",
                clean_tag.lower(),
                clean_name.lower(),
            )
            if dup is not None:
                return False, "❌ Bunday teg yoki nomli klan allaqachon mavjud."

            now_iso = self._now_iso()
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ? WHERE user_id = ?",
                clan_coin,
                clan_olmos,
                leader_id,
            )
            await self._log_tx(s, leader_id, "xon_coin", -clan_coin, f"create_clan:{clean_tag}")
            await self._log_tx(s, leader_id, "olmos", -clan_olmos, f"create_clan:{clean_tag}")
            await s.execute(
                """
                INSERT INTO clans (name, tag, leader_id, score, wins, games_played, created_at)
                VALUES (?, ?, ?, 0, 0, 0, ?)
                """,
                clean_name,
                clean_tag,
                leader_id,
                now_iso,
            )
            clan_row = await s.fetchone("SELECT id FROM clans WHERE tag = ?", clean_tag)
            assert clan_row is not None
            await s.execute(
                "INSERT INTO clan_members (user_id, clan_id, role, joined_at) VALUES (?, ?, 'leader', ?)",
                leader_id,
                int(clan_row["id"]),
                now_iso,
            )
        return True, f"🏰 Klan yaratildi: <b>[{clean_tag}] {clean_name}</b>!"

    async def join_clan(self, user_id: int, tag: str) -> Tuple[bool, str]:
        clean_tag = (tag or "").strip().upper().strip("[]")
        if not clean_tag:
            return False, "❌ Klan tegini kiriting. Masalan: <code>/clan join XON</code>"

        async with self._session(write=True) as s:
            already = await s.fetchone(
                "SELECT clan_id FROM clan_members WHERE user_id = ?",
                user_id,
            )
            if already is not None:
                return False, "❌ Siz allaqachon klandasiz. Avval <code>/clan leave</code> bilan chiqing."

            clan = await s.fetchone(
                "SELECT id, name, tag, level, is_open FROM clans WHERE UPPER(tag) = ?",
                clean_tag,
            )
            if clan is None:
                return False, f"❌ <code>[{clean_tag}]</code> tegli klan topilmadi."

            max_mem = clan_max_members_for_level(int(clan.get("level", 1) or 1))
            cnt_row = await s.fetchone(
                "SELECT COUNT(*) AS cnt FROM clan_members WHERE clan_id = ?",
                int(clan["id"]),
            )
            if cnt_row and int(cnt_row["cnt"]) >= max_mem:
                return False, f"❌ <b>[{clan['tag']}] {clan['name']}</b> klani to'lgan ({max_mem}/{max_mem})."

            if not bool(int(clan.get("is_open", 1))):
                urow = await s.fetchone("SELECT full_name FROM users WHERE user_id = ?", user_id)
                uname = str(urow["full_name"]) if urow else f"User {user_id}"
                await s.execute(
                    """
                    INSERT INTO clan_requests (clan_id, user_id, full_name, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(clan_id, user_id) DO UPDATE SET
                        full_name = EXCLUDED.full_name,
                        created_at = EXCLUDED.created_at
                    """,
                    int(clan["id"]),
                    user_id,
                    uname,
                    self._now_iso(),
                )
                return (
                    True,
                    f"📨 <b>[{clan['tag']}] {clan['name']}</b> yopiq klan! "
                    "Qo'shilish arizangiz klan sardoriga yuborildi.",
                )

            await s.execute(
                "INSERT INTO clan_members (user_id, clan_id, role, joined_at) VALUES (?, ?, 'member', ?)",
                user_id,
                int(clan["id"]),
                self._now_iso(),
            )
        return True, f"🏰 <b>[{clan['tag']}] {clan['name']}</b> klaniga qo'shildingiz!"

    async def leave_clan(self, user_id: int) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            mem = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                user_id,
            )
            if mem is None:
                return False, "❌ Siz hozir hech qaysi klanda emassiz."

            clan_id = int(mem["clan_id"])
            clan = await s.fetchone("SELECT name, tag FROM clans WHERE id = ?", clan_id)
            clan_label = f"[{clan['tag']}] {clan['name']}" if clan else "Klan"

            await s.execute("DELETE FROM clan_members WHERE user_id = ?", user_id)

            remaining = await s.fetchall(
                "SELECT user_id FROM clan_members WHERE clan_id = ? ORDER BY joined_at ASC",
                clan_id,
            )
            if not remaining:
                await s.execute("DELETE FROM clans WHERE id = ?", clan_id)
                return True, f"🗑️ <b>{clan_label}</b> klani barcha a'zolar chiqqani uchun tarqatildi."

            if str(mem["role"]) == "leader":
                new_leader_id = int(remaining[0]["user_id"])
                await s.execute(
                    "UPDATE clan_members SET role = 'leader' WHERE user_id = ?",
                    new_leader_id,
                )
                await s.execute(
                    "UPDATE clans SET leader_id = ? WHERE id = ?",
                    new_leader_id,
                    clan_id,
                )
        return True, f"🚪 <b>{clan_label}</b> klanidan chiqdingiz."

    async def kick_clan_member(self, leader_id: int, target_id: int) -> Tuple[bool, str]:
        if leader_id == target_id:
            return False, "❌ O'zingizni chiqarib yubora olmaysiz (<code>/clan leave</code> ishlating)."
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori a'zolarni chiqara oladi."

            target = await s.fetchone(
                "SELECT clan_id FROM clan_members WHERE user_id = ?",
                target_id,
            )
            if target is None or int(target["clan_id"]) != int(lead["clan_id"]):
                return False, "❌ Bu foydalanuvchi sizning klaningizda emas."

            await s.execute("DELETE FROM clan_members WHERE user_id = ?", target_id)
        return True, "✅ A'zo klandan chiqarildi."

    async def get_user_clan(self, user_id: int) -> Optional[ClanInfo]:
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT c.id, c.name, c.tag, c.leader_id, c.score, c.wins, c.games_played, c.created_at,
                       c.level, c.xp, c.treasury_coin, c.treasury_olmos, c.is_open,
                       (SELECT COUNT(*) FROM clan_members cm2 WHERE cm2.clan_id = c.id) AS member_count
                FROM clan_members cm
                JOIN clans c ON c.id = cm.clan_id
                WHERE cm.user_id = ?
                """,
                user_id,
            )
        if row is None:
            return None
        return ClanInfo(
            id=int(row["id"]),
            name=str(row["name"]),
            tag=str(row["tag"]),
            leader_id=int(row["leader_id"]),
            score=int(row["score"]),
            wins=int(row["wins"]),
            games_played=int(row["games_played"]),
            member_count=int(row["member_count"]),
            created_at=str(row["created_at"]),
            level=max(1, int(row.get("level", 1) or 1)),
            xp=max(0, int(row.get("xp", 0) or 0)),
            treasury_coin=max(0, int(row.get("treasury_coin", 0) or 0)),
            treasury_olmos=max(0, int(row.get("treasury_olmos", 0) or 0)),
            is_open=bool(int(row.get("is_open", 1))),
        )

    async def get_clan_members(self, clan_id: int) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT cm.user_id, cm.role, COALESCE(u.full_name, 'Player') AS full_name,
                       COALESCE(u.wins, 0) AS wins
                FROM clan_members cm
                LEFT JOIN users u ON u.user_id = cm.user_id
                WHERE cm.clan_id = ?
                ORDER BY CASE WHEN cm.role = 'leader' THEN 0 ELSE 1 END, COALESCE(u.wins, 0) DESC
                """,
                clan_id,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "role": str(r["role"]),
                "full_name": str(r["full_name"]),
                "wins": int(r["wins"]),
            }
            for r in rows
        ]

    async def get_clan_leaderboard(self, limit: int = 10) -> List[ClanInfo]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT c.id, c.name, c.tag, c.leader_id, c.score, c.wins, c.games_played, c.created_at,
                       c.level, c.xp, c.treasury_coin, c.treasury_olmos, c.is_open,
                       (SELECT COUNT(*) FROM clan_members cm WHERE cm.clan_id = c.id) AS member_count
                FROM clans c
                ORDER BY c.score DESC, c.wins DESC, c.games_played DESC
                LIMIT ?
                """,
                limit,
            )
        return [
            ClanInfo(
                id=int(r["id"]),
                name=str(r["name"]),
                tag=str(r["tag"]),
                leader_id=int(r["leader_id"]),
                score=int(r["score"]),
                wins=int(r["wins"]),
                games_played=int(r["games_played"]),
                member_count=int(r["member_count"]),
                created_at=str(r["created_at"]),
                level=max(1, int(r.get("level", 1) or 1)),
                xp=max(0, int(r.get("xp", 0) or 0)),
                treasury_coin=max(0, int(r.get("treasury_coin", 0) or 0)),
                treasury_olmos=max(0, int(r.get("treasury_olmos", 0) or 0)),
                is_open=bool(int(r.get("is_open", 1))),
            )
            for r in rows
        ]

    @staticmethod
    def _apply_clan_xp(level: int, xp: int, xp_gain: int) -> Tuple[int, int]:
        cur_lvl = max(1, min(level, CLAN_MAX_LEVEL))
        if cur_lvl >= CLAN_MAX_LEVEL:
            return CLAN_MAX_LEVEL, 0
        cur_xp = max(0, xp) + max(0, xp_gain)
        while cur_lvl < CLAN_MAX_LEVEL:
            req = clan_xp_for_next_level(cur_lvl)
            if req is None or cur_xp < req:
                break
            cur_xp -= req
            cur_lvl += 1
        if cur_lvl >= CLAN_MAX_LEVEL:
            return CLAN_MAX_LEVEL, 0
        return cur_lvl, cur_xp

    async def record_clan_game_result(
        self,
        user_id: int,
        *,
        won: bool,
        kills: int = 0,
    ) -> None:
        score_delta = (10 if won else 2) + max(0, int(kills)) * 3
        xp_delta = (25 if won else 8) + max(0, int(kills)) * 5
        win_inc = 1 if won else 0
        async with self._session(write=True) as s:
            mem = await s.fetchone(
                "SELECT clan_id FROM clan_members WHERE user_id = ?",
                user_id,
            )
            if mem is None:
                return
            cid = int(mem["clan_id"])
            crow = await s.fetchone("SELECT level, xp FROM clans WHERE id = ?", cid)
            new_lvl, new_xp = self._apply_clan_xp(
                int(crow["level"]) if crow else 1,
                int(crow["xp"]) if crow else 0,
                xp_delta,
            )
            await s.execute(
                """
                UPDATE clans
                SET score = score + ?, wins = wins + ?, games_played = games_played + 1,
                    level = ?, xp = ?
                WHERE id = ?
                """,
                score_delta,
                win_inc,
                new_lvl,
                new_xp,
                cid,
            )

    async def set_clan_open(self, leader_id: int, is_open: bool) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori klan holatini o'zgartira oladi."
            await s.execute(
                "UPDATE clans SET is_open = ? WHERE id = ?",
                1 if is_open else 0,
                int(lead["clan_id"]),
            )
        return True, (
            "🔓 Klan <b>Ochiq</b> qilindi — hamma darhol qo'shila oladi."
            if is_open
            else "🔒 Klan <b>Yopiq (Ariza bilan)</b> qilindi — qo'shilish uchun sardor tasdig'i kerak."
        )

    async def list_clan_requests(self, clan_id: int) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT user_id, full_name, created_at
                FROM clan_requests
                WHERE clan_id = ?
                ORDER BY created_at ASC
                """,
                clan_id,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "full_name": str(r["full_name"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    async def approve_clan_request(self, leader_id: int, target_id: int) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori arizalarni tasdiqlay oladi."
            cid = int(lead["clan_id"])
            req = await s.fetchone(
                "SELECT user_id, full_name FROM clan_requests WHERE clan_id = ? AND user_id = ?",
                cid,
                target_id,
            )
            if req is None:
                return False, "❌ Ariza topilmadi."
            already = await s.fetchone("SELECT clan_id FROM clan_members WHERE user_id = ?", target_id)
            if already is not None:
                await s.execute("DELETE FROM clan_requests WHERE clan_id = ? AND user_id = ?", cid, target_id)
                return False, "⚠️ Bu o'yinchi allaqachon boshqa klanga kirib bo'lgan."
            clan = await s.fetchone("SELECT level, name, tag FROM clans WHERE id = ?", cid)
            max_mem = clan_max_members_for_level(int(clan["level"]) if clan else 1)
            cnt_row = await s.fetchone("SELECT COUNT(*) AS cnt FROM clan_members WHERE clan_id = ?", cid)
            if cnt_row and int(cnt_row["cnt"]) >= max_mem:
                return False, f"❌ Klan to'lgan ({max_mem}/{max_mem})."
            await s.execute(
                "INSERT INTO clan_members (user_id, clan_id, role, joined_at) VALUES (?, ?, 'member', ?)",
                target_id,
                cid,
                self._now_iso(),
            )
            await s.execute("DELETE FROM clan_requests WHERE user_id = ?", target_id)
            return True, f"✅ <b>{req['full_name']}</b> klanga qabul qilindi!"

    async def reject_clan_request(self, leader_id: int, target_id: int) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori arizalarni rad eta oladi."
            await s.execute(
                "DELETE FROM clan_requests WHERE clan_id = ? AND user_id = ?",
                int(lead["clan_id"]),
                target_id,
            )
        return True, "❌ Ariza rad etildi."

    async def deposit_clan_treasury(
        self,
        user_id: int,
        currency: str,
        amount: int,
    ) -> Tuple[bool, str]:
        if currency not in ("xon_coin", "olmos") or amount <= 0:
            return False, "❌ Noto'g'ri valyuta yoki miqdor."
        async with self._session(write=True) as s:
            mem = await s.fetchone("SELECT clan_id FROM clan_members WHERE user_id = ?", user_id)
            if mem is None:
                return False, "❌ Siz hech qaysi klanda emassiz."
            cid = int(mem["clan_id"])
            urow = await s.fetchone("SELECT xon_coin, olmos FROM users WHERE user_id = ?", user_id)
            if urow is None or int(urow[currency]) < amount:
                lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                return False, f"❌ Hisobingizda yetarli {lbl} yo'q."
            if currency == "xon_coin":
                await s.execute("UPDATE users SET xon_coin = xon_coin - ? WHERE user_id = ?", amount, user_id)
                await s.execute("UPDATE clans SET treasury_coin = treasury_coin + ? WHERE id = ?", amount, cid)
            else:
                await s.execute("UPDATE users SET olmos = olmos - ? WHERE user_id = ?", amount, user_id)
                await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos + ? WHERE id = ?", amount, cid)
            await self._log_tx(s, user_id, currency, -amount, f"clan_deposit:{cid}")
        lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
        return True, f"✅ Klan xazinasiga <b>{amount:,} {lbl}</b> qo'shildi!"

    async def payout_clan_treasury(
        self,
        leader_id: int,
        target_id: int,
        currency: str,
        amount: int,
    ) -> Tuple[bool, str]:
        if currency not in ("xon_coin", "olmos") or amount <= 0:
            return False, "❌ Noto'g'ri valyuta yoki miqdor."
        async with self._session(write=True) as s:
            lead = await s.fetchone("SELECT clan_id, role FROM clan_members WHERE user_id = ?", leader_id)
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori xazinadan mukofot bera oladi."
            cid = int(lead["clan_id"])
            tmem = await s.fetchone(
                "SELECT user_id FROM clan_members WHERE clan_id = ? AND user_id = ?",
                cid,
                target_id,
            )
            if tmem is None:
                return False, "❌ Bu o'yinchi sizning klaningizda emas."
            crow = await s.fetchone("SELECT treasury_coin, treasury_olmos FROM clans WHERE id = ?", cid)
            col = "treasury_coin" if currency == "xon_coin" else "treasury_olmos"
            if crow is None or int(crow[col]) < amount:
                lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                return False, f"❌ Klan xazinasida yetarli {lbl} yo'q."
            if currency == "xon_coin":
                await s.execute("UPDATE clans SET treasury_coin = treasury_coin - ? WHERE id = ?", amount, cid)
                await s.execute("UPDATE users SET xon_coin = xon_coin + ? WHERE user_id = ?", amount, target_id)
            else:
                await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos - ? WHERE id = ?", amount, cid)
                await s.execute("UPDATE users SET olmos = olmos + ? WHERE user_id = ?", amount, target_id)
            await self._log_tx(s, target_id, currency, amount, f"clan_payout:{cid}")
        lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
        return True, f"✅ Klan xazinasidan <b>{amount:,} {lbl}</b> mukofot berildi!"

    # ---------------- ADMIN CONFIGURABLE CUSTOM PRICES ----------------

    async def _load_custom_prices(self) -> Dict[str, Any]:
        if self._cache_custom_prices is not None:
            return self._cache_custom_prices
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "custom_prices")
        data: Dict[str, Any] = {}
        if row and row["value"]:
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, dict):
                    data = parsed
            except (ValueError, TypeError):
                pass
        self._cache_custom_prices = data
        return data

    async def _save_custom_prices(self, data: Dict[str, Any]) -> None:
        payload = json.dumps(data)
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "custom_prices",
                payload,
            )
        self._cache_custom_prices = data

    async def get_hero_price(self, hero_id: str) -> Tuple[int, int]:
        hero = get_hero(hero_id)
        if hero is None:
            return 0, 0
        data = await self._load_custom_prices()
        override = (data.get("heroes") or {}).get(hero_id)
        if isinstance(override, list) and len(override) == 2:
            return max(0, int(override[0])), max(0, int(override[1]))
        return hero.price_coin, hero.price_olmos

    async def get_all_hero_prices(self) -> Dict[str, Tuple[int, int]]:
        from bot.models.heroes import list_heroes

        data = await self._load_custom_prices()
        ov = data.get("heroes") or {}
        result: Dict[str, Tuple[int, int]] = {}
        for h in list_heroes():
            entry = ov.get(h.id)
            if isinstance(entry, list) and len(entry) == 2:
                result[h.id] = (max(0, int(entry[0])), max(0, int(entry[1])))
            else:
                result[h.id] = (h.price_coin, h.price_olmos)
        return result

    async def set_hero_price(self, hero_id: str, *, coin: int = 0, olmos: int = 0) -> Tuple[int, int]:
        if get_hero(hero_id) is None:
            raise ValueError("Geroy topilmadi.")
        c, o = max(0, int(coin)), max(0, int(olmos))
        if c == 0 and o == 0:
            raise ValueError("Narx 0 dan katta bo'lishi kerak.")
        data = dict(await self._load_custom_prices())
        heroes_map = dict(data.get("heroes") or {})
        heroes_map[hero_id] = [c, o]
        data["heroes"] = heroes_map
        await self._save_custom_prices(data)
        return c, o

    async def get_item_price(self, item_id: str) -> Tuple[int, int]:
        item = get_item(item_id)
        if item is None:
            return 0, 0
        data = await self._load_custom_prices()
        override = (data.get("items") or {}).get(item_id)
        if isinstance(override, list) and len(override) == 2:
            return max(0, int(override[0])), max(0, int(override[1]))
        return item.price_coin, item.price_olmos

    async def get_all_item_prices(self) -> Dict[str, Tuple[int, int]]:
        from bot.models.items import list_items

        data = await self._load_custom_prices()
        ov = data.get("items") or {}
        result: Dict[str, Tuple[int, int]] = {}
        for it in list_items():
            entry = ov.get(it.id)
            if isinstance(entry, list) and len(entry) == 2:
                result[it.id] = (max(0, int(entry[0])), max(0, int(entry[1])))
            else:
                result[it.id] = (it.price_coin, it.price_olmos)
        return result

    async def set_item_price(self, item_id: str, *, coin: int = 0, olmos: int = 0) -> Tuple[int, int]:
        if get_item(item_id) is None:
            raise ValueError("Buyum topilmadi.")
        c, o = max(0, int(coin)), max(0, int(olmos))
        if c == 0 and o == 0:
            raise ValueError("Narx 0 dan katta bo'lishi kerak.")
        data = dict(await self._load_custom_prices())
        items_map = dict(data.get("items") or {})
        items_map[item_id] = [c, o]
        data["items"] = items_map
        await self._save_custom_prices(data)
        return c, o

    async def get_case_prices(self) -> Tuple[int, int]:
        data = await self._load_custom_prices()
        normal_c = int(data.get("case_normal_coin", NORMAL_CASE_PRICE_COIN))
        olmos_c = int(data.get("case_olmos", OLMOS_CASE_PRICE_OLMOS))
        return max(1, normal_c), max(1, olmos_c)

    async def set_case_prices(
        self,
        *,
        normal_coin: Optional[int] = None,
        olmos_case: Optional[int] = None,
    ) -> Tuple[int, int]:
        cur_n, cur_o = await self.get_case_prices()
        new_n = max(1, int(normal_coin)) if normal_coin is not None else cur_n
        new_o = max(1, int(olmos_case)) if olmos_case is not None else cur_o
        data = dict(await self._load_custom_prices())
        data["case_normal_coin"] = new_n
        data["case_olmos"] = new_o
        await self._save_custom_prices(data)
        return new_n, new_o

    async def get_clan_create_price_pair(self) -> Tuple[int, int]:
        """Return (coin, olmos) required to create a clan. Option B default: (0, 15 Olmos)."""
        data = await self._load_custom_prices()
        pair = data.get("clan_create_pair")
        if isinstance(pair, list) and len(pair) == 2:
            return max(0, int(pair[0])), max(0, int(pair[1]))
        if "clan_create_coin" in data:
            return max(1, int(data["clan_create_coin"])), 0
        return CLAN_CREATE_PRICE_COIN, CLAN_CREATE_PRICE_OLMOS

    async def get_clan_create_price(self) -> int:
        c, o = await self.get_clan_create_price_pair()
        return c if c > 0 else o

    async def set_clan_create_price(self, coin: int = 0, *, olmos: int = 0) -> int:
        c, o = max(0, int(coin)), max(0, int(olmos))
        if c == 0 and o == 0:
            raise ValueError("Narx 0 dan katta bo'lishi kerak.")
        data = dict(await self._load_custom_prices())
        data["clan_create_pair"] = [c, o]
        if c > 0 and o == 0:
            data["clan_create_coin"] = c
        else:
            data.pop("clan_create_coin", None)
        await self._save_custom_prices(data)
        return c if c > 0 else o

    async def reset_all_custom_prices(self) -> None:
        await self._save_custom_prices({})

    # ---------------- PAIRS (/para, /mypara, /unpara) ----------------

    async def get_user_pair(self, user_id: int) -> Optional[Tuple[int, str, str]]:
        """Return (partner_id, partner_full_name, created_at) or None."""
        async with self._session() as s:
            row = await s.fetchone(
                """
                SELECT user1_id, user2_id, created_at
                FROM user_pairs
                WHERE user1_id = ? OR user2_id = ?
                """,
                user_id,
                user_id,
            )
            if row is None:
                return None
            u1, u2 = int(row["user1_id"]), int(row["user2_id"])
            partner_id = u2 if u1 == user_id else u1
            urow = await s.fetchone("SELECT full_name FROM users WHERE user_id = ?", partner_id)
            partner_name = str(urow["full_name"]) if urow else f"User {partner_id}"
            return partner_id, partner_name, str(row["created_at"])

    async def create_pair(self, user_a: int, user_b: int) -> Tuple[bool, str]:
        if user_a == user_b:
            return False, "❌ O'zingiz bilan para bo'la olmaysiz."
        u1, u2 = (user_a, user_b) if user_a < user_b else (user_b, user_a)
        async with self._session(write=True) as s:
            ex = await s.fetchone(
                """
                SELECT user1_id, user2_id FROM user_pairs
                WHERE user1_id IN (?, ?) OR user2_id IN (?, ?)
                """,
                u1,
                u2,
                u1,
                u2,
            )
            if ex is not None:
                return False, "❌ Foydalanuvchilardan birida allaqachon para bor!"
            await s.execute(
                "INSERT INTO user_pairs (user1_id, user2_id, created_at) VALUES (?, ?, ?)",
                u1,
                u2,
                self._now_iso(),
            )
        return True, "💍 Para muvaffaqiyatli yaratildi!"

    async def remove_pair(self, user_id: int) -> Tuple[bool, Optional[int], str]:
        """Break up user's pair. Returns (removed, partner_id, partner_name)."""
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT user1_id, user2_id FROM user_pairs WHERE user1_id = ? OR user2_id = ?",
                user_id,
                user_id,
            )
            if row is None:
                return False, None, ""
            u1, u2 = int(row["user1_id"]), int(row["user2_id"])
            partner_id = u2 if u1 == user_id else u1
            urow = await s.fetchone("SELECT full_name FROM users WHERE user_id = ?", partner_id)
            partner_name = str(urow["full_name"]) if urow else f"User {partner_id}"
            await s.execute(
                "DELETE FROM user_pairs WHERE user1_id = ? AND user2_id = ?",
                u1,
                u2,
            )
        return True, partner_id, partner_name

    async def get_pairs_for_users(self, user_ids: List[int]) -> List[Tuple[int, int]]:
        """Return all active (u1, u2) pairs where BOTH users are in user_ids (indexed query)."""
        unique_ids = sorted({int(uid) for uid in user_ids})
        if len(unique_ids) < 2:
            return []
        placeholders = ", ".join("?" for _ in unique_ids)
        sql = (
            f"SELECT user1_id, user2_id FROM user_pairs "
            f"WHERE user1_id IN ({placeholders}) AND user2_id IN ({placeholders})"
        )
        async with self._session() as s:
            rows = await s.fetchall(sql, *unique_ids, *unique_ids)
        return [(int(r["user1_id"]), int(r["user2_id"])) for r in rows]

    async def finish_game_batch(
        self,
        chat_id: int,
        player_results: List[Dict[str, Any]],
        *,
        rating_out: Optional[Dict[int, Tuple[int, int, Optional[League]]]] = None,
    ) -> Tuple[
        Dict[int, Tuple[int, int]],
        List[Tuple[int, int, int, str]],
        Dict[int, Tuple[int, int, int, Optional[int], bool]],
    ]:
        """Atomically persist ALL players' game results, group stats, clan scores/wars, role stats, ELO/leagues, referrals, and Hero XP."""
        if not player_results:
            return {}, [], {}

        balances: Dict[int, Tuple[int, int]] = {}
        ref_notifications: List[Tuple[int, int, int, str]] = []
        hero_xp_map: Dict[int, Tuple[int, int, int, Optional[int], bool]] = {}
        league_order = {lg.id: idx for idx, lg in enumerate(LEAGUES)}
        now_iso = self._now_iso()

        async with self._session(write=True) as s:
            for item in player_results:
                uid = int(item["user_id"])
                full_name = str(item.get("full_name") or f"Player {uid}").strip()[:64]
                won = bool(item["won"])
                kills = max(0, int(item.get("kills", 0)))
                dmg_dealt = int(item.get("damage_dealt", 0))
                dmg_blocked = int(item.get("damage_blocked", 0))
                reward_coin = int(item.get("reward_coin", 0))
                reward_olmos = int(item.get("reward_olmos", 0))
                role_id_val = str(item.get("role_id") or "").strip()
                win_inc = 1 if won else 0

                # 1. Update user stats & rewards
                await s.execute(
                    """
                    UPDATE users
                    SET games_played = games_played + 1,
                        wins = wins + ?,
                        kills = kills + ?,
                        total_damage_dealt = total_damage_dealt + ?,
                        total_damage_blocked = total_damage_blocked + ?,
                        xon_coin = xon_coin + ?,
                        olmos = olmos + ?
                    WHERE user_id = ?
                    """,
                    win_inc,
                    kills,
                    dmg_dealt,
                    dmg_blocked,
                    reward_coin,
                    reward_olmos,
                    uid,
                )
                reason = "game_win" if won else "game_participation"
                await self._log_tx(s, uid, "xon_coin", reward_coin, reason)
                await self._log_tx(s, uid, "olmos", reward_olmos, reason)

                # 1b. Update ELO rating & League progression (1-time promotion bonus per league)
                urow = await s.fetchone(
                    "SELECT xon_coin, olmos, games_played, referred_by, referral_rewarded, referral_milestone, rating, highest_league FROM users WHERE user_id = ?",
                    uid,
                )
                if urow is not None:
                    cur_rating = int(urow.get("rating", DEFAULT_RATING) or DEFAULT_RATING)
                    delta_r = calculate_rating_delta(won=won, kills=kills)
                    new_rating = max(MIN_RATING, cur_rating + delta_r)
                    actual_delta = new_rating - cur_rating
                    new_league = get_league_for_rating(new_rating)
                    highest_id = str(urow.get("highest_league") or "bronze")
                    promoted_league: Optional[League] = None
                    bonus_coin = 0
                    bonus_olmos = 0
                    if league_order.get(new_league.id, 0) > league_order.get(highest_id, 0):
                        promoted_league = new_league
                        highest_id = new_league.id
                        bonus_coin = new_league.promo_coin
                        bonus_olmos = new_league.promo_olmos
                        await s.execute(
                            "UPDATE users SET rating = ?, highest_league = ?, xon_coin = xon_coin + ?, olmos = olmos + ? WHERE user_id = ?",
                            new_rating,
                            highest_id,
                            bonus_coin,
                            bonus_olmos,
                            uid,
                        )
                        await self._log_tx(s, uid, "xon_coin", bonus_coin, f"league_up:{new_league.id}")
                        await self._log_tx(s, uid, "olmos", bonus_olmos, f"league_up:{new_league.id}")
                    else:
                        await s.execute(
                            "UPDATE users SET rating = ? WHERE user_id = ?",
                            new_rating,
                            uid,
                        )
                    if rating_out is not None:
                        rating_out[uid] = (new_rating, actual_delta, promoted_league)

                    balances[uid] = (
                        int(urow["xon_coin"]) + bonus_coin,
                        int(urow["olmos"]) + bonus_olmos,
                    )
                    if urow["referred_by"] is not None and int(urow["referral_rewarded"]) == 0:
                        ref_id = int(urow["referred_by"])
                        ref_exists = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", ref_id)
                        if ref_exists is not None:
                            await s.execute(
                                "UPDATE users SET referral_rewarded = 1 WHERE user_id = ?",
                                uid,
                            )
                            await s.execute(
                                "UPDATE users SET xon_coin = xon_coin + ?, olmos = olmos + ? WHERE user_id = ?",
                                REFERRAL_REWARD_COIN,
                                REFERRAL_REWARD_OLMOS,
                                ref_id,
                            )
                            await self._log_tx(s, ref_id, "xon_coin", REFERRAL_REWARD_COIN, f"referral:{uid}")
                            await self._log_tx(s, ref_id, "olmos", REFERRAL_REWARD_OLMOS, f"referral:{uid}")
                            if ref_id in balances:
                                balances[ref_id] = (
                                    balances[ref_id][0] + REFERRAL_REWARD_COIN,
                                    balances[ref_id][1] + REFERRAL_REWARD_OLMOS,
                                )
                            ref_notifications.append(
                                (ref_id, REFERRAL_REWARD_COIN, REFERRAL_REWARD_OLMOS, full_name)
                            )
                    if (
                        urow["referred_by"] is not None
                        and int(urow.get("games_played", 0) or 0) >= REF_MILESTONE_GAMES
                        and int(urow.get("referral_milestone", 0) or 0) == 0
                    ):
                        ref_id = int(urow["referred_by"])
                        ref_exists = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", ref_id)
                        if ref_exists is not None:
                            await s.execute(
                                "UPDATE users SET referral_milestone = 1, olmos = olmos + ? WHERE user_id = ?",
                                REF_MILESTONE_OLMOS,
                                uid,
                            )
                            await s.execute(
                                "UPDATE users SET olmos = olmos + ? WHERE user_id = ?",
                                REF_MILESTONE_OLMOS,
                                ref_id,
                            )
                            await self._log_tx(s, uid, "olmos", REF_MILESTONE_OLMOS, f"ref_milestone:{REF_MILESTONE_GAMES}g")
                            await self._log_tx(s, ref_id, "olmos", REF_MILESTONE_OLMOS, f"ref_milestone:{uid}")
                            balances[uid] = (balances[uid][0], balances[uid][1] + REF_MILESTONE_OLMOS)
                            if ref_id in balances:
                                balances[ref_id] = (balances[ref_id][0], balances[ref_id][1] + REF_MILESTONE_OLMOS)
                            ref_notifications.append((ref_id, 0, REF_MILESTONE_OLMOS, f"{full_name} (2-o'yin!)"))

                # 1c. Daily quests progress (play_2, win_1, kill_1)
                q_today = self._today_uz_key()
                q_deltas = [("play_2", 2, 1)]
                if win_inc > 0:
                    q_deltas.append(("win_1", 1, win_inc))
                if kills > 0:
                    q_deltas.append(("kill_1", 1, kills))
                for q_id, q_target, q_inc in q_deltas:
                    await s.execute(
                        """
                        INSERT INTO user_quests (user_id, day_key, quest_id, progress, target, claimed)
                        VALUES (?, ?, ?, ?, ?, 0)
                        ON CONFLICT(user_id, day_key, quest_id) DO UPDATE SET
                            progress = CASE
                                WHEN user_quests.progress + EXCLUDED.progress > user_quests.target THEN user_quests.target
                                ELSE user_quests.progress + EXCLUDED.progress
                            END
                        """,
                        uid,
                        q_today,
                        q_id,
                        min(q_target, q_inc),
                        q_target,
                    )

                # 2b. Record per-role personal stats
                if role_id_val:
                    await s.execute(
                        """
                        INSERT INTO user_role_stats (user_id, role_id, games_played, wins, kills)
                        VALUES (?, ?, 1, ?, ?)
                        ON CONFLICT(user_id, role_id) DO UPDATE SET
                            games_played = user_role_stats.games_played + 1,
                            wins = user_role_stats.wins + EXCLUDED.wins,
                            kills = user_role_stats.kills + EXCLUDED.kills
                        """,
                        uid,
                        role_id_val,
                        win_inc,
                        kills,
                    )

                # 3. Update per-group leaderboard stats
                await s.execute(
                    """
                    INSERT INTO group_stats (chat_id, user_id, full_name, games_played, wins, kills)
                    VALUES (?, ?, ?, 1, ?, ?)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                        full_name = EXCLUDED.full_name,
                        games_played = group_stats.games_played + 1,
                        wins = group_stats.wins + EXCLUDED.wins,
                        kills = group_stats.kills + EXCLUDED.kills
                    """,
                    chat_id,
                    uid,
                    full_name,
                    win_inc,
                    kills,
                )

                # 4. Update clan score, XP & active Clan War score if player belongs to a clan
                mem = await s.fetchone("SELECT clan_id FROM clan_members WHERE user_id = ?", uid)
                if mem is not None:
                    cid = int(mem["clan_id"])
                    score_delta = (10 if won else 2) + kills * 3
                    xp_delta = (25 if won else 8) + kills * 5
                    crow = await s.fetchone("SELECT level, xp FROM clans WHERE id = ?", cid)
                    new_clvl, new_cxp = self._apply_clan_xp(
                        int(crow["level"]) if crow else 1,
                        int(crow["xp"]) if crow else 0,
                        xp_delta,
                    )
                    await s.execute(
                        """
                        UPDATE clans
                        SET score = score + ?, wins = wins + ?, games_played = games_played + 1,
                            level = ?, xp = ?
                        WHERE id = ?
                        """,
                        score_delta,
                        win_inc,
                        new_clvl,
                        new_cxp,
                        cid,
                    )
                    # Add war points to any active Clan War this clan is fighting
                    await s.execute(
                        """
                        UPDATE clan_wars
                        SET challenger_score = challenger_score + ?
                        WHERE status = 'active' AND challenger_clan_id = ? AND ends_at >= ?
                        """,
                        score_delta,
                        cid,
                        now_iso,
                    )
                    await s.execute(
                        """
                        UPDATE clan_wars
                        SET target_score = target_score + ?
                        WHERE status = 'active' AND target_clan_id = ? AND ends_at >= ?
                        """,
                        score_delta,
                        cid,
                        now_iso,
                    )

                # 4b. Record time-windowed activity log (powers Daily/Weekly/Monthly TOP)
                act_points = (10 if won else 2) + kills * 3
                await s.execute(
                    """
                    INSERT INTO activity_logs (user_id, chat_id, points, won, kills, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    uid,
                    chat_id,
                    act_points,
                    win_inc,
                    kills,
                    self._now_iso(),
                )

                # 5. Award Hero XP from playing the game & auto-level up!
                hero_id = item.get("hero_id")
                if hero_id and get_hero(str(hero_id)) is not None:
                    hrow = await s.fetchone(
                        "SELECT level, xp FROM user_heroes WHERE user_id = ? AND hero_id = ?",
                        uid,
                        str(hero_id),
                    )
                    if hrow is not None:
                        cur_lvl = int(hrow["level"])
                        cur_xp = int(hrow.get("xp", 0) or 0)
                        if cur_lvl < MAX_HERO_LEVEL:
                            xp_gain = calculate_game_hero_xp(
                                won=won,
                                kills=kills,
                                damage_dealt=dmg_dealt,
                                damage_blocked=dmg_blocked,
                            )
                            new_lvl, new_xp, next_req, leveled = self._apply_hero_xp_progression(
                                cur_lvl,
                                cur_xp,
                                xp_gain,
                            )
                            await s.execute(
                                "UPDATE user_heroes SET level = ?, xp = ? WHERE user_id = ? AND hero_id = ?",
                                new_lvl,
                                new_xp,
                                uid,
                                str(hero_id),
                            )
                            hero_xp_map[uid] = (xp_gain, new_lvl, new_xp, next_req, leveled)

        return balances, ref_notifications, hero_xp_map

    # ---------------- 2X EVENT TOGGLE ----------------

    async def is_double_event(self) -> bool:
        if self._cache_double_event is not None:
            return self._cache_double_event
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "double_event")
        val = bool(row and str(row["value"]) == "1")
        self._cache_double_event = val
        return val

    async def set_double_event(self, enabled: bool) -> bool:
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "double_event",
                "1" if enabled else "0",
            )
        self._cache_double_event = enabled
        return enabled

    # ---------------- ROLE SHOP (NEXT-GAME GUARANTEED ROLE) ----------------

    async def get_role_price(self, role_value: str) -> Tuple[int, int]:
        from bot.models.roles import ROLE_SHOP_CATALOG, RoleId

        try:
            rid = RoleId(role_value)
        except ValueError:
            return 0, 0
        default = ROLE_SHOP_CATALOG.get(rid)
        if default is None:
            return 0, 0
        data = await self._load_custom_prices()
        override = (data.get("roles") or {}).get(role_value)
        if isinstance(override, list) and len(override) == 2:
            return max(0, int(override[0])), max(0, int(override[1]))
        return default

    async def get_all_role_prices(self) -> Dict[str, Tuple[int, int]]:
        from bot.models.roles import ROLE_SHOP_CATALOG

        data = await self._load_custom_prices()
        ov = data.get("roles") or {}
        result: Dict[str, Tuple[int, int]] = {}
        for rid, default in ROLE_SHOP_CATALOG.items():
            entry = ov.get(rid.value)
            if isinstance(entry, list) and len(entry) == 2:
                result[rid.value] = (max(0, int(entry[0])), max(0, int(entry[1])))
            else:
                result[rid.value] = default
        return result

    async def set_role_price(self, role_value: str, *, coin: int = 0, olmos: int = 0) -> Tuple[int, int]:
        from bot.models.roles import ROLE_SHOP_CATALOG, RoleId

        try:
            rid = RoleId(role_value)
        except ValueError as exc:
            raise ValueError("Rol topilmadi.") from exc
        if rid not in ROLE_SHOP_CATALOG:
            raise ValueError("Bu rol do'konda mavjud emas.")
        c, o = max(0, int(coin)), max(0, int(olmos))
        if c == 0 and o == 0:
            raise ValueError("Narx 0 dan katta bo'lishi kerak.")
        data = dict(await self._load_custom_prices())
        roles_map = dict(data.get("roles") or {})
        roles_map[role_value] = [c, o]
        data["roles"] = roles_map
        await self._save_custom_prices(data)
        return c, o

    async def buy_role(self, user_id: int, role_value: str) -> Tuple[bool, str]:
        from bot.models.roles import ROLE_SHOP_CATALOG, ROLES, RoleId

        try:
            rid = RoleId(role_value)
        except ValueError:
            return False, "❌ Bunday rol topilmadi."
        if rid not in ROLE_SHOP_CATALOG:
            return False, "❌ Bu rolni sotib olib bo'lmaydi."

        p_coin, p_olmos = await self.get_role_price(role_value)
        role = ROLES[rid]
        async with self._session(write=True) as s:
            user = await s.fetchone(
                "SELECT xon_coin, olmos, queued_role FROM users WHERE user_id = ?",
                user_id,
            )
            if user is None:
                return False, "❌ Profil topilmadi."
            if user.get("queued_role"):
                prev = str(user["queued_role"])
                try:
                    prev_lbl = ROLES[RoleId(prev)].label
                except ValueError:
                    prev_lbl = prev
                return (
                    False,
                    f"⚠️ Sizda allaqachon keyingi o'yin uchun <b>{prev_lbl}</b> roli band qilingan!",
                )
            if int(user["xon_coin"]) < p_coin:
                return False, f"❌ Yetarli 💵 Xon Coin yo'q! Kerak: {p_coin:,}."
            if int(user["olmos"]) < p_olmos:
                return False, f"❌ Yetarli 💎 Olmos yo'q! Kerak: {p_olmos:,}."
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ?, queued_role = ? WHERE user_id = ?",
                p_coin,
                p_olmos,
                role_value,
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", -p_coin, f"buy_role:{role_value}")
            await self._log_tx(s, user_id, "olmos", -p_olmos, f"buy_role:{role_value}")
        return True, f"✅ <b>{role.label}</b> roli keyingi o'yiningiz uchun band qilindi!"

    async def get_queued_roles_for_users(self, user_ids: List[int]) -> Dict[int, str]:
        unique_ids = sorted({int(uid) for uid in user_ids})
        if not unique_ids:
            return {}
        placeholders = ", ".join("?" for _ in unique_ids)
        async with self._session() as s:
            rows = await s.fetchall(
                f"SELECT user_id, queued_role FROM users WHERE user_id IN ({placeholders}) AND queued_role IS NOT NULL AND queued_role <> ''",
                *unique_ids,
            )
        return {int(r["user_id"]): str(r["queued_role"]) for r in rows}

    async def clear_queued_role(self, user_id: int) -> None:
        async with self._session(write=True) as s:
            await s.execute("UPDATE users SET queued_role = NULL WHERE user_id = ?", user_id)

    # ---------------- VIP BADGE & PRE-SET LAST WORDS ----------------

    async def set_vip_badge(self, user_id: int, badge: str) -> Tuple[bool, str]:
        if badge not in VIP_BADGES:
            return False, "❌ Noto'g'ri VIP nishon."
        user = await self.get_user(user_id)
        if user is None:
            return False, "❌ Profil topilmadi."
        if not user.is_vip:
            return False, "👑 Maxsus nishon tanlash faqat <b>VIP</b> foydalanuvchilar uchun!"
        async with self._session(write=True) as s:
            await s.execute("UPDATE users SET vip_badge = ? WHERE user_id = ?", badge, user_id)
        return True, f"✅ VIP nishoningiz yangilandi: <b>{badge}</b>"

    async def set_last_words(self, user_id: int, text: str) -> Tuple[bool, str]:
        clean = " ".join((text or "").strip().split())[:160]
        async with self._session(write=True) as s:
            await s.execute("UPDATE users SET last_words = ? WHERE user_id = ?", clean, user_id)
        if not clean:
            return True, "🗑️ Saqlangan so'nggi so'zingiz tozalandi."
        return True, f"✅ So'nggi so'zingiz saqlandi:\n<i>«{clean}»</i>"

    # ---------------- TIME-WINDOWED LEADERBOARDS (1/7/30 DAYS) ----------------

    async def get_period_leaderboard(self, days: int, limit: int = 10) -> List[Dict[str, Any]]:
        since_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, days))).isoformat()
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT a.user_id,
                       COALESCE(u.full_name, 'Player') AS full_name,
                       SUM(a.points) AS points,
                       SUM(a.won) AS wins,
                       SUM(a.kills) AS kills,
                       COUNT(*) AS games
                FROM activity_logs a
                LEFT JOIN users u ON u.user_id = a.user_id
                WHERE a.created_at >= ?
                GROUP BY a.user_id, u.full_name
                ORDER BY points DESC, wins DESC, kills DESC
                LIMIT ?
                """,
                since_iso,
                limit,
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "full_name": str(r["full_name"]),
                "points": int(r["points"] or 0),
                "wins": int(r["wins"] or 0),
                "kills": int(r["kills"] or 0),
                "games": int(r["games"] or 0),
            }
            for r in rows
        ]

    # ---------------- SUB-ADMINS ----------------

    async def get_sub_admin_ids(self) -> Set[int]:
        if self._cache_sub_admins is not None:
            return set(self._cache_sub_admins)
        async with self._session() as s:
            rows = await s.fetchall("SELECT user_id FROM sub_admins")
        ids = {int(r["user_id"]) for r in rows}
        self._cache_sub_admins = set(ids)
        return ids

    async def is_sub_admin(self, user_id: int) -> bool:
        return user_id in await self.get_sub_admin_ids()

    async def list_sub_admins(self) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT sa.user_id, sa.added_by, sa.permissions, sa.created_at,
                       COALESCE(u.full_name, 'Admin') AS full_name, u.username
                FROM sub_admins sa
                LEFT JOIN users u ON u.user_id = sa.user_id
                ORDER BY sa.created_at ASC
                """
            )
        return [
            {
                "user_id": int(r["user_id"]),
                "added_by": int(r["added_by"]),
                "permissions": str(r["permissions"]),
                "created_at": str(r["created_at"]),
                "full_name": str(r["full_name"]),
                "username": r["username"],
            }
            for r in rows
        ]

    async def add_sub_admin(self, user_id: int, added_by: int, permissions: str = "all") -> None:
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO sub_admins (user_id, added_by, permissions, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET permissions = EXCLUDED.permissions, added_by = EXCLUDED.added_by
                """,
                user_id,
                added_by,
                permissions,
                self._now_iso(),
            )
        self._cache_sub_admins = None

    async def remove_sub_admin(self, user_id: int) -> bool:
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT user_id FROM sub_admins WHERE user_id = ?", user_id)
            if row is None:
                return False
            await s.execute("DELETE FROM sub_admins WHERE user_id = ?", user_id)
        self._cache_sub_admins = None
        return True

    # ---------------- ADMIN LOG CHAT, SEGMENTED BROADCAST, RECOVERY & MONITORING ----------------

    async def get_admin_log_chat(self) -> Optional[int]:
        if self._cache_admin_log_chat is not None:
            return self._cache_admin_log_chat[1]
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "admin_log_chat")
        val: Optional[int] = None
        if row and row["value"]:
            try:
                val = int(str(row["value"]).strip())
            except ValueError:
                val = None
        self._cache_admin_log_chat = (True, val)
        return val

    async def set_admin_log_chat(self, chat_id: Optional[int]) -> Optional[int]:
        raw = str(chat_id) if chat_id is not None else ""
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "admin_log_chat",
                raw,
            )
        self._cache_admin_log_chat = (True, chat_id)
        return chat_id

    async def is_audit_mirror_enabled(self) -> bool:
        if self._cache_audit_mirror is not None:
            return self._cache_audit_mirror
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "audit_mirror_groups")
        val = True if row is None else (str(row["value"]).strip() != "0")
        self._cache_audit_mirror = val
        return val

    async def set_audit_mirror_enabled(self, enabled: bool) -> bool:
        raw = "1" if enabled else "0"
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "audit_mirror_groups",
                raw,
            )
        self._cache_audit_mirror = bool(enabled)
        return self._cache_audit_mirror

    async def set_active_game_chats(self, chat_ids: List[int]) -> None:
        payload = json.dumps(sorted({int(c) for c in chat_ids}))
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "active_game_chats",
                payload,
            )

    async def pop_interrupted_game_chats(self) -> List[int]:
        """Read and clear any game chat_ids left active before an unexpected restart."""
        async with self._session(write=True) as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "active_game_chats")
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "active_game_chats",
                "[]",
            )
        if not row or not row["value"]:
            return []
        try:
            parsed = json.loads(str(row["value"]))
            return [int(x) for x in parsed if isinstance(x, int)]
        except (ValueError, TypeError):
            return []

    async def get_all_group_chat_ids(self) -> List[int]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT chat_id FROM group_settings WHERE chat_id < 0
                UNION
                SELECT DISTINCT chat_id FROM group_members WHERE chat_id < 0
                UNION
                SELECT DISTINCT chat_id FROM group_stats WHERE chat_id < 0
                """
            )
        return sorted({int(r["chat_id"]) for r in rows})

    async def get_audit_csv_rows(self, limit: int = 500, *, category: str = "all") -> List[Dict[str, Any]]:
        where = self._audit_where_clause(category)
        async with self._session() as s:
            rows = await s.fetchall(
                f"""
                SELECT id, COALESCE(category, 'admin') AS category, COALESCE(chat_id, 0) AS chat_id,
                       admin_id, action, target, details, created_at
                FROM admin_audit_logs
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                limit,
            )
        return [dict(r) for r in rows]

    async def get_olmos_tx_csv_rows(self, limit: int = 500) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT t.id, t.user_id, COALESCE(u.full_name, '') AS full_name,
                       t.currency, t.amount, t.reason, t.created_at
                FROM transactions t
                LEFT JOIN users u ON u.user_id = t.user_id
                WHERE t.currency = 'olmos'
                ORDER BY t.id DESC
                LIMIT ?
                """,
                limit,
            )
        return [dict(r) for r in rows]

    async def ping_ms(self) -> float:
        t0 = time.perf_counter()
        async with self._session() as s:
            await s.fetchone("SELECT 1 AS ok")
        return (time.perf_counter() - t0) * 1000.0

    # ---------------- GIFT SHOP (/gifts, /gift) ----------------

    async def get_gift_price(self, gift_id: str) -> Tuple[int, int]:
        gift = get_gift(gift_id)
        if gift is None:
            return 0, 0
        data = await self._load_custom_prices()
        ov = (data.get("gifts") or {}).get(gift_id)
        if isinstance(ov, list) and len(ov) == 2:
            return max(0, int(ov[0])), max(0, int(ov[1]))
        return gift.price_coin, gift.price_olmos

    async def get_all_gift_prices(self) -> Dict[str, Tuple[int, int]]:
        data = await self._load_custom_prices()
        ov = data.get("gifts") or {}
        result: Dict[str, Tuple[int, int]] = {}
        for g in list_gifts():
            entry = ov.get(g.id)
            if isinstance(entry, list) and len(entry) == 2:
                result[g.id] = (max(0, int(entry[0])), max(0, int(entry[1])))
            else:
                result[g.id] = (g.price_coin, g.price_olmos)
        return result

    async def set_gift_price(self, gift_id: str, *, coin: int = 0, olmos: int = 0) -> Tuple[int, int]:
        if get_gift(gift_id) is None:
            raise ValueError("Sovg'a topilmadi.")
        c, o = max(0, int(coin)), max(0, int(olmos))
        if c == 0 and o == 0:
            raise ValueError("Narx 0 dan katta bo'lishi kerak.")
        data = dict(await self._load_custom_prices())
        gmap = dict(data.get("gifts") or {})
        gmap[gift_id] = [c, o]
        data["gifts"] = gmap
        await self._save_custom_prices(data)
        return c, o

    async def send_gift(
        self,
        sender_id: int,
        receiver_id: int,
        gift_id: str,
        note: str = "",
    ) -> Tuple[bool, str]:
        if sender_id == receiver_id:
            return False, "❌ O'zingizga sovg'a yubora olmaysiz."
        gift = get_gift(gift_id)
        if gift is None:
            return False, "❌ Bunday sovg'a topilmadi."
        p_coin, p_olmos = await self.get_gift_price(gift_id)
        clean_note = " ".join((note or "").strip().split())[:120]

        async with self._session(write=True) as s:
            sender = await s.fetchone("SELECT xon_coin, olmos FROM users WHERE user_id = ?", sender_id)
            receiver = await s.fetchone("SELECT full_name FROM users WHERE user_id = ?", receiver_id)
            if sender is None:
                return False, "❌ Profilingiz topilmadi. Avval /start bosing."
            if receiver is None:
                return False, "❌ Qabul qiluvchi bazada topilmadi."
            if int(sender["xon_coin"]) < p_coin:
                return False, f"❌ Yetarli 💵 Xon Coin yo'q! Kerak: {p_coin:,}."
            if int(sender["olmos"]) < p_olmos:
                return False, f"❌ Yetarli 💎 Olmos yo'q! Kerak: {p_olmos:,}."
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos - ? WHERE user_id = ?",
                p_coin,
                p_olmos,
                sender_id,
            )
            await self._log_tx(s, sender_id, "xon_coin", -p_coin, f"gift:{gift_id}:{receiver_id}")
            await self._log_tx(s, sender_id, "olmos", -p_olmos, f"gift:{gift_id}:{receiver_id}")
            await s.execute(
                """
                INSERT INTO user_gifts (sender_id, receiver_id, gift_id, note, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                sender_id,
                receiver_id,
                gift_id,
                clean_note,
                self._now_iso(),
            )
            rec_name = str(receiver["full_name"])
        return True, f"🎁 <b>{gift.label}</b> sovg'asi <b>{rec_name}</b> ga yuborildi!"

    async def get_user_gift_summary(self, user_id: int) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT gift_id, COUNT(*) AS cnt
                FROM user_gifts
                WHERE receiver_id = ?
                GROUP BY gift_id
                ORDER BY cnt DESC
                """,
                user_id,
            )
        return [{"gift_id": str(r["gift_id"]), "count": int(r["cnt"])} for r in rows]

    async def get_user_recent_gifts(self, user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT g.gift_id, g.sender_id, g.note, g.created_at,
                       COALESCE(u.full_name, 'Player') AS sender_name
                FROM user_gifts g
                LEFT JOIN users u ON u.user_id = g.sender_id
                WHERE g.receiver_id = ?
                ORDER BY g.id DESC
                LIMIT ?
                """,
                user_id,
                limit,
            )
        return [
            {
                "gift_id": str(r["gift_id"]),
                "sender_id": int(r["sender_id"]),
                "sender_name": str(r["sender_name"]),
                "note": str(r["note"] or ""),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # ---------------- ROLE STATS (/rolestats) ----------------

    async def get_user_role_stats(self, user_id: int) -> List[Dict[str, Any]]:
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT role_id, games_played, wins, kills
                FROM user_role_stats
                WHERE user_id = ?
                ORDER BY wins DESC, games_played DESC, kills DESC
                """,
                user_id,
            )
        return [
            {
                "role_id": str(r["role_id"]),
                "games_played": int(r["games_played"]),
                "wins": int(r["wins"]),
                "kills": int(r["kills"]),
            }
            for r in rows
        ]

    # ---------------- CLAN WARS (KLANLARARO URUSHLAR) ----------------

    @staticmethod
    def _row_to_clan_war(r: Mapping[str, Any]) -> ClanWarInfo:
        return ClanWarInfo(
            id=int(r["id"]),
            challenger_clan_id=int(r["challenger_clan_id"]),
            target_clan_id=int(r["target_clan_id"]),
            challenger_tag=str(r["c_tag"]),
            challenger_name=str(r["c_name"]),
            target_tag=str(r["t_tag"]),
            target_name=str(r["t_name"]),
            currency=str(r["currency"]),
            stake=int(r["stake"]),
            challenger_score=int(r["challenger_score"]),
            target_score=int(r["target_score"]),
            status=str(r["status"]),
            winner_clan_id=int(r["winner_clan_id"]) if r.get("winner_clan_id") is not None else None,
            started_at=str(r.get("started_at") or ""),
            ends_at=str(r.get("ends_at") or ""),
            created_at=str(r.get("created_at") or ""),
        )

    async def create_clan_war(
        self,
        leader_id: int,
        target_tag: str,
        currency: str,
        stake: int,
    ) -> Tuple[bool, str]:
        if currency not in ("xon_coin", "olmos") or stake < 0:
            return False, "❌ Noto'g'ri valyuta yoki tikish miqdori."
        clean_tag = (target_tag or "").strip().upper().strip("[]")
        if not clean_tag:
            return False, "❌ Raqib klan tegini kiriting (masalan: <code>/clan war TAG 500</code>)."

        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori urush e'lon qila oladi."
            my_cid = int(lead["clan_id"])

            my_clan = await s.fetchone(
                "SELECT id, tag, name, treasury_coin, treasury_olmos FROM clans WHERE id = ?",
                my_cid,
            )
            target_clan = await s.fetchone(
                "SELECT id, tag, name, leader_id FROM clans WHERE UPPER(tag) = ?",
                clean_tag,
            )
            if my_clan is None:
                return False, "❌ Klaningiz topilmadi."
            if target_clan is None:
                return False, f"❌ <code>[{clean_tag}]</code> tegli raqib klan topilmadi."
            t_cid = int(target_clan["id"])
            if t_cid == my_cid:
                return False, "❌ O'z klaningizga urush e'lon qila olmaysiz."

            busy = await s.fetchone(
                """
                SELECT id FROM clan_wars
                WHERE status IN ('pending', 'active')
                  AND (challenger_clan_id IN (?, ?) OR target_clan_id IN (?, ?))
                """,
                my_cid,
                t_cid,
                my_cid,
                t_cid,
            )
            if busy is not None:
                return False, "⚠️ Sizning yoki raqib klaningizda allaqachon faol yoki kutilayotgan urush bor."

            col = "treasury_coin" if currency == "xon_coin" else "treasury_olmos"
            if stake > 0:
                if int(my_clan[col]) < stake:
                    lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                    return (
                        False,
                        f"❌ Klan xazinasida yetarli {lbl} yo'q! Avval <code>/clan deposit</code> bilan to'ldiring.",
                    )
                if currency == "xon_coin":
                    await s.execute("UPDATE clans SET treasury_coin = treasury_coin - ? WHERE id = ?", stake, my_cid)
                else:
                    await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos - ? WHERE id = ?", stake, my_cid)

            await s.execute(
                """
                INSERT INTO clan_wars (
                    challenger_clan_id, target_clan_id, currency, stake,
                    challenger_score, target_score, status, created_at
                )
                VALUES (?, ?, ?, ?, 0, 0, 'pending', ?)
                """,
                my_cid,
                t_cid,
                currency,
                stake,
                self._now_iso(),
            )
        cur_lbl = "💵" if currency == "xon_coin" else "💎"
        stake_str = f" · Tikish: <b>{stake:,} {cur_lbl}</b>" if stake > 0 else " · Do'stona urush"
        return (
            True,
            f"⚔️ <b>[{my_clan['tag']}]</b> klani <b>[{target_clan['tag']}] {target_clan['name']}</b> ga "
            f"24 soatlik klan urushi taklif qildi{stake_str}!\n"
            "<i>Raqib klan sardori <code>/clan</code> → ⚔️ Urushlar orqali qabul qilishi kerak.</i>",
        )

    async def accept_clan_war(
        self,
        leader_id: int,
        war_id: int,
        duration_hours: int = 24,
    ) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori urushni qabul qila oladi."
            my_cid = int(lead["clan_id"])
            war = await s.fetchone(
                "SELECT * FROM clan_wars WHERE id = ? AND status = 'pending'",
                war_id,
            )
            if war is None or int(war["target_clan_id"]) != my_cid:
                return False, "❌ Bunday kutilayotgan urush taklifi topilmadi."

            currency = str(war["currency"])
            stake = int(war["stake"])
            if stake > 0:
                my_clan = await s.fetchone(
                    "SELECT treasury_coin, treasury_olmos FROM clans WHERE id = ?",
                    my_cid,
                )
                col = "treasury_coin" if currency == "xon_coin" else "treasury_olmos"
                if my_clan is None or int(my_clan[col]) < stake:
                    lbl = "💵 Xon Coin" if currency == "xon_coin" else "💎 Olmos"
                    return False, f"❌ Klan xazinasida {stake:,} {lbl} yetarli emas!"
                if currency == "xon_coin":
                    await s.execute("UPDATE clans SET treasury_coin = treasury_coin - ? WHERE id = ?", stake, my_cid)
                else:
                    await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos - ? WHERE id = ?", stake, my_cid)

            now_dt = dt.datetime.now(dt.timezone.utc)
            end_dt = now_dt + dt.timedelta(hours=max(1, duration_hours))
            await s.execute(
                """
                UPDATE clan_wars
                SET status = 'active', started_at = ?, ends_at = ?
                WHERE id = ?
                """,
                now_dt.isoformat(),
                end_dt.isoformat(),
                war_id,
            )
        return True, f"⚔️ <b>Klanlararo urush BOSHLANDI!</b> ({duration_hours} soat davom etadi — eng ko'p ball yig'gan klan yutadi!)"

    async def decline_clan_war(self, leader_id: int, war_id: int) -> Tuple[bool, str]:
        async with self._session(write=True) as s:
            lead = await s.fetchone(
                "SELECT clan_id, role FROM clan_members WHERE user_id = ?",
                leader_id,
            )
            if lead is None or str(lead["role"]) != "leader":
                return False, "❌ Faqat klan sardori rad eta/bekor qila oladi."
            my_cid = int(lead["clan_id"])
            war = await s.fetchone(
                "SELECT * FROM clan_wars WHERE id = ? AND status = 'pending'",
                war_id,
            )
            if war is None or my_cid not in (int(war["target_clan_id"]), int(war["challenger_clan_id"])):
                return False, "❌ Kutilayotgan urush topilmadi."

            # Refund challenger's locked stake
            stake = int(war["stake"])
            currency = str(war["currency"])
            ch_cid = int(war["challenger_clan_id"])
            if stake > 0:
                if currency == "xon_coin":
                    await s.execute("UPDATE clans SET treasury_coin = treasury_coin + ? WHERE id = ?", stake, ch_cid)
                else:
                    await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos + ? WHERE id = ?", stake, ch_cid)
            await s.execute("UPDATE clan_wars SET status = 'declined' WHERE id = ?", war_id)
        return True, "❌ Urush taklifi bekor qilindi (tikilgan mablag' xazinaga qaytarildi)."

    async def finalize_expired_clan_wars(self) -> List[Dict[str, Any]]:
        """Resolve all active Clan Wars whose ends_at has passed; returns summary dicts."""
        now_iso = self._now_iso()
        resolved: List[Dict[str, Any]] = []
        async with self._session(write=True) as s:
            rows = await s.fetchall(
                """
                SELECT w.*, c1.tag AS c_tag, c1.name AS c_name, c2.tag AS t_tag, c2.name AS t_name
                FROM clan_wars w
                JOIN clans c1 ON c1.id = w.challenger_clan_id
                JOIN clans c2 ON c2.id = w.target_clan_id
                WHERE w.status = 'active' AND w.ends_at <> '' AND w.ends_at <= ?
                """,
                now_iso,
            )
            for r in rows:
                wid = int(r["id"])
                c_id = int(r["challenger_clan_id"])
                t_id = int(r["target_clan_id"])
                c_score = int(r["challenger_score"])
                t_score = int(r["target_score"])
                stake = int(r["stake"])
                currency = str(r["currency"])
                winner_id: Optional[int] = None

                if c_score > t_score:
                    winner_id = c_id
                elif t_score > c_score:
                    winner_id = t_id

                if winner_id is not None:
                    pot = stake * 2
                    if pot > 0:
                        if currency == "xon_coin":
                            await s.execute("UPDATE clans SET treasury_coin = treasury_coin + ? WHERE id = ?", pot, winner_id)
                        else:
                            await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos + ? WHERE id = ?", pot, winner_id)
                    crow = await s.fetchone("SELECT level, xp FROM clans WHERE id = ?", winner_id)
                    new_l, new_x = self._apply_clan_xp(
                        int(crow["level"]) if crow else 1,
                        int(crow["xp"]) if crow else 0,
                        100,
                    )
                    await s.execute(
                        "UPDATE clans SET score = score + 50, level = ?, xp = ? WHERE id = ?",
                        new_l,
                        new_x,
                        winner_id,
                    )
                elif stake > 0:
                    # Draw -> refund both clans
                    for cid_ref in (c_id, t_id):
                        if currency == "xon_coin":
                            await s.execute("UPDATE clans SET treasury_coin = treasury_coin + ? WHERE id = ?", stake, cid_ref)
                        else:
                            await s.execute("UPDATE clans SET treasury_olmos = treasury_olmos + ? WHERE id = ?", stake, cid_ref)

                await s.execute(
                    "UPDATE clan_wars SET status = 'finished', winner_clan_id = ? WHERE id = ?",
                    winner_id,
                    wid,
                )
                resolved.append(
                    {
                        "war_id": wid,
                        "challenger_tag": str(r["c_tag"]),
                        "target_tag": str(r["t_tag"]),
                        "challenger_score": c_score,
                        "target_score": t_score,
                        "winner_clan_id": winner_id,
                        "pot": stake * 2,
                        "currency": currency,
                    }
                )
        return resolved

    async def get_clan_wars_for_clan(self, clan_id: int) -> List[ClanWarInfo]:
        await self.finalize_expired_clan_wars()
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT w.*, c1.tag AS c_tag, c1.name AS c_name, c2.tag AS t_tag, c2.name AS t_name
                FROM clan_wars w
                JOIN clans c1 ON c1.id = w.challenger_clan_id
                JOIN clans c2 ON c2.id = w.target_clan_id
                WHERE w.challenger_clan_id = ? OR w.target_clan_id = ?
                ORDER BY
                    CASE w.status WHEN 'active' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                    w.id DESC
                LIMIT 10
                """,
                clan_id,
                clan_id,
            )
        return [self._row_to_clan_war(r) for r in rows]

    # ---------------- MINI APP SETTINGS (ON/OFF + URL) ----------------

    async def is_miniapp_enabled(self) -> bool:
        if self._cache_miniapp_enabled is not None:
            return self._cache_miniapp_enabled
        async with self._session() as s:
            row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "miniapp_enabled")
        val = True if row is None else (str(row["value"]).strip() != "0")
        self._cache_miniapp_enabled = val
        return val

    async def set_miniapp_enabled(self, enabled: bool) -> bool:
        raw = "1" if enabled else "0"
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "miniapp_enabled",
                raw,
            )
        self._cache_miniapp_enabled = bool(enabled)
        return self._cache_miniapp_enabled

    async def get_miniapp_url(self) -> str:
        if self._cache_miniapp_url is None:
            async with self._session() as s:
                row = await s.fetchone("SELECT value FROM bot_settings WHERE key = ?", "miniapp_url")
            self._cache_miniapp_url = str(row["value"]).strip() if row and row["value"] else ""
        if self._cache_miniapp_url:
            return self._cache_miniapp_url
        env_url = os.getenv("WEBAPP_URL", "").strip()
        if env_url:
            return env_url
        render_base = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        if render_base:
            return f"{render_base}/app"
        return ""

    async def set_miniapp_url(self, url: str) -> str:
        clean = (url or "").strip()
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO bot_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                """,
                "miniapp_url",
                clean,
            )
        self._cache_miniapp_url = clean
        return clean

    # ---------------- DAILY QUESTS, GROUP VIRAL REWARDS, TOP GROUPS & GROUP VIP ----------------

    async def get_daily_quests(self, user_id: int) -> List[Dict[str, Any]]:
        today = self._today_uz_key()
        async with self._session() as s:
            rows = await s.fetchall(
                "SELECT quest_id, progress, claimed FROM user_quests WHERE user_id = ? AND day_key = ?",
                user_id,
                today,
            )
        by_id = {str(r["quest_id"]): (int(r["progress"] or 0), bool(int(r["claimed"] or 0))) for r in rows}
        out: List[Dict[str, Any]] = []
        for q in DAILY_QUEST_DEFS:
            prog, claimed = by_id.get(q["id"], (0, False))
            prog = min(q["target"], prog)
            out.append(
                {
                    "id": q["id"],
                    "title": q["title"],
                    "target": q["target"],
                    "progress": prog,
                    "completed": prog >= q["target"],
                    "claimed": claimed,
                    "coin": q["coin"],
                    "olmos": q["olmos"],
                }
            )
        return out

    async def claim_daily_quest(self, user_id: int, quest_id: str) -> Tuple[bool, str]:
        q_def = next((q for q in DAILY_QUEST_DEFS if q["id"] == quest_id), None)
        if q_def is None:
            return False, "❌ Bunday vazifa topilmadi."
        today = self._today_uz_key()
        async with self._session(write=True) as s:
            row = await s.fetchone(
                "SELECT progress, claimed FROM user_quests WHERE user_id = ? AND day_key = ? AND quest_id = ?",
                user_id,
                today,
                quest_id,
            )
            prog = int(row["progress"] or 0) if row else 0
            claimed = bool(int(row["claimed"] or 0)) if row else False
            if claimed:
                return False, "✅ Bu vazifa mukofoti bugun allaqachon olingan."
            if prog < q_def["target"]:
                return False, f"⏳ Vazifa hali tugamagan ({prog}/{q_def['target']})."
            await s.execute(
                "UPDATE user_quests SET claimed = 1 WHERE user_id = ? AND day_key = ? AND quest_id = ?",
                user_id,
                today,
                quest_id,
            )
            await s.execute(
                "UPDATE users SET xon_coin = xon_coin + ?, olmos = olmos + ? WHERE user_id = ?",
                q_def["coin"],
                q_def["olmos"],
                user_id,
            )
            await self._log_tx(s, user_id, "xon_coin", q_def["coin"], f"quest:{quest_id}")
            await self._log_tx(s, user_id, "olmos", q_def["olmos"], f"quest:{quest_id}")
        return True, f"🎉 Vazifa bajarildi: +{q_def['coin']:,} 💵 va +{q_def['olmos']} 💎!"

    async def record_group_inviter(self, chat_id: int, inviter_id: int, chat_title: str = "") -> bool:
        if chat_id >= 0 or inviter_id <= 0:
            return False
        clean_title = (chat_title or str(chat_id)).strip()[:80]
        async with self._session(write=True) as s:
            existing = await s.fetchone("SELECT chat_id FROM group_referrals WHERE chat_id = ?", chat_id)
            if existing is not None:
                return False
            await s.execute(
                """
                INSERT INTO group_referrals (chat_id, inviter_id, chat_title, rewarded, created_at)
                VALUES (?, ?, ?, 0, ?)
                """,
                chat_id,
                inviter_id,
                clean_title,
                self._now_iso(),
            )
        return True

    async def record_group_match_and_bonus(
        self,
        chat_id: int,
        chat_title: str = "",
        player_count: int = 0,
    ) -> Optional[Tuple[int, str, int]]:
        """Increment group games_count, save chat_title, and award 1-time Group Add bonus after 1st match (>=4 players)."""
        clean_title = (chat_title or "").strip()[:80]
        bonus_info: Optional[Tuple[int, str, int]] = None
        async with self._session(write=True) as s:
            await s.execute(
                """
                INSERT INTO group_settings (chat_id, chat_title, games_count)
                VALUES (?, ?, 1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_title = CASE WHEN EXCLUDED.chat_title <> '' THEN EXCLUDED.chat_title ELSE group_settings.chat_title END,
                    games_count = group_settings.games_count + 1
                """,
                chat_id,
                clean_title,
            )
            if player_count >= 4:
                gref = await s.fetchone(
                    "SELECT inviter_id, chat_title, rewarded FROM group_referrals WHERE chat_id = ?",
                    chat_id,
                )
                if gref is not None and int(gref["rewarded"] or 0) == 0:
                    inv_id = int(gref["inviter_id"])
                    u_ex = await s.fetchone("SELECT user_id FROM users WHERE user_id = ?", inv_id)
                    if u_ex is not None:
                        await s.execute("UPDATE group_referrals SET rewarded = 1 WHERE chat_id = ?", chat_id)
                        await s.execute(
                            "UPDATE users SET olmos = olmos + ? WHERE user_id = ?",
                            GROUP_REF_REWARD_OLMOS,
                            inv_id,
                        )
                        await self._log_tx(s, inv_id, "olmos", GROUP_REF_REWARD_OLMOS, f"group_add:{chat_id}")
                        title_show = clean_title or str(gref["chat_title"] or chat_id)
                        bonus_info = (inv_id, title_show, GROUP_REF_REWARD_OLMOS)
        self._cache_group_settings.pop(chat_id, None)
        return bonus_info

    async def activate_group_vip(
        self,
        chat_id: int,
        buyer_id: int,
        *,
        days: int = 30,
        olmos_cost: int = GROUP_VIP_PRICE_OLMOS,
        chat_title: str = "",
    ) -> Tuple[bool, str]:
        if chat_id >= 0:
            return False, "❌ Bu buyruq guruhda ishlaydi."
        now = dt.datetime.now(dt.timezone.utc)
        clean_title = (chat_title or "").strip()[:80]
        async with self._session(write=True) as s:
            u = await s.fetchone("SELECT olmos FROM users WHERE user_id = ?", buyer_id)
            if u is None:
                return False, "❌ Avval botga /start bosing."
            if int(u["olmos"]) < olmos_cost:
                return False, f"❌ Guruh VIP narxi: <b>{olmos_cost} 💎 Olmos</b>. Sizda: <b>{int(u['olmos'])} 💎</b>."
            gs_row = await s.fetchone("SELECT vip_until FROM group_settings WHERE chat_id = ?", chat_id)
            base_dt = now
            if gs_row and gs_row.get("vip_until"):
                try:
                    prev_dt = dt.datetime.fromisoformat(str(gs_row["vip_until"]))
                    if prev_dt.tzinfo is None:
                        prev_dt = prev_dt.replace(tzinfo=dt.timezone.utc)
                    if prev_dt > now:
                        base_dt = prev_dt
                except ValueError:
                    pass
            new_until = (base_dt + dt.timedelta(days=days)).isoformat()
            await s.execute("UPDATE users SET olmos = olmos - ? WHERE user_id = ?", olmos_cost, buyer_id)
            await self._log_tx(s, buyer_id, "olmos", -olmos_cost, f"group_vip:{chat_id}")
            await s.execute(
                """
                INSERT INTO group_settings (chat_id, chat_title, vip_until)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_title = CASE WHEN EXCLUDED.chat_title <> '' THEN EXCLUDED.chat_title ELSE group_settings.chat_title END,
                    vip_until = EXCLUDED.vip_until
                """,
                chat_id,
                clean_title,
                new_until,
            )
        self._cache_group_settings.pop(chat_id, None)
        return True, f"👑 <b>GURUH VIP FAOLLASHTIRILDI!</b>\n30 kun davomida bu guruhda <b>2x Xon Coin</b> mukofoti ishlaydi! (Muddat: <code>{new_until[:10]}</code>)"

    async def get_top_groups(self, limit: int = 10) -> List[Dict[str, Any]]:
        now_m = time.monotonic()
        cached = self._cache_top_groups.get(limit)
        if cached is not None and cached[0] > now_m:
            return [dict(x) for x in cached[1]]
        now_iso = self._now_iso()
        async with self._session() as s:
            rows = await s.fetchall(
                """
                SELECT g.chat_id,
                       COALESCE(NULLIF(g.chat_title, ''), 'Guruh ' || CAST(g.chat_id AS TEXT)) AS title,
                       g.games_count,
                       g.vip_until,
                       (SELECT COUNT(*) FROM group_members m WHERE m.chat_id = g.chat_id) AS members_cnt
                FROM group_settings g
                WHERE g.chat_id < 0 AND g.games_count > 0
                ORDER BY g.games_count DESC, members_cnt DESC
                LIMIT ?
                """,
                limit,
            )
        res = [
            {
                "chat_id": int(r["chat_id"]),
                "title": str(r["title"]),
                "games_count": int(r["games_count"] or 0),
                "members_count": int(r["members_cnt"] or 0),
                "is_vip": bool(r.get("vip_until") and str(r["vip_until"]) > now_iso),
            }
            for r in rows
        ]
        self._cache_top_groups[limit] = (now_m + 60.0, res)
        return [dict(x) for x in res]

    async def get_overall_group_stats(self, limit: int = 10) -> Dict[str, Any]:
        """Return aggregated statistics across all bot groups (with 60s in-memory cache)."""
        now_m = time.monotonic()
        if (
            self._cache_overall_group_stats is not None
            and self._cache_overall_group_stats[0] > now_m
            and limit == 10
        ):
            return dict(self._cache_overall_group_stats[1])

        now_iso = self._now_iso()
        async with self._session() as s:
            gs_summary = await s.fetchone(
                """
                SELECT
                    COUNT(*) AS total_groups,
                    COALESCE(SUM(CASE WHEN games_count > 0 THEN 1 ELSE 0 END), 0) AS active_groups,
                    COALESCE(SUM(games_count), 0) AS total_games,
                    COALESCE(SUM(CASE WHEN vip_until IS NOT NULL AND vip_until > ? THEN 1 ELSE 0 END), 0) AS vip_groups,
                    COALESCE(SUM(CASE WHEN anti_link = 1 THEN 1 ELSE 0 END), 0) AS antilink_groups,
                    COALESCE(SUM(CASE WHEN anti_flood = 1 THEN 1 ELSE 0 END), 0) AS antiflood_groups
                FROM group_settings
                WHERE chat_id < 0
                """,
                now_iso,
            )
            members_summary = await s.fetchone(
                """
                SELECT
                    COUNT(*) AS total_members,
                    COUNT(DISTINCT chat_id) AS chats_with_members
                FROM group_members
                WHERE chat_id < 0
                """
            )
            act_summary = await s.fetchone(
                """
                SELECT
                    COALESCE(SUM(total_messages), 0) AS total_messages,
                    COUNT(DISTINCT user_id) AS active_chatters
                FROM group_activity
                WHERE chat_id < 0
                """
            )
            ref_summary = await s.fetchone(
                """
                SELECT
                    COUNT(*) AS ref_groups_total,
                    COALESCE(SUM(CASE WHEN rewarded = 1 THEN 1 ELSE 0 END), 0) AS ref_groups_rewarded
                FROM group_referrals
                WHERE chat_id < 0
                """
            )
            mode_rows = await s.fetchall(
                """
                SELECT mode, COUNT(*) AS cnt
                FROM group_settings
                WHERE chat_id < 0
                GROUP BY mode
                ORDER BY cnt DESC
                """
            )
            top_rows = await s.fetchall(
                """
                SELECT g.chat_id,
                       COALESCE(NULLIF(g.chat_title, ''), 'Guruh ' || CAST(g.chat_id AS TEXT)) AS title,
                       g.mode,
                       g.games_count,
                       g.vip_until,
                       (SELECT COUNT(*) FROM group_members m WHERE m.chat_id = g.chat_id) AS members_cnt
                FROM group_settings g
                WHERE g.chat_id < 0
                ORDER BY g.games_count DESC, members_cnt DESC
                LIMIT ?
                """,
                limit,
            )

        gs_cnt = int(gs_summary["total_groups"] or 0) if gs_summary else 0
        chats_m = int(members_summary["chats_with_members"] or 0) if members_summary else 0
        ref_cnt = int(ref_summary["ref_groups_total"] or 0) if ref_summary else 0
        res: Dict[str, Any] = {
            "total_groups": max(gs_cnt, chats_m, ref_cnt),
            "settings_groups": gs_cnt,
            "active_groups": int(gs_summary["active_groups"] or 0) if gs_summary else 0,
            "vip_groups": int(gs_summary["vip_groups"] or 0) if gs_summary else 0,
            "antilink_groups": int(gs_summary["antilink_groups"] or 0) if gs_summary else 0,
            "antiflood_groups": int(gs_summary["antiflood_groups"] or 0) if gs_summary else 0,
            "total_games": int(gs_summary["total_games"] or 0) if gs_summary else 0,
            "total_members": int(members_summary["total_members"] or 0) if members_summary else 0,
            "total_messages": int(act_summary["total_messages"] or 0) if act_summary else 0,
            "active_chatters": int(act_summary["active_chatters"] or 0) if act_summary else 0,
            "ref_groups_total": ref_cnt,
            "ref_groups_rewarded": int(ref_summary["ref_groups_rewarded"] or 0) if ref_summary else 0,
            "modes": {str(r["mode"]): int(r["cnt"] or 0) for r in mode_rows},
            "top_groups": [
                {
                    "chat_id": int(r["chat_id"]),
                    "title": str(r["title"]),
                    "mode": str(r.get("mode") or "classic"),
                    "games_count": int(r["games_count"] or 0),
                    "members_count": int(r["members_cnt"] or 0),
                    "is_vip": bool(r.get("vip_until") and str(r["vip_until"]) > now_iso),
                }
                for r in top_rows
            ],
        }
        if limit == 10:
            self._cache_overall_group_stats = (now_m + 60.0, res)
        return dict(res)
