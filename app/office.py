"""Agentlar ofisi (dashboard) bilan ulanish: holat va suhbat uchun kichik HTTP API.

Faqat OFFICE_TOKEN berilganda yoqiladi. Suhbat Telegramdagi admin suhbati bilan bir xil mantiqdan o'tadi
(`bot_admin.handle_message`). Kanalga joylashga olib boradigan amallar ofisda alohida tasdiq talab qiladi.
"""
from __future__ import annotations

import hmac
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import web

from app.bot_admin import DRYRUN, PAUSED, AdminContext, handle_message, is_dry_run, is_paused
from app.db.repository import Repository
from app.pipeline.reasons import CATEGORIES, category
from app.utils.logging import get_logger

log = get_logger("office")

MIN_TOKEN = 24
MAX_TEXT = 500
HISTORY_DAYS = 7


class NeedsConfirm(Exception):
    """Kanalga ta'sir qiladigan amal: ofisda foydalanuvchi tasdiqlashi kerak."""


@dataclass(frozen=True)
class OfficeSettings:
    token: str
    host: str
    port: int
    shared: bool  # bulutda health serveri bilan bitta port


def office_settings(token: str, host: str, port: int | None, env: Mapping[str, str]) -> OfficeSettings | None:
    token = token.strip()
    if not token:
        return None
    if len(token) < MIN_TOKEN:
        raise ValueError(f"OFFICE_TOKEN kamida {MIN_TOKEN} belgi bo'lsin")
    public = env.get("PORT")  # berilgan bo'lsa, health serveri shu portda turadi
    shared = bool(public) and (port is None or port == int(public))
    # Serverda PORT berilmagan bo'lsa ham tashqi manzilda tinglanadi: aks holda domen unga yetib bormaydi.
    hosted = any(env.get(name) for name in ("RAILWAY_ENVIRONMENT_ID", "RAILWAY_ENVIRONMENT", "RENDER"))
    return OfficeSettings(token, host.strip() or ("0.0.0.0" if hosted else "127.0.0.1"), port or int(public or 8772), shared)


class _ConfirmRepo:
    """Tasdiqsiz so'rovda jonli rejimga o'tkazadigan yozuvlarni to'xtatadi."""

    def __init__(self, repo: Repository, dry_default: bool, target: str):
        self._repo, self._dry_default, self._target = repo, dry_default, target

    def __getattr__(self, name: str):
        return getattr(self._repo, name)

    async def set_kv(self, key: str, value: str) -> None:
        if key == DRYRUN and value == "0":
            raise NeedsConfirm(f"Jonli rejim yoqilsa, postlar {self._target} kanaliga haqiqatan joylanadi. Tasdiqlaysizmi?")
        if key == PAUSED and value == "0" and not await is_dry_run(self._repo, self._dry_default):
            raise NeedsConfirm(f"Rejim JONLI: davom ettirilsa, postlar {self._target} kanaliga joylanadi. Tasdiqlaysizmi?")
        await self._repo.set_kv(key, value)


