from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import Database
from bot.game.engine import GameManager
from bot.game.state import GamePhase, GameState, PlayerState
from bot.handlers.admin import build_csv_bytes, build_server_monitor_text
from bot.handlers.private import _build_leaderboard_text
from bot.models.heroes import get_hero
from bot.models.roles import RoleId, build_role_pool, distribute_roles


def _run(coro):
    return asyncio.run(coro)


def test_mega_mode_never_assigns_civilian(tmp_path: Path):
    for count in (4, 5, 6, 8, 12, 16, 20, 24):
        pool = build_role_pool(count, mega_mode=True)
        assert len(pool) == count
        assert RoleId.CIVILIAN not in pool
        assert RoleId.DON in pool

    # Even if many roles are disabled, Mega Mode still assigns zero Civilians
    many_disabled = {
        RoleId.LOVER, RoleId.SNIPER, RoleId.WIZARD, RoleId.DUBLYOR,
        RoleId.JOURNALIST, RoleId.KAMIKAZE, RoleId.SUICIDE, RoleId.ANGEL,
    }
    roles = distribute_roles(list(range(1, 13)), disabled_roles=many_disabled, mega_mode=True)
    assert len(roles) == 12
    assert RoleId.CIVILIAN not in roles.values()

    # Engine-level assign_roles in mega mode
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "mega.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-1001, creator_id=1, mode="mega")
            for uid in range(1, 9):
                await db.ensure_user(uid, f"P{uid}")
                game.players[uid] = PlayerState(user_id=uid, full_name=f"P{uid}")
            await gm.assign_roles(game)
            assert all(p.role_id != RoleId.CIVILIAN for p in game.players.values())
        finally:
            await db.close()

    _run(scenario())


def test_sergeant_watcher_angel_and_no_repeat_rule(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "roles5.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in range(1, 8):
                await db.ensure_user(uid, f"Player{uid}")

            dms = []
            group_msgs = []
            gm = GameManager(bot=None, db=db, config=cfg)

            async def fake_dm(uid, text, reply_markup=None):
                dms.append((uid, text))
                return True

            async def fake_group(chat_id, text, reply_markup=None):
                group_msgs.append(text)

            gm._send_dm = fake_dm
            gm._send_group = fake_group

            game = GameState(chat_id=-1002, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-1002] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Comm", role_id=RoleId.COMMISSAR),
                3: PlayerState(user_id=3, full_name="Sgt", role_id=RoleId.SERGEANT),
                4: PlayerState(user_id=4, full_name="Watcher", role_id=RoleId.WATCHER),
                5: PlayerState(user_id=5, full_name="Doc", role_id=RoleId.DOCTOR),
                6: PlayerState(user_id=6, full_name="Angel", role_id=RoleId.ANGEL),
                7: PlayerState(user_id=7, full_name="Civ", role_id=RoleId.CIVILIAN),
            }

            # Night 1:
            # - Comm checks Don(1) -> Sergeant(3) should ALSO receive check report!
            # - Don kills Comm(2) -> Sergeant(3) should auto-promote to Commissar!
            # - Watcher(4) watches Comm(2) -> should see Don visited Comm!
            # - Doc(5) heals Civ(7)
            assert gm.submit_night_action(-1002, 2, "comm_check", 1)[0] is True
            assert gm.submit_night_action(-1002, 1, "mafia", 2)[0] is True
            assert gm.submit_night_action(-1002, 4, "watcher", 2)[0] is True
            assert gm.submit_night_action(-1002, 5, "doctor", 7)[0] is True

            await gm.resolve_night(game)

            # Sergeant received Commissar check AND was promoted to Commissar!
            sgt_dms = [txt for uid, txt in dms if uid == 3]
            assert any("Komissar hisoboti" in txt and "Mafiya" in txt for txt in sgt_dms)
            assert game.players[2].alive is False
            assert game.players[3].role_id == RoleId.COMMISSAR
            assert any("Serjant" in m for m in group_msgs)

            # Watcher saw Don visit Comm!
            watcher_dms = [txt for uid, txt in dms if uid == 4]
            assert any("Don" in txt for txt in watcher_dms)

            # Night 2: No-repeat target check for Doctor(5) on Civ(7) and Watcher(4) on anyone
            game.day_number = 2
            game.phase = GamePhase.NIGHT
            ok_rep, rep_msg = gm.submit_night_action(-1002, 5, "doctor", 7)
            assert ok_rep is False and "ketma-ket" in rep_msg
            assert gm.submit_night_action(-1002, 5, "doctor", 3)[0] is True

            # Angel(6) resurrects dead Comm(2)!
            ok_ang, _ = gm.submit_night_action(-1002, 6, "angel", 2)
            assert ok_ang is True
            reports2 = await gm.resolve_night(game)
            assert game.players[2].alive is True
            assert game.players[6].angel_revive_used is True
            assert any("TIRILISH" in r for r in reports2)

            # Angel cannot resurrect a second time
            game.players[7].alive = False
            game.day_number = 3
            game.phase = GamePhase.NIGHT
            ok_ang2, _ = gm.submit_night_action(-1002, 6, "angel", 7)
            assert ok_ang2 is False
        finally:
            await db.close()

    _run(scenario())


