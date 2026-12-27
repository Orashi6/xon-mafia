from __future__ import annotations

import asyncio
from pathlib import Path

from bot.config import Config
from bot.database import (
    NORMAL_CASE_PRICE_COIN,
    OLMOS_CASE_PRICE_OLMOS,
    REFERRAL_REWARD_COIN,
    REFERRAL_REWARD_OLMOS,
    Database,
)
from bot.game.engine import GameManager
from bot.game.state import GamePhase, GameState, PlayerState
from bot.middlewares.rate_limit import RateLimitMiddleware
from bot.models.heroes import get_hero
from bot.models.roles import RoleId


def _run(coro):
    return asyncio.run(coro)


def test_rate_limit_middleware():
    rl = RateLimitMiddleware(msg_interval=1.0, cb_interval=0.5)
    assert rl.check_allowed(10, "msg", now=100.0) is True
    assert rl.check_allowed(10, "msg", now=100.4) is False
    assert rl.check_allowed(10, "msg", now=101.1) is True

    assert rl.check_allowed(10, "cb", now=100.0) is True
    assert rl.check_allowed(10, "cb", now=100.2) is False
    assert rl.check_allowed(10, "cb", now=100.6) is True


def test_idempotent_stars_anti_farm_transfers_promos_referrals_cases_and_audit(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", admin_ids={1}, database_path=str(tmp_path / "sec.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            u1 = await db.ensure_user(10, "Referrer")
            u2 = await db.ensure_user(20, "NewFriend")

            # 1. Idempotent Stars payment: same charge_id must NOT double credit
            p1 = await db.record_star_payment(10, olmos=30, stars=40, charge_id="uniq_chg_1")
            p2 = await db.record_star_payment(10, olmos=30, stars=40, charge_id="uniq_chg_1")
            assert p1 is not None and p2 is not None
            assert p1.olmos == cfg.starting_olmos + 30
            assert p2.olmos == cfg.starting_olmos + 30

            # 2. Anti-farm transfer: blocked when games_played == 0
            ok_block, msg_block = await db.transfer_currency(20, 10, "xon_coin", 100, enforce_limits=True)
            assert ok_block is False
            assert "o'yin" in msg_block

            # 3. Referral binding + anti-farm payout only after friend finishes 1st game
            assert await db.set_referrer(20, 10) is True
            assert await db.set_referrer(20, 10) is False  # cannot re-bind
            total_inv, rewarded_before = await db.get_referral_stats(10)
            assert total_inv == 1 and rewarded_before == 0

            before_ref_coin = (await db.get_user(10)).xon_coin
            payout = await db.record_game_result(20, True, 0, 0, 0, 100, 1)
            assert payout == (10, REFERRAL_REWARD_COIN, REFERRAL_REWARD_OLMOS)
            assert (await db.get_user(10)).xon_coin == before_ref_coin + REFERRAL_REWARD_COIN

            # Second game must NOT pay referral again
            payout2 = await db.record_game_result(20, False, 0, 0, 0, 30, 0)
            assert payout2 is None

            # Now user 20 has games_played >= 1 -> transfer allowed up to daily cap
            await db.add_balance(20, coin=10000)
            ok_tr, _ = await db.transfer_currency(20, 10, "xon_coin", 4000, enforce_limits=True)
            assert ok_tr is True
            ok_cap, cap_msg = await db.transfer_currency(20, 10, "xon_coin", 2000, enforce_limits=True)
            assert ok_cap is False
            assert "limit" in cap_msg.lower()

            # 4. Promocodes
            ok_pr, _ = await db.create_promo("XON2026", coin=300, olmos=2, max_uses=1)
            assert ok_pr is True
            ok_red, _ = await db.redeem_promo(10, "xon2026")
            assert ok_red is True
            ok_dup, _ = await db.redeem_promo(10, "XON2026")
            assert ok_dup is False
            ok_lim, _ = await db.redeem_promo(20, "XON2026")
            assert ok_lim is False  # max_uses=1 exhausted

            # 5. Cases (Normal & Olmos)
            await db.add_balance(10, coin=NORMAL_CASE_PRICE_COIN, olmos=OLMOS_CASE_PRICE_OLMOS)
            ok_c1, txt_c1 = await db.open_case(10, "normal")
            assert ok_c1 is True and "Oddiy sandiq" in txt_c1
            ok_c2, txt_c2 = await db.open_case(10, "olmos")
            assert ok_c2 is True and "Olmos sandig'i" in txt_c2

            # 6. Group Settings, Maintenance & Audit Log
            gs = await db.update_group_settings(-10055, mode="fast", night_silence=False, min_players=5)
            assert gs.mode == "fast" and gs.night_silence is False and gs.min_players == 5

            assert await db.is_maintenance() is False
            await db.set_maintenance(True)
            assert await db.is_maintenance() is True

            await db.log_admin_action(1, "maintenance", details="ON")
            logs = await db.get_audit_logs(limit=5)
            assert len(logs) == 1 and logs[0].action == "maintenance"
        finally:
            await db.close()

    _run(scenario())


def test_new_roles_bodyguard_wizard_suicide_mafia_chat_and_single_game_per_player(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "roles3.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [(1, "Don"), (2, "Mafia2"), (3, "Wizard"), (4, "Bodyguard"), (5, "Civ"), (6, "Suicide")]:
                await db.ensure_user(uid, name)

            gm = GameManager(bot=None, db=db, config=cfg)

            # Maintenance blocks new lobby
            await db.set_maintenance(True)
            ok_m, msg_m = await gm.create_lobby(-1001, 1, "Don")
            assert ok_m is False and "texnik" in msg_m.lower()
            await db.set_maintenance(False)

            # 1 player cannot join 2 different active lobbies at once
            await gm.create_lobby(-1001, 1, "Don")
            await gm.create_lobby(-1002, 2, "Mafia2")
            assert (await gm.join_lobby(-1001, 1, "Don"))[0] is True
            ok_second, msg_second = await gm.join_lobby(-1002, 1, "Don")
            assert ok_second is False and "boshqa guruh" in msg_second.lower()
            await gm.stop_game(-1001)
            await gm.stop_game(-1002)

            # Night resolution: Bodyguard intercepts Don's attack on Civ; Wizard curses Civ
            dm_received = []

            async def fake_dm(uid, text, reply_markup=None):
                dm_received.append((uid, text))
                return True

            gm._send_dm = fake_dm

            game = GameState(chat_id=-1003, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-1003] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Mafia2", role_id=RoleId.MAFIA),
                3: PlayerState(user_id=3, full_name="Wizard", role_id=RoleId.WIZARD),
                4: PlayerState(user_id=4, full_name="Bodyguard", role_id=RoleId.BODYGUARD),
                5: PlayerState(
                    user_id=5,
                    full_name="Civ",
                    role_id=RoleId.CIVILIAN,
                    hero=get_hero("great_xon"),
                    hero_level=5,
                ),
                6: PlayerState(user_id=6, full_name="Suicide", role_id=RoleId.SUICIDE),
            }

            # Night Mafia Secret Chat relays from Don to Mafia2 and Wizard (NOT Civ)
            assert await gm.relay_mafia_chat(1, "Bugun 5 ga hujum qilamiz!") is True
            relayed_to = {uid for uid, txt in dm_received if "Mafiya chati" in txt}
            assert relayed_to == {2, 3}

            # Bodyguard guards Civ(5); Don attacks Civ(5) -> Bodyguard(4) takes the hit and dies, Civ(5) survives!
            assert gm.submit_night_action(-1003, 4, "bodyguard", 5)[0] is True
            assert gm.submit_night_action(-1003, 1, "mafia", 5)[0] is True
            reports = await gm.resolve_night(game)
            assert game.players[4].alive is False
            assert game.players[5].alive is True
            assert any("Qorovul" in r for r in reports)

            # Next night: Wizard curses Hero-shielded Civ(5), disabling Civ's hero defense -> Don kills Civ!
            game.day_number = 2
            game.begin_phase(GamePhase.NIGHT)
            assert gm.submit_night_action(-1003, 5, "shield", 0)[0] is True
            assert gm.submit_night_action(-1003, 3, "wizard", 5)[0] is True
            assert gm.submit_night_action(-1003, 1, "mafia", 5)[0] is True
            await gm.resolve_night(game)
            assert game.players[5].alive is False

            # Suicide lynch marks suicide_winner_id & removes Suicide, while game continues for remaining teams!
            game.players[6].alive = False
            game.players[6].hp = 0
            game.suicide_winner_id = 6
            # Don(1)+Mafia2(2)+Wizard(3) alive vs nobody else -> Mafia wins now
            assert game.check_winner() == "mafia"
        finally:
            await db.close()

    _run(scenario())


def test_chat_keeper_mute_duration_and_dot_commands():
    from bot.handlers.chat_keeper import (
        DOT_CMD_RE,
        _bulk_cancel_kb,
        _cancel_action_kb,
        _format_member_status,
        _reason_line,
        _user_tag_id,
        build_user_info_text,
        extract_target_tokens,
        format_del_notice,
        parse_mute_args,
        parse_mute_duration,
    )

    assert parse_mute_duration("10m") == (600, "10 daqiqa")
    assert parse_mute_duration("2soat") == (7200, "2 soat")
    assert parse_mute_duration("1k") == (86400, "1 kun")
    assert parse_mute_duration("15") == (900, "15 daqiqa")
    assert parse_mute_duration("20s") == (35, "20 soniya")
    assert parse_mute_duration("abadiy") == (None, "Abadiy")
    assert parse_mute_duration("spam") is None

    assert parse_mute_args("30m reklama tashladi") == (1800, "30 daqiqa", "reklama tashladi")
    assert parse_mute_args("2h") == (7200, "2 soat", "")
    assert parse_mute_args("haqorat qildi") == (3600, "1 soat", "haqorat qildi")
    assert parse_mute_args("") == (3600, "1 soat", "")
    assert parse_mute_args("abadiy qoidabuzar") == (None, "Abadiy", "qoidabuzar")

    # Reason line omitted when empty, rendered when present
    assert _reason_line("") == ""
    assert _reason_line("   ") == ""
    assert "Sabab:" in _reason_line("reklama")

    # .del notice formatting (with profile link when reason given; None when no reason)
    del_with = format_del_notice(42, "Ali", "reklama")
    assert del_with is not None
    assert 'tg://user?id=42' in del_with and "Ali" in del_with
    assert "Hurmatli" in del_with and "sizning xabaringiz o'chirildi" in del_with and "Sababi:" in del_with and "reklama" in del_with
    assert format_del_notice(42, "Ali", "") is None
    assert format_del_notice(42, "Ali", "   ") is None

    # Cancel inline buttons for mute, warn, & ban
    kb_mute = _cancel_action_kb("unmute", -1001, 42)
    assert kb_mute.inline_keyboard[0][0].callback_data == "ck:unmute:-1001:42"
    kb_warn = _cancel_action_kb("unwarn", -1001, 42)
    assert kb_warn.inline_keyboard[0][0].callback_data == "ck:unwarn:-1001:42"
    kb_ban = _cancel_action_kb("unban", -1001, 42)
    assert kb_ban.inline_keyboard[0][0].callback_data == "ck:unban:-1001:42"

    assert DOT_CMD_RE.match(".mute 10m spam") is not None
    assert DOT_CMD_RE.match(".ban qoidabuzar") is not None
    assert DOT_CMD_RE.match(".multiban @ali @vali 123456789 spam") is not None
    assert DOT_CMD_RE.match(".mban @ali, @vali") is not None
    assert DOT_CMD_RE.match(".del") is not None
    assert DOT_CMD_RE.match(".delwarn reklama") is not None
    assert DOT_CMD_RE.match(".dwarn spam") is not None
    assert DOT_CMD_RE.match(".dw") is not None
    assert DOT_CMD_RE.match(".info") is not None
    assert DOT_CMD_RE.match(".info @ali") is not None
    assert DOT_CMD_RE.match(".unmute") is not None
    assert DOT_CMD_RE.match(".unban 12345") is not None
    assert DOT_CMD_RE.match("salom .del") is None

    # Multi-target token extractor (handles @username, >=5-digit IDs, commas, preserves duration/reason)
    assert extract_target_tokens("@ali @vali 123456789 15m spam") == (["@ali", "@vali", "123456789"], "15m spam")
    assert extract_target_tokens("@ali,@vali,987654321 reklama") == (["@ali", "@vali", "987654321"], "reklama")
    assert extract_target_tokens("15m spam") == ([], "15m spam")
    assert extract_target_tokens("15 spam") == ([], "15 spam")  # 2-digit duration is NOT treated as user_id!
    assert extract_target_tokens("123456789") == (["123456789"], "")
    bkb = _bulk_cancel_kb("unban", -1001, [11111, 22222])
    assert bkb.inline_keyboard[0][0].callback_data.startswith("ckm:")

    # Clean GroupHelp-style formatting & .info card
    assert "@codeauthors [<code>7867630106</code>]" == _user_tag_id(7867630106, "FA", "codeauthors")
    info_txt = build_user_info_text(
        user_id=7867630106,
        full_name="FA",
        username="codeauthors",
        status_label=_format_member_status("restricted", is_muted=True, until_date="2026-12-08T05:51:00+00:00"),
        custom_title="Taskmaster",
        warns_count=2,
        joined_at="2026-01-01T18:50:00+00:00",
        lang_code="en",
    )
    assert "#id7867630106" in info_txt
    assert "@codeauthors" in info_txt
    assert "Taskmaster" in info_txt
    assert "2/3" in info_txt
    assert "08/12/26 · 10:51" in info_txt
    assert "01/01/26 · 23:50" in info_txt
    assert "English" in info_txt


def test_admin_configurable_exchange_rates(tmp_path: Path):
    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "rates.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            assert await db.get_exchange_rates() == (cfg.olmos_buy_price_coin, cfg.olmos_sell_price_coin)

            # Admin updates rates to 500 buy / 350 sell
            assert await db.set_exchange_rates(buy_price=500, sell_price=350) == (500, 350)
            assert await db.get_exchange_rates() == (500, 350)

            await db.ensure_user(1, "Trader")
            await db.add_balance(1, coin=1000)
            before = await db.get_user(1)

            ok1, _ = await db.exchange_coin_to_olmos(1, 2)  # costs 2 * 500 = 1000 coin
            assert ok1 is True
            mid = await db.get_user(1)
            assert mid.xon_coin == before.xon_coin - 1000
            assert mid.olmos == before.olmos + 2

            # By default in Option B, Olmos -> Coin selling is disabled until admin turns it ON
            ok2_off, _ = await db.exchange_olmos_to_coin(1, 1)
            assert ok2_off is False
            await db.set_olmos_sell_enabled(True)
            ok2, _ = await db.exchange_olmos_to_coin(1, 1)  # gains 1 * 350 = 350 coin
            assert ok2 is True
            after = await db.get_user(1)
            assert after.xon_coin == mid.xon_coin + 350
            assert after.olmos == mid.olmos - 1
        finally:
            await db.close()

    _run(scenario())


def test_group_member_tracking_and_tag_batches(tmp_path: Path):
    from bot.handlers.game_group import TAG_ALL_RE, build_tag_batches

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "tag.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in range(1, 9):
                await db.record_group_member(-10077, uid, f"User{uid}", f"u{uid}")

            # Duplicate call hits in-memory cache cleanly; first_seen_at recorded for .info
            await db.record_group_member(-10077, 1, "User1", "u1")
            rec1 = await db.get_group_member_record(-10077, 1)
            assert rec1 is not None and len(rec1["first_seen_at"]) >= 10

            members = await db.get_group_members(-10077, limit=100)
            assert len(members) == 8

            # Exclude caller (1) and already-joined lobby player (2) -> 6 left -> batches of 5 + 1
            batches = build_tag_batches(members, exclude_ids={1, 2}, batch_size=5)
            assert len(batches) == 2
            assert len(batches[0]) == 5
            assert len(batches[1]) == 1
            all_tagged = {uid for batch in batches for uid, _ in batch}
            assert all_tagged == {3, 4, 5, 6, 7, 8}

            assert TAG_ALL_RE.match("@all") is not None
            assert TAG_ALL_RE.match("@all O'yinga kiringlar!") is not None
            assert TAG_ALL_RE.match("salom @all") is None
        finally:
            await db.close()

    _run(scenario())


def test_warns_group_leaderboard_spectator_silence_and_welcome(tmp_path: Path):
    from bot.handlers.chat_keeper import DOT_CMD_RE

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "grp_ext.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            # 1. DOT_CMD_RE matches warn/unwarn/warns
            assert DOT_CMD_RE.match(".warn spam tashladi") is not None
            assert DOT_CMD_RE.match(".unwarn") is not None
            assert DOT_CMD_RE.match(".warns") is not None

            # 2. Warns lifecycle: 0 -> 1 -> 2 -> 3 -> reset -> 0, plus remove_warn
            assert await db.get_warns(-10088, 50) == 0
            assert await db.add_warn(-10088, 50, "Spam") == 1
            assert await db.add_warn(-10088, 50, "Haqorat") == 2
            assert await db.remove_warn(-10088, 50) == 1
            assert await db.add_warn(-10088, 50, "Reklama") == 2
            assert await db.add_warn(-10088, 50, "Yana reklama") == 3
            await db.reset_warns(-10088, 50)
            assert await db.get_warns(-10088, 50) == 0
            assert await db.remove_warn(-10088, 50) == 0

            # 3. Group leaderboard ordering & per-chat isolation
            await db.record_group_game_result(-10088, 1, "Ali", won=True, kills=2)
            await db.record_group_game_result(-10088, 1, "Ali", won=True, kills=1)
            await db.record_group_game_result(-10088, 2, "Vali", won=True, kills=4)
            await db.record_group_game_result(-10088, 3, "Soli", won=False, kills=0)
            await db.record_group_game_result(-10099, 9, "OtherChat", won=True, kills=5)

            top = await db.get_group_leaderboard(-10088, limit=10)
            assert [r["user_id"] for r in top] == [1, 2, 3]
            assert top[0]["wins"] == 2 and top[0]["games_played"] == 2 and top[0]["kills"] == 3
            assert top[1]["wins"] == 1 and top[1]["kills"] == 4

            # 4. GroupSettings spectator_silence & welcome_enabled defaults + persistence + GameState snapshot
            gs_def = await db.get_group_settings(-10088)
            assert gs_def.spectator_silence is True and gs_def.welcome_enabled is True

            gs_upd = await db.update_group_settings(
                -10088,
                spectator_silence=False,
                welcome_enabled=False,
            )
            assert gs_upd.spectator_silence is False and gs_upd.welcome_enabled is False

            # Clear in-memory cache and re-read from DB to verify SQLite persistence
            db._cache_group_settings.clear()
            gs_reloaded = await db.get_group_settings(-10088)
            assert gs_reloaded.spectator_silence is False and gs_reloaded.welcome_enabled is False

            gm = GameManager(bot=None, db=db, config=cfg)
            await db.ensure_user(1, "Ali")
            ok_lob, _ = await gm.create_lobby(-10088, 1, "Ali")
            assert ok_lob is True
            assert gm.get_game(-10088).spectator_silence is False
            await gm.stop_game(-10088)
        finally:
            await db.close()

    _run(scenario())


def test_drop_last_will_45s_and_lock_unlock(tmp_path: Path):
    import time as _time
    from bot.game.engine import LAST_WILL_DURATION
    from bot.handlers.chat_keeper import DOT_CMD_RE
    from bot.handlers.game_group import parse_drop_args, split_drop_shares

    assert LAST_WILL_DURATION == 45
    assert DOT_CMD_RE.match(".lock") is not None
    assert DOT_CMD_RE.match(".lock 10 daqiqa tanaffus") is not None
    assert DOT_CMD_RE.match(".unlock") is not None

    # /drop parsing & fair share splitting
    assert parse_drop_args("500")[0] == (500, "xon_coin", 5)
    assert parse_drop_args("500 10")[0] == (500, "xon_coin", 10)
    assert parse_drop_args("10 olmos 2")[0] == (10, "olmos", 2)
    assert parse_drop_args("3 💎")[0] == (3, "olmos", 3)
    assert parse_drop_args("5")[0] is None  # min 10 coin
    assert parse_drop_args("50 30")[0] is None  # max 20 winners
    assert parse_drop_args("10 15")[0] is None  # amount < winners

    assert split_drop_shares(500, 5) == [100, 100, 100, 100, 100]
    assert split_drop_shares(10, 3) == [4, 3, 3]
    assert sum(split_drop_shares(97, 7)) == 97

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "drop_lw.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Rich")
            await db.add_balance(1, coin=500, olmos=5)
            before = await db.get_user(1)

            ok1, _ = await db.debit_balance(1, "xon_coin", 300, reason="group_drop")
            assert ok1 is True
            assert (await db.get_user(1)).xon_coin == before.xon_coin - 300

            ok_fail, err_msg = await db.debit_balance(1, "olmos", 999999, reason="group_drop")
            assert ok_fail is False
            assert str(before.olmos) not in err_msg  # privacy: never leak balance

            # Last Will 45s flow
            gm = GameManager(bot=None, db=db, config=cfg)
            group_msgs = []
            dm_msgs = []

            async def fake_group(chat_id, text, reply_markup=None):
                group_msgs.append((chat_id, text))
                return None

            async def fake_dm(uid, text, reply_markup=None):
                dm_msgs.append((uid, text))
                return True

            gm._send_group = fake_group
            gm._send_dm = fake_dm

            game = GameState(chat_id=-10055, creator_id=1, phase=GamePhase.DAY, day_number=1)
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON, alive=True),
                2: PlayerState(user_id=2, full_name="Civ1", role_id=RoleId.CIVILIAN, alive=True),
                3: PlayerState(user_id=3, full_name="Civ2", role_id=RoleId.CIVILIAN, alive=True),
                4: PlayerState(user_id=4, full_name="Victim", role_id=RoleId.COMMISSAR, alive=False),
            }
            gm.games[-10055] = game

            await gm.open_last_will(game, [game.players[4]])
            assert 4 in game.last_will_deadlines
            assert any("45 soniya" in txt for uid, txt in dm_msgs if uid == 4)

            handled, reply = await gm.submit_last_will(4, "1-raqam Don! Uni osinglar!")
            assert handled is True and "e'lon qilindi" in reply
            assert any("Oxirgi so'z" in txt and "1-raqam Don" in txt for _, txt in group_msgs)

            # Second last will must be ignored
            handled2, _ = await gm.submit_last_will(4, "Yana bir xabar")
            assert handled2 is False

            # Expired last will must not post to group
            game.last_will_deadlines[4] = _time.monotonic() - 1.0
            before_cnt = len(group_msgs)
            handled3, reply3 = await gm.submit_last_will(4, "Kech qoldim")
            assert handled3 is True and "tugagan" in reply3
            assert len(group_msgs) == before_cnt
        finally:
            await db.close()

    _run(scenario())


