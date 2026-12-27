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


def test_clan_wars_lifecycle_scoring_and_payout(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "clanwars.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [(1, "BossA"), (2, "BossB")]:
                await db.ensure_user(uid, name)
                await db.add_balance(uid, coin=5000, olmos=20, reason="test")

            assert (await db.create_clan(1, "ALPHA", "Alpha Clan"))[0] is True
            assert (await db.create_clan(2, "BETA", "Beta Clan"))[0] is True
            assert (await db.deposit_clan_treasury(1, "xon_coin", 1000))[0] is True
            assert (await db.deposit_clan_treasury(2, "xon_coin", 1000))[0] is True

            # Challenge BETA for 500 Coin
            ok_c, _ = await db.create_clan_war(1, "BETA", "xon_coin", 500)
            assert ok_c is True
            c1 = await db.get_user_clan(1)
            c2 = await db.get_user_clan(2)
            assert c1 is not None and c2 is not None
            assert c1.treasury_coin == 500  # 500 locked in war escrow

            wars = await db.get_clan_wars_for_clan(c2.id)
            assert len(wars) == 1 and wars[0].status == "pending"

            # Accept war -> locks BETA's 500 too
            ok_a, _ = await db.accept_clan_war(2, wars[0].id, duration_hours=24)
            assert ok_a is True
            c2_after = await db.get_user_clan(2)
            assert c2_after is not None and c2_after.treasury_coin == 500

            # BossA wins a game -> ALPHA scores in active war!
            await db.finish_game_batch(
                -10077,
                [
                    {"user_id": 1, "full_name": "BossA", "won": True, "kills": 2, "reward_coin": 100, "reward_olmos": 1, "role_id": "don"},
                    {"user_id": 2, "full_name": "BossB", "won": False, "kills": 0, "reward_coin": 30, "reward_olmos": 0, "role_id": "civilian"},
                ],
            )
            wars_mid = await db.get_clan_wars_for_clan(c1.id)
            assert wars_mid[0].challenger_score == 16  # 10 + 2*3
            assert wars_mid[0].target_score == 2

            # Force war expiration and finalize -> ALPHA wins combined 1000 Coin pot + 100 XP!
            async with db._session(write=True) as s:
                await s.execute("UPDATE clan_wars SET ends_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", wars[0].id)
            resolved = await db.finalize_expired_clan_wars()
            assert len(resolved) == 1 and resolved[0]["winner_clan_id"] == c1.id
            c1_final = await db.get_user_clan(1)
            assert c1_final is not None and c1_final.treasury_coin == 1500  # 500 remaining + 1000 pot!
            assert c1_final.level >= 2
        finally:
            await db.close()

    _run(scenario())


def test_gifts_role_stats_and_elo_leagues(tmp_path: Path):
    from bot.handlers.private import _build_leagues_info_text, _build_my_gifts_text, _build_profile_text, _build_role_stats_text

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "gifts_elo.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Sender")
            await db.ensure_user(2, "Receiver")
            await db.add_balance(1, coin=2000, olmos=30, reason="test")

            # Admin custom gift price
            await db.set_gift_price("rose", coin=100, olmos=0)
            assert await db.get_gift_price("rose") == (100, 0)

            # Send gifts (self-gift rejected)
            assert (await db.send_gift(1, 1, "rose"))[0] is False
            assert (await db.send_gift(1, 2, "rose"))[0] is True
            assert (await db.send_gift(1, 2, "crown"))[0] is True

            summary = await db.get_user_gift_summary(2)
            assert len(summary) == 2
            gifts_txt = await _build_my_gifts_text(db, 2)
            assert "Atirgul" in gifts_txt and "Buyuk Toj" in gifts_txt

            # Role stats & ELO League promotion (1000 -> 1050+ promotes to Silver once!)
            rating_out = {}
            for _ in range(2):
                await db.finish_game_batch(
                    -10088,
                    [{"user_id": 2, "full_name": "Receiver", "won": True, "kills": 1, "reward_coin": 100, "reward_olmos": 1, "role_id": "commissar"}],
                    rating_out=rating_out,
                )
            u2 = await db.get_user(2)
            assert u2 is not None
            assert u2.rating == 1000 + 28 * 2  # 1056 -> Silver League!
            assert u2.league.id == "silver"
            assert rating_out[2][2] is not None and rating_out[2][2].id == "silver"

            rstats = await db.get_user_role_stats(2)
            assert len(rstats) == 1 and rstats[0]["role_id"] == "commissar" and rstats[0]["wins"] == 2
            rs_txt = await _build_role_stats_text(db, 2)
            assert "Komissar" in rs_txt and "100%" in rs_txt

            prof_txt = await _build_profile_text(db, 2)
            assert "Kumush" in prof_txt and "1056 ELO" in prof_txt and "🌹" in prof_txt

            lg_txt = _build_leagues_info_text(u2.rating)
            assert "Kumush" in lg_txt and "Buyuk Xon" in lg_txt

            top_elo = await _build_leaderboard_text(db, "rating")
            assert "ELO" in top_elo and "Receiver" in top_elo
        finally:
            await db.close()

    _run(scenario())


def test_random_night_events_fog_blackout_full_moon_and_airdrop(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "events.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in (1, 2, 3, 4):
                await db.ensure_user(uid, f"P{uid}")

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

            game = GameState(chat_id=-10099, creator_id=1, phase=GamePhase.NIGHT, day_number=2, random_events=True)
            gm.games[-10099] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Comm", role_id=RoleId.COMMISSAR),
                3: PlayerState(user_id=3, full_name="Watcher", role_id=RoleId.WATCHER),
                4: PlayerState(user_id=4, full_name="Civ", role_id=RoleId.CIVILIAN, hero=get_hero("great_xon"), hero_level=1),
            }

            # 1. FOG blocks Commissar check & Watcher
            banner = await gm.roll_night_event(game, force_event="fog")
            assert banner is not None and "TUMAN" in banner
            gm.submit_night_action(-10099, 2, "comm_check", 1)
            gm.submit_night_action(-10099, 3, "watcher", 1)
            await gm.resolve_night(game)
            assert any("Qalin tuman" in txt for uid, txt in dms if uid == 2)
            assert any("Qalin tuman" in txt for uid, txt in dms if uid == 3)

            # 2. AIRDROP gives a free shield to one alive player
            before_shields = sum(p.items.get("shield", 0) for p in game.alive_players())
            ab = await gm.roll_night_event(game, force_event="airdrop")
            assert ab is not None and "TUSHUM" in ab
            after_shields = sum(p.items.get("shield", 0) for p in game.alive_players())
            assert after_shields == before_shields + 1

            # 3. BLACKOUT hides day vote group announcements
            await gm.roll_night_event(game, force_event="blackout")
            game.begin_phase(GamePhase.VOTING)
            group_msgs.clear()
            ok_v, _ = await gm.handle_day_vote(-10099, 2, 1, day_number=2)
            assert ok_v is True
            assert len(group_msgs) == 0  # Secret ballot!

            # 4. Group settings random_events toggle persists
            gs_off = await db.update_group_settings(-10099, random_events=False)
            assert gs_off.random_events is False
            gs_on = await db.update_group_settings(-10099, random_events=True)
            assert gs_on.random_events is True
        finally:
            await db.close()

    _run(scenario())


def test_zero_blockquotes_and_dead_player_dm_last_words(tmp_path: Path):
    # 1. Zero <blockquote> tags anywhere inside bot/
    bot_dir = Path(__file__).resolve().parent.parent / "bot"
    for py_file in bot_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "<blockquote>" not in content and "</blockquote>" not in content, f"blockquote found in {py_file}"

    # 2. Dead player receives DM asking "Oxirgi so'zlaringizni aytishingiz mumkin" (even on final kill)
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "lw_dm.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            dms = []
            group_msgs = []
            gm = GameManager(bot=None, db=db, config=cfg)

            async def fake_dm(uid, text, reply_markup=None):
                dms.append((uid, text))
                return True

            async def fake_group(chat_id, text, reply_markup=None):
                group_msgs.append((chat_id, text))

            gm._send_dm = fake_dm
            gm._send_group = fake_group

            game = GameState(chat_id=-10100, creator_id=1, phase=GamePhase.DAY)
            gm.games[-10100] = game
            dead_p = PlayerState(user_id=2, full_name="Alisher", role_id=RoleId.DOCTOR, alive=False)
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON, alive=True),
                2: dead_p,
            }

            await gm.open_last_will(game, [dead_p], allow_after_finish=True)
            assert len(dms) == 1 and dms[0][0] == 2
            assert "oxirgi so'zlaringizni aytishingiz mumkin" in dms[0][1].lower()
            assert "<blockquote>" not in dms[0][1]

            handled, reply = await gm.submit_last_will(2, "Don 1-raqam edi!")
            assert handled is True
            assert any(cid == -10100 and "Don 1-raqam edi!" in txt for cid, txt in group_msgs)
        finally:
            await db.close()

    _run(scenario())


def test_option_b_olmos_primary_economy_and_admin_limits(tmp_path: Path):
    from bot.handlers.admin import _build_rates_admin_text
    from bot.keyboards.builders import admin_rates_kb, exchange_kb
    from bot.models.roles import ROLE_SHOP_CATALOG

    # All Role Shop roles are priced in Olmos (primary currency)
    assert all(coin == 0 and olmos > 0 for coin, olmos in ROLE_SHOP_CATALOG.values())

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "opt_b.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Player1")
            await db.ensure_user(2, "Player2")
            await db.add_balance(1, coin=10000, olmos=100, reason="test")

            # Default Option B: 500 Coin = 1 Olmos, daily limit = 5 Olmos/day, Olmos selling = OFF
            assert await db.get_exchange_rates() == (500, 250)
            assert await db.get_exchange_daily_limit() == 5
            assert await db.is_olmos_sell_enabled() is False

            # Player can exchange up to 5 Olmos in 24h
            ok1, _ = await db.exchange_coin_to_olmos(1, 3)
            assert ok1 is True
            assert await db.get_user_daily_exchanged_olmos(1) == 3

            # Trying +3 more exceeds 5/day limit -> blocked!
            ok_over, msg_over = await db.exchange_coin_to_olmos(1, 3)
            assert ok_over is False and "limiti" in msg_over.lower()

            # Remaining 2 Olmos succeeds
            ok2, _ = await db.exchange_coin_to_olmos(1, 2)
            assert ok2 is True
            assert await db.get_user_daily_exchanged_olmos(1) == 5

            # Admin raises daily exchange limit via Admin Panel DB method -> player can exchange again!
            assert await db.set_exchange_daily_limit(8) == 8
            ok3, _ = await db.exchange_coin_to_olmos(1, 2)
            assert ok3 is True
            assert await db.get_user_daily_exchanged_olmos(1) == 7

            # Admin sets limit to 0 (unlimited)
            assert await db.set_exchange_daily_limit(0) == 0
            ok4, _ = await db.exchange_coin_to_olmos(1, 5)
            assert ok4 is True

            # Admin controls transfer limits too
            assert await db.set_transfer_limits(coin_limit=1000, olmos_limit=10) == (1000, 10)
            await db.record_game_result(1, True, 1, 100, 0, 100, 1)
            ok_tr_over, msg_tr = await db.transfer_currency(1, 2, "olmos", 15, enforce_limits=True)
            assert ok_tr_over is False and "limiti" in msg_tr.lower()
            ok_tr_ok, _ = await db.transfer_currency(1, 2, "olmos", 10, enforce_limits=True)
            assert ok_tr_ok is True

            # Exchange keyboard hides o2c buttons when sell_enabled=False, shows when True
            kb_off = exchange_kb(500, 250, sell_enabled=False)
            cbs_off = [b.callback_data for r in kb_off.inline_keyboard for b in r if b.callback_data]
            assert not any(c.startswith("ex:o2c:") for c in cbs_off)
            kb_on = exchange_kb(500, 250, sell_enabled=True)
            cbs_on = [b.callback_data for r in kb_on.inline_keyboard for b in r if b.callback_data]
            assert any(c.startswith("ex:o2c:") for c in cbs_on)

            # Admin rates text & keyboard render cleanly without blockquotes
            adm_txt = await _build_rates_admin_text(db)
            assert "limit" in adm_txt.lower() and "<blockquote>" not in adm_txt
            adm_kb = admin_rates_kb(exchange_limit=5, sell_enabled=False)
            adm_cbs = [b.callback_data for r in adm_kb.inline_keyboard for b in r if b.callback_data]
            assert "adm:exlim:1" in adm_cbs and "adm:toggle_sell" in adm_cbs and "adm:set_trlim" in adm_cbs
        finally:
            await db.close()

    _run(scenario())


