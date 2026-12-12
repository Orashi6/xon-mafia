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