def test_group_moderators_permissions_and_db(tmp_path: Path):
    from bot.handlers.chat_keeper import DOT_CMD_RE, MODER_ALLOWED_CMDS

    assert DOT_CMD_RE.match(".moder") is not None
    assert DOT_CMD_RE.match(".unmoder") is not None
    assert DOT_CMD_RE.match(".unmoder 12345") is not None
    assert DOT_CMD_RE.match(".moders") is not None

    # Moderators can use up to mute (del, warn, delwarn/dwarn/dw, unwarn, mute, unmute) — NO ban/unban/lock/unlock/moder
    assert {"del", "warn", "delwarn", "dwarn", "dw", "unwarn", "mute", "unmute"} == set(MODER_ALLOWED_CMDS)
    assert "ban" not in MODER_ALLOWED_CMDS
    assert "unban" not in MODER_ALLOWED_CMDS
    assert "lock" not in MODER_ALLOWED_CMDS
    assert "moder" not in MODER_ALLOWED_CMDS

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "moders.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            assert await db.is_group_moder(-10077, 50) is False
            await db.add_group_moder(-10077, 50, "Aziz", added_by=1)
            assert await db.is_group_moder(-10077, 50) is True
            assert await db.is_group_moder(-10088, 50) is False  # isolated per group

            moders = await db.list_group_moders(-10077)
            assert moders == [(50, "Aziz")]

            # Cache reload from DB
            db._cache_group_moders.clear()
            assert await db.is_group_moder(-10077, 50) is True

            assert await db.remove_group_moder(-10077, 50) is True
            assert await db.remove_group_moder(-10077, 50) is False
            assert await db.is_group_moder(-10077, 50) is False
        finally:
            await db.close()

    _run(scenario())