def test_day_alive_roles_count_summary():
    async def scenario():
        gm = GameManager(bot=None, db=None, config=Config(bot_token="test"))
        game = GameState(chat_id=-10111, creator_id=1, phase=GamePhase.DAY)
        game.players = {
            1: PlayerState(user_id=1, full_name="A", role_id=RoleId.DON, alive=True),
            2: PlayerState(user_id=2, full_name="B", role_id=RoleId.DOCTOR, alive=True),
            3: PlayerState(user_id=3, full_name="C", role_id=RoleId.CIVILIAN, alive=True),
            4: PlayerState(user_id=4, full_name="D", role_id=RoleId.CIVILIAN, alive=True),
            5: PlayerState(user_id=5, full_name="E", role_id=RoleId.COMMISSAR, alive=False),
        }

        day_txt = gm.format_alive_list(game, include_roles=True)
        assert "O'yindagi tirik rollar (4 ta)" in day_txt
        assert "Tinch aholi ×<b>2</b>" in day_txt
        assert "Don" in day_txt
        assert "Doktor" in day_txt
        # Dead Commissar must NOT be counted among alive roles
        assert "Komissar" not in day_txt
        assert "<blockquote>" not in day_txt

    _run(scenario())


def test_night_go_to_bot_and_back_to_group_buttons():
    from bot.handlers.game_actions import cb_night_action
    from bot.keyboards.builders import back_to_group_kb, go_to_bot_kb

    # 1. go_to_bot_kb builds direct bot link
    bot_kb = go_to_bot_kb("xon_mafia_bot")
    assert bot_kb is not None
    assert bot_kb.inline_keyboard[0][0].text == "🤖 Botga o'tish"
    assert bot_kb.inline_keyboard[0][0].url == "https://t.me/xon_mafia_bot"

    async def scenario():
        gm = GameManager(bot=None, db=None, config=Config(bot_token="test"))
        gm.bot_username = "xon_mafia_bot"
        sent_dms = []

        async def fake_dm(uid, text, reply_markup=None):
            sent_dms.append((uid, text, reply_markup))
            return True

        gm._send_dm = fake_dm

        # Public group URL & private supergroup /c/ URL
        pub_game = GameState(chat_id=-100999888, creator_id=1, chat_username="xon_group", last_group_message_id=77)
        assert pub_game.group_url() == "https://t.me/xon_group/77"

        priv_game = GameState(
            chat_id=-1001234567890,
            creator_id=1,
            phase=GamePhase.NIGHT,
            day_number=1,
            last_group_message_id=55,
        )
        assert priv_game.group_url() == "https://t.me/c/1234567890/55"
        gm.games[priv_game.chat_id] = priv_game
        priv_game.players = {
            1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
            2: PlayerState(user_id=2, full_name="Doc", role_id=RoleId.DOCTOR),
            3: PlayerState(user_id=3, full_name="Civ", role_id=RoleId.CIVILIAN),
        }

        await gm._send_night_prompts(priv_game)
        dm_by_uid = {uid: (txt, kb) for uid, txt, kb in sent_dms}

        # Civilian without hero gets ONLY the "👥 Guruhga qaytish" button
        assert 3 in dm_by_uid
        civ_kb = dm_by_uid[3][1]
        assert civ_kb is not None
        assert len(civ_kb.inline_keyboard) == 1
        assert len(civ_kb.inline_keyboard[0]) == 1
        assert civ_kb.inline_keyboard[0][0].text == "👥 Guruhga qaytish"
        assert civ_kb.inline_keyboard[0][0].url == "https://t.me/c/1234567890/55"

        # Active role (Doctor) finishes night action -> DM edits with "👥 Guruhga qaytish" button!
        edited = []

        class _FakeUser:
            id = 2

        class _FakeMsg:
            reply_markup = None

            async def edit_text(self, text, parse_mode=None, reply_markup=None):
                edited.append((text, reply_markup))

        class _FakeCB:
            data = f"night:doctor:{priv_game.chat_id}:3"
            from_user = _FakeUser()
            message = _FakeMsg()

            async def answer(self, text=None, show_alert=False):
                pass

        await cb_night_action(_FakeCB(), gm)
        assert len(edited) == 1
        _, edit_kb = edited[0]
        assert edit_kb is not None
        assert edit_kb.inline_keyboard[0][0].text == "👥 Guruhga qaytish"
        assert edit_kb.inline_keyboard[0][0].url == "https://t.me/c/1234567890/55"

    _run(scenario())


def test_chat_keeper_composable_combos_and_group_mgmt(tmp_path: Path):
    """Composable Chat Keeper combos (/del warn mute, .mute 15m del warn, etc.) + pin/unpin/tag/admin/unadmin/moder."""
    from types import SimpleNamespace
    from aiogram.exceptions import TelegramBadRequest
    from bot.handlers.chat_keeper import (
        DOT_CMD_RE,
        _is_keeper_message,
        _strip_clicked_button,
        on_chat_keeper_command,
        parse_keeper_combo,
    )

    # 1. Regex accepts both '/' and '.' prefixes + optional @botname
    for sample in (
        "/del warn mute 10m spam",
        ".mute 15m del warn @ali spam",
        "/dwm@xon_mafia_bot 1h reklama",
        "/pin",
        ".pin loud",
        "/unpin all",
        "/admin Nazoratchi",
        ".unadmin @ali",
        "/tag Taskmaster",
        "/moder @ali",
        "/unmoder 123456",
        "/kick del spam",
    ):
        assert DOT_CMD_RE.match(sample) is not None, f"Failed to match: {sample}"

    # 2. Combo parser supports ANY order and combination
    c1 = parse_keeper_combo("del", "warn mute 10m spam qildi")
    assert c1 is not None and c1.actions == {"del", "warn", "mute"}
    assert c1.duration == (600, "10 daqiqa") and c1.reason == "spam qildi"

    c2 = parse_keeper_combo("mute", "15m del warn @ali reklama")
    assert c2 is not None and c2.actions == {"del", "warn", "mute"}
    assert c2.duration == (900, "15 daqiqa") and c2.target_tokens == ["@ali"] and c2.reason == "reklama"

    c3 = parse_keeper_combo("warn", "@user1 @user2 del ban qoidabuzar")
    assert c3 is not None and c3.actions == {"del", "warn", "ban"}
    assert c3.target_tokens == ["@user1", "@user2"] and c3.reason == "qoidabuzar"

    c4 = parse_keeper_combo("dwm", "1h")
    assert c4 is not None and c4.actions == {"del", "warn", "mute"} and c4.duration == (3600, "1 soat")

    c5 = parse_keeper_combo("del", "/warn /mute 30m flood")
    assert c5 is not None and c5.actions == {"del", "warn", "mute"}
    assert c5.duration == (1800, "30 daqiqa") and c5.reason == "flood"

    c6 = parse_keeper_combo("del", "warn+mute 20m spam")
    assert c6 is not None and c6.actions == {"del", "warn", "mute"}
    assert c6.duration == (1200, "20 daqiqa") and c6.reason == "spam"

    # Duration is NOT stolen when 'mute' is not part of the combo
    c7 = parse_keeper_combo("del", "15 daqiqa oldin")
    assert c7 is not None and c7.actions == {"del"} and c7.duration is None and c7.reason == "15 daqiqa oldin"

    # Short 2-letter tokens like 'db'/'dm'/'dw' without prefix are treated as reason, NOT ban/mute/warn!
    c8 = parse_keeper_combo("del", "db")
    assert c8 is not None and c8.actions == {"del"} and c8.reason == "db"
    c9 = parse_keeper_combo("del", "dm yozma")
    assert c9 is not None and c9.actions == {"del"} and c9.reason == "dm yozma"
    # While explicit '.db' / '/db' as primary command still works as del+ban
    c10 = parse_keeper_combo("db", "spam")
    assert c10 is not None and c10.actions == {"del", "ban"} and c10.reason == "spam"

    # 3. _is_keeper_message preserves '/tag <text>' for game_group's group call
    assert _is_keeper_message(SimpleNamespace(text="/tag O'yinga kiring!", reply_to_message=None)) is False
    assert _is_keeper_message(SimpleNamespace(text="/tag", reply_to_message=None)) is False
    assert _is_keeper_message(SimpleNamespace(text=".tag Boss", reply_to_message=None)) is True
    assert _is_keeper_message(SimpleNamespace(text="/tag Boss", reply_to_message=SimpleNamespace(message_id=5))) is True
    assert _is_keeper_message(SimpleNamespace(text="/tag @ali Boss", reply_to_message=None)) is True

    # 4. End-to-end handler execution with FakeBot & real SQLite DB
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "keeper.db"), admin_ids={100})
        db = Database(cfg.database_path, cfg)
        await db.init()

        api_calls = []

        class _FakeBot:
            async def get_me(self):
                return SimpleNamespace(id=999)

            async def get_chat_administrators(self, chat_id):
                return [SimpleNamespace(user=SimpleNamespace(id=100))]

            async def restrict_chat_member(self, chat_id, user_id, permissions, until_date=None):
                api_calls.append(("restrict", chat_id, user_id, until_date is not None))

            async def ban_chat_member(self, chat_id, user_id):
                api_calls.append(("ban", chat_id, user_id))

            async def unban_chat_member(self, chat_id, user_id, only_if_banned=False):
                api_calls.append(("unban", chat_id, user_id, only_if_banned))

            async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
                api_calls.append(("pin", chat_id, message_id, disable_notification))

            async def unpin_chat_message(self, chat_id, message_id=None):
                api_calls.append(("unpin", chat_id, message_id))

            async def unpin_all_chat_messages(self, chat_id):
                api_calls.append(("unpin_all", chat_id))

            async def promote_chat_member(self, chat_id, user_id, **kwargs):
                api_calls.append(("promote", chat_id, user_id, bool(kwargs.get("can_manage_chat", False))))

            async def set_chat_administrator_custom_title(self, chat_id, user_id, custom_title):
                if getattr(self, "fail_first_title", False):
                    self.fail_first_title = False
                    raise TelegramBadRequest(method=None, message="user is not an administrator")
                api_calls.append(("title", chat_id, user_id, custom_title))

            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                api_calls.append(("send", chat_id, text, reply_markup))

        fake_bot = _FakeBot()

        def _make_msg(text, *, from_id=100, from_name="Admin", reply_uid=200, reply_name="Spammer", reply_username="spammer", reply_mid=55):
            deleted_flags = []

            async def _del_reply():
                deleted_flags.append(("del_reply", reply_mid))

            async def _del_cmd():
                deleted_flags.append(("del_cmd", 56))

            reply_msg = None
            if reply_uid is not None:
                reply_msg = SimpleNamespace(
                    message_id=reply_mid,
                    from_user=SimpleNamespace(id=reply_uid, full_name=reply_name, username=reply_username, is_bot=False),
                    delete=_del_reply,
                )

            answers = []

            async def _answer(txt, parse_mode=None, reply_markup=None):
                answers.append((txt, reply_markup))

            msg = SimpleNamespace(
                chat=SimpleNamespace(id=-100555, type="supergroup"),
                from_user=SimpleNamespace(id=from_id, full_name=from_name, username=from_name.lower(), is_bot=False),
                sender_chat=None,
                text=text,
                entities=None,
                reply_to_message=reply_msg,
                bot=fake_bot,
                delete=_del_cmd,
                answer=_answer,
            )
            return msg, answers, deleted_flags

        try:
            # A) /del warn mute 10m spam -> deletes msg, adds 1 warn, restricts user, posts BOTH undo buttons
            m1, _, del1 = _make_msg("/del warn mute 10m spam")
            await on_chat_keeper_command(m1, cfg, db)
            assert ("del_reply", 55) in del1 and ("del_cmd", 56) in del1
            assert await db.get_warns(-100555, 200) == 1
            assert any(c[0] == "restrict" and c[2] == 200 for c in api_calls)
            send_events = [c for c in api_calls if c[0] == "send"]
            assert len(send_events) == 1
            combo_txt, combo_kb = send_events[0][2], send_events[0][3]
            assert "1/3" in combo_txt and "Mute" in combo_txt and "spam" in combo_txt and "°" not in combo_txt
            assert combo_kb is not None and len(combo_kb.inline_keyboard[0]) == 2
            cb_datas = [b.callback_data for b in combo_kb.inline_keyboard[0]]
            assert "ck:unwarn:-100555:200" in cb_datas and "ck:unmute:-100555:200" in cb_datas
            # Stripping one undo button leaves the other intact
            remaining_kb = _strip_clicked_button(combo_kb, "ck:unwarn:-100555:200")
            assert remaining_kb is not None and len(remaining_kb.inline_keyboard[0]) == 1
            assert remaining_kb.inline_keyboard[0][0].callback_data == "ck:unmute:-100555:200"
            assert _strip_clicked_button(remaining_kb, "ck:unmute:-100555:200") is None

            # A2) .del db -> ONLY deletes message (with reason 'db'), NEVER bans!
            api_calls.clear()
            m_del_db, _, del_db_flags = _make_msg(".del db")
            await on_chat_keeper_command(m_del_db, cfg, db)
            assert ("del_reply", 55) in del_db_flags
            assert not any(c[0] == "ban" for c in api_calls)
            assert any(c[0] == "send" and "db" in c[2] for c in api_calls)

            # A3) Pure .warn has NO '°' degree sign
            api_calls.clear()
            m_warn_only, _, _ = _make_msg(".warn qoidabuzar")
            await on_chat_keeper_command(m_warn_only, cfg, db)
            warn_sends = [c[2] for c in api_calls if c[0] == "send"]
            assert len(warn_sends) == 1 and "2/3" in warn_sends[0] and "°" not in warn_sends[0]

            # B) /del kick reklama -> deletes + ban + unban
            api_calls.clear()
            m2, _, del2 = _make_msg("/del kick reklama")
            await on_chat_keeper_command(m2, cfg, db)
            assert ("del_reply", 55) in del2
            assert ("ban", -100555, 200) in api_calls
            assert ("unban", -100555, 200, False) in api_calls

            # C) /pin, /pin loud, /unpin, /unpin all
            api_calls.clear()
            m_pin, ans_pin, _ = _make_msg("/pin")
            await on_chat_keeper_command(m_pin, cfg, db)
            assert ("pin", -100555, 55, True) in api_calls and "mahkamlandi" in ans_pin[0][0]

            m_pin_loud, _, _ = _make_msg(".pin loud")
            await on_chat_keeper_command(m_pin_loud, cfg, db)
            assert ("pin", -100555, 55, False) in api_calls

            m_unpin, _, _ = _make_msg("/unpin")
            await on_chat_keeper_command(m_unpin, cfg, db)
            assert ("unpin", -100555, 55) in api_calls

            m_unpin_all, _, _ = _make_msg("/unpin all", reply_uid=None)
            await on_chat_keeper_command(m_unpin_all, cfg, db)
            assert ("unpin_all", -100555) in api_calls

            # D) /admin Nazoratchi & /unadmin
            api_calls.clear()
            m_adm, ans_adm, _ = _make_msg("/admin Nazoratchi")
            await on_chat_keeper_command(m_adm, cfg, db)
            assert ("promote", -100555, 200, True) in api_calls
            assert ("title", -100555, 200, "Nazoratchi") in api_calls
            assert "Nazoratchi" in ans_adm[0][0]

            m_unadm, ans_unadm, _ = _make_msg("/unadmin")
            await on_chat_keeper_command(m_unadm, cfg, db)
            assert ("promote", -100555, 200, False) in api_calls
            assert "adminlikdan olindi" in ans_unadm[0][0]

            # E) /tag Taskmaster (ONLY sets tag via setChatMemberTag + DB, NEVER promotes to admin!)
            api_calls.clear()
            fake_bot.set_chat_member_tag = lambda chat_id, user_id, tag: _async_record(api_calls, ("member_tag", chat_id, user_id, tag))
            fake_bot.get_chat_member = lambda chat_id, user_id: _async_val(SimpleNamespace(status="member", user=SimpleNamespace(id=user_id, full_name="Spammer", username="spammer", language_code="uz")))
            m_tag, ans_tag, _ = _make_msg("/tag Taskmaster")
            await on_chat_keeper_command(m_tag, cfg, db)
            assert not any(c[0] == "promote" for c in api_calls)
            assert ("member_tag", -100555, 200, "Taskmaster") in api_calls
            assert await db.get_group_member_tag(-100555, 200) == "Taskmaster"
            assert "Taskmaster" in ans_tag[0][0]

            # F) /moder + moderator permissions (allowed: /pin, /del warn mute; blocked: /del ban, /admin)
            api_calls.clear()
            m_mod, _, _ = _make_msg("/moder", reply_uid=300, reply_name="ModerUser", reply_username="moderuser")
            await on_chat_keeper_command(m_mod, cfg, db)
            assert await db.is_group_moder(-100555, 300) is True

            # Moder runs /pin -> allowed
            m_mod_pin, ans_mp, _ = _make_msg("/pin", from_id=300, from_name="ModerUser", reply_uid=200)
            await on_chat_keeper_command(m_mod_pin, cfg, db)
            assert ("pin", -100555, 55, True) in api_calls and "mahkamlandi" in ans_mp[0][0]

            # Moder runs /del ban -> denied
            m_mod_ban, ans_mb, _ = _make_msg("/del ban", from_id=300, from_name="ModerUser", reply_uid=200)
            await on_chat_keeper_command(m_mod_ban, cfg, db)
            assert "adminlari" in ans_mb[0][0]

            # /unmoder removes moderator
            m_unmod, _, _ = _make_msg("/unmoder", reply_uid=300, reply_name="ModerUser", reply_username="moderuser")
            await on_chat_keeper_command(m_unmod, cfg, db)
            assert await db.is_group_moder(-100555, 300) is False
        finally:
            await db.close()

    async def _async_record(lst, item):
        lst.append(item)
        return True

    async def _async_val(val):
        return val

    _run(scenario())


