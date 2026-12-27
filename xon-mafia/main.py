from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Optional

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery, ChatAdministratorRights, ErrorEvent

ALLOWED_UPDATES = [
    "message",
    "edited_message",
    "callback_query",
    "inline_query",
    "chosen_inline_result",
    "pre_checkout_query",
    "my_chat_member",
    "chat_member",
]

from bot.config import load_config
from bot.database import Database
from bot.game.engine import GameManager
from bot.handlers import (
    admin_router,
    characters_router,
    chat_keeper_router,
    clans_router,
    community_router,
    extras_router,
    game_actions_router,
    game_group_router,
    pairs_router,
    payments_router,
    private_router,
    shop_router,
)
from bot.middlewares import ForceSubscribeMiddleware, RateLimitMiddleware
from bot.utils.neon_monitor import run_neon_watch_loop
from bot.webapp import register_webapp_routes


async def set_bot_commands(bot: Bot, admin_ids: set[int]) -> None:
    commands = [
        BotCommand(command="start", description="Asosiy menyu"),
        BotCommand(command="game", description="Guruhda Mafia o'yinini boshlash"),
        BotCommand(command="tag", description="Guruh a'zolarini o'yinga chaqirish"),
        BotCommand(command="startgame", description="O'yinni darhol boshlash"),
        BotCommand(command="extend", description="Ro'yxat vaqtini +30s uzaytirish"),
        BotCommand(command="players", description="Shahar o'yinchilari ro'yxati"),
        BotCommand(command="tep", description="AFK o'yinchini o'yindan chetlatish (admin)"),
        BotCommand(command="lastwords", description="Oldindan so'nggi so'z saqlash"),
        BotCommand(command="settings", description="Guruh sozlamalari (adminlar)"),
        BotCommand(command="stopgame", description="O'yinni to'xtatish"),
        BotCommand(command="profile", description="Mening profilim va balansim"),
        BotCommand(command="money", description="Hamyon / Xon Coin berish (/money 500)"),
        BotCommand(command="give", description="Olmos berish (/give 5)"),
        BotCommand(command="drop", description="Guruhda Coin / Olmos tarqatish"),
        BotCommand(command="shop", description="Buyuk Xon do'koni"),
        BotCommand(command="roleshop", description="Keyingi o'yinga aniq rol sotib olish"),
        BotCommand(command="gifts", description="Sovg'alar do'koni (/gift reply)"),
        BotCommand(command="rolestats", description="Rollar bo'yicha shaxsiy statistika"),
        BotCommand(command="leagues", description="Reyting ligalari (ELO)"),
        BotCommand(command="heroes", description="Mening geroyim (Buyuk Xon)"),
        BotCommand(command="case", description="Sandiqlar ochish"),
        BotCommand(command="buy", description="Olmos / VIP sotib olish (Stars)"),
        BotCommand(command="promo", description="Promokod faollashtirish"),
        BotCommand(command="ref", description="Do'st taklif qilish mukofoti"),
        BotCommand(command="characters", description="Barcha rollar va Buyuk Xon"),
        BotCommand(command="top", description="Eng kuchli o'yinchilar (Top 10)"),
        BotCommand(command="gtop", description="Guruh reytingi (Top 10)"),
        BotCommand(command="topgroups", description="Eng faol TOP guruhlar"),
        BotCommand(command="quests", description="Kunlik vazifalar va mukofotlar"),
        BotCommand(command="groupvip", description="Guruhga 2x VIP yoqish"),
        BotCommand(command="app", description="Xon Mafia Mini App ni ochish"),
        BotCommand(command="clan", description="Mening klanim / Klan yaratish"),
        BotCommand(command="clantop", description="Eng kuchli klanlar (Top 10)"),
        BotCommand(command="para", description="Para (juftlik) taklif qilish"),
        BotCommand(command="mypara", description="Mening param"),
        BotCommand(command="unpara", description="Paradan ajralish"),
        BotCommand(command="info", description="Foydalanuvchi ma'lumotlari"),
        BotCommand(command="keeper", description="Chat Keeper buyruqlari"),
        BotCommand(command="tools", description="Foydali toollar (Shaxsiy xabar, Obro', Random, Parol)"),
        BotCommand(command="kg", description="Kg ↔ Gramm konvertor va hisoblagich (/kg 2.5)"),
        BotCommand(command="obro", description="Guruhda obro' ko'rish yoki berish"),
        BotCommand(command="topobro", description="Guruh obro' reytingi (Top 10)"),
        BotCommand(command="setlog", description="Guruh log kanalini ulash"),
        BotCommand(command="setnight", description="Guruh tun rasmini o'rnatish"),
        BotCommand(command="setday", description="Guruh kun rasmini o'rnatish"),
        BotCommand(command="rules", description="O'yin qoidalari"),
    ]
    await bot.set_my_commands(commands)
    try:
        await bot.set_my_default_administrator_rights(
            rights=ChatAdministratorRights(
                is_anonymous=False,
                can_manage_chat=True,
                can_delete_messages=True,
                can_manage_video_chats=False,
                can_restrict_members=True,
                can_promote_members=False,
                can_change_info=False,
                can_invite_users=True,
                can_post_stories=False,
                can_edit_stories=False,
                can_delete_stories=False,
                can_pin_messages=True,
            ),
            for_channels=False,
        )
    except TelegramAPIError:
        pass

    admin_commands = [
        BotCommand(command="admin", description="Admin panel"),
        BotCommand(command="broadcast", description="Barchaga xabar yuborish"),
        BotCommand(command="maintenance", description="Texnik ishlar rejimi"),
        BotCommand(command="user", description="User profilini boshqarish"),
        BotCommand(command="add_promo", description="Promokod yaratish"),
        BotCommand(command="set_welcome", description="Welcome bonus sozlash"),
        BotCommand(command="set_rate", description="Olmos ayirboshlash kursini sozlash"),
        BotCommand(command="set_exchange_limit", description="Kunlik almashish limitini sozlash"),
        BotCommand(command="set_transfer_limit", description="Kunlik o'tkazma limitini sozlash"),
        BotCommand(command="set_stars", description="Stars paketini sozlash"),
        BotCommand(command="set_vip_price", description="VIP narxini sozlash"),
        BotCommand(command="set_night_media", description="Global tun rasmini o'rnatish"),
        BotCommand(command="set_day_media", description="Global kun rasmini o'rnatish"),
        BotCommand(command="groupstats", description="Guruhlardagi umumiy statistika"),
        BotCommand(command="syncdb", description="DB va Supabase zaxira holati"),
        BotCommand(command="add_channel", description="Majburiy kanal qo'shish"),
    ] + commands
    for admin_id in admin_ids:
        try:
            await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except TelegramAPIError:
            pass