def test_journalist_dublyor_role_toggles_play_again_and_clans(tmp_path: Path):
    from bot.database import CLAN_CREATE_PRICE_COIN
    from bot.keyboards.builders import group_roles_kb, play_again_kb
    from bot.models.roles import build_role_pool

    # 1. Role pool for 16 players includes Journalist & Dublyor, and respects disabled_roles
    pool16 = build_role_pool(16)
    assert RoleId.JOURNALIST in pool16
    assert RoleId.DUBLYOR in pool16

    pool_filtered = build_role_pool(16, disabled_roles={RoleId.DUBLYOR, RoleId.MANIAC, RoleId.DON})
    assert RoleId.DUBLYOR not in pool_filtered
    assert RoleId.MANIAC not in pool_filtered
    assert RoleId.DON in pool_filtered  # core role cannot be disabled!
    assert len(pool_filtered) == 16

    # 2. Play again keyboard
    kb = play_again_kb(-10055)
    assert kb.inline_keyboard[0][0].callback_data == "game:again:-10055"

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "roles_clans.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [
                (1, "Don"),
                (2, "Dublyor"),
                (3, "Journalist"),
                (4, "Doctor"),
                (5, "Civ"),
            ]:
                await db.ensure_user(uid, name)

            # Per-group role toggles in DB
            gs1 = await db.toggle_group_role(-10066, "maniac")
            assert "maniac" in gs1.disabled_roles
            gs_core = await db.toggle_group_role(-10066, "don")
            assert "don" not in gs_core.disabled_roles
            db._cache_group_settings.clear()
            gs_re = await db.get_group_settings(-10066)
            assert "maniac" in gs_re.disabled_roles
            rkb = group_roles_kb(gs_re)
            assert any("grole:-10066:maniac" == b.callback_data for row in rkb.inline_keyboard for b in row)

            gm = GameManager(bot=None, db=db, config=cfg)
            dm_msgs = []
            group_sent = []

            async def fake_dm(uid, text, reply_markup=None):
                dm_msgs.append((uid, text))
                return True

            async def fake_group(chat_id, text, reply_markup=None):
                group_sent.append((chat_id, text, reply_markup))
                return None

            gm._send_dm = fake_dm
            gm._send_group = fake_group

            game = GameState(chat_id=-10066, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-10066] = game
            game.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON),
                2: PlayerState(user_id=2, full_name="Dublyor", role_id=RoleId.DUBLYOR),
                3: PlayerState(user_id=3, full_name="Journalist", role_id=RoleId.JOURNALIST),
                4: PlayerState(user_id=4, full_name="Doctor", role_id=RoleId.DOCTOR),
                5: PlayerState(user_id=5, full_name="Civ", role_id=RoleId.CIVILIAN),
            }

            # Dublyor participates in Mafia Night Chat
            assert await gm.relay_mafia_chat(1, "Salom Dublyor!") is True
            assert any(uid == 2 and "Salom Dublyor" in txt for uid, txt in dm_msgs)

            # Night 1: Dublyor(2) steals Doctor(4)'s job (Doctor blocked!); Don kills Civ(5); Journalist compares 1 & 2
            assert gm.submit_night_action(-10066, 2, "dublyor", 4)[0] is True
            assert gm.submit_night_action(-10066, 4, "doctor", 5)[0] is True
            assert gm.submit_night_action(-10066, 1, "mafia", 5)[0] is True
            assert gm.submit_night_action(-10066, 3, "journ1", 1)[0] is True
            assert gm.submit_night_action(-10066, 3, "journ2", 2)[0] is True

            await gm.resolve_night(game)
            assert game.players[5].alive is False  # Doctor was blocked by Dublyor!
            assert game.players[2].stolen_role_id == RoleId.DOCTOR
            assert game.players[2].effective_role_id == RoleId.DOCTOR
            assert any(uid == 2 and "Doktor" in txt for uid, txt in dm_msgs)
            assert any(uid == 3 and "BIR JAMOADA" in txt for uid, txt in dm_msgs)

            # Night 2: Dublyor performs stolen Doctor job for 1 night -> heals Journalist(3) from Don's attack!
            game.day_number = 2
            game.begin_phase(GamePhase.NIGHT)
            assert gm.submit_night_action(-10066, 2, "doctor", 3)[0] is True
            assert gm.submit_night_action(-10066, 1, "mafia", 3)[0] is True
            await gm.resolve_night(game)
            assert game.players[3].alive is True  # Saved by Dublyor acting as Doctor!
            assert game.players[2].stolen_role_id is None  # Expired after 1 night!
            assert game.players[2].effective_role_id == RoleId.DUBLYOR

            # Clans lifecycle (Option B: default clan creation costs Olmos)
            await db.add_balance(1, coin=CLAN_CREATE_PRICE_COIN, olmos=20)
            ok_c, _ = await db.create_clan(1, "xon", "Buyuk Xonlar")
            assert ok_c is True
            ok_dup, _ = await db.create_clan(2, "XON", "Boshqa")
            assert ok_dup is False

            ok_j, _ = await db.join_clan(2, "XON")
            assert ok_j is True
            ok_j3, _ = await db.join_clan(3, "xon")
            assert ok_j3 is True

            clan1 = await db.get_user_clan(1)
            assert clan1 is not None and clan1.tag == "XON" and clan1.member_count == 3

            # Finish game -> sends clean end-of-game post with NO buttons AND credits Clan score automatically!
            await gm._finish_game(game, "mafia")
            assert group_sent and all(rm is None for _, _, rm in group_sent)

            top_clans = await db.get_clan_leaderboard(limit=5)
            assert len(top_clans) == 1 and top_clans[0].tag == "XON"
            assert top_clans[0].score > 0 and top_clans[0].wins >= 2

            # Kick member & leader leave transfer & disband
            assert (await db.kick_clan_member(1, 3))[0] is True
            assert await db.get_user_clan(3) is None
            assert (await db.leave_clan(1))[0] is True  # transfers leadership to 2
            clan_after = await db.get_user_clan(2)
            assert clan_after is not None and clan_after.leader_id == 2
            assert (await db.leave_clan(2))[0] is True  # last member -> disbanded
            assert await db.get_clan_leaderboard(limit=5) == []
        finally:
            await db.close()

    _run(scenario())


