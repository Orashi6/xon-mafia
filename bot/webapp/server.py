from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl

from aiohttp import web

from bot.config import Config
from bot.database import Database
from bot.models.extras import get_league_for_rating
from bot.models.heroes import HERO_XP_THRESHOLDS, get_upgrade_cost, list_heroes
from bot.models.items import list_items
from bot.models.roles import ROLE_SHOP_CATALOG, ROLES

_WEBAPP_DIR = Path(__file__).resolve().parent
_INDEX_HTML = _WEBAPP_DIR / "index.html"

_DISABLED_HTML = """<!DOCTYPE html>
<html lang="uz">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" />
  <title>Xon Mafia — Mini App</title>
  <style>
    body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      background:#0A0C10;color:#EEF1F6;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:24px;text-align:center;}
    .box{max-width:340px;padding:28px 24px;background:#12151C;border:1px solid rgba(255,255,255,0.08);border-radius:18px;}
    h1{font-size:18px;margin:0 0 8px;letter-spacing:-0.02em;}
    p{font-size:14px;color:#8E98AA;margin:0;line-height:1.5;}
  </style>
</head>
<body>
  <div class="box">
    <h1>Mini App vaqtincha o'chirilgan</h1>
    <p>Admin panel orqali qayta yoqilgandan keyin barcha bo'limlar yana ishlaydi.</p>
  </div>
</body>
</html>"""


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age: int = 86400,
) -> Optional[Dict[str, Any]]:
    """Verify Telegram WebApp initData signature using official HMAC-SHA256 formula."""
    if not init_data or not bot_token:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    recv_hash = parsed.pop("hash", "")
    if not recv_hash:
        return None
    if max_age > 0:
        try:
            auth_ts = int(parsed.get("auth_date", "0"))
        except ValueError:
            return None
        if auth_ts <= 0 or (time.time() - auth_ts) > max_age:
            return None

    check_str = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, recv_hash):
        return None

    raw_user = parsed.get("user")
    if not raw_user:
        return None
    try:
        user_obj = json.loads(raw_user)
    except (ValueError, TypeError):
        return None
    if not isinstance(user_obj, dict) or not isinstance(user_obj.get("id"), int):
        return None
    return user_obj


async def _build_me_payload(db: Database, user_id: int) -> Dict[str, Any]:
    (
        profile,
        quests,
        case_prices,
        rates,
        sell_on,
        daily_lim,
        used_today,
        owned_heroes,
        user_items,
        hero_prices,
        item_prices,
        role_prices,
        top_players,
        top_groups,
        clan,
        pair,
        ref_stats,
    ) = await asyncio.gather(
        db.get_user(user_id),
        db.get_daily_quests(user_id),
        db.get_case_prices(),
        db.get_exchange_rates(),
        db.is_olmos_sell_enabled(),
        db.get_exchange_daily_limit(),
        db.get_user_daily_exchanged_olmos(user_id),
        db.get_user_heroes(user_id),
        db.get_user_items(user_id),
        db.get_all_hero_prices(),
        db.get_all_item_prices(),
        db.get_all_role_prices(),
        db.get_leaderboard("wins", limit=10),
        db.get_top_groups(limit=10),
        db.get_user_clan(user_id),
        db.get_user_pair(user_id),
        db.get_referral_stats(user_id),
    )
    assert profile is not None
    lg = get_league_for_rating(profile.rating)
    owned_map = {oh.hero.id: oh for oh in owned_heroes}
    heroes_out = []
    for h in list_heroes():
        c_p, o_p = hero_prices.get(h.id, (h.price_coin, h.price_olmos))
        oh = owned_map.get(h.id)
        up_cost = get_upgrade_cost(h, oh.level, current_xp=oh.xp) if oh else None
        next_xp = HERO_XP_THRESHOLDS.get(oh.level) if oh else None
        heroes_out.append(
            {
                "id": h.id,
                "name": h.name,
                "emoji": h.emoji,
                "description": h.description,
                "coin": c_p,
                "olmos": o_p,
                "owned": oh is not None,
                "equipped": bool(oh and oh.is_equipped),
                "level": oh.level if oh else 0,
                "xp": oh.xp if oh else 0,
                "next_xp": next_xp,
                "damage_bonus_pct": oh.damage_bonus_pct if oh else h.base_damage_pct,
                "defense_pct": oh.defense_pct(True) if oh else h.base_defense_pct,
                "upgrade_coin": up_cost[0] if up_cost else None,
                "upgrade_olmos": up_cost[1] if up_cost else None,
            }
        )

    items_out = []
    for it in list_items():
        ic, io = item_prices.get(it.id, (it.price_coin, it.price_olmos))
        items_out.append(
            {
                "id": it.id,
                "name": it.name,
                "emoji": it.emoji,
                "description": it.description,
                "coin": ic,
                "olmos": io,
                "qty": user_items.get(it.id, 0),
            }
        )

    roles_out = []
    for rid in ROLE_SHOP_CATALOG:
        r = ROLES[rid]
        rc, ro = role_prices.get(rid.value, (0, 0))
        roles_out.append(
            {
                "id": rid.value,
                "name": r.name,
                "emoji": r.emoji,
                "description": r.description,
                "coin": rc,
                "olmos": ro,
            }
        )

    return {
        "ok": True,
        "user": {
            "user_id": profile.user_id,
            "full_name": profile.full_name,
            "username": profile.username or "",
            "xon_coin": profile.xon_coin,
            "olmos": profile.olmos,
            "games_played": profile.games_played,
            "wins": profile.wins,
            "kills": profile.kills,
            "rating": profile.rating,
            "league_name": lg.name,
            "league_emoji": lg.emoji,
            "is_vip": profile.is_vip,
            "vip_badge": profile.vip_badge,
            "queued_role": profile.queued_role or "",
        },
        "quests": quests,
        "cases": {"normal_coin": case_prices[0], "olmos_olmos": case_prices[1]},
        "rates": {
            "buy_coin": rates[0],
            "sell_coin": rates[1],
            "sell_enabled": sell_on,
            "daily_limit": daily_lim,
            "used_today": used_today,
        },
        "heroes": heroes_out,
        "items": items_out,
        "roles": roles_out,
        "top_players": [
            {
                "user_id": u.user_id,
                "full_name": u.full_name,
                "wins": u.wins,
                "games_played": u.games_played,
                "rating": u.rating,
            }
            for u in top_players
        ],
        "top_groups": top_groups,
        "clan": {"tag": clan.tag, "name": clan.name, "score": clan.score, "level": clan.level} if clan else None,
        "pair": {"partner_name": pair[1], "since": pair[2][:10]} if pair else None,
        "referral": {"total": ref_stats[0], "rewarded": ref_stats[1], "payload": f"ref_{user_id}"},
    }


