from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import Database
from bot.game.combat import (
    calculate_defense_pct,
    calculate_hero_strike_damage,
    resolve_attack,
)
from bot.game.engine import GameManager
from bot.game.state import GamePhase, GameState, PlayerState
from bot.handlers.admin import _run_broadcast
from bot.middlewares.force_sub import get_missing_channels
from bot.models.heroes import get_hero
from bot.models.roles import RoleId


def _run(coro):
    return asyncio.run(coro)


def test_stars_packages_payments_and_vip(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "stars.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            u = await db.ensure_user(101, "StarBuyer", "buyer")
            assert u.is_vip is False

            # Default packages exist and admin can add/edit/delete
            pkgs = await db.get_star_packages()
            assert len(pkgs) >= 3
            pkgs2 = await db.set_star_package(150, 175)
            assert any(p.olmos == 150 and p.stars == 175 for p in pkgs2)
            pkgs3 = await db.delete_star_package(150)
            assert not any(p.olmos == 150 for p in pkgs3)

            # Record a Telegram Stars payment -> credits Olmos & logs Stars revenue
            after_pay = await db.record_star_payment(101, olmos=75, stars=90, charge_id="chg_123")
            assert after_pay is not None
            assert after_pay.olmos == cfg.starting_olmos + 75

            stats = await db.get_bot_stats()
            assert stats["total_stars_earned"] == 90
            assert stats["star_payments_count"] == 1

            # Admin configures VIP price and user buys VIP with Olmos
            assert await db.set_vip_price(50) == 50
            ok_vip, _ = await db.buy_vip(101, days=30)
            assert ok_vip is True
            u_vip = await db.get_user(101)
            assert u_vip is not None and u_vip.is_vip is True
            assert u_vip.olmos == cfg.starting_olmos + 75 - 50
        finally:
            await db.close()

    _run(scenario())


def test_vip_combat_super_shield_and_double_reward(tmp_path: Path):
    # VIP adds +5% Hero Damage and +5% Hero Defense
    hero = get_hero("great_xon")
    assert hero is not None
    don_normal = PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON, hero=hero, hero_level=1, is_vip=False)
    don_vip = PlayerState(user_id=2, full_name="DonVIP", role_id=RoleId.DON, hero=hero, hero_level=1, is_vip=True)
    _, pct_norm = calculate_hero_strike_damage(don_normal)
    _, pct_vip = calculate_hero_strike_damage(don_vip)
    assert pct_vip == pct_norm + 5

    civ_norm = PlayerState(user_id=3, full_name="C", role_id=RoleId.CIVILIAN, hero=hero, hero_level=1, hero_shield_active=True, is_vip=False)
    civ_vip = PlayerState(user_id=4, full_name="CV", role_id=RoleId.CIVILIAN, hero=hero, hero_level=1, hero_shield_active=True, is_vip=True)
    assert calculate_defense_pct(civ_vip)[0] == calculate_defense_pct(civ_norm)[0] + 5

    # Super Shield blocks TWO lethal hits in the same game!
    attacker = PlayerState(user_id=10, full_name="Don", role_id=RoleId.DON)
    defender = PlayerState(user_id=11, full_name="Lucky", role_id=RoleId.CIVILIAN, items={"super_shield": 1})

    out1 = resolve_attack(attacker, defender)
    assert out1.saved_by_shield_item is True
    assert out1.consumed_super_shield is True
    assert defender.alive is True
    assert defender.super_shield_charges == 1

    out2 = resolve_attack(attacker, defender)
    assert out2.saved_by_shield_item is True
    assert out2.consumed_super_shield is False
    assert defender.alive is True
    assert defender.super_shield_charges == 0

    out3 = resolve_attack(attacker, defender)
    assert out3.killed is True
    assert defender.alive is False

    # Double Reward item doubles Xon Coin game payout
    async def check_double_reward():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "dbl.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Winner")
            await db.add_balance(1, olmos=20)
            ok_buy, _ = await db.buy_item(1, "double_reward", qty=1)
            assert ok_buy is True

            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-100222, creator_id=1, phase=GamePhase.DAY)
            gm.games[-100222] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Winner", role_id=RoleId.CIVILIAN, items={"double_reward": 1}),
            }
            before = (await db.get_user(1)).xon_coin
            await gm._finish_game(game, "peaceful")
            after = (await db.get_user(1)).xon_coin
            assert after - before == cfg.win_coin_reward * 2
            assert (await db.get_user_items(1)).get("double_reward", 0) == 0
        finally:
            await db.close()

    _run(check_double_reward())


def test_force_subscribe_news_and_broadcast(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "growth.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "U1")
            await db.ensure_user(2, "U2")
            await db.ensure_user(3, "BannedU")
            await db.set_banned(3, True)

            # Force subscribe channels CRUD + membership check
            await db.add_required_channel("@xon_news", "Xon News", "https://t.me/xon_news")
            await db.add_required_channel("@xon_chat", "Xon Chat", "https://t.me/xon_chat")
            channels = await db.list_required_channels()
            assert len(channels) == 2

            class FakeMember:
                def __init__(self, status):
                    self.status = status

            class FakeBot:
                def __init__(self):
                    self.sent_texts = []

                async def get_chat_member(self, chat_id, user_id):
                    if chat_id == "@xon_news":
                        return FakeMember("member")
                    return FakeMember("left")

                async def send_message(self, chat_id, text, parse_mode=None):
                    self.sent_texts.append((chat_id, text))

            fake_bot = FakeBot()
            missing = await get_missing_channels(fake_bot, db, user_id=1)
            assert len(missing) == 1
            assert missing[0].channel_id == "@xon_chat"

            assert await db.remove_required_channel("@xon_chat") is True
            assert len(await db.list_required_channels()) == 1

            # Broadcast sends only to non-banned users (1 and 2, NOT 3)
            sent, failed = await _run_broadcast(fake_bot, db, text="Salom hammaga!")
            assert sent == 2 and failed == 0
            assert {uid for uid, _ in fake_bot.sent_texts} == {1, 2}
        finally:
            await db.close()

    _run(scenario())