def test_admin_configurable_all_prices(tmp_path: Path):
    from bot.handlers.admin import parse_price_input

    # Parser tests
    assert parse_price_input("1500", default_is_olmos=False) == (1500, 0)
    assert parse_price_input("50", default_is_olmos=True) == (0, 50)
    assert parse_price_input("2000 coin", default_is_olmos=True) == (2000, 0)
    assert parse_price_input("25 olmos", default_is_olmos=False) == (0, 25)
    assert parse_price_input("1000 5") == (1000, 5)
    assert parse_price_input("0") is None
    assert parse_price_input("abc") is None

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "prices.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "Buyer")
            await db.set_balance(1, coin=5000, olmos=100)

            # 1. Custom hero price (switch great_xon to 2000 coin)
            await db.set_hero_price("great_xon", coin=2000, olmos=0)
            assert await db.get_hero_price("great_xon") == (2000, 0)
            ok_h, _ = await db.buy_hero(1, "great_xon")
            assert ok_h is True
            assert (await db.get_user(1)).xon_coin == 3000

            # 2. Custom item price (switch shield to 7 olmos!)
            await db.set_item_price("shield", coin=0, olmos=7)
            assert await db.get_item_price("shield") == (0, 7)
            ok_i, _ = await db.buy_item(1, "shield", qty=2)
            assert ok_i is True
            assert (await db.get_user(1)).olmos == 86

            # 3. Custom case prices & clan create price
            await db.set_case_prices(normal_coin=250, olmos_case=12)
            await db.set_clan_create_price(750)

            # Reload from DB after cache clear to verify persistence
            db._cache_custom_prices = None
            assert await db.get_hero_price("great_xon") == (2000, 0)
            assert await db.get_item_price("shield") == (0, 7)
            assert await db.get_case_prices() == (250, 12)
            assert await db.get_clan_create_price() == 750

            # create_clan uses custom 750 coin price
            before_c = (await db.get_user(1)).xon_coin
            ok_cl, _ = await db.create_clan(1, "PRC", "Price Clan")
            assert ok_cl is True
            assert (await db.get_user(1)).xon_coin == before_c - 750

            # Reset restores all defaults
            await db.reset_all_custom_prices()
            assert await db.get_hero_price("great_xon") == (0, 180)
            assert await db.get_case_prices() == (NORMAL_CASE_PRICE_COIN, OLMOS_CASE_PRICE_OLMOS)
        finally:
            await db.close()

    _run(scenario())


