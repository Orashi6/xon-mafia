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
                    hero=get_hero("great_xon"),
                    hero_level=2,  # 45 + 1*5 = 50% active defense
                    items={"medkit": 1},
                ),
                5: PlayerState(
                    user_id=5,
                    full_name="Manyak",
                    role_id=RoleId.MANIAC,
                    hero=get_hero("great_xon"),
                    hero_level=3,  # +67% -> 167 dmg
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

            # Civilian took 50 dmg (50% blocked by Buyuk Xon Lv.2) -> 50 HP -> +40 Medkit = 90 HP!
            assert game.players[4].alive is True
            assert game.players[4].hp == 90
            assert game.players[4].damage_blocked == 50

            # Commissar had no Hero/Doctor -> eliminated by Manyak (167 dmg)
            assert game.players[3].alive is False
            assert game.players[5].kills == 1
            assert game.players[5].damage_dealt == 167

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


def test_lobby_single_join_button_and_one_game_per_group(tmp_path: Path):
    from bot.keyboards.builders import lobby_kb

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "lobby.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            gm = GameManager(bot=None, db=db, config=cfg)
            gm.bot_username = "xon_mafia_test_bot"

            ok1, _ = await gm.create_lobby(-100777, 1, "Creator")
            assert ok1 is True
            # Second game in same group MUST be rejected
            ok2, msg2 = await gm.create_lobby(-100777, 2, "Other")
            assert ok2 is False
            assert "allaqachon" in msg2

            game = gm.get_game(-100777)
            assert game is not None
            await gm.join_lobby(-100777, 1, "Azimjon")
            lobby_txt = gm.format_lobby_text(game)
            assert "Geroylar faol" not in lobby_txt
            assert "Ro'yxatdan o'tish davom etmoqda!" in lobby_txt
            assert "Ro'yhatdan o'tganlar:" in lobby_txt
            assert "Azimjon" in lobby_txt
            assert "Jami: 1 ta" in lobby_txt

            kb = lobby_kb(-100777, gm.bot_username)
            assert len(kb.inline_keyboard) == 1
            assert len(kb.inline_keyboard[0]) == 1
            btn = kb.inline_keyboard[0][0]
            assert btn.url == "https://t.me/xon_mafia_test_bot?start=join_-100777"

            await gm.stop_game(-100777)
        finally:
            await db.close()

    _run(scenario())


def test_commissar_shoot_hero_only_hp_and_multiplayer_voting_lynch(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "vote.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [(1, "Don"), (2, "Comm"), (3, "Doc"), (4, "CivA"), (5, "CivB")]:
                await db.ensure_user(uid, name)

            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-100888, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-100888] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Comm", role_id=RoleId.COMMISSAR),
                3: PlayerState(user_id=3, full_name="Doc", role_id=RoleId.DOCTOR),
                4: PlayerState(user_id=4, full_name="CivA", role_id=RoleId.CIVILIAN),
                5: PlayerState(user_id=5, full_name="CivB", role_id=RoleId.CIVILIAN),
            }

            # Alive list must NOT show HP
            alive_txt = gm.format_alive_list(game)
            assert "HP" not in alive_txt

            # Non-hero Commissar shoots Don -> lethal, no HP shown in report
            ok_shoot, _ = gm.submit_night_action(-100888, 2, "comm_shoot", 1)
            assert ok_shoot is True
            reports = await gm.resolve_night(game)
            assert len(reports) == 1
            assert game.players[1].alive is False
            assert "HP" not in reports[0]

            # Multi-player voting: 4 alive players (2, 3, 4, 5)
            vote_ev = game.begin_phase(GamePhase.VOTING)
            ok1, _, gmsg1 = gm.submit_day_vote(-100888, 2, 4, day_number=1)
            assert ok1 is True
            assert gmsg1 is not None and "➜" in gmsg1
            assert not vote_ev.is_set()
            assert game.phase == GamePhase.VOTING

            # Other players MUST still be able to vote!
            ok2, _, _ = gm.submit_day_vote(-100888, 3, 4, day_number=1)
            assert ok2 is True
            assert not vote_ev.is_set()

            ok3, _, _ = gm.submit_day_vote(-100888, 4, 3, day_number=1)
            assert ok3 is True
            assert not vote_ev.is_set()

            ok4, _, _ = gm.submit_day_vote(-100888, 5, 4, day_number=1)
            assert ok4 is True
            assert vote_ev.is_set()

            # Multi-player lynch: candidate=4, eligible voters=(2, 3, 5)
            game.lynch_candidate_id = 4
            game.lynch_votes.clear()
            lynch_ev = game.begin_phase(GamePhase.LYNCH)

            l1, _, y1, n1 = gm.submit_lynch_vote(-100888, 2, True, day_number=1)
            assert l1 is True and y1 == 1 and n1 == 0
            assert not lynch_ev.is_set()

            l2, _, y2, n2 = gm.submit_lynch_vote(-100888, 3, False, day_number=1)
            assert l2 is True and y2 == 1 and n2 == 1
            assert not lynch_ev.is_set()

            # Candidate cannot vote for themselves
            l_self, _, _, _ = gm.submit_lynch_vote(-100888, 4, False, day_number=1)
            assert l_self is False

            l3, _, y3, n3 = gm.submit_lynch_vote(-100888, 5, True, day_number=1)
            assert l3 is True and y3 == 2 and n3 == 1
            assert lynch_ev.is_set()
        finally:
            await db.close()

    _run(scenario())


