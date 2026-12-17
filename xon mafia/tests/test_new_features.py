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


def test_viral_inline_and_community_conveniences(tmp_path: Path):
    """Test Inline Whisper/Profile/Compatibility/Picker + Activity, Karma, AFK, Notes (#tag), Reminders, /tools."""
    from types import SimpleNamespace
    from bot.handlers.community import (
        KARMA_TRIGGER_RE,
        _active_reminders,
        _afk_notify_cooldown,
        _bg_tasks,
        _karma_chat_cooldown,
        _karma_cooldown,
        _karma_giver_cooldown,
        _reminder_tasks,
        _whisper_store,
        cb_open_whisper,
        compute_compatibility,
        handle_group_community_passive,
        on_community_command,
        on_inline_query,
        parse_whisper_query,
    )

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "comm.db"), admin_ids={101})
        db = Database(cfg.database_path, cfg)
        await db.init()
        gm = GameManager(bot=None, db=db, config=cfg)
        gm.bot_username = "xon_mafia_bot"

        chat_id = -100333444
        _karma_cooldown.clear()
        _karma_giver_cooldown.clear()
        _karma_chat_cooldown.clear()
        _afk_notify_cooldown.clear()
        _whisper_store.clear()

        await db.ensure_user(601, "Ali", "ali_user")
        await db.ensure_user(602, "Vali", "vali_user")
        await db.record_group_member(chat_id, 601, "Ali", "ali_user", force=True)
        await db.record_group_member(chat_id, 602, "Vali", "vali_user", force=True)

        class _FakeBot:
            async def get_chat_administrators(self, cid):
                return [SimpleNamespace(status="creator", user=SimpleNamespace(id=101, full_name="Owner", username="owner"))]

            async def send_message(self, chat_id, text, parse_mode=None):
                pass

        fake_bot = _FakeBot()

        def _mk(text, *, from_id=601, from_name="Ali", from_uname="ali_user", reply_uid=None, reply_name="Vali"):
            answers = []

            async def _answer(txt, parse_mode=None, reply_markup=None):
                answers.append((txt, reply_markup))

            reply_msg = None
            if reply_uid is not None:
                reply_msg = SimpleNamespace(
                    message_id=10,
                    from_user=SimpleNamespace(id=reply_uid, full_name=reply_name, username="vali_user", is_bot=False),
                    text="Saqlanadigan matn",
                    caption=None,
                )

            msg = SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type="supergroup"),
                from_user=SimpleNamespace(id=from_id, full_name=from_name, username=from_uname, is_bot=False),
                sender_chat=None,
                text=text,
                caption=None,
                reply_to_message=reply_msg,
                bot=fake_bot,
                answer=_answer,
            )
            return msg, answers

        try:
            # 0. parse_whisper_query handles leading, trailing, multi-target, and rejects non-whispers
            assert parse_whisper_query("@ali Salom") == (["@ali"], "Salom")
            assert parse_whisper_query("Salom qalaysan @ali") == (["@ali"], "Salom qalaysan")
            assert parse_whisper_query("@ali @vali Sirli") == (["@ali", "@vali"], "Sirli")
            assert parse_whisper_query("Sirli @ali @vali") == (["@ali", "@vali"], "Sirli")
            assert parse_whisper_query("60200 Salom") == (["60200"], "Salom")
            assert parse_whisper_query("Salom 60200") == (["60200"], "Salom")
            assert parse_whisper_query("@ali @vali") is None
            assert parse_whisper_query("moslik @ali @vali") is None

            # 1. Inline Mode: Whisper + access control (recipient & sender allowed, stranger denied!)
            inline_results = []

            async def _iq_answer(res, cache_time=0, is_personal=True):
                inline_results.extend(res)

            iq_wsp = SimpleNamespace(
                from_user=SimpleNamespace(id=601, full_name="Ali", username="ali_user"),
                query="@vali_user Salom, sirli gap!",
                answer=_iq_answer,
            )
            await on_inline_query(iq_wsp, db, gm)
            assert len(inline_results) == 1
            wsp_cb_data = inline_results[0].reply_markup.inline_keyboard[0][0].callback_data
            assert wsp_cb_data.startswith("wsp:")

            # Stranger (603) denied
            alerts = []
            async def _cb_ans(txt="", show_alert=False):
                alerts.append(txt)

            await cb_open_whisper(SimpleNamespace(data=wsp_cb_data, from_user=SimpleNamespace(id=603, username="stranger"), answer=_cb_ans), db)
            assert "faqat @vali_user" in alerts[-1]

            # Recipient (@vali_user) allowed!
            await cb_open_whisper(SimpleNamespace(data=wsp_cb_data, from_user=SimpleNamespace(id=602, username="vali_user"), answer=_cb_ans), db)
            assert "Salom, sirli gap!" in alerts[-1]

            # Trailing-username whisper + DB persistence after clearing _whisper_store (simulating restart)
            inline_results.clear()
            iq_trail = SimpleNamespace(
                from_user=SimpleNamespace(id=601, full_name="Ali", username="ali_user"),
                query="Salom maxfiy @vali_user",
                answer=_iq_answer,
            )
            await on_inline_query(iq_trail, db, gm)
            assert len(inline_results) == 1
            trail_cb_data = inline_results[0].reply_markup.inline_keyboard[0][0].callback_data
            _whisper_store.clear()  # Simulate bot restart!
            await cb_open_whisper(SimpleNamespace(data=trail_cb_data, from_user=SimpleNamespace(id=602, username="vali_user"), answer=_cb_ans), db)
            assert "Salom maxfiy" in alerts[-1]

            # Multi-recipient whisper opens for both recipients and denies stranger
            inline_results.clear()
            iq_multi = SimpleNamespace(
                from_user=SimpleNamespace(id=101, full_name="Owner", username="owner"),
                query="@ali_user @vali_user Ikkalangizga",
                answer=_iq_answer,
            )
            await on_inline_query(iq_multi, db, gm)
            multi_cb_data = inline_results[0].reply_markup.inline_keyboard[0][0].callback_data
            await cb_open_whisper(SimpleNamespace(data=multi_cb_data, from_user=SimpleNamespace(id=601, username="ali_user"), answer=_cb_ans), db)
            assert "Ikkalangizga" in alerts[-1]
            await cb_open_whisper(SimpleNamespace(data=multi_cb_data, from_user=SimpleNamespace(id=602, username="vali_user"), answer=_cb_ans), db)
            assert "Ikkalangizga" in alerts[-1]
            await cb_open_whisper(SimpleNamespace(data=multi_cb_data, from_user=SimpleNamespace(id=603, username="stranger"), answer=_cb_ans), db)
            assert "faqat" in alerts[-1]

            # Empty inline query returns Profile Share card with referral link & Add to Group!
            inline_results.clear()
            iq_prof = SimpleNamespace(
                from_user=SimpleNamespace(id=601, full_name="Ali", username="ali_user"),
                query="",
                answer=_iq_answer,
            )
            await on_inline_query(iq_prof, db, gm)
            assert any("ref_601" in (b.url or "") for row in inline_results[0].reply_markup.inline_keyboard for b in row)

            # Compatibility deterministic check
            p1 = compute_compatibility("Ali", "Vali", day_key="2026-12-17")
            p2 = compute_compatibility("Vali", "Ali", day_key="2026-12-17")
            assert p1 == p2 and 0 <= p1[0] <= 100

            # 2. Passive Activity + Karma ('+' / 'rahmat' on reply; emojis NEVER trigger!) + /activ + /reptop
            for emoji_txt in ("❤️", "🔥", "👍"):
                assert KARMA_TRIGGER_RE.match(emoji_txt) is None

            m_chat1, _ = _mk("Salom hammaga!", from_id=601)
            await handle_group_community_passive(m_chat1, db)
            m_emoji, ans_em = _mk("❤️", from_id=601, reply_uid=602, reply_name="Vali")
            await handle_group_community_passive(m_emoji, db)
            assert not ans_em and await db.get_group_karma(chat_id, 602) == 0

            m_chat2, ans_k = _mk("rahmat", from_id=601, reply_uid=602, reply_name="Vali")
            await handle_group_community_passive(m_chat2, db)
            assert ans_k and "+1" in ans_k[0][0] and await db.get_group_karma(chat_id, 602) == 1

            # Giver (601) cannot spam '+' to another user (101) within 3-minute giver cooldown!
            m_spam_passive, ans_sp = _mk("+", from_id=601, reply_uid=101, reply_name="Owner")
            await handle_group_community_passive(m_spam_passive, db)
            assert not ans_sp and await db.get_group_karma(chat_id, 101) == 0

            # Explicit /rep informs giver about remaining wait time
            m_spam_rep, ans_sr = _mk("/rep", from_id=601, reply_uid=101, reply_name="Owner")
            await on_community_command(m_spam_rep, cfg, db, gm)
            assert ans_sr and "Navbatdagi obro'ni" in ans_sr[0][0]

            # Batched activity flushes accurately when /activ is called (4 messages from 601 above!)
            m_act, ans_act = _mk("/activ", from_id=601)
            await on_community_command(m_act, cfg, db, gm)
            assert ans_act and "Ali" in ans_act[0][0] and "4" in ans_act[0][0] and ans_act[0][1] is not None

            m_rt, ans_rt = _mk("/reptop", from_id=601)
            await on_community_command(m_rt, cfg, db, gm)
            assert ans_rt and "Vali" in ans_rt[0][0]

            # 3. AFK set -> mention notifies -> sender speaks clears AFK
            m_afk, ans_afk = _mk("/afk darsdaman", from_id=602, from_name="Vali", from_uname="vali_user")
            await on_community_command(m_afk, cfg, db, gm)
            assert ans_afk and "AFK" in ans_afk[0][0]

            m_ping_afk, ans_pa = _mk("Salom @vali_user qayerdasan?", from_id=601)
            await handle_group_community_passive(m_ping_afk, db)
            assert any("darsdaman" in t for t, _ in ans_pa)

            m_back, ans_back = _mk("Men keldim!", from_id=602, from_name="Vali", from_uname="vali_user")
            await handle_group_community_passive(m_back, db)
            assert any("qaytdi" in t for t, _ in ans_back)
            assert await db.get_user_afk(602) is None

            # 4. Saved Group Notes: Admin saves, member triggers with #wifi
            m_save_no, ans_sn = _mk("/save wifi Parol123", from_id=601)
            await on_community_command(m_save_no, cfg, db, gm)
            assert "adminlar" in ans_sn[0][0]

            m_save_ok, ans_so = _mk("/save wifi Parol123", from_id=101, from_name="Owner")
            await on_community_command(m_save_ok, cfg, db, gm)
            assert "#wifi" in ans_so[0][0]

            m_hash, ans_h = _mk("#wifi", from_id=601)
            await handle_group_community_passive(m_hash, db)
            assert ans_h and "Parol123" in ans_h[0][0]

            # 5. /tools, /tanla, /kim, /eslat
            m_tools, ans_tools = _mk("/tools", from_id=601)
            await on_community_command(m_tools, cfg, db, gm)
            assert ans_tools and "Sirli xabar" in ans_tools[0][0] and ans_tools[0][1] is not None

            m_tanla, ans_tanla = _mk("/tanla Osh, Pizza, Shashlik", from_id=601)
            await on_community_command(m_tanla, cfg, db, gm)
            assert ans_tanla and any(x in ans_tanla[0][0] for x in ("Osh", "Pizza", "Shashlik"))

            m_kim, ans_kim = _mk("/kim bugun eng faol?", from_id=601)
            await on_community_command(m_kim, cfg, db, gm)
            assert ans_kim and any(x in ans_kim[0][0] for x in ("Ali", "Vali"))

            m_rem, ans_rem = _mk("/eslat 10s Choy ichish", from_id=601)
            await on_community_command(m_rem, cfg, db, gm)
            assert ans_rem and "Choy ichish" in ans_rem[0][0]
        finally:
            for t in list(_reminder_tasks):
                t.cancel()
            for t in list(_bg_tasks):
                t.cancel()
            _active_reminders.clear()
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