async def start_health_server(port: int, state: dict) -> web.AppRunner:
    """Start HTTP server on 0.0.0.0:$PORT serving Render health checks, Mini App /app, and /api/*."""
    app = web.Application()
    register_webapp_routes(app, state)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logging.info("HTTP + Mini App server ishga tushdi: 0.0.0.0:%s", port)
    return runner


async def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    webapp_state: dict = {}
    health_runner: Optional[web.AppRunner] = None
    raw_port = os.getenv("PORT", "").strip()
    if raw_port.isdigit():
        health_runner = await start_health_server(int(raw_port), webapp_state)

    config = load_config()
    if not config.bot_token or "YOUR_TELEGRAM_BOT_TOKEN" in config.bot_token:
        logging.error(
            "BOT_TOKEN sozlanmagan! .env fayl yaratib, @BotFather dan olingan tokenni kiriting."
        )
        sys.exit(1)

    db_target = config.database_url or config.database_path
    if "USER:PASSWORD@HOST" in db_target:
        logging.error(
            "DATABASE_URL da namuna qiymat turibdi! Neon (https://console.neon.tech) "
            "dan haqiqiy PostgreSQL connection string ni .env faylga kiriting."
        )
        sys.exit(1)

    db = Database(
        db_target,
        config,
        backup_dsn_or_path=config.backup_database_url,
    )
    await db.init()
    logging.info("Ma'lumotlar bazasi ulandi: %s", db.backend_label)

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    db.set_log_bot(bot)
    game_manager = GameManager(bot=bot, db=db, config=config)
    await game_manager.init_bot_info()
    webapp_state["db"] = db
    webapp_state["config"] = config
    webapp_state["gm"] = game_manager

    dp = Dispatcher()
    dp["config"] = config
    dp["db"] = db
    dp["game_manager"] = game_manager

    rate_limit = RateLimitMiddleware(msg_interval=0.8, cb_interval=0.25)
    force_sub = ForceSubscribeMiddleware()
    dp.message.middleware(rate_limit)
    dp.callback_query.middleware(rate_limit)
    dp.message.middleware(force_sub)
    dp.callback_query.middleware(force_sub)

    async def _trace_cb_outer(handler, event, data):
        if isinstance(event, CallbackQuery):
            chat_id = event.message.chat.id if event.message is not None else None
            logging.info("CB in: user=%s data=%r chat=%s", event.from_user.id, event.data, chat_id)
            res = await handler(event, data)
            if res is UNHANDLED:
                logging.warning("CB UNHANDLED: user=%s data=%r", event.from_user.id, event.data)
                try:
                    await event.answer("⚠️ Bu tugma eskirgan, /start ni bosing.", show_alert=False)
                except TelegramAPIError:
                    pass
            return res
        return await handler(event, data)

    dp.callback_query.outer_middleware(_trace_cb_outer)

    @dp.error()
    async def on_dispatcher_error(event: ErrorEvent) -> None:
        logging.exception("Unhandled update error: %s", event.exception)
        cq = getattr(event.update, "callback_query", None)
        if cq is not None:
            try:
                await cq.answer("⚠️ Xatolik yuz berdi, qayta urinib ko'ring.", show_alert=False)
            except TelegramAPIError:
                pass

    dp.include_router(admin_router)
    dp.include_router(payments_router)
    dp.include_router(clans_router)
    dp.include_router(pairs_router)
    dp.include_router(extras_router)
    dp.include_router(characters_router)
    dp.include_router(private_router)
    dp.include_router(shop_router)
    dp.include_router(chat_keeper_router)
    dp.include_router(game_actions_router)
    dp.include_router(community_router)
    dp.include_router(game_group_router)

    await set_bot_commands(bot, config.admin_ids)
    recovered = await game_manager.recover_interrupted_games()
    if recovered:
        logging.info("Restart recovery notified %d group(s): %s", len(recovered), recovered)
    logging.info("Admin IDs: %s", sorted(config.admin_ids))
    logging.info("Xon Mafia bot ishga tushdi: @%s", game_manager.bot_username)

    try:
        await bot.delete_webhook(drop_pending_updates=False)
    except TelegramAPIError as exc:
        logging.warning("delete_webhook failed: %s", exc)
    logging.info("Allowed updates: %s", ALLOWED_UPDATES)

    neon_watch_task = asyncio.create_task(
        run_neon_watch_loop(bot, db, config),
        name="neon-5h-monitor",
    )
    try:
        await dp.start_polling(
            bot,
            allowed_updates=ALLOWED_UPDATES,
        )
    finally:
        neon_watch_task.cancel()
        try:
            await neon_watch_task
        except asyncio.CancelledError:
            pass
        for chat_id in list(game_manager.games.keys()):
            await game_manager.stop_game(chat_id)
        await db.close()
        await bot.session.close()
        if health_runner is not None:
            await health_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
