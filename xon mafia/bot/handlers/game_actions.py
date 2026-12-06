from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery

from bot.game.engine import GameManager
from bot.keyboards.builders import lynch_kb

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

    ok, msg = game_manager.submit_night_action(chat_id, cb.from_user.id, action, target_id)
    await cb.answer(msg, show_alert=not ok)

    if ok and cb.message is not None:
        if action != "shield":
            try:
                await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML")
            except TelegramAPIError:
                pass
        else:
            # For civilians who only had shield button, mark message done;
            # for roles with other night actions, update the shield button text to show active state.
            game = game_manager.get_game(chat_id)
            player = game.players.get(cb.from_user.id) if game else None
            if player and player.role_id.value == "civilian":
                try:
                    await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML")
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
                                    update={"text": f"✅ Geroy himoyasi YOQILDI ({pct}%)"}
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
    if len(parts) != 3:
        await cb.answer("Noto'g'ri ovoz.", show_alert=True)
        return
    try:
        chat_id = int(parts[1])
        target_id = int(parts[2])
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return

    ok, msg = game_manager.submit_day_vote(chat_id, cb.from_user.id, target_id)
    await cb.answer(msg, show_alert=not ok)
    if ok and cb.message is not None:
        try:
            await cb.message.edit_text(f"✅ {msg}", parse_mode="HTML")
        except TelegramAPIError:
            pass


@router.callback_query(F.data.startswith("lynch:"))
async def cb_lynch_vote(cb: CallbackQuery, game_manager: GameManager) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer("Noto'g'ri ovoz.", show_alert=True)
        return
    try:
        chat_id = int(parts[1])
    except ValueError:
        await cb.answer("Noto'g'ri ma'lumot.", show_alert=True)
        return
    hang = parts[2] == "yes"

    ok, msg, yes_c, no_c = game_manager.submit_lynch_vote(chat_id, cb.from_user.id, hang)
    await cb.answer(msg, show_alert=not ok)
    if ok and cb.message is not None:
        try:
            await cb.message.edit_reply_markup(reply_markup=lynch_kb(chat_id, yes_c, no_c))
        except TelegramAPIError:
            pass
