"""Flusso completo: post in coda -> scheduler -> Meta (mock) -> esito, storico, notifiche."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import respx
from sqlalchemy import select

from app.db.models import Account, Event, Post, PublishAttempt
from app.domain.enums import AccountStatus, AttemptOutcome, PostFormat, PostStatus, PublishStep
from app.scheduler.runner import Outcome
from app.services.container import Services
from app.services.posts import Mode, PostInput
from tests.integration.conftest import Clock, add_account, add_image, add_video, mock_meta_ok
from tests.meta_fakes import BASE, IG_USER, meta_error


async def _post(
    sv: Services,
    tmp: Path,
    *,
    fmt: PostFormat = PostFormat.PHOTO,
    video: bool = False,
    **kw: object,
) -> Post:
    acc = await add_account(sv)
    asset = await (add_video(sv, tmp) if video else add_image(sv, tmp))
    [post] = await sv.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=fmt,
            media_ids=[asset.id],
            caption="Nuovo singolo #rap",
            mode=Mode.NOW,
            **kw,
        )  # type: ignore[arg-type]
    )
    return post


async def _reload(sv: Services, post_id: int) -> Post:
    async with sv.db.session() as s:
        post = await s.get(Post, post_id)
        assert post is not None
        return post


async def _attempts(sv: Services, post_id: int) -> list[PublishAttempt]:
    async with sv.db.session() as s:
        return list(
            (
                await s.execute(
                    select(PublishAttempt)
                    .where(PublishAttempt.post_id == post_id)
                    .order_by(PublishAttempt.id)
                )
            ).scalars()
        )


async def test_photo_published_end_to_end(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    post = await _post(services, tmp_path)
    report = await services.scheduler.tick()
    assert [r.outcome for r in report.results] == [Outcome.PUBLISHED]
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED
    assert p.ig_media_id == "M1"
    assert p.permalink == "https://www.instagram.com/p/M1/"
    assert p.publish_step is PublishStep.DONE
    assert p.lock_token is None
    assert routes["publish"].call_count == 1
    # Meta ha ricevuto un URL firmato e pubblico dell'app
    image_url = routes["create"].calls.last.request.content.decode()
    assert "test.example.org%2Fmedia%2F" in image_url
    assert "sig%3D" in image_url
    [attempt] = await _attempts(services, post.id)
    assert attempt.outcome is AttemptOutcome.OK
    assert attempt.finished_at is not None
    [note] = services.notifier.sent  # type: ignore[attr-defined]
    assert note.title.startswith("✅ @gruppo")
    assert note.url == "https://www.instagram.com/p/M1/"
    async with services.db.session() as s:
        messages = [
            e.message
            for e in (await s.execute(select(Event).where(Event.post_id == post.id))).scalars()
        ]
    assert "Post pubblicato" in messages


async def test_future_posts_are_not_touched(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    acc = await add_account(services)
    asset = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=PostFormat.PHOTO,
            media_ids=[asset.id],
            scheduled_at=clock.now + timedelta(hours=2),
        )
    )
    routes = mock_meta_ok(meta)
    assert (await services.scheduler.tick()).results == []
    clock.advance(hours=2, seconds=1)
    assert [r.outcome for r in (await services.scheduler.tick()).results] == [Outcome.PUBLISHED]
    assert routes["publish"].call_count == 1
    assert (await _reload(services, post.id)).status is PostStatus.PUBLISHED


async def test_unreachable_media_fails_without_calling_meta(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    post = await _post(services, tmp_path)
    meta.routes["media_head"].side_effect = None
    meta.routes["media_head"].return_value = httpx.Response(404)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.FAILED
    assert "non raggiungibile" in (p.last_error_message or "")
    assert not routes["me"].called
    assert not routes["create"].called


async def test_transient_error_retries_with_backoff_then_succeeds(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    routes = mock_meta_ok(meta)
    routes["create"].mock(
        side_effect=[
            httpx.Response(500, json=meta_error(2, message="Service temporarily unavailable")),
            httpx.Response(200, json={"id": "C1"}),
        ]
    )
    post = await _post(services, tmp_path)

    [r1] = (await services.scheduler.tick()).results
    assert r1.outcome is Outcome.RETRY
    p = await _reload(services, post.id)
    assert p.status is PostStatus.SCHEDULED
    assert p.attempts == 1
    assert p.next_attempt_at is not None
    wait = (p.next_attempt_at - clock.now).total_seconds()
    assert 48 <= wait <= 72  # 60 s ± 20%
    assert "temporaneo" in (p.last_error_message or "")

    assert (await services.scheduler.tick()).results == []  # backoff non ancora scaduto
    clock.advance(seconds=wait + 1)
    [r2] = (await services.scheduler.tick()).results
    assert r2.outcome is Outcome.PUBLISHED
    outcomes = [a.outcome for a in await _attempts(services, post.id)]
    assert outcomes == [AttemptOutcome.TRANSIENT_ERROR, AttemptOutcome.OK]


async def test_attempts_exhausted_fail(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    routes = mock_meta_ok(meta)
    routes["create"].respond(500, json=meta_error(1))
    post = await _post(services, tmp_path)
    for _ in range(3):
        await services.scheduler.tick()
        clock.advance(hours=2)
    p = await _reload(services, post.id)
    assert p.status is PostStatus.FAILED
    assert p.attempts == 3
    assert "dopo 3 tentativi" in (p.last_error_message or "")
    assert services.notifier.sent[-1].title.startswith("❌")  # type: ignore[attr-defined]


async def test_validation_error_is_not_retried(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    routes["status"].respond(json={"status_code": "ERROR", "status": "Error: 2207026"})
    post = await _post(services, tmp_path)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.FAILED
    assert p.attempts == 0
    assert not routes["publish"].called


async def test_quota_defers_without_consuming_attempts(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    routes = mock_meta_ok(meta, quota_usage=50)
    post = await _post(services, tmp_path)
    [r] = (await services.scheduler.tick()).results
    assert r.outcome is Outcome.DEFERRED
    p = await _reload(services, post.id)
    assert p.status is PostStatus.SCHEDULED
    assert p.attempts == 0
    assert p.next_attempt_at == clock.now + timedelta(seconds=1800)
    assert not routes["create"].called
    assert services.notifier.sent[-1].title.startswith("⏸")  # type: ignore[attr-defined]
    [a] = await _attempts(services, post.id)
    assert a.outcome is AttemptOutcome.DEFERRED_QUOTA
    # il limite si libera
    routes["limit"].respond(json={"data": [{"quota_usage": 10, "config": {"quota_total": 50}}]})
    clock.advance(minutes=31)
    assert [x.outcome for x in (await services.scheduler.tick()).results] == [Outcome.PUBLISHED]


async def test_expired_token_marks_account(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    routes["me"].respond(400, json=meta_error(190, message="Error validating access token"))
    post = await _post(services, tmp_path)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.FAILED
    async with services.db.session() as s:
        acc = await s.get(Account, p.account_id)
        assert acc is not None
        assert acc.status is AccountStatus.NEEDS_REAUTH
    titles = [n.title for n in services.notifier.sent]  # type: ignore[attr-defined]
    assert any("ricollega" in t for t in titles)
    assert any(t.startswith("❌") for t in titles)


async def test_account_needing_reauth_fails_without_meta(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    acc = await add_account(services, status=AccountStatus.NEEDS_REAUTH)
    asset = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[asset.id], mode=Mode.NOW
        )
    )
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.FAILED
    assert "ricollegato" in (p.last_error_message or "")
    assert not routes["me"].called


async def test_expired_container_is_recreated_on_retry(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    routes = mock_meta_ok(meta)
    routes["publish"].mock(
        side_effect=[
            httpx.Response(400, json=meta_error(-2, 2207020)),
            httpx.Response(200, json={"id": "M1"}),
        ]
    )
    post = await _post(services, tmp_path)
    [r] = (await services.scheduler.tick()).results
    assert r.outcome is Outcome.RETRY
    p = await _reload(services, post.id)
    assert p.container_id is None
    assert p.publish_step is PublishStep.NONE
    clock.advance(hours=1)
    await services.scheduler.tick()
    assert routes["create"].call_count == 2
    assert (await _reload(services, post.id)).status is PostStatus.PUBLISHED


async def test_reel_and_carousel(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    reel = await _post(services, tmp_path, fmt=PostFormat.REEL, video=True, share_to_feed=False)
    await services.scheduler.tick()
    assert (await _reload(services, reel.id)).status is PostStatus.PUBLISHED
    body = routes["create"].calls.last.request.content.decode()
    assert "media_type=REELS" in body
    assert "share_to_feed=false" in body

    a1 = await add_image(services, tmp_path, name="a.jpg", color=(200, 30, 30))
    a2 = await add_image(services, tmp_path, name="b.jpg", color=(30, 200, 30))
    [car] = await services.posts.create(
        PostInput(
            account_ids=[reel.account_id],
            format=PostFormat.CAROUSEL,
            media_ids=[a1.id, a2.id],
            mode=Mode.NOW,
        )
    )
    routes["create"].mock(
        side_effect=[httpx.Response(200, json={"id": i}) for i in ("K1", "K2", "P1")]
    )
    for cid in ("K1", "K2", "P1"):
        meta.get(f"{BASE}/{cid}").respond(json={"status_code": "FINISHED"})
    await services.scheduler.tick()
    p = await _reload(services, car.id)
    assert p.status is PostStatus.PUBLISHED
    assert p.children_container_ids == ["K1", "K2"]
    assert p.container_id == "P1"


async def test_dry_run_simulates(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    post = await _post(services, tmp_path, dry_run=True)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED
    assert (p.ig_media_id or "").startswith("dryrun_")
    assert not routes["create"].called
    assert not routes["publish"].called
    assert services.notifier.sent[-1].title.startswith("🧪")  # type: ignore[attr-defined]


async def test_multi_account_batch_publishes_each(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    other_user = "17841400000000002"
    # il token del secondo account viene attribuito al primo (id del primo)
    meta.get(f"{BASE}/{other_user}").respond(
        json={"id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    a1 = await add_account(services)
    a2 = await add_account(services, ig_user_id=other_user, name="Pagina", username="pagina")
    asset = await add_image(services, tmp_path)
    posts = await services.posts.create(
        PostInput(
            account_ids=[a1.id, a2.id], format=PostFormat.PHOTO, media_ids=[asset.id], mode=Mode.NOW
        )
    )
    assert len({p.batch_id for p in posts}) == 1
    # il secondo account ha un token che /me attribuisce al primo: errore di permessi solo per lui
    await services.scheduler.tick()
    statuses = {
        (await _reload(services, p.id)).account_id: (await _reload(services, p.id)).status
        for p in posts
    }
    assert statuses[a1.id] is PostStatus.PUBLISHED
    assert statuses[a2.id] is PostStatus.FAILED


async def test_unexpected_exception_is_retried(
    services: Services, meta: respx.MockRouter, tmp_path: Path, monkeypatch: object
) -> None:
    mock_meta_ok(meta)
    post = await _post(services, tmp_path)

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("bug")

    services.runner._publisher.publish = boom  # type: ignore[method-assign]
    [r] = (await services.scheduler.tick()).results
    assert r.outcome is Outcome.RETRY
    assert "RuntimeError" in r.message
    assert (await _reload(services, post.id)).status is PostStatus.SCHEDULED
