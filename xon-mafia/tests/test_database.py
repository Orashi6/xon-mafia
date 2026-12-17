from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import (
    Database,
    convert_placeholders,
    is_postgres_dsn,
    prepare_neon_dsn,
)


def _run(coro):
    return asyncio.run(coro)


def test_neon_dsn_parsing_and_placeholders():
    raw_neon = (
        "postgres://neondb_owner:secret123@ep-cool-sky-123456-pooler.us-east-2.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require"
    )
    assert is_postgres_dsn(raw_neon) is True
    assert is_postgres_dsn("xon_mafia.db") is False

    clean_dsn, ssl_opt = prepare_neon_dsn(raw_neon)
    assert clean_dsn.startswith("postgresql://neondb_owner:secret123@")
    assert "channel_binding" not in clean_dsn
    assert "sslmode" not in clean_dsn
    assert ssl_opt == "require"

    no_ssl_dsn, ssl_disabled = prepare_neon_dsn("postgresql://u:p@localhost/db?sslmode=disable")
    assert ssl_disabled is False
    assert "sslmode" not in no_ssl_dsn

    converted = convert_placeholders(
        "UPDATE users SET xon_coin = xon_coin - ?, olmos = olmos + ? WHERE user_id = ?"
    )
    assert converted == "UPDATE users SET xon_coin = xon_coin - $1, olmos = olmos + $2 WHERE user_id = $3"


def test_postgres_backend_detection():
    cfg = Config(bot_token="test")
    pg_db = Database("postgresql://user:pass@ep-test-pooler.aws.neon.tech/neondb?sslmode=require", cfg)
    assert pg_db.backend == "postgres"
    assert "Neon PostgreSQL" in pg_db.backend_label

    sq_db = Database("xon_mafia.db", cfg)
    assert sq_db.backend == "sqlite"


def test_neon_init_passes_pooler_safe_options(monkeypatch):
    import asyncpg

    captured_kwargs = {}
    executed_sql = []

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        async def execute(self, sql, *args):
            executed_sql.append((sql, args))

        async def fetchrow(self, sql, *args):
            executed_sql.append((sql, args))
            return None

        def transaction(self):
            return FakeTx()

    class FakeAcquire:
        def __init__(self, conn):
            self.conn = conn

        async def __aenter__(self):
            return self.conn

        async def __aexit__(self, *args):
            return False

    class FakePool:
        def __init__(self):
            self.conn = FakeConn()
            self.closed = False

        def acquire(self):
            return FakeAcquire(self.conn)

        async def close(self):
            self.closed = True

    fake_pool = FakePool()

    async def fake_create_pool(**kwargs):
        captured_kwargs.update(kwargs)
        return fake_pool

    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)

    async def run_init():
        cfg = Config(bot_token="test")
        dsn = (
            "postgresql://neondb_owner:pw@ep-demo-pooler.us-east-2.aws.neon.tech"
            "/neondb?sslmode=require&channel_binding=require"
        )
        db = Database(dsn, cfg)
        await db.init()
        assert await db.get_user(9999999999) is None
        await db.close()

    _run(run_init())

    assert captured_kwargs["statement_cache_size"] == 0
    assert captured_kwargs["ssl"] == "require"
    assert "channel_binding" not in captured_kwargs["dsn"]
    assert fake_pool.closed is True
    # Schema statements + get_user query ($1 placeholder)
    assert any("CREATE TABLE IF NOT EXISTS users" in sql for sql, _ in executed_sql)
    assert any("BIGINT PRIMARY KEY" in sql for sql, _ in executed_sql)
    assert any("SELECT * FROM users WHERE user_id = $1" in sql for sql, _ in executed_sql)


def test_economy_heroes_and_items_lifecycle(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "test.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()

        try:
            u1 = await db.ensure_user(1001, "Azimjon", "azim")
            u2 = await db.ensure_user(1002, "Sardor", "sardor")
            assert u1.xon_coin == cfg.starting_xon_coin
            assert u1.olmos == cfg.starting_olmos

            # Daily bonus works once, rejected second time
            ok, _ = await db.claim_daily_bonus(1001)
            assert ok is True
            ok2, _ = await db.claim_daily_bonus(1001)
            assert ok2 is False

            # Add funds and test Option B exchange (Coin->Olmos allowed up to daily limit; Olmos->Coin disabled by default)
            await db.add_balance(1001, coin=40000, olmos=600, reason="test_topup")
            ok_ex, _ = await db.exchange_coin_to_olmos(1001, 4)
            assert ok_ex is True
            ok_ex_blocked, _ = await db.exchange_olmos_to_coin(1001, 2)
            assert ok_ex_blocked is False
            await db.set_olmos_sell_enabled(True)
            ok_ex2, _ = await db.exchange_olmos_to_coin(1001, 2)
            assert ok_ex2 is True

            # Transfer coin & olmos to u2
            ok_tr, _ = await db.transfer_currency(1001, 1002, "xon_coin", 500)
            assert ok_tr is True
            ok_tr2, _ = await db.transfer_currency(1001, 1002, "olmos", 3)
            assert ok_tr2 is True
            u2_after = await db.get_user(1002)
            assert u2_after is not None
            assert u2_after.xon_coin == cfg.starting_xon_coin + 500
            assert u2_after.olmos == cfg.starting_olmos + 3

            # Buy exclusive Buyuk Xon hero and upgrade up to level 6
            ok_h1, _ = await db.buy_hero(1001, "great_xon")
            assert ok_h1 is True
            active = await db.get_active_hero(1001)
            assert active is not None
            assert active.hero.id == "great_xon"
            assert active.level == 1

            ok_eq, _ = await db.equip_hero(1001, "great_xon")
            assert ok_eq is True

            # Upgrade hero up to level 6 (tests both coin-only and coin+olmos tiers)
            for expected_lvl in range(2, 7):
                ok_up, _ = await db.upgrade_hero(1001, "great_xon")
                assert ok_up is True
                owned = await db.get_owned_hero(1001, "great_xon")
                assert owned is not None
                assert owned.level == expected_lvl

            # Buy & consume shop item
            ok_item, _ = await db.buy_item(1001, "shield", qty=2)
            assert ok_item is True
            inv = await db.get_user_items(1001)
            assert inv["shield"] == 2
            assert await db.consume_item(1001, "shield") is True
            inv2 = await db.get_user_items(1001)
            assert inv2["shield"] == 1

            # Record game result & check leaderboard
            await db.record_game_result(
                user_id=1001,
                won=True,
                kills=2,
                damage_dealt=260,
                damage_blocked=40,
                reward_coin=330,
                reward_olmos=3,
            )
            top = await db.get_leaderboard("wins", limit=5)
            assert top[0].user_id == 1001
            assert top[0].wins == 1

            stats = await db.get_bot_stats()
            assert stats["total_users"] == 2
            assert stats["total_heroes_owned"] == 1
        finally:
            await db.close()

    _run(scenario())
