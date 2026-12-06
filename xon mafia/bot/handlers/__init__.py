from bot.handlers.admin import router as admin_router
from bot.handlers.characters import router as characters_router
from bot.handlers.game_actions import router as game_actions_router
from bot.handlers.game_group import router as game_group_router
from bot.handlers.payments import router as payments_router
from bot.handlers.private import router as private_router
from bot.handlers.shop import router as shop_router

__all__ = [
    "admin_router",
    "characters_router",
    "game_actions_router",
    "game_group_router",
    "payments_router",
    "private_router",
    "shop_router",
]