def test_pairs_zombie_para_clan_modes_and_group_security(tmp_path: Path):
    from bot.handlers.game_group import has_disallowed_link, record_flood_hit

    # 1. Anti-link & Anti-flood helpers
    assert has_disallowed_link("Salom hammaga!") is False
    assert has_disallowed_link("Kirib ko'ring https://t.me/test") is True
    assert has_disallowed_link("Kanalimiz t.me/xonmafia") is True
    assert has_disallowed_link("Sayt: www.example.com") is True

    for i in range(4):
        assert record_flood_hit(-100999, 777, now=100.0 + i * 0.5) is False
    assert record_flood_hit(-100999, 777, now=102.0) is True  # 5th within 4s triggers!
    assert record_flood_hit(-100999, 777, now=110.0) is False  # cleared after trigger

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "modes.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid in range(1, 7):
                await db.ensure_user(uid, f"Player{uid}")

            # 2. Pairs DB lifecycle (/para, /mypara, /unpara)
            assert (await db.create_pair(1, 1))[0] is False  # self
            assert (await db.create_pair(1, 2))[0] is True
            assert (await db.create_pair(1, 3))[0] is False  # already paired
            p1 = await db.get_user_pair(1)
            assert p1 is not None and p1[0] == 2
            assert await db.get_pairs_for_users([1, 2, 3, 4]) == [(1, 2)]

            # 3. GroupSettings new modes + anti_link + anti_flood persistence
            gs = await db.update_group_settings(-10044, mode="zombie", anti_link=True, anti_flood=True)
            assert gs.mode == "zombie" and gs.anti_link is True and gs.anti_flood is True
            db._cache_group_settings.clear()
            gs_re = await db.get_group_settings(-10044)
            assert gs_re.mode == "zombie" and gs_re.anti_link is True and gs_re.anti_flood is True

            gm = GameManager(bot=None, db=db, config=cfg)
            dm_log = []

            async def fake_dm(uid, text, reply_markup=None):
                dm_log.append((uid, text))
                return True

            gm._send_dm = fake_dm

            # 4. ZOMBIE MODE: 2 initial zombies, Don & Maniac immune to becoming zombie
            z_game = GameState(chat_id=-10010, creator_id=1, phase=GamePhase.NIGHT, day_number=1, mode="zombie")
            gm.games[-10010] = z_game
            for uid in range(1, 7):
                z_game.players[uid] = PlayerState(user_id=uid, full_name=f"P{uid}")
            await gm.assign_roles(z_game)

            zombies = [p for p in z_game.players.values() if p.is_zombie]
            assert len(zombies) == 2
            for zp in zombies:
                assert zp.role_id not in (RoleId.DON, RoleId.MANIAC)

            # Controlled night: Zombie(1) bites Civilian(3) -> turns into zombie; next night bites Don(4) -> dies, NOT zombie!
            z_game.players = {
                1: PlayerState(user_id=1, full_name="Z1", role_id=RoleId.CIVILIAN, is_zombie=True),
                2: PlayerState(user_id=2, full_name="Z2", role_id=RoleId.DOCTOR, is_zombie=True),
                3: PlayerState(user_id=3, full_name="Civ", role_id=RoleId.CIVILIAN, is_zombie=False),
                4: PlayerState(user_id=4, full_name="Don", role_id=RoleId.DON, is_zombie=False),
                5: PlayerState(user_id=5, full_name="Qotil", role_id=RoleId.MANIAC, is_zombie=False),
            }
            ok_zc, _ = await gm.relay_mode_chat(1, "Keling 3 ni tishlaymiz")
            assert ok_zc is True
            assert any(uid == 2 and "Zombi chati" in txt for uid, txt in dm_log)

            assert gm.submit_night_action(-10010, 1, "zombie", 3)[0] is True
            assert gm.submit_night_action(-10010, 2, "zombie", 3)[0] is True
            await gm.resolve_night(z_game)
            assert z_game.players[3].alive is True and z_game.players[3].is_zombie is True

            # Zombie bites Don(4) -> Don CANNOT become zombie, dies instead!
            z_game.day_number = 2
            z_game.begin_phase(GamePhase.NIGHT)
            assert gm.submit_night_action(-10010, 1, "zombie", 4)[0] is True
            await gm.resolve_night(z_game)
            assert z_game.players[4].is_zombie is False and z_game.players[4].alive is False

            # Kill Maniac(5) -> all remaining alive are zombies -> zombies win!
            z_game.players[5].alive = False
            assert z_game.check_winner() == "zombies"
            gm.games.pop(-10010, None)

            # 5. PARA MODE: DB pair (1,2) kept + unpaired (3,4) auto-paired, couple chat, linked death, 1 couple wins!
            p_game = GameState(chat_id=-10020, creator_id=1, phase=GamePhase.DAY, day_number=1, mode="para")
            gm.games[-10020] = p_game
            for uid in range(1, 5):
                p_game.players[uid] = PlayerState(user_id=uid, full_name=f"P{uid}")
            await gm.assign_roles(p_game)
            assert p_game.players[1].partner_id == 2 and p_game.players[2].partner_id == 1
            assert p_game.players[3].partner_id == 4 and p_game.players[4].partner_id == 3

            # Couple chat works during DAY!
            ok_pc, _ = await gm.relay_mode_chat(1, "Salom juftim!")
            assert ok_pc is True
            assert any(uid == 2 and "Para chati" in txt for uid, txt in dm_log)

            # Linked death: kill 3 -> 4 automatically dies too -> (1, 2) win!
            p_game.players[3].alive = False
            notes = gm._apply_para_linked_deaths(p_game)
            assert p_game.players[4].alive is False
            assert len(notes) == 1
            assert p_game.check_winner() == "pair"
            gm.games.pop(-10020, None)

            # 6. CLAN MODE (Red vs Blue): role-independent team victory + night team chat
            c_game = GameState(chat_id=-10030, creator_id=1, phase=GamePhase.NIGHT, day_number=1, mode="clan")
            gm.games[-10030] = c_game
            for uid in range(1, 7):
                c_game.players[uid] = PlayerState(user_id=uid, full_name=f"P{uid}")
            await gm.assign_roles(c_game)

            red = [p for p in c_game.players.values() if p.team == "red"]
            blue = [p for p in c_game.players.values() if p.team == "blue"]
            assert len(red) == 3 and len(blue) == 3

            ok_cc, _ = await gm.relay_mode_chat(red[0].user_id, "Qizillar olg'a!")
            assert ok_cc is True
            assert any(uid == red[1].user_id and "Qizil klan" in txt for uid, txt in dm_log)

            # Eliminate all Blue -> Red wins regardless of mixed Mafia/Peaceful roles inside Red!
            for bp in blue:
                bp.alive = False
            assert c_game.check_winner() == "clan_red"

            # Remove pair (/unpara)
            removed, pid_out, _ = await db.remove_pair(1)
            assert removed is True and pid_out == 2
            assert await db.get_user_pair(1) is None
        finally:
            await db.close()

    _run(scenario())