def test_chat_keeper_rights_channel_ban_info_and_conveniences(tmp_path: Path):
    """Verify mirrored Telegram admin rights, non-admin .tag/.untag, channel sender ban, .info without reply, and member conveniences."""
    from types import SimpleNamespace
    from bot.handlers.chat_keeper import (
        _invalidate_admin_cache,
        _report_cooldown,
        cb_chat_keeper_undo,
        on_at_admin_report,
        on_chat_keeper_command,
    )

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "keeper2.db"), admin_ids=set())
        db = Database(cfg.database_path, cfg)
        await db.init()

        chat_id = -100777888
        _invalidate_admin_cache(chat_id)
        _report_cooldown.pop(chat_id, None)

        # Register users in DB so .info @username works without reply!
        await db.ensure_user(501, "Ali", "ali_dev")
        await db.ensure_user(502, "Vali", "vali_pro")

        api_calls = []

        # Group admins with DISTINCT granular Telegram permissions:
        # 101: Creator (full rights)
        # 102: Admin with ONLY can_delete_messages=True
        # 103: Admin with ONLY can_pin_messages=True
        # 104: Admin with ONLY can_restrict_members=True
        # 105: Admin with ONLY can_manage_tags=True
        fake_admins = [
            SimpleNamespace(status="creator", user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"), custom_title="Boshliq"),
            SimpleNamespace(status="administrator", user=SimpleNamespace(id=102, full_name="DelAdmin", username="del_adm"), can_delete_messages=True, can_restrict_members=False, can_pin_messages=False, can_promote_members=False, can_change_info=False, can_manage_tags=False, custom_title="Tozalovchi"),
            SimpleNamespace(status="administrator", user=SimpleNamespace(id=103, full_name="PinAdmin", username="pin_adm"), can_delete_messages=False, can_restrict_members=False, can_pin_messages=True, can_promote_members=False, can_change_info=False, can_manage_tags=False, custom_title=None),
            SimpleNamespace(status="administrator", user=SimpleNamespace(id=104, full_name="BanAdmin", username="ban_adm"), can_delete_messages=False, can_restrict_members=True, can_pin_messages=False, can_promote_members=False, can_change_info=False, can_manage_tags=False, custom_title=None),
            SimpleNamespace(status="administrator", user=SimpleNamespace(id=105, full_name="TagAdmin", username="tag_adm"), can_delete_messages=False, can_restrict_members=False, can_pin_messages=False, can_promote_members=False, can_change_info=False, can_manage_tags=True, custom_title=None),
        ]

        class _FakeBot:
            async def get_me(self):
                return SimpleNamespace(id=999)

            async def get_chat_administrators(self, cid):
                return fake_admins

            async def get_chat_member(self, cid, uid):
                names = {501: ("Ali", "ali_dev"), 502: ("Vali", "vali_pro")}
                fn, un = names.get(uid, (f"User{uid}", None))
                return SimpleNamespace(
                    status="member",
                    user=SimpleNamespace(id=uid, full_name=fn, username=un, language_code="uz"),
                )

            async def set_chat_member_tag(self, chat_id, user_id, tag):
                api_calls.append(("set_tag", chat_id, user_id, tag))
                return True

            async def promote_chat_member(self, chat_id, user_id, **kwargs):
                api_calls.append(("promote", chat_id, user_id))

            async def ban_chat_sender_chat(self, chat_id, sender_chat_id):
                api_calls.append(("ban_ch", chat_id, sender_chat_id))

            async def unban_chat_sender_chat(self, chat_id, sender_chat_id):
                api_calls.append(("unban_ch", chat_id, sender_chat_id))

            async def ban_chat_member(self, chat_id, user_id):
                api_calls.append(("ban_u", chat_id, user_id))

            async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
                api_calls.append(("pin", chat_id, message_id))

            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                api_calls.append(("send", chat_id, text, reply_markup))

        fake_bot = _FakeBot()

        def _mk(text, *, from_id=501, from_name="Ali", from_username="ali_dev", reply_uid=502, reply_name="Vali", reply_ch=None, mid=88):
            answers = []
            dels = []

            async def _del_r():
                dels.append("reply")

            async def _del_m():
                dels.append("cmd")

            reply_msg = None
            if reply_ch is not None:
                reply_msg = SimpleNamespace(
                    message_id=mid,
                    from_user=SimpleNamespace(id=136817688, full_name="Channel", username="Channel_Bot", is_bot=True),
                    sender_chat=reply_ch,
                    delete=_del_r,
                )
            elif reply_uid is not None:
                reply_msg = SimpleNamespace(
                    message_id=mid,
                    from_user=SimpleNamespace(id=reply_uid, full_name=reply_name, username="vali_pro", is_bot=False, language_code="uz"),
                    sender_chat=None,
                    delete=_del_r,
                )

            async def _answer(txt, parse_mode=None, reply_markup=None):
                answers.append((txt, reply_markup))
                return SimpleNamespace(edit_text=lambda *a, **k: _noop())

            async def _noop():
                return None

            msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", username="xon_group"),
                from_user=SimpleNamespace(id=from_id, full_name=from_name, username=from_username, is_bot=False, language_code="uz"),
                sender_chat=None,
                text=text,
                entities=None,
                reply_to_message=reply_msg,
                bot=fake_bot,
                delete=_del_m,
                answer=_answer,
            )
            return msg, answers, dels

        try:
            # 1. .info works WITHOUT reply: self, @username, numeric ID, and channel reply!
            m_i1, ans_i1, _ = _mk(".info", reply_uid=None)
            await on_chat_keeper_command(m_i1, cfg, db)
            assert "501" in ans_i1[0][0] and "Ali" in ans_i1[0][0]

            m_i2, ans_i2, _ = _mk(".info @vali_pro", reply_uid=None)
            await on_chat_keeper_command(m_i2, cfg, db)
            assert "502" in ans_i2[0][0] and "Vali" in ans_i2[0][0]

            m_i3, ans_i3, _ = _mk(".info 502", reply_uid=None)
            await on_chat_keeper_command(m_i3, cfg, db)
            assert "502" in ans_i3[0][0]

            ch_obj = SimpleNamespace(id=-100999888777, title="Spam Kanal", username="spam_ch", type="channel")
            m_ich, ans_ich, _ = _mk(".info", reply_ch=ch_obj)
            await on_chat_keeper_command(m_ich, cfg, db)
            assert "-100999888777" in ans_ich[0][0] and "Spam Kanal" in ans_ich[0][0]

            # 2. Granular Telegram admin permissions mirrored accurately!
            # DelAdmin (102) CAN .del, CANNOT .ban, CANNOT .del ban, CANNOT .pin
            m_d1, _, dels_d1 = _mk(".del", from_id=102, from_name="DelAdmin")
            await on_chat_keeper_command(m_d1, cfg, db)
            assert "reply" in dels_d1

            m_d2, ans_d2, _ = _mk(".ban", from_id=102, from_name="DelAdmin")
            await on_chat_keeper_command(m_d2, cfg, db)
            assert "cheklash" in ans_d2[0][0] and not any(c[0] == "ban_u" for c in api_calls)

            m_d3, ans_d3, _ = _mk(".del ban", from_id=102, from_name="DelAdmin")
            await on_chat_keeper_command(m_d3, cfg, db)
            assert "cheklash" in ans_d3[0][0]

            m_d4, ans_d4, _ = _mk(".pin", from_id=102, from_name="DelAdmin")
            await on_chat_keeper_command(m_d4, cfg, db)
            assert "mahkamlash" in ans_d4[0][0]

            # PinAdmin (103) CAN .pin, CANNOT .del
            m_p1, ans_p1, _ = _mk(".pin", from_id=103, from_name="PinAdmin")
            await on_chat_keeper_command(m_p1, cfg, db)
            assert ("pin", chat_id, 88) in api_calls

            m_p2, ans_p2, _ = _mk(".del", from_id=103, from_name="PinAdmin")
            await on_chat_keeper_command(m_p2, cfg, db)
            assert "o'chirish" in ans_p2[0][0]

            # 3. Non-admin .tag & .untag (by TagAdmin 105): NEVER promotes!
            api_calls.clear()
            m_t1, ans_t1, _ = _mk(".tag Legend", from_id=105, from_name="TagAdmin", reply_uid=502)
            await on_chat_keeper_command(m_t1, cfg, db)
            assert ("set_tag", chat_id, 502, "Legend") in api_calls
            assert not any(c[0] == "promote" for c in api_calls)
            assert await db.get_group_member_tag(chat_id, 502) == "Legend"

            # .info shows the newly set tag!
            m_it, ans_it, _ = _mk(".info @vali_pro", reply_uid=None)
            await on_chat_keeper_command(m_it, cfg, db)
            assert "Legend" in ans_it[0][0]

            # .untag clears it
            m_ut, _, _ = _mk(".untag @vali_pro", from_id=105, from_name="TagAdmin", reply_uid=None)
            await on_chat_keeper_command(m_ut, cfg, db)
            assert ("set_tag", chat_id, 502, "") in api_calls
            assert await db.get_group_member_tag(chat_id, 502) is None

            # 4. Channel Sender Ban (replying to channel post -> ban_chat_sender_chat + undo button!)
            api_calls.clear()
            m_cb, _, dels_cb = _mk(".del ban reklama", from_id=101, from_name="Owner", reply_ch=ch_obj)
            await on_chat_keeper_command(m_cb, cfg, db)
            assert "reply" in dels_cb
            assert ("ban_ch", chat_id, -100999888777) in api_calls
            ch_send = [c for c in api_calls if c[0] == "send"][0]
            assert "boshqa kanal nomidan ham yoza olmaydi" in ch_send[2]
            assert ch_send[3].inline_keyboard[0][0].callback_data == f"ck:unbanch:{chat_id}:-100999888777"

            # Undo channel ban via button (blocked for DelAdmin 102, allowed for BanAdmin 104!)
            cb_denied_alerts = []
            cb_bad = SimpleNamespace(
                data=f"ck:unbanch:{chat_id}:-100999888777",
                from_user=SimpleNamespace(id=102, full_name="DelAdmin"),
                bot=fake_bot,
                message=None,
                answer=lambda txt="", show_alert=False: _rec(cb_denied_alerts, txt),
            )
            async def _rec(lst, x):
                lst.append(x)
            await cb_chat_keeper_undo(cb_bad, cfg, db)
            assert cb_denied_alerts and "huquqi yo'q" in cb_denied_alerts[0]

            cb_ok_alerts = []
            cb_good = SimpleNamespace(
                data=f"ck:unbanch:{chat_id}:-100999888777",
                from_user=SimpleNamespace(id=104, full_name="BanAdmin"),
                bot=fake_bot,
                message=None,
                answer=lambda txt="", show_alert=False: _rec(cb_ok_alerts, txt),
            )
            await cb_chat_keeper_undo(cb_good, cfg, db)
            assert ("unban_ch", chat_id, -100999888777) in api_calls

            # 5. Member conveniences usable by regular member (501)!
            for cmd_txt, needle in (
                (".id", "501"),
                (".admins", "Owner"),
                (".ping", "Pong"),
                (".stats", "ELO"),
                (".keeper", "Chat Keeper"),
            ):
                m_c, ans_c, _ = _mk(cmd_txt, from_id=501, reply_uid=None)
                await on_chat_keeper_command(m_c, cfg, db)
                assert ans_c and needle in ans_c[0][0], f"{cmd_txt} missing {needle}: {ans_c}"

            # Group rules: Owner sets, regular member reads via .qoida & .rules
            m_sr, ans_sr, _ = _mk(".setrules 1. Hurmat saqlang!", from_id=101, reply_uid=None)
            await on_chat_keeper_command(m_sr, cfg, db)
            assert "saqlandi" in ans_sr[0][0]
            m_qr, ans_qr, _ = _mk(".qoida", from_id=501, reply_uid=None)
            await on_chat_keeper_command(m_qr, cfg, db)
            assert "1. Hurmat saqlang!" in ans_qr[0][0]

            # @admin report on reply
            m_rep, ans_rep, _ = _mk("@admin reklama tashladi", from_id=501, reply_uid=502)
            await on_at_admin_report(m_rep, db)
            assert ans_rep and "shikoyat yuborildi" in ans_rep[0][0] and ans_rep[0][1] is not None
        finally:
            await db.close()

    _run(scenario())


