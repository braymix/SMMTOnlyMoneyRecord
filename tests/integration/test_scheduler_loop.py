from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import respx
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import SchedulerState
from app.domain.enums import PostFormat, PostStatus
from app.main import create_app
from app.scheduler.loop import scheduler_status
from app.services.container import Services
from app.services.posts import Mode, PostInput
from tests.integration.conftest import Clock, add_account, add_image, mock_meta_ok


async def test_periodic_jobs_run_on_schedule(services: Services, clock: Clock) -> None:
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("refresh")

    async def purge() -> None:
        calls.append("purge")

    services.scheduler._refresh_tokens = refresh
    services.scheduler._purge_media = purge
    r1 = await services.scheduler.tick()
    assert r1.jobs == ["refresh_tokens", "purge_media"]
    assert (await services.scheduler.tick()).jobs == []
    clock.advance(hours=6, seconds=1)
    assert (await services.scheduler.tick()).jobs == ["refresh_tokens"]
    clock.advance(hours=18)
    assert (await services.scheduler.tick()).jobs == ["refresh_tokens", "purge_media"]
    assert calls.count("refresh") == 3


async def test_failing_job_does_not_break_tick(services: Services) -> None:
    async def boom() -> None:
        raise RuntimeError("x")

    services.scheduler._refresh_tokens = boom
    services.scheduler._purge_media = boom
    report = await services.scheduler.tick()
    assert report.jobs == []
    async with services.db.session() as s:
        state = await s.get(SchedulerState, 1)
        assert state is not None
        assert state.last_token_refresh_at is not None  # non riprova a ogni tick


async def test_heartbeat_and_status(services: Services, clock: Clock) -> None:
    assert (await scheduler_status(services.db))["alive"] is False
    await services.scheduler.tick()
    st = await scheduler_status(services.db, clock.now + timedelta(seconds=10))
    assert st["alive"] is True
    assert st["seconds_ago"] == 10
    assert (await scheduler_status(services.db, clock.now + timedelta(minutes=5)))["alive"] is False


async def test_loop_start_wake_stop(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    services.scheduler._s = services.settings.model_copy(update={"scheduler_interval_s": 3600})
    services.scheduler.start()
    services.scheduler.start()  # idempotente
    assert services.scheduler.running
    await asyncio.sleep(0.05)  # primo tick a vuoto
    acc = await add_account(services)
    img = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.NOW)
    )
    services.scheduler.wake()  # "Pubblica ora": non aspetta l'ora di intervallo
    for _ in range(100):
        p = await services.posts.get(post.id)
        if p is not None and p.status is PostStatus.PUBLISHED:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("il post non è stato pubblicato dopo wake()")
    await services.scheduler.stop()
    assert not services.scheduler.running
    await services.scheduler.stop()  # idempotente


def test_app_lifespan_starts_scheduler(settings: Settings, migrated_url: str) -> None:
    enabled = settings.model_copy(update={"scheduler_enabled": True, "scheduler_interval_s": 3600})
    with TestClient(create_app(enabled)) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["scheduler"] == "ok"
        services: Services = client.app.state.services  # type: ignore[attr-defined]
        assert services.scheduler.running
    assert not services.scheduler.running


async def test_stop_and_wake_during_tick_are_not_lost(services: Services) -> None:
    services.scheduler._s = services.settings.model_copy(update={"scheduler_interval_s": 3600})
    ticks = 0
    original = services.scheduler.tick
    gate = asyncio.Event()

    async def slow_tick() -> object:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            await gate.wait()
        return await original()

    services.scheduler.tick = slow_tick  # type: ignore[method-assign]
    services.scheduler.start()
    await asyncio.sleep(0.01)
    services.scheduler.wake()  # arriva durante il primo giro
    gate.set()
    for _ in range(200):  # attende senza dipendere dalla velocità della macchina
        if ticks >= 2:
            break
        await asyncio.sleep(0.01)
    assert ticks == 2  # il wake non è andato perso
    loop = asyncio.get_running_loop()
    started = loop.time()
    stop = asyncio.create_task(services.scheduler.stop(grace_s=5))
    await stop
    assert loop.time() - started < 1