class Office:
    def __init__(
        self,
        ctx: AdminContext,
        *,
        dry_run_default: bool = True,
        tz: str = "Asia/Tashkent",
        connected: Callable[[], bool] = lambda: True,
        sources: Callable[[], list[str]] = lambda: [],
    ):
        self.ctx, self.dry_default = ctx, dry_run_default
        self.tz = ZoneInfo(tz)
        self.connected, self.sources = connected, sources
        self.started = time.time()

    async def status(self) -> dict[str, Any]:
        repo = self.ctx.repo
        midnight = datetime.now(self.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        days = [midnight - timedelta(days=i) for i in range(HISTORY_DAYS - 1, -1, -1)]
        rows = await repo.activity_since(days[0].astimezone(timezone.utc))
        history, today = [], {}
        for day in days:
            end = day + timedelta(days=1)
            states = [state for state, at, _ in rows if day <= at < end]
            history.append({
                "day": day.strftime("%Y-%m-%d"),
                "posted": sum(s in ("posted", "dryrun") for s in states),
                "rejected": states.count("rejected"),
                "attention": sum(s in ("manual_review", "error") for s in states),
            })
            if day == midnight:
                today = {s: states.count(s) for s in set(states)}
        events = [
            {"id": u.id, "state": u.state, "reason": u.decision_reason, "score": u.score,
             "channel": u.channel_title, "at": _utc(u.decided_at or u.created_at).timestamp()}
            for u in await repo.recent_activity(20)
        ]
        return {
            "agent": "hunter", "protocol": 1, "polling": bool(self.connected()), "db": "ok",
            "uptime": int(time.time() - self.started),
            "paused": await is_paused(repo), "dry_run": await is_dry_run(repo, self.dry_default),
            "pending": await repo.count_pending(), "today": today, "history": history, "events": events,
            "reasons": [
                {"name": name, "count": n}
                for name, n in Counter(
                    CATEGORIES[category(reason)]
                    for state, _, reason in rows if state in ("rejected", "manual_review", "error")
                ).most_common(6)
            ],
            "sources": list(self.sources()), "target": self.ctx.target,
        }

    async def chat(self, text: str, confirmed: bool = False) -> dict[str, Any]:
        ctx = self.ctx
        if not confirmed:
            async def publish(unit_id: int) -> str:
                raise NeedsConfirm(f"#{unit_id} post {ctx.target} kanaliga HAQIQATAN joylanadi. Tasdiqlaysizmi?")

            async def recheck() -> str:
                if not await is_dry_run(ctx.repo, self.dry_default):
                    raise NeedsConfirm(f"Rejim JONLI: qayta tekshirilgan eski postlar {ctx.target} kanaliga joylanishi mumkin. Tasdiqlaysizmi?")
                return await ctx.recheck_fn()

            ctx = replace(
                ctx,
                repo=_ConfirmRepo(ctx.repo, self.dry_default, ctx.target),
                publish_fn=publish if ctx.publish_fn else None,
                recheck_fn=recheck if ctx.recheck_fn else None,
            )
        try:
            reply = await handle_message(text, ctx)
        except NeedsConfirm as question:
            return {"reply": str(question), "needs_confirm": True}
        if confirmed:
            await self.ctx.repo.audit("office_confirmed", text=text[:100])
        return {"reply": reply, "needs_confirm": False}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)  # SQLite zonani saqlamaydi


class OfficeLink:
    """HTTP yo'llari. `office` agent to'liq ishga tushgach beriladi, ungacha 503."""

    def __init__(self, token: str):
        self._expected = f"Bearer {token}".encode()
        self.office: Office | None = None

    def register(self, app: web.Application) -> None:
        app.router.add_get("/office/v1/status", self._guard(self._status))
        app.router.add_post("/office/v1/chat", self._guard(self._chat))

    def _guard(self, handler):
        async def run(request: web.Request) -> web.StreamResponse:
            if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), self._expected):
                return web.json_response({"error": "unauthorized"}, status=401)
            if self.office is None:
                return web.json_response({"error": "starting"}, status=503)
            return await handler(request)

        return run

    async def _status(self, _: web.Request) -> web.Response:
        return web.json_response(await self.office.status())

    async def _chat(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            text = str(body["text"]).strip()
            confirmed = body.get("confirm") is True
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({"error": "bad_request"}, status=400)
        if not text or len(text) > MAX_TEXT:
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            return web.json_response(await self.office.chat(text, confirmed))
        except Exception:
            log.exception("office_chat_failed")
            return web.json_response({"reply": "⚠️ Javob tayyorlashda xatolik yuz berdi.", "needs_confirm": False})

    async def serve(self, host: str, port: int) -> web.AppRunner:
        app = web.Application(client_max_size=16 * 1024)
        self.register(app)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        log.info("office_link_started", host=host, port=port)
        return runner
