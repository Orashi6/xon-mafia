from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.config import Config
from bot.database import Database, GroupSettings
from bot.game.engine import GameManager
from bot.game.state import GamePhase
from bot.keyboards.builders import group_settings_kb

router = Router(name="game_group")


def _is_group(message: Message) -> bool:
    return message.chat.type in ("group", "supergroup")


async def _is_group_admin(
    bot,
    chat_id: int,
    user_id: int,
    config: Config,
    *,
    sender_chat_id: int | None = None,
) -> bool:
    # Anonymous group admin / owner posting as the group itself
    if sender_chat_id is not None and sender_chat_id == chat_id:
        return True
    if user_id in config.admin_ids:
        return True
    if bot is not None:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            if member.status in ("creator", "administrator"):
                return True
        except Exception:
            pass
    return False


async def _can_manage_game(message: Message, creator_id: int, config: Config) -> bool:
    if message.from_user is None:
        return False
    if message.from_user.id == creator_id:
        return True
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    return await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    )


def _settings_text(gs: GroupSettings) -> str:
    mode_desc = "⚡ Tezkor (25s tun/kun)" if gs.mode == "fast" else "🎩 Klassik (40s tun / 45s kun)"
    return (
        "⚙️ <b>GURUH SOZLAMALARI</b>\n\n"
        f"• Rejim: <b>{mode_desc}</b>\n"
        f"• Tungi sukunat: <b>{'Yoqilgan' if gs.night_silence else 'O`chirilgan'}</b>\n"
        f"• O'liklar sukuti: <b>{'Yoqilgan' if gs.dead_silence else 'O`chirilgan'}</b>\n"
        f"• Minimal o'yinchilar: <b>{gs.min_players}</b>\n\n"
        "<i>Sukut ishlashi uchun bot guruhda admin bo'lishi kerak.</i>"
    )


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
    _, msg = await game_manager.force_start(message.chat.id)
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


@router.message(Command("settings", "setting"))
async def cmd_group_settings(message: Message, db: Database, config: Config) -> None:
    if not _is_group(message) or message.from_user is None:
        await message.answer("⚙️ Bu buyruq faqat guruh adminlari uchun guruh ichida ishlaydi.")
        return
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    if not await _is_group_admin(
        message.bot,
        message.chat.id,
        message.from_user.id,
        config,
        sender_chat_id=sender_chat_id,
    ):
        await message.answer("❌ Faqat guruh adminlari sozlamalarni o'zgartira oladi.")
        return
    gs = await db.get_group_settings(message.chat.id)
    await message.answer(_settings_text(gs), parse_mode="HTML", reply_markup=group_settings_kb(gs))


@router.callback_query(F.data.startswith("gset:"))
async def cb_group_settings(cb: CallbackQuery, db: Database, config: Config) -> None:
    parts = (cb.data or "").split(":")
    if len(parts) != 3:
        await cb.answer()
        return
    chat_id = int(parts[1])
    field = parts[2]
    if not await _is_group_admin(cb.bot, chat_id, cb.from_user.id, config):
        await cb.answer("❌ Faqat guruh adminlari uchun!", show_alert=True)
        return

    gs = await db.get_group_settings(chat_id)
    if field == "mode":
        gs = await db.update_group_settings(chat_id, mode=("fast" if gs.mode == "classic" else "classic"))
    elif field == "night":
        gs = await db.update_group_settings(chat_id, night_silence=not gs.night_silence)
    elif field == "dead":
        gs = await db.update_group_settings(chat_id, dead_silence=not gs.dead_silence)
    elif field == "minp":
        next_min = {4: 5, 5: 6, 6: 4}.get(gs.min_players, 4)
        gs = await db.update_group_settings(chat_id, min_players=next_min)

    if cb.message is not None:
        try:
            await cb.message.edit_text(
                _settings_text(gs),
                parse_mode="HTML",
                reply_markup=group_settings_kb(gs),
            )
        except TelegramAPIError:
            pass
    await cb.answer("✅ Saqlandi")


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


# ---------------- IN-GAME ANTI-CHEAT: NIGHT SILENCE & DEAD SILENCE ----------------

@router.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_game_chat_guard(message: Message, game_manager: GameManager) -> None:
    """Delete messages during Night or from dead players when an active game has silence enabled."""
    if message.from_user is None or message.from_user.is_bot:
        return
    if (message.text or "").startswith("/"):
        return

    game = game_manager.get_game(message.chat.id)
    if game is None or game.phase in (GamePhase.LOBBY, GamePhase.FINISHED):
        return

    should_delete = False
    if game.phase == GamePhase.NIGHT and game.night_silence:
        should_delete = True
    elif game.dead_silence:
        player = game.players.get(message.from_user.id)
        if player is not None and not player.alive:
            should_delete = True

    if should_delete:
        try:
            await message.delete()
        except TelegramAPIError:
            pass
