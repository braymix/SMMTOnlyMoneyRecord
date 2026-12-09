"""Nessuna doppia pubblicazione: due worker in parallelo e crash a ogni passo.

Il crash è simulato con un'eccezione BaseException (come un processo ucciso): il runner non la
intercetta, quindi il post resta `publishing` con il lock, esattamente come dopo un riavvio.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx

from app.config import Settings
from app.db.models import Post
from app.domain.enums import PostFormat, PostStatus, PublishStep
from app.domain.timeutil import utcnow
from app.services.container import Services, build_services
from app.services.posts import Mode, PostInput
from tests.integration.conftest import Clock, FakeNotifier, add_account, add_image, mock_meta_ok
from tests.meta_fakes import BASE, IG_USER


class SimulatedCrash(BaseException):
    pass


async def _reload(sv: Services, post_id: int) -> Post:
    async with sv.db.session() as s:
        post = await s.get(Post, post_id)
        assert post is not None
        return post


async def test_two_workers_never_publish_twice(
    svc_settings: Settings, migrated_url: str, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    routes = mock_meta_ok(meta)
    container_ids = iter(f"C{i}" for i in range(100))
    routes["create"].mock(
        side_effect=lambda req: httpx.Response(200, json={"id": next(container_ids)})
    )
    meta.get(path__regex=r"/v27\.0/C\d+$").respond(json={"status_code": "FINISHED"})

    workers = [build_services(svc_settings, notifier=FakeNotifier()) for _ in range(2)]
    for w in workers:
        w.runner._clock = clock
        w.scheduler._clock = clock
        w.posts._clock = clock
    try:
        acc = await add_account(workers[0])
        posts: list[Post] = []
        for i in range(6):
            asset = await add_image(
                workers[0], tmp_path, name=f"{i}.jpg", color=(40 * i, 255 - 40 * i, 100)
            )
            posts += await workers[0].posts.create(
                PostInput(
                    account_ids=[acc.id],
                    format=PostFormat.PHOTO,
                    media_ids=[asset.id],
                    caption=f"post {i}",
                    mode=Mode.NOW,
                )
            )
        # i due worker girano insieme, più volte
        for _ in range(3):
            reports = await asyncio.gather(*(w.scheduler.tick() for w in workers))
            published = [r.post_id for rep in reports for r in rep.results]
            assert len(published) == len(set(published))
        for p in posts:
            assert (await _reload(workers[0], p.id)).status is PostStatus.PUBLISHED
        assert routes["publish"].call_count == len(posts)
        creation_ids = [c.request.content.decode() for c in routes["publish"].calls]
        assert len(set(creation_ids)) == len(posts)
    finally:
        for w in workers:
            await w.aclose()


CrashPoint = Callable[[respx.MockRouter, dict[str, respx.Route]], None]


def crash_once(then: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    """Prima chiamata: il processo "muore". Dalla seconda: risposta normale."""
    calls = {"n": 0}

    def effect(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise SimulatedCrash
        return then

    return effect


def crash_on_me(meta: respx.MockRouter, routes: dict[str, respx.Route]) -> None:
    routes["me"].mock(side_effect=crash_once(httpx.Response(200, json={"user_id": IG_USER})))


def crash_after_container_created(meta: respx.MockRouter, routes: dict[str, respx.Route]) -> None:
    routes["status"].mock(
        side_effect=crash_once(httpx.Response(200, json={"status_code": "FINISHED"}))
    )


def crash_after_publish_on_meta(meta: respx.MockRouter, routes: dict[str, respx.Route]) -> None:
    """Il caso peggiore: Meta ha pubblicato, ma noi moriamo prima di salvarlo."""

    def publish_then_die(request: httpx.Request) -> httpx.Response:
        meta.get(f"{BASE}/{IG_USER}/media").respond(
            json={
                "data": [
                    {
                        "id": "M1",
                        "caption": "Ciao",
                        "permalink": "https://www.instagram.com/p/M1/",
                        "timestamp": utcnow().strftime("%Y-%m-%dT%H:%M:%S+0000"),
                    }
                ]
            }
        )
        meta.get(f"{BASE}/C1").respond(json={"status_code": "PUBLISHED"})
        raise SimulatedCrash

    routes["publish"].mock(side_effect=publish_then_die)


def crash_before_publish_reaches_meta(
    meta: respx.MockRouter, routes: dict[str, respx.Route]
) -> None:
    """Moriamo dopo aver salvato PUBLISH_SENT ma prima che Meta riceva la richiesta."""
    routes["publish"].mock(side_effect=crash_once(httpx.Response(200, json={"id": "M1"})))
    meta.get(f"{BASE}/{IG_USER}/media").respond(json={"data": []})


def crash_on_permalink(meta: respx.MockRouter, routes: dict[str, respx.Route]) -> None:
    routes["media"].mock(
        side_effect=crash_once(httpx.Response(200, json={"id": "M1", "permalink": "p"}))
    )
    meta.get(f"{BASE}/{IG_USER}/media").respond(json={"data": [{"id": "M1", "caption": "Ciao"}]})


@pytest.mark.parametrize(
    ("crash", "expected_publish_calls"),
    [
        (crash_on_me, 1),
        (crash_after_container_created, 1),
        (crash_after_publish_on_meta, 1),
        (crash_before_publish_reaches_meta, 2),  # la prima non è mai arrivata a Meta
        (crash_on_permalink, 1),
    ],
)
async def test_restart_mid_publish_never_duplicates(
    services: Services,
    meta: respx.MockRouter,
    tmp_path: Path,
    clock: Clock,
    crash: CrashPoint,
    expected_publish_calls: int,
) -> None:
    routes = mock_meta_ok(meta)
    crash(meta, routes)
    # Conta ogni richiesta di media_publish, anche quelle "interrotte" dal crash.
    hits: list[int] = []
    inner = routes["publish"].side_effect

    def counting(request: httpx.Request) -> httpx.Response:
        hits.append(1)
        if callable(inner):
            return inner(request)
        return httpx.Response(200, json={"id": "M1"})

    routes["publish"].side_effect = counting
    acc = await add_account(services)
    asset = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=PostFormat.PHOTO,
            media_ids=[asset.id],
            caption="Ciao",
            mode=Mode.NOW,
        )
    )

    with pytest.raises(SimulatedCrash):
        await services.scheduler.tick()
    crashed = await _reload(services, post.id)
    assert crashed.status is PostStatus.PUBLISHING  # come dopo un kill -9

    # Riavvio: prima della scadenza del lock nessuno lo tocca...
    restarted = build_services(services.settings, notifier=FakeNotifier())
    restarted.runner._clock = clock
    restarted.scheduler._clock = clock
    try:
        assert (await restarted.scheduler.tick()).results == []
        # ...dopo la scadenza viene ripreso dal punto in cui era.
        clock.advance(seconds=services.settings.lock_ttl_s + 1)
        await restarted.scheduler.tick()
        final = await _reload(restarted, post.id)
        assert final.status is PostStatus.PUBLISHED
        assert final.ig_media_id == "M1"
        assert final.publish_step is PublishStep.DONE
        assert len(hits) == expected_publish_calls
    finally:
        await restarted.aclose()


async def test_lock_renewed_during_long_polling(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    """Durante il polling il lock si rinnova: un secondo worker non lo ruba."""
    routes = mock_meta_ok(meta)
    seen_locks: list[object] = []

    def slow_status(request: httpx.Request) -> httpx.Response:
        clock.advance(seconds=services.settings.lock_ttl_s - 60)
        seen_locks.append(len(seen_locks))
        code = "FINISHED" if len(seen_locks) >= 4 else "IN_PROGRESS"
        return httpx.Response(200, json={"status_code": code})

    routes["status"].mock(side_effect=slow_status)
    services.publisher._timeout = 10**6
    acc = await add_account(services)
    asset = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[asset.id], mode=Mode.NOW
        )
    )
    await services.scheduler.tick()
    assert (await _reload(services, post.id)).status is PostStatus.PUBLISHED
    assert routes["publish"].call_count == 1


async def test_lock_lost_stops_writes(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    """Se un altro worker si prende il post (lock scaduto), il primo non scrive più nulla."""
    from sqlalchemy import update

    routes = mock_meta_ok(meta)

    async def steal(request: httpx.Request) -> httpx.Response:
        async with services.db.session() as s:
            await s.execute(update(Post).values(lock_token="altro-worker"))
            await s.commit()
        return httpx.Response(200, json={"status_code": "FINISHED"})

    routes["status"].mock(side_effect=steal)
    acc = await add_account(services)
    asset = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[asset.id], mode=Mode.NOW
        )
    )
    report = await services.scheduler.tick()
    assert report.skipped == 1
    assert not routes["publish"].called
    p = await _reload(services, post.id)
    assert p.lock_token == "altro-worker"
    assert p.status is PostStatus.PUBLISHING