def test_optimizations_batch_finish_indexed_pairs_and_lobby_debounce(tmp_path: Path):
    from bot.database import CLAN_CREATE_PRICE_COIN, REFERRAL_REWARD_COIN, REFERRAL_REWARD_OLMOS

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "opt.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            for uid, name in [(1, "Ali"), (2, "Vali"), (3, "Sami"), (4, "Diyor")]:
                await db.ensure_user(uid, name, username=f"u{uid}")

            # Referrer(1) invited Player(2), and Player(1) owns a clan
            assert await db.set_referrer(2, 1) is True
            await db.add_balance(1, coin=CLAN_CREATE_PRICE_COIN + 1000, olmos=20, reason="test_clan_seed")
            ok_c, _ = await db.create_clan(1, "XON", "XonClan")
            assert ok_c is True

            # Indexed get_pairs_for_users returns only pairs where BOTH members are in the query list
            await db.create_pair(1, 2)
            await db.create_pair(3, 4)
            assert await db.get_pairs_for_users([1, 2, 3]) == [(1, 2)]
            assert set(await db.get_pairs_for_users([1, 2, 3, 4])) == {(1, 2), (3, 4)}
            assert await db.get_pairs_for_users([1]) == []

            # Single-transaction finish_game_batch updates users, group_stats, clan score, and referral payouts
            u1_before = await db.get_user(1)
            u2_before = await db.get_user(2)
            assert u1_before is not None and u2_before is not None

            balances, ref_notifs, _ = await db.finish_game_batch(
                -10099,
                [
                    {
                        "user_id": 1,
                        "full_name": "Ali",
                        "won": True,
                        "kills": 2,
                        "damage_dealt": 120,
                        "damage_blocked": 30,
                        "reward_coin": 1000,
                        "reward_olmos": 2,
                    },
                    {
                        "user_id": 2,
                        "full_name": "Vali",
                        "won": False,
                        "kills": 0,
                        "damage_dealt": 0,
                        "damage_blocked": 0,
                        "reward_coin": 200,
                        "reward_olmos": 0,
                    },
                ],
            )

            assert len(ref_notifs) == 1
            assert ref_notifs[0] == (1, REFERRAL_REWARD_COIN, REFERRAL_REWARD_OLMOS, "Vali")

            # Referrer balance in returned map includes BOTH game reward AND referral bonus!
            expected_u1_coin = u1_before.xon_coin + 1000 + REFERRAL_REWARD_COIN
            expected_u1_olmos = u1_before.olmos + 2 + REFERRAL_REWARD_OLMOS
            assert balances[1] == (expected_u1_coin, expected_u1_olmos)
            assert balances[2] == (u2_before.xon_coin + 200, u2_before.olmos)

            u1_after = await db.get_user(1)
            assert u1_after is not None
            assert u1_after.xon_coin == expected_u1_coin
            assert u1_after.olmos == expected_u1_olmos
            assert u1_after.wins == 1 and u1_after.kills == 2

            gstats = await db.get_group_user_stats(-10099, 1)
            assert gstats is not None and gstats["wins"] == 1 and gstats["kills"] == 2

            clan_after = await db.get_user_clan(1)
            assert clan_after is not None and clan_after.score == 16  # 10 (win) + 2*3 (kills)

            # Lobby edit debounce collapses 5 rapid edits into 1 actual edit call + cleanup frees locks
            class _FakeBot:
                pass

            gm = GameManager(bot=_FakeBot(), db=db, config=cfg)
            edit_calls = []

            async def fake_edit_lobby(g):
                edit_calls.append(len(g.players))

            gm._edit_lobby_message = fake_edit_lobby
            game = GameState(chat_id=-10077, creator_id=1, phase=GamePhase.LOBBY, lobby_message_id=555)
            gm.games[-10077] = game
            _ = gm._chat_lock(-10077)
            assert -10077 in gm._chat_locks

            for i in range(5):
                game.players[i + 1] = PlayerState(user_id=i + 1, full_name=f"P{i + 1}")
                gm._schedule_lobby_edit(game, delay=0.04)

            await asyncio.sleep(0.12)
            assert edit_calls == [5]  # 5 rapid joins coalesced into 1 edit with final player count!

            gm._cleanup_chat_resources(-10077)
            assert -10077 not in gm._chat_locks
            assert -10077 not in gm._lobby_edit_tasks
        finally:
            await db.close()

    _run(scenario())