def test_safe_edit_fallback_on_uneditable_message():
    """Verify _safe_edit falls back to message.answer() when edit_text fails (e.g. >48h old or media message), while ignoring 'not modified'."""
    from types import SimpleNamespace
    from aiogram.exceptions import TelegramBadRequest
    from bot.handlers.private import _safe_edit

    async def scenario():
        sent_answers = []

        class _MediaOrOldMsg:
            async def edit_text(self, *args, **kwargs):
                raise TelegramBadRequest(method=None, message="Bad Request: there is no text in the message to edit")

            async def answer(self, text, parse_mode=None, reply_markup=None):
                sent_answers.append((text, parse_mode, reply_markup))

        await _safe_edit(SimpleNamespace(data="menu:profile", bot=None, message=_MediaOrOldMsg()), "Yangi ekran", reply_markup="KB")
        assert sent_answers == [("Yangi ekran", "HTML", "KB")]

        sent_answers.clear()

        class _NotModifiedMsg:
            async def edit_text(self, *args, **kwargs):
                raise TelegramBadRequest(method=None, message="Bad Request: message is not modified")

            async def answer(self, text, parse_mode=None, reply_markup=None):
                sent_answers.append((text, parse_mode, reply_markup))

        await _safe_edit(SimpleNamespace(data="menu:profile", bot=None, message=_NotModifiedMsg()), "O'sha matn")
        assert sent_answers == []

        # InaccessibleMessage (>48h old) has chat.id and NO edit_text/answer -> falls back to cb.bot.send_message
        bot_sends = []

        class _FakeBot:
            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                bot_sends.append((chat_id, text, parse_mode, reply_markup))

        inaccessible_msg = SimpleNamespace(chat=SimpleNamespace(id=777))
        await _safe_edit(SimpleNamespace(data="menu:home", bot=_FakeBot(), message=inaccessible_msg), "Eski tugma", reply_markup="KB2")
        assert bot_sends == [(777, "Eski tugma", "HTML", "KB2")]

    _run(scenario())