def test_mayor_double_vote_and_judge_veto(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "mj.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-1003, creator_id=1, phase=GamePhase.LYNCH, day_number=1)
            gm.games[-1003] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Mayor", role_id=RoleId.MAYOR),
                3: PlayerState(user_id=3, full_name="Judge", role_id=RoleId.JUDGE),
                4: PlayerState(user_id=4, full_name="Civ", role_id=RoleId.CIVILIAN),
            }
            game.lynch_candidate_id = 1

            # Mayor votes YES -> counts as 2 votes!
            ok_m, _, yes_c, no_c = gm.submit_lynch_vote(-1003, 2, True, day_number=1)
            assert ok_m is True and yes_c == 2 and no_c == 0

            # Civ votes NO -> counts as 1 vote (total 2 vs 1)
            ok_c, _, yes_c2, no_c2 = gm.submit_lynch_vote(-1003, 4, False, day_number=1)
            assert ok_c is True and yes_c2 == 2 and no_c2 == 1

            # Judge triggers Veto -> spares candidate & signals phase done!
            ok_v, v_msg = gm.submit_judge_veto(-1003, 3, day_number=1)
            assert ok_v is True and "Veto" in v_msg
            assert game.judge_vetoed_today is True
            assert game.players[3].judge_veto_used is True
            assert game.phase_done_event.is_set()

            # Judge cannot veto twice
            ok_v2, _ = gm.submit_judge_veto(-1003, 3, day_number=1)
            assert ok_v2 is False
        finally:
            await db.close()

    _run(scenario())


