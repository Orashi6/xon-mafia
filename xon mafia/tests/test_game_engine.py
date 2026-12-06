from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import Database
from bot.game.engine import GameManager
from bot.game.state import GamePhase, GameState, PlayerState
from bot.models.heroes import get_hero
from bot.models.roles import RoleId, distribute_roles


def _run(coro):
    return asyncio.run(coro)


def test_role_distribution_and_active_role_boost():
    for count in (4, 6, 8, 12, 16):
        ids = list(range(1, count + 1))
        roles = distribute_roles(ids, active_role_boost_ids={1})
        assert len(roles) == count
        assert RoleId.DON in roles.values()
        assert RoleId.DOCTOR in roles.values()
        assert RoleId.COMMISSAR in roles.values()
        # Player 1 had active_role boost, so must receive a special role
        assert roles[1] != RoleId.CIVILIAN


def test_night_resolution_with_hero_combat_and_win_check(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "engine.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()

        try:
            for uid, name in [(1, "Don"), (2, "Doc"), (3, "Comm"), (4, "Civ"), (5, "Manyak")]:
                await db.ensure_user(uid, name)
            await db.add_balance(4, coin=2000, reason="test")
            await db.buy_item(4, "medkit", qty=1)

            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-100123, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-100123] = game

            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Doc", role_id=RoleId.DOCTOR),
                3: PlayerState(user_id=3, full_name="Comm", role_id=RoleId.COMMISSAR),
                4: PlayerState(
                    user_id=4,
                    full_name="Civ",
                    role_id=RoleId.CIVILIAN,
                    hero=get_hero("frost_shield"),
                    hero_level=4,  # 35 + 3*5 = 50% active defense
                    items={"medkit": 1},
                ),
                5: PlayerState(
                    user_id=5,
                    full_name="Manyak",
                    role_id=RoleId.MANIAC,
                    hero=get_hero("shadow_assassin"),
                    hero_level=3,  # +46% -> 146 dmg
                ),
            }

            # Civilian activates Hero Shield, Don attacks Civilian, Manyak attacks Comm, Doc heals Doc
            ok_sh, _ = gm.submit_night_action(-100123, 4, "shield", 0)
            assert ok_sh is True
            ok_m, _ = gm.submit_night_action(-100123, 1, "mafia", 4)
            assert ok_m is True
            ok_mn, _ = gm.submit_night_action(-100123, 5, "maniac", 3)
            assert ok_mn is True
            ok_d, _ = gm.submit_night_action(-100123, 2, "doctor", 2)
            assert ok_d is True

            reports = await gm.resolve_night(game)
            assert len(reports) == 2

            # Civilian took 50 dmg (50% blocked by Frost Shield Lv.4) -> 50 HP -> +40 Medkit = 90 HP!
            assert game.players[4].alive is True
            assert game.players[4].hp == 90
            assert game.players[4].damage_blocked == 50

            # Commissar had no Hero/Doctor -> eliminated by Manyak (146 dmg)
            assert game.players[3].alive is False
            assert game.players[5].kills == 1
            assert game.players[5].damage_dealt == 146

            # Medkit consumed from DB
            inv4 = await db.get_user_items(4)
            assert inv4.get("medkit", 0) == 0

            # Game continues (Don, Doc, Civ, Manyak alive)
            assert game.check_winner() is None

            # Eliminate Don and Manyak -> Peaceful wins!
            game.players[1].alive = False
            game.players[5].alive = False
            assert game.check_winner() == "peaceful"
        finally:
            await db.close()

    _run(scenario())