def test_dual_log_system_admin_and_group(tmp_path):
    """Verify bot global admin log forwarding + per-group /setlog /dellog join/leave/moderation/undo logs."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.chat_keeper import (
        _invalidate_admin_cache,
        cb_chat_keeper_undo,
        on_chat_keeper_command,
        on_native_chat_member_update,
    )
    from bot.handlers.game_group import on_left_chat_member, on_new_chat_members

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "dual_log.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()

        chat_id = -100555666
        group_log_id = -100888999
        admin_log_id = -100999111
        _invalidate_admin_cache(chat_id)

        sent_msgs = []

        class _FakeBot:
            async def get_me(self):
                return SimpleNamespace(id=999)

            async def get_chat_administrators(self, cid):
                return [
                    SimpleNamespace(
                        status="creator",
                        user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"),
                        custom_title="Boshliq",
                    )
                ]

            async def get_chat_member(self, cid, uid):
                return SimpleNamespace(
                    status="member",
                    user=SimpleNamespace(id=uid, full_name=f"User{uid}", username=None),
                )

            async def restrict_chat_member(self, **kwargs):
                return True

            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                sent_msgs.append((chat_id, text, reply_markup))

        fake_bot = _FakeBot()
        db.set_log_bot(fake_bot)

        async def _noop(*args, **kwargs):
            return None

        async def _answer_noop(text, parse_mode=None, reply_markup=None):
            return SimpleNamespace(edit_text=_noop)

        def _mk_cmd(text, *, from_id=101, reply_uid=502):
            reply_msg = (
                SimpleNamespace(
                    message_id=77,
                    from_user=SimpleNamespace(id=reply_uid, full_name="Vali", username="vali", is_bot=False),
                    sender_chat=None,
                    delete=_noop,
                )
                if reply_uid is not None
                else None
            )
            return SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia", username=None),
                from_user=SimpleNamespace(id=from_id, full_name="Owner", username="grp_owner", is_bot=False),
                sender_chat=None,
                text=text,
                entities=None,
                reply_to_message=reply_msg,
                bot=fake_bot,
                delete=_noop,
                answer=_answer_noop,
            )

        try:
            # 1. Global Admin Log forwarding
            await db.set_admin_log_chat(admin_log_id)
            await db.log_admin_action(1, "add_olmos", target="502", details="+100 olmos")
            admin_logs = [t for cid, t, _ in sent_msgs if cid == admin_log_id]
            assert admin_logs and "add_olmos" in admin_logs[0] and "+100 olmos" in admin_logs[0]

            # 2. Group /setlog attaches log chat
            sent_msgs.clear()
            await on_chat_keeper_command(_mk_cmd(f"/setlog {group_log_id}", reply_uid=None), cfg, db)
            gs = await db.get_group_settings(chat_id)
            assert gs.log_chat_id == group_log_id
            assert any(cid == group_log_id and "ulandi" in t for cid, t, _ in sent_msgs)

            # 3. Moderation combo + Undo button callback both log to group_log_id
            sent_msgs.clear()
            await on_chat_keeper_command(_mk_cmd("/del warn mute 10m spam", reply_uid=502), cfg, db)
            grp_logs = [t for cid, t, _ in sent_msgs if cid == group_log_id]
            assert grp_logs and "Kombo" in grp_logs[0] and "502" in grp_logs[0]

            sent_msgs.clear()
            cb_undo = SimpleNamespace(
                data=f"ck:unwarn:{chat_id}:502",
                from_user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"),
                bot=fake_bot,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id, title="Test Mafia"),
                    html_text="Warned",
                    reply_markup=None,
                    edit_text=_noop,
                ),
                answer=_noop,
            )
            await cb_chat_keeper_undo(cb_undo, cfg, db)
            assert any(cid == group_log_id and "Warn bekor qilindi" in t for cid, t, _ in sent_msgs)

            # 3b. Standalone /warn & /mute + native Telegram UI chat_member mute/ban log
            sent_msgs.clear()
            await on_chat_keeper_command(_mk_cmd("/warn qoidabuzarlik", reply_uid=502), cfg, db)
            assert any(cid == group_log_id and "Ogohlantirish (Warn)" in t and "502" in t for cid, t, _ in sent_msgs)

            sent_msgs.clear()
            await on_chat_keeper_command(_mk_cmd("/mute 10m spamer", reply_uid=502), cfg, db)
            assert any(cid == group_log_id and "Mute qilindi" in t and "502" in t for cid, t, _ in sent_msgs)

            sent_msgs.clear()
            native_mute_ev = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia"),
                from_user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"),
                old_chat_member=SimpleNamespace(status="member", user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False)),
                new_chat_member=SimpleNamespace(status="restricted", can_send_messages=False, until_date=None, user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False)),
                bot=fake_bot,
            )
            await on_native_chat_member_update(native_mute_ev, db)
            assert any(cid == group_log_id and "Mute qilindi (Telegram)" in t and "502" in t for cid, t, _ in sent_msgs)

            # Bot's own chat_member change is skipped to prevent duplicate logs
            sent_msgs.clear()
            bot_mute_ev = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia"),
                from_user=SimpleNamespace(id=999, full_name="XonMafiaBot", username="bot"),
                old_chat_member=SimpleNamespace(status="member", user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False)),
                new_chat_member=SimpleNamespace(status="restricted", can_send_messages=False, until_date=None, user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False)),
                bot=fake_bot,
            )
            await on_native_chat_member_update(bot_mute_ev, db)
            assert not sent_msgs

            # 4. Member join & leave log to group_log_id
            sent_msgs.clear()
            join_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia"),
                from_user=SimpleNamespace(id=503, full_name="Hasan", username="hasan_u", is_bot=False),
                new_chat_members=[SimpleNamespace(id=503, full_name="Hasan", username="hasan_u", is_bot=False)],
                bot=fake_bot,
                answer=_answer_noop,
            )
            await on_new_chat_members(join_msg, db)
            assert any(cid == group_log_id and "Guruhga kirdi" in t and "503" in t for cid, t, _ in sent_msgs)

            sent_msgs.clear()
            leave_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia"),
                from_user=SimpleNamespace(id=503, full_name="Hasan", username="hasan_u", is_bot=False),
                left_chat_member=SimpleNamespace(id=503, full_name="Hasan", username="hasan_u", is_bot=False),
                bot=fake_bot,
            )
            await on_left_chat_member(leave_msg, db)
            assert any(cid == group_log_id and "Guruhdan chiqdi" in t and "503" in t for cid, t, _ in sent_msgs)

            # 5. /dellog disconnects group log
            await on_chat_keeper_command(_mk_cmd("/dellog", reply_uid=None), cfg, db)
            assert (await db.get_group_settings(chat_id)).log_chat_id == 0
            sent_msgs.clear()
            leave_msg_2 = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Test Mafia"),
                from_user=SimpleNamespace(id=504, full_name="Zafar", username="zafar_u", is_bot=False),
                left_chat_member=SimpleNamespace(id=504, full_name="Zafar", username="zafar_u", is_bot=False),
                bot=fake_bot,
            )
            await on_left_chat_member(leave_msg_2, db)
            assert not any(cid == group_log_id for cid, _, _ in sent_msgs)
        finally:
            await db.close()

    _run(scenario())


def test_audit_center_mirror_and_tools_hub(tmp_path):
    """Verify Audit Center mirrors group/setlog & bot events, filters categories, validates IDs, and /tools works."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.admin import _apply_audit_log_chat, _build_audit_text, cb_admin_audit_mirror
    from bot.handlers.chat_keeper import _invalidate_admin_cache, mark_member_event_seen, on_chat_keeper_command
    from bot.handlers.community import cmd_calc, cmd_textstats, cmd_tools_hub, generate_password, safe_eval_math
    from bot.handlers.game_group import on_left_chat_member, on_new_chat_members
    from bot.keyboards.builders import main_menu_kb

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "audit_tools.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()

        chat_id = -100111222
        setlog_id = -100333444
        audit_id = -100777999
        _invalidate_admin_cache(chat_id)

        delivered = []

        class _FakeBot:
            async def get_me(self):
                return SimpleNamespace(id=999)

            async def get_chat_administrators(self, cid):
                return [
                    SimpleNamespace(
                        status="creator",
                        user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"),
                        custom_title="Boshliq",
                    )
                ]

            async def restrict_chat_member(self, **kwargs):
                return True

            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                delivered.append((chat_id, text))

        bot = _FakeBot()
        db.set_log_bot(bot)

        async def _noop(*args, **kwargs):
            return None

        async def _answer_noop(text, parse_mode=None, reply_markup=None):
            return SimpleNamespace(edit_text=_noop)

        try:
            # 1. Audit chat validation rejects positive user-like ID (e.g. 5405574424) and accepts -100...
            ok_bad, msg_bad = await _apply_audit_log_chat(bot, db, 1, "5405574424")
            assert not ok_bad and "guruh ID si emas" in msg_bad

            ok_good, msg_good = await _apply_audit_log_chat(bot, db, 1, str(audit_id))
            assert ok_good and any(cid == audit_id and "AUDIT GURUH" in txt for cid, txt in delivered)

            # 2. Group has its own /setlog -> events go to BOTH setlog_id AND audit_id (mirror ON by default!)
            await db.set_group_log_chat(chat_id, setlog_id)
            delivered.clear()
            join_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Alpha Group"),
                from_user=SimpleNamespace(id=601, full_name="Karim", username="karim_k", is_bot=False),
                new_chat_members=[SimpleNamespace(id=601, full_name="Karim", username="karim_k", is_bot=False)],
                bot=bot,
                answer=_answer_noop,
            )
            await on_new_chat_members(join_msg, db)
            assert any(cid == setlog_id and "Guruhga kirdi" in t for cid, t in delivered)
            assert any(cid == audit_id and "Guruhga kirdi" in t for cid, t in delivered)

            # Dedup check: same user join within 5s is ignored
            assert mark_member_event_seen(chat_id, 601, "join") is True

            # 3. Bot action logs with category='bot' go to Audit group & DB
            delivered.clear()
            await db.log_admin_action(601, "transfer_olmos", target="602", details="5 Olmos", category="bot")
            assert any(cid == audit_id and "BOT O'ZGARISH LOGI" in t and "5 Olmos" in t for cid, t in delivered)

            # 4. Audit Center filtering ('all', 'admin', 'group') & mirror toggle OFF stops forwarding to audit_id
            all_txt, _, mirror_on = await _build_audit_text(db, category="all", page=0)
            assert mirror_on and "AUDIT MARKAZI" in all_txt
            grp_txt, _, _ = await _build_audit_text(db, category="group", page=0)
            assert "Guruhga kirdi" in grp_txt and "transfer_olmos" not in grp_txt
            adm_txt, _, _ = await _build_audit_text(db, category="admin", page=0)
            assert "transfer_olmos" in adm_txt

            cb_mirror = SimpleNamespace(
                data="adm:audit_mirror:all:0",
                from_user=SimpleNamespace(id=1, full_name="Boss"),
                bot=bot,
                message=SimpleNamespace(edit_text=_noop),
                answer=_noop,
            )
            await cb_admin_audit_mirror(cb_mirror, db, cfg)
            assert (await db.is_audit_mirror_enabled()) is False

            delivered.clear()
            leave_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Alpha Group"),
                from_user=SimpleNamespace(id=601, full_name="Karim", username="karim_k", is_bot=False),
                left_chat_member=SimpleNamespace(id=601, full_name="Karim", username="karim_k", is_bot=False),
                bot=bot,
            )
            await on_left_chat_member(leave_msg, db)
            assert any(cid == setlog_id and "Guruhdan chiqdi" in t for cid, t in delivered)
            assert not any(cid == audit_id for cid, _ in delivered)

            # 5. Reconnected /tools hub & main menu button
            kb = main_menu_kb("xon_mafia_bot", is_admin=True)
            cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
            assert "menu:tools" in cbs

            assert safe_eval_math("(250 + 50) * 3") == 900.0
            assert len(generate_password(20)) == 20

            tool_answers = []
            async def _rec_tool(txt, parse_mode=None, reply_markup=None):
                tool_answers.append(txt)

            await cmd_tools_hub(SimpleNamespace(answer=_rec_tool))
            await cmd_calc(SimpleNamespace(answer=_rec_tool), SimpleNamespace(args="1200/4"), db)
            await cmd_textstats(SimpleNamespace(answer=_rec_tool, reply_to_message=None), SimpleNamespace(args="salom xon mafia"))
            assert any("FOYDALI TOOLLAR" in a for a in tool_answers)
            assert any("300" in a for a in tool_answers)
            assert any("3" in a and "MATN STATISTIKASI" in a for a in tool_answers)
        finally:
            await db.close()

    _run(scenario())


def test_inline_whisper_and_antiflood_obro(tmp_path):
    """Verify inline_query enabled, inline whisper save/access check, and silent anti-flood obro' cooldown."""
    from types import SimpleNamespace
    import main as main_mod
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.community import (
        _obro_daily_cnt,
        _obro_pair_cd,
        _obro_user_cd,
        cb_read_whisper,
        on_group_obro_reply,
        on_inline_whisper_query,
        parse_whisper_query,
    )

    assert "inline_query" in main_mod.ALLOWED_UPDATES

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "whisper_obro.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()
        _obro_user_cd.clear()
        _obro_pair_cd.clear()
        _obro_daily_cnt.clear()

        try:
            # 1. Whisper parser works with @user at start OR end
            p1 = parse_whisper_query("@ali Salomsir!")
            p2 = parse_whisper_query("Salomsir! @ali")
            assert p1 == (["ali"], ["@ali"], "Salomsir!")
            assert p2 == (["ali"], ["@ali"], "Salomsir!")

            # 2. Inline query saves whisper & callback restricts to sender + target
            inline_results = []

            async def _iq_answer(results, cache_time=1, is_personal=True):
                inline_results.extend(results)

            iq = SimpleNamespace(
                query="@ali Bugun kechda uchrashamiz",
                from_user=SimpleNamespace(id=101, full_name="Sender", username="sender_u"),
                answer=_iq_answer,
            )
            await on_inline_whisper_query(iq, db)
            assert len(inline_results) == 1
            cb_data = inline_results[0].reply_markup.inline_keyboard[0][0].callback_data
            assert cb_data.startswith("wh:")

            alerts = []

            async def _cb_ans(txt="", show_alert=False):
                alerts.append((txt, show_alert))

            # Stranger denied
            await cb_read_whisper(
                SimpleNamespace(data=cb_data, from_user=SimpleNamespace(id=999, username="stranger"), answer=_cb_ans),
                db,
            )
            assert "siz uchun emas" in alerts[-1][0] and alerts[-1][1] is True

            # Target @ali allowed
            await cb_read_whisper(
                SimpleNamespace(data=cb_data, from_user=SimpleNamespace(id=202, username="Ali"), answer=_cb_ans),
                db,
            )
            assert "Bugun kechda uchrashamiz" in alerts[-1][0] and alerts[-1][1] is True

            # 3. Anti-flood Obro': 1st reply succeeds, immediate 2nd reply is silently blocked (zero flood!)
            obro_msgs = []

            async def _ans_obro(txt, parse_mode=None):
                obro_msgs.append(txt)
                return None

            rep_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-100444, type="supergroup"),
                from_user=SimpleNamespace(id=101, full_name="Sender", is_bot=False),
                reply_to_message=SimpleNamespace(
                    from_user=SimpleNamespace(id=202, full_name="Ali", is_bot=False)
                ),
                text="+",
                answer=_ans_obro,
            )
            await on_group_obro_reply(rep_msg, db)
            assert len(obro_msgs) == 1 and "+1 obro'" in obro_msgs[0]

            # Immediate spam click from same user is silently ignored -> no second message sent!
            await on_group_obro_reply(rep_msg, db)
            assert len(obro_msgs) == 1
            assert await db.get_group_karma(-100444, 202) == 1
        finally:
            await db.close()

    _run(scenario())


