from __future__ import annotations

import asyncio
import os
import signal
from datetime import datetime, timedelta, timezone

from aiogram import Bot

from app.bot_admin import AdminContext, build_dispatcher, is_dry_run, is_paused
from app.config import get_settings, load_app_config
from app.db.repository import Repository
from app.db.session import create_all, make_engine, make_sessionmaker
from app.health import keep_alive_loop, start_health_server
from app.llm.factory import build_llm
from app.media_telethon import TelethonMedia
from app.office import Office, OfficeLink, office_settings
from app.pipeline.publisher import AiogramPublisher
from app.pipeline.runner import Pipeline
from app.reports.scheduler import ReportService, downtime_notice, heartbeat
from app.utils.logging import get_logger, setup_logging
from app.watcher.listener import Watcher, build_client, history_floor


async def run() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    log = get_logger("main")

    # Render bepul 'web service': $PORT da HTTP javob berish shart va uxlab qolmaslik uchun o'zimizga so'rov yuboramiz.
    health_runner = keep_alive_task = office_runner = None
    try:  # agentlar ofisi ixtiyoriy: undagi sozlash xatosi agentni to'xtatmaydi
        office_cfg = office_settings(settings.office_token, settings.office_host, settings.office_port, os.environ)
    except ValueError as exc:
        office_cfg = None
        log.error("office_disabled", error=str(exc))
    office_link = OfficeLink(office_cfg.token) if office_cfg else None
    if os.environ.get("PORT"):
        health_runner = await start_health_server(
            int(os.environ["PORT"]), register=office_link.register if office_cfg and office_cfg.shared else None
        )
        if os.environ.get("RENDER_EXTERNAL_URL"):
            keep_alive_task = asyncio.create_task(keep_alive_loop(os.environ["RENDER_EXTERNAL_URL"]), name="keep_alive")

    cfg = load_app_config(settings.config_path)
    settings.require_telegram()
    settings.require_bot()

    engine = make_engine(settings.database_url)
    await create_all(engine)  # prod: `alembic upgrade head` ham mumkin
    repo = Repository(make_sessionmaker(engine))

    client = build_client(settings, cfg)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telethon session avtorizatsiyadan o'tmagan: `python -m scripts.login` ni ishga tushiring")

    bot = Bot(settings.bot_token)
    admin_id, target = settings.admin_id, settings.target_channel

    async def notify(text: str) -> None:
        await bot.send_message(admin_id, text[:4000])

    llm = build_llm(settings, cfg)
    pipeline = Pipeline(
        repo, llm, cfg, AiogramPublisher(bot, telethon_client=client), TelethonMedia(client),
        target=target, admin_id=admin_id, dry_run_default=settings.dry_run, notify=notify,
    )
    watcher = Watcher(client, repo, settings.source_channels, on_new_unit=pipeline.wake, notify=notify, include_groups=cfg.watcher.include_groups)
    await watcher.resolve_sources()
    watcher.floor, fresh_history = await history_floor(repo, datetime.now(timezone.utc))
    watcher.register()

    async def source_lines() -> str:
        stats = await repo.source_stats()
        out = []
        for cid in sorted(watcher.source_ids):
            last = stats.get(cid)
            when = f"{last[0].astimezone(reports_tz()).strftime('%d.%m %H:%M')} (jami {last[1]} ta)" if last else "hali post kelmagan"
            ign = " — o'tkazib yuboriladi" if watcher.kinds.get(cid) == "guruh" and not watcher.include_groups else ""
            out.append(f"  • {watcher.titles.get(cid, cid)} [{watcher.kinds.get(cid, '?')}]{ign}: oxirgi qabul — {when}")
        return "\n".join(out)

    def reports_tz():
        return reports.tz

    async def status() -> str:
        return (
            f"Agent ishlayapti.\nRejim: {'DRY-RUN' if await is_dry_run(repo, settings.dry_run) else 'JONLI'}"
            f"{' | ⏸ PAUZA' if await is_paused(repo) else ''}\nTelethon: {'ulangan' if client.is_connected() else 'UZILGAN'}"
            f"\nNavbat: {await repo.count_pending()}\nPostlar orasida tanaffus: {cfg.pipeline.min_post_gap_minutes:g} daqiqa"
            f"\nLLM: {cfg.llm.provider}\nManbalar:\n{await source_lines()}"
        )

    async def poll_job() -> int:
        try:
            n = await watcher.poll_recent(
                datetime.now(timezone.utc) - timedelta(hours=cfg.watcher.poll_window_hours),
                limit=100,
            )
            if n:
                log.info("poll_found_new", count=n)
                pipeline.wake()
            return n
        except Exception:
            log.exception("poll_failed")
            return 0

    async def recheck_now() -> str:
        reset_count = await repo.reset_errors_to_received()
        new_count = await poll_job()
        pipeline.wake()
        pending = await repo.count_pending()
        return (
            f"🔄 Ishlamagan paytidagi xabarlar qayta tekshiruvga qo'yildi!\n"
            f"• Xatoga tushgan postlar: {reset_count} ta qayta navbatga olindi\n"
            f"• Yangi topilgan xabarlar: {new_count} ta\n"
            f"• Hozir navbatda jami: {pending} ta post\n\n"
            f"Agent ularni ketma-ket baholab, moslarini kanalga (@muhtashamtraveluzz) joylaydi."
        )

    async def on_wake() -> None:
        await client.catch_up()
        await poll_job()

    reports = ReportService(
        repo, notify, slots=cfg.report_times, tz=cfg.timezone, target=target, sources=settings.source_channels,
        connected=client.is_connected, dry_run_default=settings.dry_run,
        grace=timedelta(hours=cfg.reports.grace_hours), sleep_gap=timedelta(minutes=cfg.reports.sleep_gap_minutes),
        on_wake=on_wake,  # uyqudan keyin: Telegram yangiliklarini majburan qayta olish + manbalarni o'zimiz tekshirish
    )
    admin_ctx = AdminContext(
        repo,
        settings.source_channels,
        target,
        status,
        report_fn=reports.preview_now,
        sources_fn=watcher.describe,
        llm=llm,
        publish_fn=pipeline.force_publish,
        recheck_fn=recheck_now,
    )
    dp = build_dispatcher(admin_id, admin_ctx)
    if office_link:
        office_link.office = Office(
            admin_ctx, dry_run_default=settings.dry_run, tz=cfg.timezone, connected=client.is_connected,
            sources=lambda: [str(watcher.titles.get(cid, cid)) for cid in sorted(watcher.source_ids)],
        )
        if not office_cfg.shared:
            try:
                office_runner = await office_link.serve(office_cfg.host, office_cfg.port)
            except OSError as exc:
                log.error("office_disabled", error=str(exc)[:120])
    gap_text = await downtime_notice(repo, datetime.now(timezone.utc), reports.tz, cfg.pipeline.downtime_notice_minutes)
    await repo.set_kv("started_at", datetime.now(timezone.utc).isoformat())
    await heartbeat(repo)
    scheduler = reports.start()
    scheduler.add_job(
        poll_job, "interval", minutes=cfg.watcher.poll_minutes, id="poll_sources", coalesce=True, max_instances=1,
        misfire_grace_time=None, next_run_time=datetime.now(reports.tz) + timedelta(seconds=20),
    )

    log.info("started", dry_run=settings.dry_run, sources=len(watcher.source_ids), provider=cfg.llm.provider)
    try:
        await notify(f"🟢 Agent Hunter ishga tushdi.\n{await status()}\n\nBirinchi ishga tushirish DRY-RUN da: postlar kanalga emas, sizga ko'rsatiladi. Jonli rejim: /dryrun off")
        if gap_text:
            await notify(gap_text)
        if fresh_history:
            await notify(
                "ℹ️ Baza yangi (bo'sh): shu paytgacha manbalarda chiqqan postlar olinmaydi, faqat yangilari. "
                "Bu eski postlar kanalga takror chiqmasligi uchun."
            )
        if watcher.ignored_groups():
            await notify(
                "⚠️ Quyidagi manba KANAL emas, GURUH: " + "; ".join(watcher.ignored_groups()) + "\n"
                "Guruhdagi a'zolar yozishmalari qayta ishlanmaydi (maxfiylik va keraksiz shovqinni oldini olish uchun).\n"
                "Agar aynan shu guruhdagi postlar kerak bo'lsa, config.yaml da `watcher: include_groups: true` qiling."
            )
    except Exception as exc:  # admin botga hali /start yozmagan bo'lishi mumkin
        log.warning("startup_notice_failed", error=str(exc)[:120], hint="Botga Telegramda /start yozing")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    tasks = [
        asyncio.create_task(pipeline.run_forever(), name="pipeline"),
        asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="admin_bot"),
        asyncio.create_task(client.run_until_disconnected(), name="telethon"),
        asyncio.create_task(stop.wait(), name="stop"),
    ]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in done:
        if t.get_name() != "stop" and t.exception():
            log.error("task_crashed", task=t.get_name(), error=repr(t.exception()))

    log.info("shutting_down")
    pipeline.running = False
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if office_runner:
        await office_runner.cleanup()
    scheduler.shutdown(wait=False)
    await bot.session.close()
    await client.disconnect()
    await engine.dispose()
    if keep_alive_task:
        keep_alive_task.cancel()
        await asyncio.gather(keep_alive_task, return_exceptions=True)
    if health_runner:
        await health_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
