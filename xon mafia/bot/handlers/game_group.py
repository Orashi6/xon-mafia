from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.config import Config
from bot.game.engine import GameManager

router = Router(name="game_group")


def _is_group(message: Message) -> bool:
    return message.chat.type in ("group", "supergroup")


async def _can_manage_game(message: Message, creator_id: int, config: Config) -> bool:
    if message.from_user is None:
        return False
    uid = message.from_user.id
    if uid == creator_id or uid in config.admin_ids:
        return True
    if message.bot is not None:
        try:
            member = await message.bot.get_chat_member(message.chat.id, uid)
            if member.status in ("creator", "administrator"):
                return True
        except Exception:
            pass
    return False


@router.message(Command("game"))
async def cmd_game(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        await message.answer(
            "👥 Mafia o'yinini faqat <b>guruhda</b> boshlash mumkin!\n"
            "Botni guruhingizga qo'shing va <code>/game</code> yozing.",
            parse_mode="HTML",
        )
        return
    if message.from_user is None:
        return

    ok, msg = await game_manager.create_lobby(
        chat_id=message.chat.id,
        creator_id=message.from_user.id,
        creator_name=message.from_user.full_name,
        creator_username=message.from_user.username,
    )
    if not ok:
        await message.answer(msg)


@router.message(Command("startgame"))
async def cmd_startgame(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    ok, msg = await game_manager.force_start(message.chat.id)
    await message.answer(msg, parse_mode="HTML")


@router.message(Command("extend"))
async def cmd_extend(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    _, msg = await game_manager.extend_lobby(message.chat.id, seconds=30)
    await message.answer(msg)


@router.message(Command("leave"))
async def cmd_leave(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message) or message.from_user is None:
        return
    _, msg = await game_manager.leave_lobby(message.chat.id, message.from_user.id)
    await message.answer(msg)


@router.message(Command("players"))
async def cmd_players(message: Message, game_manager: GameManager) -> None:
    if not _is_group(message):
        return
    game = game_manager.get_game(message.chat.id)
    if game is None:
        await message.answer("❌ Bu guruhda faol o'yin yo'q.")
        return
    await message.answer(game_manager.format_alive_list(game), parse_mode="HTML")


@router.message(Command("stopgame"))
async def cmd_stopgame(message: Message, game_manager: GameManager, config: Config) -> None:
    if not _is_group(message):
        return
    game = game_manager.get_game(message.chat.id)
    if game is None:
        await message.answer("❌ Bu guruhda faol o'yin yo'q.")
        return
    if not await _can_manage_game(message, game.creator_id, config):
        await message.answer("❌ Faqat o'yin yaratuvchisi yoki guruh admini o'yinni to'xtata oladi.")
        return
    _, msg = await game_manager.stop_game(message.chat.id)
    await message.answer(msg)


# ---------------- LOBBY CALLBACKS ----------------

@router.callback_query(F.data.startswith("game:join:"))
async def cb_game_join(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:join:0").split(":")[2])
    ok, msg = await game_manager.join_lobby(
        chat_id,
        cb.from_user.id,
        cb.from_user.full_name,
        cb.from_user.username,
    )
    await cb.answer(msg, show_alert=not ok)


@router.callback_query(F.data.startswith("game:leave:"))
async def cb_game_leave(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:leave:0").split(":")[2])
    _, msg = await game_manager.leave_lobby(chat_id, cb.from_user.id)
    await cb.answer(msg, show_alert=True)


@router.callback_query(F.data.startswith("game:start:"))
async def cb_game_start(cb: CallbackQuery, game_manager: GameManager) -> None:
    chat_id = int((cb.data or "game:start:0").split(":")[2])
    ok, msg = await game_manager.force_start(chat_id)
    await cb.answer(msg, show_alert=not ok)