def test_deleted_message_audit_link_and_para_unpara_nikoh(tmp_path):
    """Verify deleted message preview + group link in Audit, and Nikoh / Ajralish dual mentions on /para & /unpara."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.chat_keeper import _invalidate_admin_cache, on_chat_keeper_command
    from bot.handlers.pairs import cb_para_response, cmd_para, cmd_unpara

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "del_para.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()

        pub_chat_id = -100123456
        priv_chat_id = -100987654
        audit_id = -100777888
        _invalidate_admin_cache(pub_chat_id)
        _invalidate_admin_cache(priv_chat_id)

        sent_audit = []

        class _FakeBot:
            async def get_me(self):
                return SimpleNamespace(id=999)

            async def get_chat_administrators(self, cid):
                return [
                    SimpleNamespace(
                        status="creator",
                        user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner"),
                        custom_title="Boshliq",
                    )
                ]

            async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                sent_audit.append((chat_id, text))

        bot = _FakeBot()
        db.set_log_bot(bot)
        await db.set_admin_log_chat(audit_id)

        async def _noop(*args, **kwargs):
            return None

        async def _ans_noop(txt, parse_mode=None, reply_markup=None):
            return SimpleNamespace(edit_text=_noop)

        try:
            # 1. Public group pure .del -> deleted text + https://t.me/xon_pub link in Audit
            m_pub = SimpleNamespace(
                message_id=321,
                chat=SimpleNamespace(id=pub_chat_id, type="supergroup", title="Xon Public", username="xon_pub"),
                from_user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner", is_bot=False),
                sender_chat=None,
                text=".del spam",
                entities=None,
                reply_to_message=SimpleNamespace(
                    message_id=320,
                    from_user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False),
                    sender_chat=None,
                    text="Bu reklama xabari edi",
                    caption=None,
                    delete=_noop,
                ),
                bot=bot,
                delete=_noop,
                answer=_ans_noop,
            )
            await on_chat_keeper_command(m_pub, cfg, db)
            pub_logs = [t for cid, t in sent_audit if cid == audit_id]
            assert pub_logs and "Bu reklama xabari edi" in pub_logs[0] and "https://t.me/xon_pub" in pub_logs[0]

            # 2. Private supergroup /del warn -> deleted media+caption + https://t.me/c/987654/555 link in Audit
            sent_audit.clear()
            m_priv = SimpleNamespace(
                message_id=555,
                chat=SimpleNamespace(id=priv_chat_id, type="supergroup", title="Xon Private", username=None),
                from_user=SimpleNamespace(id=101, full_name="Owner", username="grp_owner", is_bot=False),
                sender_chat=None,
                text="/del warn reklama",
                entities=None,
                reply_to_message=SimpleNamespace(
                    message_id=554,
                    from_user=SimpleNamespace(id=502, full_name="Vali", username="vali", is_bot=False),
                    sender_chat=None,
                    text=None,
                    caption="Sotuv e'loni",
                    photo=[object()],
                    delete=_noop,
                ),
                bot=bot,
                delete=_noop,
                answer=_ans_noop,
            )
            await on_chat_keeper_command(m_priv, cfg, db)
            priv_logs = [t for cid, t in sent_audit if cid == audit_id]
            assert priv_logs and "Sotuv e&#x27;loni" in priv_logs[0] and "🖼️ [Rasm]" in priv_logs[0] and "https://t.me/c/987654/555" in priv_logs[0]

            # 3. /para Nikoh & /unpara Ajralish mention both profiles cleanly
            para_msgs = []
            async def _para_ans(txt, parse_mode=None, reply_markup=None):
                para_msgs.append((txt, reply_markup))

            m_para = SimpleNamespace(
                chat=SimpleNamespace(id=pub_chat_id, type="supergroup"),
                from_user=SimpleNamespace(id=601, full_name="Aziz", username="aziz_u", is_bot=False),
                reply_to_message=SimpleNamespace(
                    from_user=SimpleNamespace(id=602, full_name="Madina", username="madina_u", is_bot=False)
                ),
                answer=_para_ans,
            )
            await cmd_para(m_para, SimpleNamespace(args=""), db)
            pid_cb = para_msgs[0][1].inline_keyboard[0][0].callback_data

            edited_nikoh = []
            async def _edit_nikoh(txt, parse_mode=None, reply_markup=None):
                edited_nikoh.append(txt)

            cb_yes = SimpleNamespace(
                data=pid_cb,
                from_user=SimpleNamespace(id=602, full_name="Madina", username="madina_u"),
                message=SimpleNamespace(chat=SimpleNamespace(id=pub_chat_id), edit_text=_edit_nikoh, edit_reply_markup=_noop),
                answer=_noop,
            )
            await cb_para_response(cb_yes, db)
            assert edited_nikoh and "NIKOH MAROSIMI" in edited_nikoh[0]
            assert "tg://user?id=601" in edited_nikoh[0] and "tg://user?id=602" in edited_nikoh[0]

            unpara_msgs = []
            async def _unpara_ans(txt, parse_mode=None, reply_markup=None):
                unpara_msgs.append(txt)

            m_unpara = SimpleNamespace(
                chat=SimpleNamespace(id=pub_chat_id, type="supergroup"),
                from_user=SimpleNamespace(id=601, full_name="Aziz", username="aziz_u", is_bot=False),
                answer=_unpara_ans,
            )
            await cmd_unpara(m_unpara, db)
            assert unpara_msgs and "AJRALISH MAROSIMI" in unpara_msgs[0]
            assert "tg://user?id=601" in unpara_msgs[0] and "tg://user?id=602" in unpara_msgs[0]
        finally:
            await db.close()

    _run(scenario())


def test_kg_gram_converter_calc_and_group_settings_toggle(tmp_path):
    """Verify kg <-> gram conversion, mixed gram calculations, no mobile 5g false positives, and /settings toggle."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.community import cmd_weight_convert, convert_or_calc_weight
    from bot.handlers.game_group import cb_group_settings, on_group_game_chat_guard

    # 1. Pure unit tests for conversion & calculations
    assert "1,000 g" in (convert_or_calc_weight("1 kg") or "")
    assert "2,500 g" in (convert_or_calc_weight("2,5 kg") or "")
    assert "0.5 kg" in (convert_or_calc_weight("500 g") or "")
    res_add = convert_or_calc_weight("1 kg + 500 g") or ""
    assert "1,500 g" in res_add and "1.5 kg" in res_add
    res_space = convert_or_calc_weight("1 kg 500 gr") or ""
    assert "1,500 g" in res_space and "1.5 kg" in res_space
    res_mul = convert_or_calc_weight("2 kg * 3") or ""
    assert "6,000 g" in res_mul and "6 kg" in res_mul

    # No false positives on mobile 5g or casual prose
    assert convert_or_calc_weight("5g") is None
    assert convert_or_calc_weight("bugun 2 kg olma oldim") is None

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "weight.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()

        chat_id = -100777111
        cmd_replies = []

        async def _ans(txt, parse_mode=None, reply_markup=None):
            cmd_replies.append(txt)

        try:
            # 2. Explicit /kg and /gram commands
            await cmd_weight_convert(SimpleNamespace(answer=_ans), SimpleNamespace(command="kg", args="1.5"))
            assert "1,500 g" in cmd_replies[-1]
            await cmd_weight_convert(SimpleNamespace(answer=_ans), SimpleNamespace(command="gram", args="750"))
            assert "0.75 kg" in cmd_replies[-1]

            # 3. Group auto-reply works when weight_converter=True (default)
            gm_stub = SimpleNamespace(get_game=lambda cid: None)
            grp_replies = []

            async def _reply(txt, parse_mode=None):
                grp_replies.append(txt)

            class _FakeBot:
                async def get_chat_administrators(self, cid):
                    return [SimpleNamespace(status="creator", user=SimpleNamespace(id=1, full_name="Adm"))]

                async def send_message(self, **kwargs):
                    return None

            bot = _FakeBot()
            msg_1kg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Weight Group"),
                from_user=SimpleNamespace(id=50, full_name="Ali", username="ali", is_bot=False),
                sender_chat=None,
                text="1 kg",
                caption=None,
                entities=None,
                caption_entities=None,
                bot=bot,
                reply=_reply,
            )
            await on_group_game_chat_guard(msg_1kg, db, gm_stub, cfg)
            assert len(grp_replies) == 1 and "1,000 g" in grp_replies[0]

            # 4. Toggle OFF in /settings -> group auto-reply stops
            async def _noop(*args, **kwargs):
                return None

            cb_off = SimpleNamespace(
                data=f"gset:{chat_id}:weight",
                from_user=SimpleNamespace(id=1, full_name="Adm"),
                bot=bot,
                message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, title="Weight Group"), edit_text=_noop),
                answer=_noop,
            )
            await cb_group_settings(cb_off, db, cfg)
            assert (await db.get_group_settings(chat_id)).weight_converter is False

            grp_replies.clear()
            await on_group_game_chat_guard(msg_1kg, db, gm_stub, cfg)
            assert grp_replies == []
        finally:
            await db.close()

    _run(scenario())