def test_role_shop_vip_badges_lastwords_and_period_top(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "shop_top.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in range(1, 6):
                await db.ensure_user(uid, f"U{uid}")
            await db.add_balance(1, coin=5000, olmos=100, reason="test")

            # Admin edits Role Shop price dynamically
            await db.set_role_price("angel", coin=0, olmos=12)
            assert await db.get_role_price("angel") == (0, 12)

            # Player 1 buys Angel role for next game
            ok_b, _ = await db.buy_role(1, "angel")
            assert ok_b is True
            u1 = await db.get_user(1)
            assert u1 is not None and u1.queued_role == "angel" and u1.olmos == 5 + 100 - 12

            # Cannot double-buy while one is queued
            ok_b2, _ = await db.buy_role(1, "don")
            assert ok_b2 is False

            # Assign roles in a new game -> Player 1 MUST get Angel and queued_role cleared!
            gm = GameManager(bot=None, db=db, config=cfg)
            game = GameState(chat_id=-1004, creator_id=1)
            for uid in range(1, 6):
                game.players[uid] = PlayerState(user_id=uid, full_name=f"U{uid}")
            await gm.assign_roles(game)
            assert game.players[1].role_id == RoleId.ANGEL
            u1_after = await db.get_user(1)
            assert u1_after is not None and u1_after.queued_role is None

            # VIP badge: non-VIP rejected, VIP succeeds
            ok_nv, _ = await db.set_vip_badge(2, "🔥")
            assert ok_nv is False
            await db.buy_vip(1, days=30)
            ok_v, _ = await db.set_vip_badge(1, "🔥")
            assert ok_v is True
            u1_vip = await db.get_user(1)
            assert u1_vip is not None and u1_vip.vip_badge == "🔥"

            # Pre-saved /lastwords publishes immediately on death
            ok_lw, _ = await db.set_last_words(1, "Mafiyani topinglar!")
            assert ok_lw is True
            u1_lw = await db.get_user(1)
            assert u1_lw is not None and u1_lw.last_words == "Mafiyani topinglar!"

            published = []

            async def fake_group(chat_id, text, reply_markup=None):
                published.append(text)

            gm._send_group = fake_group
            lw_game = GameState(chat_id=-1004, creator_id=1, phase=GamePhase.DAY)
            p1 = PlayerState(user_id=1, full_name="U1", role_id=RoleId.DOCTOR, alive=False, last_words=u1_lw.last_words)
            lw_game.players = {
                1: p1,
                2: PlayerState(user_id=2, full_name="Don", role_id=RoleId.DON, alive=True),
                3: PlayerState(user_id=3, full_name="Comm", role_id=RoleId.COMMISSAR, alive=True),
                4: PlayerState(user_id=4, full_name="Civ", role_id=RoleId.CIVILIAN, alive=True),
            }
            await gm.open_last_will(lw_game, [p1])
            assert any("Mafiyani topinglar!" in m for m in published)

            # Time-windowed TOP (day1 / day7 / day30) populated via finish_game_batch
            await db.finish_game_batch(
                -1004,
                [
                    {"user_id": 1, "full_name": "U1", "won": True, "kills": 2, "reward_coin": 100, "reward_olmos": 1},
                    {"user_id": 2, "full_name": "U2", "won": False, "kills": 0, "reward_coin": 30, "reward_olmos": 0},
                ],
            )
            top1 = await db.get_period_leaderboard(days=1, limit=5)
            assert len(top1) == 2 and top1[0]["user_id"] == 1 and top1[0]["points"] == 16
            top_txt = await _build_leaderboard_text(db, "day7")
            assert "HAFTALIK" in top_txt and "U1" in top_txt
        finally:
            await db.close()

    _run(scenario())


def test_extended_clans_xp_requests_and_treasury(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "clans_ext.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Leader")
            await db.ensure_user(2, "Recruit")
            await db.add_balance(1, coin=5000, olmos=20, reason="test")
            await db.add_balance(2, coin=1000, olmos=10, reason="test")

            assert (await db.create_clan(1, "XON", "Buyuk Xonlar"))[0] is True
            # Make clan closed (approval required)
            assert (await db.set_clan_open(1, False))[0] is True

            # Recruit tries to join -> creates join request instead of immediate join
            ok_req, msg_req = await db.join_clan(2, "XON")
            assert ok_req is True and "ariza" in msg_req.lower()
            assert await db.get_user_clan(2) is None

            clan = await db.get_user_clan(1)
            assert clan is not None
            reqs = await db.list_clan_requests(clan.id)
            assert len(reqs) == 1 and reqs[0]["user_id"] == 2

            # Leader approves request
            assert (await db.approve_clan_request(1, 2))[0] is True
            assert (await db.get_user_clan(2)) is not None

            # Treasury deposit & payout
            assert (await db.deposit_clan_treasury(2, "xon_coin", 500))[0] is True
            assert (await db.deposit_clan_treasury(2, "olmos", 3))[0] is True
            clan2 = await db.get_user_clan(1)
            assert clan2 is not None and clan2.treasury_coin == 500 and clan2.treasury_olmos == 3

            assert (await db.payout_clan_treasury(1, 2, "xon_coin", 300))[0] is True
            clan3 = await db.get_user_clan(1)
            assert clan3 is not None and clan3.treasury_coin == 200

            # Clan XP levels up clan and increases max_members!
            for _ in range(5):
                await db.record_clan_game_result(1, won=True, kills=1)  # 30 XP each -> 150 XP -> Lv.2!
            clan_lv = await db.get_user_clan(1)
            assert clan_lv is not None and clan_lv.level >= 2 and clan_lv.max_members > 15
        finally:
            await db.close()

    _run(scenario())


def test_group_timers_toggles_tep_2x_event_subadmins_monitor_csv_recovery(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", admin_ids={1}, database_path=str(tmp_path / "admin_ext.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in (1, 2, 3, 4):
                await db.ensure_user(uid, f"User{uid}")
            await db.add_balance(2, coin=5000, olmos=50, reason="test")
            await db.buy_hero(2, "great_xon")
            await db.buy_item(2, "shield")

            # Group custom timers + disallow items & heroes
            gs = await db.update_group_settings(
                -10055,
                mode="mega",
                lobby_time=60,
                night_time=25,
                day_time=30,
                vote_time=20,
                allow_items=False,
                allow_heroes=False,
            )
            assert gs.lobby_time == 60 and gs.night_time == 25 and gs.allow_items is False and gs.allow_heroes is False

            # Enable 2x Event
            assert await db.set_double_event(True) is True

            gm = GameManager(bot=None, db=db, config=cfg)
            await gm.create_lobby(-10055, 1, "User1")
            await gm.join_lobby(-10055, 1, "User1")
            await gm.join_lobby(-10055, 2, "User2")
            await gm.join_lobby(-10055, 3, "User3")
            await gm.join_lobby(-10055, 4, "User4")

            game = gm.get_game(-10055)
            assert game is not None
            assert gm._phase_durations(game)[:3] == (25, 30, 20)
            # Hero & items disabled in this group!
            assert game.players[2].hero is None and game.players[2].items == {}
            assert "2X EVENT" in gm.format_lobby_text(game)
            assert "MEGA REJIM" in gm.format_lobby_text(game)

            # Active game chat persisted for restart recovery
            recovered_ids = await db.pop_interrupted_game_chats()
            assert -10055 in recovered_ids
            assert await db.pop_interrupted_game_chats() == []

            # /tep kick player #4 during active game
            game.phase = GamePhase.DAY
            game.players[1].role_id = RoleId.DON
            game.players[2].role_id = RoleId.DOCTOR
            game.players[3].role_id = RoleId.COMMISSAR
            game.players[4].role_id = RoleId.WATCHER
            ok_tep, _ = await gm.kick_player_from_game(-10055, "4")
            assert ok_tep is True
            assert game.players[4].alive is False

            # 2x Event doubles Coin reward in _finish_game!
            bal_before = (await db.get_user(2)).xon_coin
            game.players[1].alive = False
            await gm._finish_game(game, "peaceful")
            bal_after = (await db.get_user(2)).xon_coin
            assert (bal_after - bal_before) == cfg.win_coin_reward * 2

            # Sub-Admins
            await db.add_sub_admin(2, added_by=1)
            assert await db.is_sub_admin(2) is True
            assert len(await db.list_sub_admins()) == 1
            assert await db.remove_sub_admin(2) is True
            assert await db.is_sub_admin(2) is False

            # Admin Log Chat & Group Broadcast IDs
            assert await db.set_admin_log_chat(-100999) == -100999
            assert await db.get_admin_log_chat() == -100999
            assert -10055 in await db.get_all_group_chat_ids()

            # Server Monitoring text & CSV export
            mon = await build_server_monitor_text(db, gm)
            assert "RAM:" in mon and "DB Ping:" in mon and "Uptime:" in mon

            await db.log_admin_action(1, "test_action", "target", "ok")
            audit_csv = build_csv_bytes(
                await db.get_audit_csv_rows(),
                ["id", "admin_id", "action", "target", "details", "created_at"],
            )
            assert b"test_action" in audit_csv
            olmos_csv = build_csv_bytes(
                await db.get_olmos_tx_csv_rows(),
                ["id", "user_id", "full_name", "currency", "amount", "reason", "created_at"],
            )
            assert b"olmos" in olmos_csv
        finally:
            await db.close()

    _run(scenario())