def test_phase_media_global_group_override_and_game_duration_format(tmp_path: Path):
    from bot.game.engine import format_game_duration

    assert format_game_duration(45) == "45 son."
    assert format_game_duration(117) == "1 daq. 57 son."
    assert format_game_duration(3665) == "1 soat 1 daq. 5 son."

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "media.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            # Initially no media
            assert await db.get_phase_media("night", chat_id=-10010) is None
            assert await db.get_phase_media("day", chat_id=-10010) is None

            # Global admin default media
            await db.set_phase_media("night", "photo", "global_night_file_1")
            await db.set_phase_media("day", "animation", "global_day_gif_1")
            assert await db.get_phase_media("night", chat_id=-10010) == ("photo", "global_night_file_1")
            assert await db.get_phase_media("day", chat_id=-10010) == ("animation", "global_day_gif_1")

            # Per-group override takes priority over global default
            await db.set_phase_media("night", "video", "group_night_vid_9", chat_id=-10010)
            assert await db.get_phase_media("night", chat_id=-10010) == ("video", "group_night_vid_9")
            assert await db.get_phase_media("night", chat_id=-10020) == ("photo", "global_night_file_1")

            # Reload from DB (bypass cache)
            db._cache_phase_media = None
            db._cache_group_phase_media.clear()
            assert await db.get_phase_media("night", chat_id=-10010) == ("video", "group_night_vid_9")
            assert await db.get_phase_media("day", chat_id=-10010) == ("animation", "global_day_gif_1")

            # Engine sends photo/animation/video with caption for Night/Day phases
            sent_events = []

            class _MediaBot:
                async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
                    sent_events.append(("photo", chat_id, photo, caption))

                async def send_animation(self, chat_id, animation, caption=None, parse_mode=None, reply_markup=None):
                    sent_events.append(("animation", chat_id, animation, caption))

                async def send_video(self, chat_id, video, caption=None, parse_mode=None, reply_markup=None):
                    sent_events.append(("video", chat_id, video, caption))

                async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
                    sent_events.append(("text", chat_id, None, text))

            gm = GameManager(bot=_MediaBot(), db=db, config=cfg)
            await gm._send_group_phase_media(-10010, "night", "🌃 1-TUN")
            await gm._send_group_phase_media(-10010, "day", "🌅 1-TONG")
            await gm._send_group_phase_media(-10020, "night", "🌃 1-TUN")

            assert sent_events[0] == ("video", -10010, "group_night_vid_9", "🌃 1-TUN")
            assert sent_events[1] == ("animation", -10010, "global_day_gif_1", "🌅 1-TONG")
            assert sent_events[2] == ("photo", -10020, "global_night_file_1", "🌃 1-TUN")

            # Clearing per-group override falls back to global default; clearing global falls back to text
            assert await db.clear_phase_media("night", chat_id=-10010) is True
            assert await db.get_phase_media("night", chat_id=-10010) == ("photo", "global_night_file_1")
            assert await db.clear_phase_media("night") is True
            await gm._send_group_phase_media(-10010, "night", "🌃 2-TUN")
            assert sent_events[3] == ("text", -10010, None, "🌃 2-TUN")
        finally:
            await db.close()

    _run(scenario())