def test_viral_features_quests_topgroups_victory_card_and_miniapp_toggle(tmp_path):
    """Verify Victory PNG card, Daily Quests, Top Groups, Group VIP, 2-game referral milestone, and Mini App ON/OFF + HMAC API."""
    import hashlib
    import hmac
    import json
    import time
    from types import SimpleNamespace
    from urllib.parse import urlencode
    from aiohttp.test_utils import make_mocked_request
    from bot.config import Config
    from bot.database import Database, GROUP_REF_REWARD_OLMOS, GROUP_VIP_PRICE_OLMOS, REF_MILESTONE_OLMOS
    from bot.handlers.admin import cb_admin_toggle_miniapp
    from bot.handlers.extras import cb_claim_quest
    from bot.handlers.game_group import cmd_group_vip, on_bot_added_to_group
    from bot.handlers.private import _active_miniapp_url, _build_top_groups_text
    from bot.keyboards.builders import main_menu_kb
    from bot.utils.victory_card import render_victory_card_png
    from bot.webapp.server import create_webapp_app, verify_telegram_init_data

    # 1. Pure-stdlib Victory PNG Card
    png = render_victory_card_png("Tinch aholi", mvp_name="Aziz", duration_text="2m 15s", alive_count=4, total_count=6)
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 500

    def _sign_init_data(bot_token: str, user_id: int, name: str = "Aziz") -> str:
        params = {
            "auth_date": str(int(time.time())),
            "query_id": "AAEAAAE",
            "user": json.dumps({"id": user_id, "first_name": name, "username": "aziz_test"}, separators=(",", ":")),
        }
        check_str = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        params["hash"] = hmac.new(secret, check_str.encode(), hashlib.sha256).hexdigest()
        return urlencode(params)

    async def scenario():
        token = "123456:TEST_BOT_TOKEN"
        cfg = Config(bot_token=token, database_path=str(tmp_path / "viral_miniapp.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()

        chat_id = -100999222
        try:
            await db.ensure_user(1, "Boss", "boss")
            await db.ensure_user(201, "Inviter", "inviter")
            await db.ensure_user(202, "Friend", "friend")
            await db.set_referrer(202, 201)
            await db.add_balance(201, olmos=50, coin=1000)

            # 2. Bot added to group by 201 -> tracked for +10 Olmos bonus after 1st match
            add_ev = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", title="Mega Mafia Chat"),
                from_user=SimpleNamespace(id=201, full_name="Inviter", username="inviter", is_bot=False),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(status="member"),
            )
            await on_bot_added_to_group(add_ev, db)
            bonus = await db.record_group_match_and_bonus(chat_id, "Mega Mafia Chat", player_count=5)
            assert bonus == (201, "Mega Mafia Chat", GROUP_REF_REWARD_OLMOS)
            # One-time only
            assert await db.record_group_match_and_bonus(chat_id, "Mega Mafia Chat", player_count=5) is None
            assert (await db.get_user(201)).olmos == cfg.starting_olmos + 50 + GROUP_REF_REWARD_OLMOS

            # 3. Top Groups & Group VIP
            top_txt = await _build_top_groups_text(db)
            assert "Mega Mafia Chat" in top_txt
            vip_replies = []
            async def _vip_ans(txt, parse_mode=None):
                vip_replies.append(txt)
            await cmd_group_vip(
                SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id, type="supergroup", title="Mega Mafia Chat"),
                    from_user=SimpleNamespace(id=201, full_name="Inviter", username="inviter"),
                    answer=_vip_ans,
                ),
                db,
            )
            assert (await db.get_group_settings(chat_id)).is_vip is True
            assert (await db.get_user(201)).olmos == cfg.starting_olmos + 50 + GROUP_REF_REWARD_OLMOS - GROUP_VIP_PRICE_OLMOS

            # 4. Two matches complete -> Daily Quest (win_1, kill_1, play_2) & 2-game referral milestone!
            for _m in range(2):
                await db.finish_game_batch(
                    chat_id,
                    [
                        {
                            "user_id": 202,
                            "full_name": "Friend",
                            "won": True,
                            "kills": 1,
                            "damage_dealt": 100,
                            "damage_blocked": 0,
                            "reward_coin": 100,
                            "reward_olmos": 1,
                            "role_id": "commissar",
                        }
                    ],
                )
            u202_after = await db.get_user(202)
            assert u202_after.games_played == 2
            # starting_olmos + 2 matches (2 Olmos) + 2-game ref milestone + league promo bonus
            from bot.database import get_league_for_rating
            promo_olmos = get_league_for_rating(u202_after.rating).promo_olmos
            assert u202_after.olmos == cfg.starting_olmos + 2 + REF_MILESTONE_OLMOS + promo_olmos
            quests = await db.get_daily_quests(202)
            assert all(q["completed"] for q in quests)

            # Claim a daily quest via callback
            cb_alerts = []
            async def _noop(*a, **k):
                return None
            async def _rec_alert(txt="", show_alert=False):
                cb_alerts.append(txt)
            await cb_claim_quest(
                SimpleNamespace(
                    data="quest:claim:win_1",
                    from_user=SimpleNamespace(id=202, full_name="Friend", username="friend"),
                    message=SimpleNamespace(chat=SimpleNamespace(id=202), edit_text=_noop),
                    answer=_rec_alert,
                ),
                db,
            )
            assert cb_alerts and "Vazifa bajarildi" in cb_alerts[0]

            # 5. Mini App HMAC Verification, API, and ON/OFF Toggle
            signed = _sign_init_data(token, 202, "Friend")
            assert verify_telegram_init_data(signed, token)["id"] == 202
            assert verify_telegram_init_data(signed + "tamper", token) is None

            await db.set_miniapp_url("https://xon-mafia.onrender.com/app")
            assert await _active_miniapp_url(db, "xon_bot") is not None
            kb_on = main_menu_kb("xon_bot", is_admin=True, miniapp_url=await _active_miniapp_url(db, "xon_bot"))
            assert any(btn.web_app is not None for row in kb_on.inline_keyboard for btn in row)

            app = create_webapp_app(db, cfg)
            async def _req(method: str, path: str, headers=None):
                req = make_mocked_request(method, path, headers=headers or {}, app=app)
                match = await app.router.resolve(req)
                return await match.handler(req)

            r_app = await _req("GET", "/app")
            assert r_app.status == 200 and "Xon Mafia" in r_app.text

            r_unauth = await _req("GET", "/api/me")
            assert r_unauth.status == 401

            r_me = await _req("GET", "/api/me", headers={"X-Telegram-Init-Data": signed})
            assert r_me.status == 200
            me_json = json.loads(r_me.text)
            assert me_json["ok"] is True and me_json["user"]["user_id"] == 202

            # Toggle Mini App OFF via admin callback -> hides button & returns 503 on API!
            gm_stub = SimpleNamespace(games={})
            await cb_admin_toggle_miniapp(
                SimpleNamespace(
                    data="adm:miniapp",
                    from_user=SimpleNamespace(id=1, full_name="Boss"),
                    message=SimpleNamespace(chat=SimpleNamespace(id=1), edit_text=_noop),
                    answer=_noop,
                ),
                db,
                gm_stub,
                cfg,
            )
            assert await db.is_miniapp_enabled() is False
            assert await _active_miniapp_url(db, "xon_bot") is None
            kb_off = main_menu_kb("xon_bot", is_admin=True, miniapp_url=await _active_miniapp_url(db, "xon_bot"))
            assert not any(btn.web_app is not None for row in kb_off.inline_keyboard for btn in row)

            r_off_api = await _req("GET", "/api/me", headers={"X-Telegram-Init-Data": signed})
            assert r_off_api.status == 503
            r_off_html = await _req("GET", "/app")
            assert "o'chirilgan" in r_off_html.text
        finally:
            await db.close()

    _run(scenario())


def test_dual_db_sync_replication_and_failover(tmp_path):
    """Verify Supabase DSN parsing, real-time replication, bidirectional snapshot sync, and quota failover."""
    from types import SimpleNamespace
    from bot.config import Config, load_config
    from bot.database import Database, prepare_neon_dsn
    from bot.handlers.admin import cb_admin_db_home, cb_admin_db_sync

    clean, ssl_opt = prepare_neon_dsn(
        "postgres://postgres.ref:secret@aws-0-eu.pooler.supabase.com:6543/postgres?pgbouncer=true&channel_binding=require"
    )
    assert clean.startswith("postgresql://postgres.ref:secret@")
    assert "pgbouncer" not in clean and "channel_binding" not in clean
    assert ssl_opt == "require"

    async def scenario():
        p_path = str(tmp_path / "primary_neon.db")
        b_path = str(tmp_path / "backup_supabase.db")
        cfg = Config(bot_token="123:TEST", database_path=p_path, backup_database_url=b_path, admin_ids={1})

        # 1. Seed Primary before backup exists
        db_seed = Database(p_path, cfg, backup_dsn_or_path="")
        await db_seed.init()
        await db_seed.ensure_user(101, "Alpha", "alpha")
        await db_seed.add_balance(101, coin=777, olmos=12, reason="seed")
        await db_seed.close()

        # 2. Boot with Primary + Backup -> initial empty Backup auto-syncs from Primary!
        db = Database(p_path, cfg)
        await db.init()
        try:
            assert db.has_backup is True
            assert db.active_role == "primary"
            st0 = await db.get_db_status()
            assert st0["primary"]["users"] == 1 and st0["backup"]["users"] == 1

            # 3. Real-time async replication copies subsequent writes to Backup
            await db.ensure_user(102, "Bravo", "bravo")
            await db.add_balance(102, coin=333, olmos=7, reason="rt")
            await db.flush_replication(timeout=3.0)

            b_check = Database(b_path, cfg, backup_dsn_or_path="")
            await b_check.init()
            u102_b = await b_check.get_user(102)
            await b_check.close()
            assert u102_b is not None
            assert u102_b.xon_coin == cfg.starting_xon_coin + 333
            assert u102_b.olmos == cfg.starting_olmos + 7

            # 4. Simulate runtime Primary failure (e.g. Neon quota exceeded) -> automatic Failover to Backup!
            await db._close_endpoint(db._primary)
            db._primary.last_error = "Your account or project has exceeded the quota."
            await db.ensure_user(103, "Charlie", "charlie")
            assert db.active_role == "backup"
            assert db._failover_count >= 1
            assert (await db.get_user(103)) is not None

            # 5. Primary recovers later -> sync Backup -> Primary and switch back to Primary!
            await db._init_endpoint(db._primary)
            ok_b2p, _msg = await db.sync_databases("backup_to_primary")
            assert ok_b2p is True
            ok_sw, _ = await db.switch_active_db("primary")
            assert ok_sw is True and db.active_role == "primary"
            assert (await db.get_user(103)) is not None

            # 6. Admin DB panel callbacks
            edits = []
            async def _rec_edit(text="", reply_markup=None, parse_mode=None):
                edits.append(text)
            async def _noop(*args, **kwargs):
                pass
            cb_stub = SimpleNamespace(
                data="adm:db",
                from_user=SimpleNamespace(id=1, full_name="Admin"),
                message=SimpleNamespace(chat=SimpleNamespace(id=1), edit_text=_rec_edit),
                answer=_noop,
            )
            await cb_admin_db_home(cb_stub, db, cfg)
            assert edits and "SUPABASE ZAXIRA" in edits[-1]
            cb_stub.data = "adm:db_sync_p2b"
            await cb_admin_db_sync(cb_stub, db, cfg)
            assert "sinxronlandi" in edits[-1]
        finally:
            await db.close()

        # 7. Startup failover when Primary fails at init()!
        orig_init_ep = Database._init_endpoint
        db_fail = Database(p_path, cfg)
        async def _broken_primary(self, ep):
            if ep.role == "primary":
                raise RuntimeError("Your account or project has exceeded the quota.")
            return await orig_init_ep(self, ep)
        db_fail._init_endpoint = _broken_primary.__get__(db_fail, Database)
        await db_fail.init()
        try:
            assert db_fail.active_role == "backup"
            assert (await db_fail.get_user(103)) is not None
        finally:
            await db_fail.close()

    _run(scenario())


def test_neon_monitor_5h_threshold_sync_and_db_caching(tmp_path):
    """Verify 5h Neon compute monitor (>=97h auto-sync + switch + admin alert) and DB read/batch caching."""
    import types
    from bot.config import Config
    from bot.database import Database
    import bot.utils.neon_monitor as nm

    cfg_defaults = Config(bot_token="123:TEST")
    assert cfg_defaults.neon_check_interval_seconds == 18000
    assert cfg_defaults.neon_compute_threshold_hours == 97.0

    async def scenario():
        p_path = str(tmp_path / "mon_primary.db")
        b_path = str(tmp_path / "mon_backup.db")
        cfg = Config(
            bot_token="123:TEST",
            database_path=p_path,
            backup_database_url=b_path,
            neon_api_key="neon_secret_test",
            neon_project_id="proj_123",
            admin_ids={1},
        )
        db = Database(p_path, cfg)
        await db.init()

        sent_msgs = []
        async def _fake_send(chat_id, text, parse_mode=None):
            sent_msgs.append((chat_id, text))
        bot_stub = types.SimpleNamespace(send_message=_fake_send)

        try:
            await db.ensure_user(501, "Econom", "econom")
            # 1. Verify _cache_users hits cache on repeat get_user, and invalidates on write!
            u1 = await db.get_user(501)
            assert u1 is not None and 501 in db._cache_users
            orig_coin = u1.xon_coin
            await db.add_balance(501, coin=250, reason="cache_test")
            assert 501 not in db._cache_users
            u2 = await db.get_user(501)
            assert u2 is not None and u2.xon_coin == orig_coin + 250

            # 2. Simulate Neon API returning 42.5h (< 97h) -> stays on Primary, no alert
            fake_hours = {"val": 42.5}
            orig_fetch = nm.fetch_neon_compute_hours
            async def _mock_fetch(api_key, project_id="", *, session=None):
                return {
                    "ok": True,
                    "source": "neon_api",
                    "project_id": "proj_123",
                    "project_name": "XonNeon",
                    "compute_hours": fake_hours["val"],
                    "active_hours": 12.0,
                }
            nm.fetch_neon_compute_hours = _mock_fetch
            st = nm.NeonMonitorState()
            try:
                r1 = await nm.check_neon_and_protect(bot_stub, db, cfg, state=st)
                assert r1["ok"] is True and r1["triggered"] is False
                assert db.active_role == "primary"
                assert sent_msgs == []

                # 3. Simulate Neon API hitting 97.4h (>= 97h) -> syncs to Backup, switches DB, notifies admin!
                fake_hours["val"] = 97.4
                r2 = await nm.check_neon_and_protect(bot_stub, db, cfg, state=st)
                assert r2["triggered"] is True
                assert db.active_role == "backup"
                assert st.auto_switched is True
                assert len(sent_msgs) == 1
                assert sent_msgs[0][0] == 1 and "97.40 / 100" in sent_msgs[0][1]

                # 4. Subsequent check same month -> no duplicate alert spam
                r3 = await nm.check_neon_and_protect(bot_stub, db, cfg, state=st)
                assert r3["triggered"] is True and len(sent_msgs) == 1
            finally:
                nm.fetch_neon_compute_hours = orig_fetch
        finally:
            await db.close()

    _run(scenario())


