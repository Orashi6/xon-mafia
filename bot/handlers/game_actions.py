from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from bot.game.combat import calculate_hero_strike_damage
from bot.game.engine import GameManager
from bot.game.state import GamePhase
from bot.keyboards.builders import back_to_group_kb, commissar_mode_kb, lynch_kb, night_targets_kb
from bot.models.roles import RoleId

router = Router(name="game_actions")


@router.callback_query(F.data.startswith("night:"))
async def cb_night_action(cb: CallbackQuery, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4:
        await cb.answer("Noto'g'ri harakat.", show_alert=True)
        return

    _, action, raw_chat_id, raw_target_id = parts
    try:
        chat_id = int(raw_chat_id)
        target_id = int(raw_target_id)
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return

    # Commissar mode selection (Check vs Shoot) and Back button
    if action in ("comm_mode", "comm_back"):
        game = game_manager.get_game(chat_id)
        if game is None or game.phase != GamePhase.NIGHT:
            await cb.answer("⏳ Hozir tun fazasi emas.", show_alert=True)
            return
        player = game.players.get(cb.from_user.id)
        if player is None or not player.alive or player.effective_role_id != RoleId.COMMISSAR:
            await cb.answer("❌ Bu amal faqat tirik Komissar uchun.", show_alert=True)
            return

        if action == "comm_back":
            if cb.message is not None:
                try:
                    await cb.message.edit_text(
                        f"🕵️ <b>{game.day_number}-TUN · TERGOV</b>\n\n"
                        "<i>Shubhalini tekshirasizmi yoki o'q bilan hukm chiqarasizmi?</i>",
                        parse_mode="HTML",
                        reply_markup=commissar_mode_kb(chat_id),
                    )
                except TelegramAPIError:
                    pass
            await cb.answer()
            return

        targets = [t for t in game.alive_players() if t.user_id != cb.from_user.id]
        if target_id == 0:
            sub_action = "comm_check"
            prompt = (
                f"🔍 <b>{game.day_number}-TUN · TEKSHIRUV</b>\n\n"
                "<i>Kimning yashirin dosyesini ochasiz?</i>"
            )
        else:
            sub_action = "comm_shoot"
            prompt = (
                f"🔫 <b>{game.day_number}-TUN · OTISH</b>\n\n"
                "<i>Adolat o'qini kimga yo'naltirasiz?</i>"
            )

        if cb.message is not None:
            try:
                await cb.message.edit_text(
                    prompt,
                    parse_mode="HTML",
                    reply_markup=night_targets_kb(
                        chat_id,
                        sub_action,
                        targets,
                        allow_back_comm=True,
                    ),
                )
            except TelegramAPIError:
                pass
        await cb.answer()
        return

    ok, msg = game_manager.submit_night_action(chat_id, cb.from_user.id, action, target_id)
    await cb.answer(msg, show_alert=not ok)

    if ok and action in ("mafia", "maniac", "sniper", "comm_shoot") and cb.message is not None:
        hero_targets = game_manager.get_hero_strike_targets(chat_id, cb.from_user.id)
        if hero_targets:
            game = game_manager.get_game(chat_id)
            player = game.players.get(cb.from_user.id) if game else None
            if player is not None and player.hero is not None:
                _, hero_pct = calculate_hero_strike_damage(player)
                try:
                    await cb.message.edit_text(
                        f"✅ {msg}\n\n"
                        f"👑 <b>{player.hero.label} · Lv.{player.hero_level} (⚔️ {hero_pct}%)</b>\n"
                        "<i>Geroy qo'shimcha zarbasi uchun 2-nishonni tanlang "
                        "(faqat geroy % zarar beradi):</i>",
                        parse_mode="HTML",
                        reply_markup=night_targets_kb(chat_id, "hero", hero_targets, allow_skip=True),
                    )
                except TelegramAPIError:
                    pass
                return

    if ok and action == "journ1" and cb.message is not None:
        game = game_manager.get_game(chat_id)
        if game is not None:
            first_p = game.players.get(target_id)
            first_name = first_p.full_name if first_p else ""
            targets2 = [
                t for t in game.alive_players()
                if t.user_id != cb.from_user.id and t.user_id != target_id
            ]
            try:
                await cb.message.edit_text(
                    f"📰 <b>{game.day_number}-TUN · SURISHTIRUV</b>\n\n"
                    f"▪ 1-o'yinchi: <b>{first_name}</b>\n"
                    "<i>Endi solishtirish uchun <b>2-o'yinchini</b> tanlang.</i>",
                    parse_mode="HTML",
                    reply_markup=night_targets_kb(chat_id, "journ2", targets2, allow_skip=True),
                )
            except TelegramAPIError:
                pass
        return

    if ok and cb.message is not None:
        game = game_manager.get_game(chat_id)
        back_kb = back_to_group_kb(game.group_url()) if game is not None else None
        if action != "shield":
            try:
                await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML", reply_markup=back_kb)
            except TelegramAPIError:
                pass
        else:
            player = game.players.get(cb.from_user.id) if game else None
            if player and player.role_id in (RoleId.CIVILIAN, RoleId.SERGEANT, RoleId.JUDGE, RoleId.MAYOR):
                try:
                    await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML", reply_markup=back_kb)
                except TelegramAPIError:
                    pass
            elif cb.message.reply_markup and player and player.hero:
                pct = player.hero.defense_pct(player.hero_level, active=True)
                new_rows = []
                for row in cb.message.reply_markup.inline_keyboard:
                    new_row = []
                    for btn in row:
                        if btn.callback_data and btn.callback_data.startswith("night:shield:"):
                            new_row.append(
                                btn.model_copy(
                                    update={"text": f"✅ Geroy himoyasi faol ({pct}%)"}
                                )
                            )
                        else:
                            new_row.append(btn)
                    new_rows.append(new_row)
                try:
                    await cb.message.edit_reply_markup(
                        reply_markup=cb.message.reply_markup.model_copy(
                            update={"inline_keyboard": new_rows}
                        )
                    )
                except TelegramAPIError:
                    pass


@router.callback_query(F.data.startswith("vote:"))
async def cb_day_vote(cb: CallbackQuery, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    day_number = None
    try:
        if len(parts) == 4:
            chat_id = int(parts[1])
            day_number = int(parts[2])
            target_id = int(parts[3])
        elif len(parts) == 3:
            chat_id = int(parts[1])
            target_id = int(parts[2])
        else:
            await cb.answer("Noto'g'ri ovoz.", show_alert=True)
            return
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return

    ok, msg = await game_manager.handle_day_vote(
        chat_id,
        cb.from_user.id,
        target_id,
        day_number=day_number,
    )
    await cb.answer(msg, show_alert=not ok)
    if ok and cb.message is not None:
        try:
            await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML")
        except TelegramAPIError:
            pass


@router.callback_query(F.data.startswith("lynch:"))
async def cb_lynch_vote(cb: CallbackQuery, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    day_number = None
    try:
        if len(parts) == 4:
            chat_id = int(parts[1])
            day_number = int(parts[2])
            hang = parts[3] == "yes"
        elif len(parts) == 3:
            chat_id = int(parts[1])
            hang = parts[2] == "yes"
        else:
            await cb.answer("Noto'g'ri ovoz.", show_alert=True)
            return
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return

    ok, msg, yes_c, no_c = game_manager.submit_lynch_vote(
        chat_id,
        cb.from_user.id,
        hang,
        day_number=day_number,
    )
    await cb.answer(msg, show_alert=not ok)
    if ok and cb.message is not None:
        game = game_manager.get_game(chat_id)
        cur_day = day_number if day_number is not None else (game.day_number if game else 1)
        try:
            await cb.message.edit_reply_markup(
                reply_markup=lynch_kb(chat_id, yes_c, no_c, day_number=cur_day)
            )
        except TelegramAPIError:
            pass


@router.callback_query(F.data.startswith("judge:veto:"))
async def cb_judge_veto(cb: CallbackQuery, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 4:
        await cb.answer("Noto'g'ri so'rov.", show_alert=True)
        return
    try:
        chat_id = int(parts[2])
        day_number = int(parts[3])
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return
    ok, msg = game_manager.submit_judge_veto(chat_id, cb.from_user.id, day_number=day_number)
    await cb.answer(msg, show_alert=True)
    if ok and cb.message is not None:
        try:
            await cb.message.edit_text(f"⚖️ <b>{msg}</b>", parse_mode="HTML")
        except TelegramAPIError:
            pass


# ---------------- LAST WILL (45s) & NIGHT MAFIA SECRET CHAT ----------------

@router.message(
    F.chat.type == "private",
    F.text,
    ~F.text.startswith("/"),
)
async def on_mafia_night_chat(message: Message, game_manager: GameManager) -> None:
    if message.from_user is None or not message.text:
        return
    lw_handled, lw_reply = await game_manager.submit_last_will(message.from_user.id, message.text)
    if lw_handled:
        if lw_reply:
            try:
                await message.reply(lw_reply)
            except TelegramAPIError:
                pass
        return

    relayed, reply_note = await game_manager.relay_mode_chat(message.from_user.id, message.text)
    if relayed and reply_note:
        try:
            await message.reply(reply_note)
        except TelegramAPIError:
            pass
