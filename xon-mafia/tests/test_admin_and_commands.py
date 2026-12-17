from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import Database
from bot.game.engine import GameManager
from bot.handlers.characters import (
    build_distribution_text,
    build_heroes_catalog_text,
    build_role_detail_text,
    build_roles_list_text,
)
from bot.handlers.private import parse_currency_transfer
from bot.models.roles import RoleId


def _run(coro):
    return asyncio.run(coro)


def test_parse_currency_transfer_all_group_formats():
    # /money default -> xon_coin
    assert parse_currency_transfer(["500"], has_reply=True, default_currency="xon_coin") == (None, "xon_coin", 500)
    assert parse_currency_transfer(["@ali", "500"], has_reply=False, default_currency="xon_coin") == ("@ali", "xon_coin", 500)

    # /give default -> olmos
    assert parse_currency_transfer(["5"], has_reply=True, default_currency="olmos") == (None, "olmos", 5)
    assert parse_currency_transfer(["@ali", "5"], has_reply=False, default_currency="olmos") == ("@ali", "olmos", 5)
    assert parse_currency_transfer(["12345", "3"], has_reply=False, default_currency="olmos") == ("12345", "olmos", 3)

    # Explicit currency overrides still work for both commands
    assert parse_currency_transfer(["coin", "250"], has_reply=True, default_currency="olmos") == (None, "xon_coin", 250)
    assert parse_currency_transfer(["250", "coin"], has_reply=True, default_currency="olmos") == (None, "xon_coin", 250)
    assert parse_currency_transfer(["olmos", "10"], has_reply=True, default_currency="xon_coin") == (None, "olmos", 10)
    assert parse_currency_transfer(["10", "olmos"], has_reply=True, default_currency="xon_coin") == (None, "olmos", 10)
    assert parse_currency_transfer(["@ali", "coin", "500"], has_reply=False, default_currency="olmos") == ("@ali", "xon_coin", 500)
    assert parse_currency_transfer(["@ali", "500", "coin"], has_reply=False, default_currency="olmos") == ("@ali", "xon_coin", 500)
    assert parse_currency_transfer(["@ali", "olmos", "7"], has_reply=False, default_currency="xon_coin") == ("@ali", "olmos", 7)
    assert parse_currency_transfer(["@ali", "7", "olmos"], has_reply=False, default_currency="xon_coin") == ("@ali", "olmos", 7)
    assert parse_currency_transfer(["12345", "olmos", "3"], has_reply=False, default_currency="xon_coin") == ("12345", "olmos", 3)

    # Non-transfer / invalid
    assert parse_currency_transfer([], has_reply=True) is None
    assert parse_currency_transfer(["@ali"], has_reply=False) is None
    assert parse_currency_transfer(["500"], has_reply=False) is None
    assert parse_currency_transfer(["@ali", "unknown", "10"], has_reply=False) is None


def test_characters_and_roles_encyclopedia():
    roles_txt = build_roles_list_text()
    assert "Don" in roles_txt
    assert "Tinch aholi" in roles_txt
    assert "Damage beruvchi rollar" in roles_txt
    assert "Tinch / Himoyaviy rollar" in roles_txt

    for rid in RoleId:
        detail = build_role_detail_text(rid)
        assert detail

    heroes_txt = build_heroes_catalog_text()
    assert "Buyuk Xon" in heroes_txt
    assert "Temir Soqchi" not in heroes_txt

    dist_txt = build_distribution_text()
    assert "4 kishi" in dist_txt
    assert "12 kishi" in dist_txt


def test_admin_user_management_and_ban_enforcement(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", admin_ids={1}, database_path=str(tmp_path / "adm.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()

        try:
            await db.ensure_user(1, "Admin", "admin_boss")
            await db.ensure_user(2, "Azizbek", "aziz")
            await db.ensure_user(3, "Dilshod", "dilshod")

            # Pagination & search
            page1, total = await db.list_users(offset=0, limit=2)
            assert total == 3
            assert len(page1) == 2

            found = await db.search_users("aziz")
            assert len(found) == 1 and found[0].user_id == 2
            found_id = await db.search_users("3")
            assert len(found_id) == 1 and found_id[0].user_id == 3

            # Set balance & verify transactions
            u2 = await db.set_balance(2, coin=9999, olmos=77, reason="admin_set")
            assert u2 is not None
            assert u2.xon_coin == 9999
            assert u2.olmos == 77
            txs = await db.get_recent_transactions(2, limit=5)
            assert len(txs) >= 2

            # Grant hero + boost level
            ok_g, _ = await db.grant_hero(2, "great_xon", level=2)
            assert ok_g is True
            ok_b, _ = await db.boost_active_hero_level(2, delta=1)
            assert ok_b is True
            active = await db.get_active_hero(2)
            assert active is not None and active.level == 3

            # Record stats then reset
            await db.record_game_result(2, True, 3, 400, 50, 250, 3)
            u2_reset = await db.reset_user_stats(2)
            assert u2_reset is not None
            assert u2_reset.games_played == 0
            assert u2_reset.wins == 0
            assert u2_reset.kills == 0

            # Ban user and verify lobby join is rejected
            u3_ban = await db.set_banned(3, True)
            assert u3_ban is not None and u3_ban.is_banned is True

            gm = GameManager(bot=None, db=db, config=cfg)
            await gm.create_lobby(-100555, 1, "Admin", "admin_boss")
            ok_join, msg = await gm.join_lobby(-100555, 3, "Dilshod", "dilshod")
            assert ok_join is False
            assert "bloklangansiz" in msg
            await gm.stop_game(-100555)

            # Bot stats include banned count and transactions
            stats = await db.get_bot_stats()
            assert stats["total_users"] == 3
            assert stats["banned_users"] == 1
            assert stats["total_transactions"] > 0
        finally:
            await db.close()

    _run(scenario())


def test_configurable_welcome_bonus_from_admin(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", admin_ids={1}, database_path=str(tmp_path / "welcome.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            # Default welcome bonus
            assert await db.get_welcome_bonus() == (cfg.starting_xon_coin, cfg.starting_olmos)

            # Admin changes welcome bonus
            assert await db.set_welcome_bonus(coin=1250, olmos=12) == (1250, 12)

            # New user receives custom welcome bonus
            profile, is_new, granted = await db.ensure_user_with_status(501, "YangiUser", "yangi")
            assert is_new is True
            assert granted == (1250, 12)
            assert profile.xon_coin == 1250
            assert profile.olmos == 12

            # Existing user does NOT receive welcome bonus again
            profile2, is_new2, granted2 = await db.ensure_user_with_status(501, "YangiUser", "yangi")
            assert is_new2 is False
            assert granted2 == (0, 0)
            assert profile2.xon_coin == 1250
            assert profile2.olmos == 12
        finally:
            await db.close()

    _run(scenario())


def test_admin_ids_flexible_parsing_and_lower_rewards():
    from bot.config import _parse_admin_ids

    assert _parse_admin_ids("12345") == {12345}
    assert _parse_admin_ids("12345, 67890") == {12345, 67890}
    assert _parse_admin_ids("[12345 67890]") == {12345, 67890}
    assert _parse_admin_ids("") == set()

    cfg = Config(bot_token="test")
    assert cfg.win_coin_reward == 100
    assert cfg.win_olmos_reward == 1
    assert cfg.participation_coin_reward == 30
