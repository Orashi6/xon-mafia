from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, field
from html import escape
from typing import Any, Dict, List, Optional

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from bot.config import Config
from bot.database import Database

logger = logging.getLogger(__name__)

NEON_API_BASE = "https://console.neon.tech/api/v2"


@dataclass
class NeonMonitorState:
    last_check_at: str = ""
    last_compute_hours: Optional[float] = None
    last_active_hours: Optional[float] = None
    project_id: str = ""
    project_name: str = ""
    last_source: str = ""  # "neon_api" | "db_probe" | "api_error" | "no_api_key"
    last_message: str = ""
    last_alert_month: str = ""
    auto_switched: bool = False
    check_count: int = 0
    history: List[str] = field(default_factory=list)


_state = NeonMonitorState()


def get_neon_monitor_state() -> NeonMonitorState:
    return _state


def _month_bounds_utc() -> tuple[str, str]:
    now = dt.datetime.now(dt.timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (
        start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


async def fetch_neon_compute_hours(
    api_key: str,
    project_id: str = "",
    *,
    session: Optional[aiohttp.ClientSession] = None,
) -> Dict[str, Any]:
    """Query Neon REST API v2 without waking PostgreSQL compute endpoints."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "source": "no_api_key", "error": "NEON_API_KEY sozlanmagan"}

    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }
    owns_session = session is None
    if session is None:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

    try:
        pid = (project_id or "").strip()
        proj_obj: Optional[Dict[str, Any]] = None

        if pid:
            async with session.get(f"{NEON_API_BASE}/projects/{pid}", headers=headers) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    return {
                        "ok": False,
                        "source": "api_error",
                        "error": f"HTTP {resp.status}: {str(data)[:160]}",
                    }
                proj_obj = data.get("project") if isinstance(data, dict) else None
        else:
            async with session.get(f"{NEON_API_BASE}/projects", headers=headers) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    return {
                        "ok": False,
                        "source": "api_error",
                        "error": f"HTTP {resp.status}: {str(data)[:160]}",
                    }
                projects = data.get("projects") if isinstance(data, dict) else None
                if isinstance(projects, list) and projects:
                    proj_obj = projects[0]
                    pid = str(proj_obj.get("id") or "")

        if not isinstance(proj_obj, dict):
            return {"ok": False, "source": "api_error", "error": "Neon loyihasi topilmadi"}

        compute_sec = float(proj_obj.get("compute_time_seconds") or 0.0)
        active_sec = float(proj_obj.get("active_time_seconds") or 0.0)
        org_id = str(proj_obj.get("org_id") or "").strip()
        proj_name = str(proj_obj.get("name") or pid or "Neon")

        # Also check current usage-based consumption endpoint if org_id is present
        cu_sec = 0.0
        if org_id:
            from_iso, to_iso = _month_bounds_utc()
            url = (
                f"{NEON_API_BASE}/consumption_history/v2/projects"
                f"?org_id={org_id}&from={from_iso}&to={to_iso}&granularity=monthly&metrics=compute_unit_seconds"
            )
            try:
                async with session.get(url, headers=headers) as c_resp:
                    if c_resp.status < 400:
                        c_data = await c_resp.json(content_type=None)
                        for p_entry in (c_data.get("projects") or []):
                            if pid and p_entry.get("project_id") != pid:
                                continue
                            for period in (p_entry.get("periods") or []):
                                for cons in (period.get("consumption") or []):
                                    for metric in (cons.get("metrics") or []):
                                        if metric.get("metric_name") == "compute_unit_seconds":
                                            cu_sec += float(metric.get("value") or 0.0)
            except Exception as exc:
                logger.debug("Neon consumption_history v2 optional query failed: %s", exc)

        best_compute_sec = max(compute_sec, cu_sec)
        compute_hours = round(best_compute_sec / 3600.0, 2)
        active_hours = round(active_sec / 3600.0, 2)
        return {
            "ok": True,
            "source": "neon_api",
            "project_id": pid,
            "project_name": proj_name,
            "compute_hours": compute_hours,
            "active_hours": active_hours,
        }
    except Exception as exc:
        return {"ok": False, "source": "api_error", "error": str(exc)[:180]}
    finally:
        if owns_session:
            await session.close()


async def _notify_admins_neon(bot: Optional[Bot], db: Database, config: Config, text: str) -> None:
    if bot is None:
        return
    targets = set(config.admin_ids)
    try:
        log_chat = await db.get_admin_log_chat()
        if log_chat is not None:
            targets.add(log_chat)
    except Exception:
        pass
    for cid in sorted(targets):
        try:
            await bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
        except TelegramAPIError as exc:
            logger.warning("Neon monitor xabarini %s ga yuborib bo'lmadi: %s", cid, exc)


async def check_neon_and_protect(
    bot: Optional[Bot],
    db: Database,
    config: Config,
    *,
    session: Optional[aiohttp.ClientSession] = None,
    state: Optional[NeonMonitorState] = None,
    force_notify: bool = False,
) -> Dict[str, Any]:
    """Check Neon compute hours (or quota health) and failover/sync to Supabase at >= threshold."""
    st = state or _state
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    month_key = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    threshold = float(getattr(config, "neon_compute_threshold_hours", 97.0) or 97.0)

    st.last_check_at = now_str
    st.check_count += 1

    # Reset monthly alert deduplication when a new billing month starts
    if st.last_alert_month and st.last_alert_month != month_key:
        st.last_alert_month = ""
        st.auto_switched = False

    api_key = getattr(config, "neon_api_key", "")
    project_id = getattr(config, "neon_project_id", "")

    if api_key:
        res = await fetch_neon_compute_hours(api_key, project_id, session=session)
        if res.get("ok"):
            ch = float(res["compute_hours"])
            ah = float(res["active_hours"])
            st.last_compute_hours = ch
            st.last_active_hours = ah
            st.project_id = str(res.get("project_id") or "")
            st.project_name = str(res.get("project_name") or "Neon")
            st.last_source = "neon_api"
            st.last_message = f"Compute: {ch:.2f} / 100 soat (chegara: {threshold:.0f}h)"
            logger.info("Neon 5h tekshiruv: %s compute_hours=%.2f (chegara=%.1f)", st.project_name, ch, threshold)

            if ch >= threshold:
                already_alerted = (st.last_alert_month == month_key) and not force_notify
                sync_msg = "⚪ Zaxira (Supabase) ulanmagan."
                switch_msg = ""
                if db.has_backup:
                    if db.active_role == "primary":
                        ok_sync, sync_msg = await db.sync_databases("primary_to_backup")
                        sw_ok, sw_msg = await db.switch_active_db("backup")
                        switch_msg = f"\n🔄 Faol baza: {sw_msg if sw_ok else sw_msg}"
                        if sw_ok:
                            st.auto_switched = True
                    else:
                        ok_sync, sync_msg = True, "✅ Bot allaqachon Supabase zaxira bazasida ishlamoqda."
                if not already_alerted:
                    st.last_alert_month = month_key
                    alert_text = (
                        "⚠️ <b>NEON COMPUTE LIMITI OGOHLANTIRISHI!</b>\n\n"
                        f"🗄️ Loyiha: <b>{escape(st.project_name)}</b>\n"
                        f"⏱️ Sarflangan Compute Hour: <b>{ch:.2f} / 100 soat</b> (Chegara: <b>{threshold:.0f} soat</b>)\n"
                        f"📦 Zaxira sinxronlash: {sync_msg}"
                        f"{switch_msg}\n\n"
                        "🛡️ <i>Bot ma'lumotlari xavfsiz holda Supabase ga olindi.</i>"
                    )
                    await _notify_admins_neon(bot, db, config, alert_text)
                return {"ok": True, "triggered": True, "compute_hours": ch, "message": st.last_message}

            return {"ok": True, "triggered": False, "compute_hours": ch, "message": st.last_message}

        st.last_source = "api_error"
        st.last_message = f"Neon API xatosi: {res.get('error', 'noma`lum')}"
        logger.warning("Neon API tekshiruvi muvaffaqiyatsiz: %s", st.last_message)
        return {"ok": False, "triggered": False, "message": st.last_message}

    # No NEON_API_KEY configured -> only probe Primary if currently inactive/error or fallback check needed
    st.last_source = "no_api_key"
    if db._primary.backend == "postgres" and db.active_role == "primary":
        try:
            async with db._endpoint_session(db._primary, write=False) as s:
                await s.fetchone("SELECT 1 AS ok")
            st.last_message = "Primary ulanish OK (NEON_API_KEY kiritilsa aniq Compute Hour o'qiladi)"
            return {"ok": True, "triggered": False, "message": st.last_message}
        except Exception as exc:
            err = str(exc)[:180]
            st.last_message = f"Primary xato: {err}"
            if db.has_backup:
                moved = await db._failover_to_backup(err)
                if moved and st.last_alert_month != month_key:
                    st.last_alert_month = month_key
                    st.auto_switched = True
                    await _notify_admins_neon(
                        bot,
                        db,
                        config,
                        "⚠️ <b>NEON ULANISH XATOSI -> SUPABASE FAILOVER</b>\n\n"
                        f"❌ Sabab: <code>{escape(err)}</code>\n"
                        "✅ Bot avtomatik <b>Supabase zaxira bazasiga</b> o'tkazildi!",
                    )
                return {"ok": False, "triggered": moved, "message": st.last_message}
            return {"ok": False, "triggered": False, "message": st.last_message}

    st.last_message = "NEON_API_KEY sozlanmagan; bot zaxira/lokal rejimda."
    return {"ok": True, "triggered": False, "message": st.last_message}


async def run_neon_watch_loop(bot: Bot, db: Database, config: Config) -> None:
    """Periodic background task checking Neon compute usage every 5 hours (18000s)."""
    interval = max(60, int(getattr(config, "neon_check_interval_seconds", 18000) or 18000))
    try:
        # Short initial delay so startup stays instant
        await asyncio.sleep(20)
        while True:
            try:
                await check_neon_and_protect(bot, db, config)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Neon 5-soatlik monitor siklida xato: %s", exc)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("Neon 5-soatlik monitor to'xtatildi.")