def test_reload_staff_direct_night_suicide_continue_vote_btn_and_game_repin(tmp_path):
    """Verify .reload, .staff, Night-1 without town list, Suicide continuing & sharing victory, vote button, and /game repin."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.game.engine import GameManager
    from bot.game.state import GamePhase, GameState, PlayerState
    from bot.handlers.chat_keeper import DOT_CMD_RE, on_chat_keeper_command
    from bot.handlers.game_group import cmd_game
    from bot.models.roles import RoleId

    assert DOT_CMD_RE.match(".reload") is not None
    assert DOT_CMD_RE.match(".staff") is not None

    async def scenario():
        cfg = Config(bot_token="123:TEST", database_path=str(tmp_path / "ux5.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            chat_id = -100777888
            sent = []
            deleted = []
            pinned = []
            unpinned = []
            next_mid = {"n": 100}

            class FakeBot:
                async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                    next_mid["n"] += 1
                    mid = next_mid["n"]
                    sent.append((chat_id, mid, text, reply_markup))
                    return SimpleNamespace(message_id=mid, edit_text=lambda *a, **k: None)

                async def delete_message(self, chat_id, message_id):
                    deleted.append((chat_id, message_id))

                async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
                    pinned.append((chat_id, message_id))

                async def unpin_chat_message(self, chat_id, message_id):
                    unpinned.append((chat_id, message_id))

                async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
                    pass

                async def get_chat_administrators(self, chat_id):
                    return [
                        SimpleNamespace(
                            status="creator",
                            user=SimpleNamespace(id=1, full_name="Owner", username="owner"),
                            custom_title="Xon",
                        ),
                        SimpleNamespace(
                            status="administrator",
                            user=SimpleNamespace(id=2, full_name="Admin2", username="adm2"),
                            custom_title=None,
                            can_delete_messages=True,
                            can_restrict_members=True,
                            can_pin_messages=True,
                            can_promote_members=False,
                            can_change_info=False,
                            can_manage_tags=True,
                        ),
                    ]

            bot = FakeBot()

            # 1. .staff and .reload in chat_keeper
            replies = []
            async def _answer(text, parse_mode=None, reply_markup=None):
                replies.append(text)
                return SimpleNamespace(edit_text=lambda *a, **k: None)

            staff_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup"),
                from_user=SimpleNamespace(id=1, full_name="Owner", username="owner", is_bot=False),
                text=".staff",
                bot=bot,
                sender_chat=None,
                reply_to_message=None,
                answer=_answer,
            )
            await on_chat_keeper_command(staff_msg, cfg, db)
            assert any("Owner" in r and ".staff" in r for r in replies)

            reload_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup"),
                from_user=SimpleNamespace(id=1, full_name="Owner", username="owner", is_bot=False),
                text=".reload",
                bot=bot,
                sender_chat=None,
                reply_to_message=None,
                answer=_answer,
            )
            await on_chat_keeper_command(reload_msg, cfg, db)
            assert any("yangilandi" in r and "Adminlar: <b>2</b>" in r for r in replies)

            # 2. Active lobby + second /game unpins & deletes old, posts & pins new!
            gm = GameManager(bot=bot, db=db, config=cfg)
            gm.bot_username = "xon_test_bot"
            ok, _ = await gm.create_lobby(chat_id, 1, "Owner", "owner")
            assert ok is True
            game = gm.get_game(chat_id)
            assert game is not None
            first_mid = game.lobby_message_id
            assert (chat_id, first_mid) in pinned

            game_cmd_msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup", username=None),
                from_user=SimpleNamespace(id=2, full_name="Admin2", username="adm2"),
                sender_chat=None,
                bot=bot,
                answer=_answer,
            )
            await cmd_game(game_cmd_msg, SimpleNamespace(args=""), db, gm, cfg)
            assert (chat_id, first_mid) in unpinned
            assert (chat_id, first_mid) in deleted
            second_mid = game.lobby_message_id
            assert second_mid is not None and second_mid != first_mid
            assert (chat_id, second_mid) in pinned
            await gm.stop_game(chat_id)

            # 3. Day voting message includes "🗳️ Ovoz berish" button to bot
            sent.clear()
            g_vote = GameState(chat_id=chat_id, creator_id=1, phase=GamePhase.DAY, day_number=1, vote_time=1)
            g_vote.players = {
                10: PlayerState(user_id=10, full_name="Maf", role_id=RoleId.DON),
                11: PlayerState(user_id=11, full_name="Civ1", role_id=RoleId.CIVILIAN),
                12: PlayerState(user_id=12, full_name="Civ2", role_id=RoleId.CIVILIAN),
                13: PlayerState(user_id=13, full_name="Suic", role_id=RoleId.SUICIDE),
            }
            for uid, p in g_vote.players.items():
                await db.ensure_user(uid, p.full_name)
            g_vote.lynch_time = 1
            await gm._run_day_voting(g_vote)
            vote_msgs = [(txt, kb) for _, _, txt, kb in sent if "OVOZ BERISH BOSHLANDI" in txt]
            assert vote_msgs and vote_msgs[0][1] is not None
            assert vote_msgs[0][1].inline_keyboard[0][0].text == "🗳️ Ovoz berish"
            assert "t.me/xon_test_bot" in vote_msgs[0][1].inline_keyboard[0][0].url

            # 4. Suicide lynched -> game continues (winner is None), then when Peaceful wins, Suicide wins too!
            g_vote.players[13].alive = False
            g_vote.players[13].hp = 0
            g_vote.suicide_winner_id = 13
            assert g_vote.check_winner() is None  # Don(10) vs Civ1(11), Civ2(12) -> game continues!

            # Mafia eliminated -> Peaceful wins, and lynched Suicide(13) ALSO gets won=True & wins!
            g_vote.players[10].alive = False
            g_vote.players[10].hp = 0
            winner = g_vote.check_winner()
            assert winner == "peaceful"
            sent.clear()
            await gm._finish_game(g_vote, winner)
            fin_texts = [txt for _, _, txt, _ in sent if "O'YIN YAKUNLANDI" in txt or "G'oliblar" in txt]
            assert fin_texts and "Suic" in fin_texts[0]
            # Verify end-of-game post has NO inline buttons
            assert all(kb is None for _, _, txt, kb in sent if "O'yin tugadi" in txt or "G'oliblar" in txt)
            suic_prof = await db.get_user(13)
            assert suic_prof is not None and suic_prof.wins == 1

            # 5. Don is main killer while Mafias only recommend/vote!
            g_maf = GameState(chat_id=chat_id, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            g_maf.players = {
                20: PlayerState(user_id=20, full_name="DonBoss", role_id=RoleId.DON),
                21: PlayerState(user_id=21, full_name="MafOne", role_id=RoleId.MAFIA),
                22: PlayerState(user_id=22, full_name="MafTwo", role_id=RoleId.MAFIA),
                23: PlayerState(user_id=23, full_name="TargetA", role_id=RoleId.CIVILIAN),
                24: PlayerState(user_id=24, full_name="TargetB", role_id=RoleId.CIVILIAN),
            }
            gm.games[chat_id] = g_maf
            ok_m1, msg_m1 = gm.submit_night_action(chat_id, 21, "mafia", 23)
            ok_m2, msg_m2 = gm.submit_night_action(chat_id, 22, "mafia", 23)
            assert ok_m1 and "Tavsiya" in msg_m1
            assert ok_m2 and "Tavsiya" in msg_m2
            ok_don, msg_don = gm.submit_night_action(chat_id, 20, "mafia", 24)
            assert ok_don and "Don qarori" in msg_don
            striker, chosen_target = gm._select_mafia_strike(g_maf)
            assert striker is not None and striker.user_id == 20
            assert chosen_target is not None and chosen_target.user_id == 24
        finally:
            await db.close()

    _run(scenario())


def test_overall_group_stats_and_admin_panel(tmp_path):
    """Verify aggregated group statistics in DB, Admin Panel (adm:groups), and /topgroups summary."""
    from types import SimpleNamespace
    from bot.config import Config
    from bot.database import Database
    from bot.handlers.admin import cb_admin_groups
    from bot.handlers.private import _build_top_groups_text

    async def scenario():
        cfg = Config(bot_token="123:TEST", database_path=str(tmp_path / "gstats.db"), admin_ids={1})
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Admin", "adm")
            await db.ensure_user(2, "PlayerA", "pa")
            await db.add_balance(1, olmos=50)

            await db.update_group_settings(-1001, mode="mega", anti_link=True)
            await db.update_group_settings(-1002, mode="zombie", anti_flood=True)
            await db.record_group_inviter(-1001, 1, "Alpha Mafia")
            await db.record_group_match_and_bonus(-1001, "Alpha Mafia", player_count=6)
            await db.record_group_match_and_bonus(-1001, "Alpha Mafia", player_count=5)
            await db.record_group_match_and_bonus(-1002, "Zombie Clan", player_count=4)
            await db.record_group_member(-1001, 1, "Admin", "adm")
            await db.record_group_member(-1001, 2, "PlayerA", "pa")
            await db.activate_group_vip(-1001, 1, days=30, olmos_cost=25, chat_title="Alpha Mafia")

            gs = await db.get_overall_group_stats(limit=10)
            assert gs["total_groups"] == 2
            assert gs["active_groups"] == 2
            assert gs["vip_groups"] == 1
            assert gs["total_games"] == 3
            assert gs["total_members"] == 2
            assert gs["antilink_groups"] == 1 and gs["antiflood_groups"] == 1
            assert gs["modes"]["mega"] == 1 and gs["modes"]["zombie"] == 1
            assert gs["top_groups"][0]["title"] == "Alpha Mafia"

            edits = []
            async def _rec_edit(text="", reply_markup=None, parse_mode=None):
                edits.append(text)
            async def _noop(*a, **k):
                pass
            cb = SimpleNamespace(
                data="adm:groups",
                from_user=SimpleNamespace(id=1, full_name="Admin"),
                message=SimpleNamespace(chat=SimpleNamespace(id=1), edit_text=_rec_edit),
                answer=_noop,
            )
            await cb_admin_groups(cb, db, SimpleNamespace(games={-1001: object()}), cfg)
            assert edits and "GURUHLARDAGI UMUMIY STATISTIKA" in edits[-1]
            assert "Alpha Mafia" in edits[-1] and "Jami o'ynalgan o'yinlar: <b>3</b>" in edits[-1]

            top_txt = await _build_top_groups_text(db)
            assert "Jami: <b>2</b> guruh" in top_txt and "O'yinlar: <b>3</b>" in top_txt

            from bot.keyboards.builders import main_menu_kb
            from bot.handlers.game_group import on_bot_added_to_group
            kb = main_menu_kb("xon_test_bot")
            add_btn = next(b for row in kb.inline_keyboard for b in row if b.url and "startgroup=" in b.url)
            assert "admin=delete_messages+restrict_members+pin_messages+invite_users" in add_btn.url

            sent_notes = []
            async def _fake_send_msg(chat_id, text, parse_mode=None):
                sent_notes.append((chat_id, text))
            bot_stub = SimpleNamespace(send_message=_fake_send_msg)
            await on_bot_added_to_group(
                SimpleNamespace(
                    chat=SimpleNamespace(id=-1003, type="supergroup", title="NewGroup"),
                    from_user=SimpleNamespace(id=2, full_name="PlayerA", username="pa", is_bot=False),
                    old_chat_member=SimpleNamespace(status="left"),
                    new_chat_member=SimpleNamespace(status="member"),
                    bot=bot_stub,
                ),
                db,
            )
            assert sent_notes and "Admin" in sent_notes[-1][1] and "afzal" in sent_notes[-1][1]
        finally:
            await db.close()

    _run(scenario())