def register_webapp_routes(app: web.Application, state: Dict[str, Any]) -> None:
    """Attach health, /app HTML, and Telegram-HMAC-authenticated /api/* routes onto an aiohttp app."""

    def _ctx() -> Tuple[Optional[Database], Optional[Config]]:
        return state.get("db"), state.get("config")

    async def _auth(request: web.Request) -> Tuple[Optional[int], Optional[web.Response]]:
        db, config = _ctx()
        if db is None or config is None:
            return None, web.json_response({"ok": False, "error": "Server ishga tushmoqda..."}, status=503)
        if not await db.is_miniapp_enabled():
            return None, web.json_response({"ok": False, "error": "Mini App hozir o'chirilgan."}, status=503)
        init_data = (
            request.headers.get("X-Telegram-Init-Data")
            or request.query.get("initData")
            or ""
        ).strip()
        u_obj = verify_telegram_init_data(init_data, config.bot_token)
        if u_obj is None:
            return None, web.json_response({"ok": False, "error": "Autentifikatsiya xatosi."}, status=401)
        uid = int(u_obj["id"])
        full_name = " ".join(filter(None, [u_obj.get("first_name", ""), u_obj.get("last_name", "")])).strip() or str(uid)
        await db.ensure_user(uid, full_name, u_obj.get("username"))
        return uid, None

    async def health(_req: web.Request) -> web.Response:
        return web.Response(text="OK - Xon Mafia Bot is running")

    async def serve_app(_req: web.Request) -> web.Response:
        db, _ = _ctx()
        if db is not None and not await db.is_miniapp_enabled():
            return web.Response(text=_DISABLED_HTML, content_type="text/html", charset="utf-8")
        if _INDEX_HTML.exists():
            return web.Response(text=_INDEX_HTML.read_text(encoding="utf-8"), content_type="text/html", charset="utf-8")
        return web.Response(text="Mini App topilmadi", status=404)

    async def api_me(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        return web.json_response(await _build_me_payload(db, uid))

    async def api_claim_quest(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
        except Exception:
            body = {}
        ok, msg = await db.claim_daily_quest(uid, str(body.get("quest_id") or ""))
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    async def api_open_case(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
        except Exception:
            body = {}
        ctype = str(body.get("case_type") or "normal")
        ok, msg = await db.open_case(uid, ctype)
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    async def api_exchange(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
            amt = int(body.get("olmos_amount", 1))
        except Exception:
            amt = 1
        ok, msg = await db.exchange_coin_to_olmos(uid, max(1, min(100, amt)))
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    async def api_buy_role(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
        except Exception:
            body = {}
        ok, msg = await db.buy_role(uid, str(body.get("role_id") or ""))
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    async def api_buy_item(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
        except Exception:
            body = {}
        ok, msg = await db.buy_item(uid, str(body.get("item_id") or ""))
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    async def api_hero_action(request: web.Request) -> web.Response:
        uid, err = await _auth(request)
        if err is not None:
            return err
        db, _ = _ctx()
        assert db is not None and uid is not None
        try:
            body = await request.json()
        except Exception:
            body = {}
        hid = str(body.get("hero_id") or "")
        act = str(body.get("action") or "buy")
        if act == "equip":
            ok, msg = await db.equip_hero(uid, hid)
        elif act == "upgrade":
            ok, msg = await db.upgrade_hero(uid, hid)
        else:
            ok, msg = await db.buy_hero(uid, hid)
        payload = await _build_me_payload(db, uid)
        payload["ok"] = ok
        payload["message"] = msg
        return web.json_response(payload, status=200 if ok else 400)

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/app", serve_app)
    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/quests/claim", api_claim_quest)
    app.router.add_post("/api/cases/open", api_open_case)
    app.router.add_post("/api/exchange", api_exchange)
    app.router.add_post("/api/shop/role", api_buy_role)
    app.router.add_post("/api/shop/item", api_buy_item)
    app.router.add_post("/api/shop/hero", api_hero_action)


def create_webapp_app(
    db: Database,
    config: Config,
    game_manager: Any = None,
) -> web.Application:
    app = web.Application()
    register_webapp_routes(app, {"db": db, "config": config, "gm": game_manager})
    return app