def test_bonus_removed_from_menu_and_private_handlers():
    from bot.handlers import private as private_mod
    from bot.keyboards.builders import main_menu_kb
    from bot.models.heroes import list_heroes

    kb = main_menu_kb("xon_mafia_bot", is_admin=True)
    all_callbacks = [
        btn.callback_data
        for row in kb.inline_keyboard
        for btn in row
        if btn.callback_data
    ]
    assert "menu:daily" not in all_callbacks
    assert not hasattr(private_mod, "cmd_bonus")
    assert not hasattr(private_mod, "cb_menu_daily")
    assert "/bonus" not in private_mod._rules_text()

    # Only Buyuk Xon remains in the hero system
    heroes = list_heroes()
    assert len(heroes) == 1
    assert heroes[0].id == "great_xon"
    assert heroes[0].name == "Buyuk Xon"

    # Noir roster uses ▪ and <s>strikethrough</s> for dead players, and role briefings use <tg-spoiler>
    async def check_noir_ui():
        gm = GameManager(bot=None, db=None, config=Config(bot_token="test"))
        dms = []

        async def fake_dm(uid, text, reply_markup=None):
            dms.append((uid, text))
            return True

        gm._send_dm = fake_dm
        g = GameState(chat_id=-1001, creator_id=1)
        g.players = {
            1: PlayerState(user_id=1, full_name="Alice", role_id=RoleId.DOCTOR, alive=True),
            2: PlayerState(user_id=2, full_name="Charlie", role_id=RoleId.DON, alive=False),
        }
        roster = gm.format_alive_list(g)
        assert "▪ <b>" in roster and "Alice" in roster
        assert "▪ <s>Charlie</s>" in roster

        await gm._send_role_briefings(g)
        assert len(dms) == 2
        assert all("<tg-spoiler>" in txt and "<blockquote>" not in txt for _, txt in dms)

    _run(check_noir_ui())


def test_hero_second_target_strike_xp_auto_level_and_olmos_discount(tmp_path: Path):
    from bot.models.heroes import get_upgrade_cost, get_xp_for_next_level

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "hero_xp.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            await db.ensure_user(1, "XonPlayer")
            await db.set_balance(1, coin=1000, olmos=300)
            ok_b, _ = await db.buy_hero(1, "great_xon")
            assert ok_b is True

            h1 = await db.get_owned_hero(1, "great_xon")
            assert h1 is not None and h1.level == 1 and h1.xp == 0
            # Base Olmos cost for Lv.1 -> Lv.2 is 15 💎 (0 coin)
            assert get_upgrade_cost(h1.hero, 1, current_xp=0) == (0, 15)
            assert get_upgrade_cost(h1.hero, 2, current_xp=0) == (0, 25)
            assert get_xp_for_next_level(1) == 100

            # Game 1 win + 1 kill + dmg -> 25 + 35 + 15 + 10 = 85 XP (still Lv.1, 85/100 XP!)
            _, _, xp_map1 = await db.finish_game_batch(
                -10055,
                [
                    {
                        "user_id": 1,
                        "full_name": "XonPlayer",
                        "won": True,
                        "kills": 1,
                        "damage_dealt": 50,
                        "damage_blocked": 0,
                        "reward_coin": 200,
                        "reward_olmos": 2,
                        "hero_id": "great_xon",
                    }
                ],
            )
            assert xp_map1[1] == (85, 1, 85, 100, False)
            # Partial XP discounts Olmos upgrade cost proportionally! (15 * 0.15 = 2 💎)
            assert get_upgrade_cost(h1.hero, 1, current_xp=85) == (0, 2)

            # Game 2 participation (+25 XP -> 85+25=110 XP -> auto-levels up to Lv.2 with 10 XP left!)
            _, _, xp_map2 = await db.finish_game_batch(
                -10055,
                [
                    {
                        "user_id": 1,
                        "full_name": "XonPlayer",
                        "won": False,
                        "kills": 0,
                        "damage_dealt": 0,
                        "damage_blocked": 0,
                        "reward_coin": 50,
                        "reward_olmos": 0,
                        "hero_id": "great_xon",
                    }
                ],
            )
            assert xp_map2[1] == (25, 2, 10, 180, True)

            h2 = await db.get_owned_hero(1, "great_xon")
            assert h2 is not None and h2.level == 2 and h2.xp == 10

            # Now upgrade Lv.2 -> Lv.3 using discounted Olmos; XP resets to 0!
            bal_before = (await db.get_user(1)).olmos
            expected_cost = get_upgrade_cost(h2.hero, 2, current_xp=10)[1]
            ok_up, _ = await db.upgrade_hero(1, "great_xon")
            assert ok_up is True
            h3 = await db.get_owned_hero(1, "great_xon")
            assert h3 is not None and h3.level == 3 and h3.xp == 0
            assert (await db.get_user(1)).olmos == bal_before - expected_cost

            # Verify cannot pick primary target as 2nd hero target
            gm = GameManager(bot=None, db=db, config=cfg)
            g = GameState(chat_id=-10055, creator_id=1, phase=GamePhase.NIGHT, day_number=1)
            gm.games[-10055] = g
            g.players = {
                1: PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON, hero=h3.hero, hero_level=3),
                2: PlayerState(user_id=2, full_name="Civ1", role_id=RoleId.CIVILIAN),
                3: PlayerState(user_id=3, full_name="Civ2", role_id=RoleId.CIVILIAN),
            }
            assert gm.submit_night_action(-10055, 1, "mafia", 2)[0] is True
            # Still prompted for 2nd hero target -> cannot pick 2 again, can pick 3
            assert gm.submit_night_action(-10055, 1, "hero", 2)[0] is False
            assert gm.submit_night_action(-10055, 1, "hero", 3)[0] is True
            assert 1 in g.night.acted_users
        finally:
            await db.close()

    _run(scenario())


def test_admin_only_start_setting_and_drop_pin_unpin(tmp_path: Path):
    from bot.handlers.game_group import _pin_drop_message, _unpin_drop_message
    from bot.keyboards.builders import group_settings_kb

    async def scenario():
        cfg = Config(bot_token="test", database_path=str(tmp_path / "admin_start.db"))
        db = Database(cfg.database_path, cfg)
        await db.init()
        try:
            gs0 = await db.get_group_settings(-10088)
            assert gs0.admin_only_start is False

            gs1 = await db.update_group_settings(-10088, admin_only_start=True)
            assert gs1.admin_only_start is True

            # Persist across cache clear
            db._cache_group_settings.clear()
            gs_re = await db.get_group_settings(-10088)
            assert gs_re.admin_only_start is True

            kb = group_settings_kb(gs_re)
            cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
            assert "gset:-10088:adminstart" in cbs

            # Pin / Unpin helpers for /drop
            pin_log = []

            class _PinBot:
                async def pin_chat_message(self, chat_id, message_id, disable_notification=True):
                    pin_log.append(("pin", chat_id, message_id, disable_notification))

                async def unpin_chat_message(self, chat_id, message_id):
                    pin_log.append(("unpin", chat_id, message_id))

            bot = _PinBot()
            await _pin_drop_message(bot, -10088, 777)
            await _unpin_drop_message(bot, -10088, 777)
            assert pin_log == [
                ("pin", -10088, 777, True),
                ("unpin", -10088, 777),
            ]
        finally:
            await db.close()

    _run(scenario())