def test_finish_game_winners_losers_in_group_and_rewards_in_dm(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "finish.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [(1, "Don"), (2, "Doc"), (3, "Civ"), (4, "DeadCiv")]:
                await db.ensure_user(uid, name)

            group_msgs = []
            dm_msgs = {}

            gm = GameManager(bot=None, db=db, config=cfg)

            async def fake_send_group(chat_id, text, reply_markup=None):
                group_msgs.append((chat_id, text))

            async def fake_send_dm(user_id, text, reply_markup=None):
                dm_msgs[user_id] = text
                return True

            gm._send_group = fake_send_group
            gm._send_dm = fake_send_dm

            game = GameState(chat_id=-100999, creator_id=1, phase=GamePhase.DAY, day_number=2)
            gm.games[-100999] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON, alive=False),
                2: PlayerState(user_id=2, full_name="Doc", role_id=RoleId.DOCTOR, alive=True),
                3: PlayerState(user_id=3, full_name="Civ", role_id=RoleId.CIVILIAN, alive=True),
                4: PlayerState(user_id=4, full_name="DeadCiv", role_id=RoleId.CIVILIAN, alive=False),
            }

            await gm._finish_game(game, "peaceful")

            assert len(group_msgs) == 1
            group_txt = group_msgs[0][1]
            assert "O'yin tugadi!" in group_txt
            assert "G'oliblar:" in group_txt
            assert "Boshqa ishtirokchilar:" in group_txt
            assert "O'yin davomiyligi:" in group_txt
            assert "Doc" in group_txt and "Civ" in group_txt and "Don" in group_txt
            # DeadCiv is Peaceful but DIED -> must appear in Boshqa ishtirokchilar, NOT G'oliblar!
            winners_part, others_part = group_txt.split("Boshqa ishtirokchilar:", 1)
            assert "Doc" in winners_part and "Civ" in winners_part
            assert "DeadCiv" not in winners_part and "DeadCiv" in others_part
            # Rewards must NOT be shown in group summary, only sent in DMs
            assert f"+{cfg.win_coin_reward}" not in group_txt
            assert "💵" not in group_txt
            assert "💎" not in group_txt

            # Every player received personal DM with their reward; dead teammate did NOT win
            assert set(dm_msgs.keys()) == {1, 2, 3, 4}
            assert f"+{cfg.win_coin_reward:,}" in dm_msgs[2]
            assert f"+{cfg.win_olmos_reward:,}" in dm_msgs[2]
            assert f"+{cfg.participation_coin_reward:,}" in dm_msgs[1]
            assert f"+{cfg.participation_coin_reward:,}" in dm_msgs[4]
            assert f"+{cfg.win_olmos_reward:,}" not in dm_msgs[4]
            assert "g'alaba" in dm_msgs[2].lower()
            assert "mag'lubiyat" in dm_msgs[1].lower()
            assert "halok" in dm_msgs[4].lower()

            dead_civ_prof = await db.get_user(4)
            assert dead_civ_prof is not None and dead_civ_prof.wins == 0 and dead_civ_prof.games_played == 1
        finally:
            await db.close()

    _run(scenario())


def test_lobby_pin_on_create_and_unpin_on_finish_and_stop(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "pin.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            events = []

            class FakeMsg:
                message_id = 4242

            class FakeBot:
                async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                    return FakeMsg()

                async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
                    events.append(("pin", chat_id, message_id))

                async def unpin_chat_message(self, chat_id, message_id):
                    events.append(("unpin", chat_id, message_id))

                async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
                    pass

            gm = GameManager(bot=FakeBot(), db=db, config=cfg)
            await gm.create_lobby(-10042, 1, "Creator")
            assert ("pin", -10042, 4242) in events

            await gm.stop_game(-10042)
            assert ("unpin", -10042, 4242) in events

            # Also verify unpin on _finish_game
            events.clear()
            await db.ensure_user(1, "Winner")
            game = GameState(chat_id=-10043, creator_id=1, phase=GamePhase.DAY, lobby_message_id=999)
            gm.games[-10043] = game
            game.players = {1: PlayerState(user_id=1, full_name="Winner", role_id=RoleId.CIVILIAN)}
            await gm._finish_game(game, "peaceful")
            assert ("unpin", -10043, 999) in events
        finally:
            await db.close()

    _run(scenario())
