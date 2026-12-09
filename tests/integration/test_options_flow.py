"""Opzioni Instagram dall'inserimento fino a Meta, primo commento e statistiche."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy import select

from app.db.models import Account, Event, Post, PostMedia
from app.domain.enums import AccountStatus, PostFormat, PostStatus
from app.meta.options import UserTag
from app.services.container import Services
from app.services.engagement import FOLLOWUP_MAX_ATTEMPTS, insights_due
from app.services.posts import Mode, PostError, PostInput
from tests.integration.conftest import (
    Clock,
    FakeNotifier,
    add_account,
    add_image,
    add_video,
    mock_meta_ok,
)
from tests.meta_fakes import BASE, meta_error


async def _reload(sv: Services, post_id: int) -> Post:
    async with sv.db.session() as s:
        post = await s.get(Post, post_id)
        assert post is not None
        return post


async def _photo_post(sv: Services, tmp: Path, **kw: object) -> Post:
    acc = await add_account(sv)
    asset = await add_image(sv, tmp)
    [post] = await sv.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=PostFormat.PHOTO,
            media_ids=[asset.id],
            caption="Ciao",
            mode=Mode.NOW,
            **kw,
        )  # type: ignore[arg-type]
    )
    return post


# --- servizio post ------------------------------------------------------------------


async def test_options_are_saved_and_sent(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    post = await _photo_post(
        services,
        tmp_path,
        item_tags=[[UserTag("mario", 0.3, 0.4)]],
        alt_texts=["  Foto di gruppo  "],
        collaborators=["lucia"],
        first_comment="#primo",
    )
    async with services.db.session() as s:
        link = (await s.execute(select(PostMedia).where(PostMedia.post_id == post.id))).scalar_one()
        assert link.user_tags == [{"username": "mario", "x": 0.3, "y": 0.4}]
        assert link.alt_text == "Foto di gruppo"
    p = await _reload(services, post.id)
    assert p.collaborators == ["lucia"]
    assert p.first_comment == "#primo"

    comment = meta.post(f"{BASE}/M1/comments").respond(json={"id": "K1"})
    await services.scheduler.tick()
    sent = parse_qs(routes["create"].calls.last.request.content.decode())
    assert json.loads(sent["user_tags"][0]) == [{"username": "mario", "x": 0.3, "y": 0.4}]
    assert sent["alt_text"] == ["Foto di gruppo"]
    assert json.loads(sent["collaborators"][0]) == ["lucia"]
    # il primo commento parte nello stesso giro, subito dopo la pubblicazione
    assert comment.call_count == 1
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED
    assert p.first_comment_id == "K1"
    assert p.followup_pending is False
    assert p.followup_error is None


async def test_invalid_options_rejected_by_service(services: Services, tmp_path: Path) -> None:
    with pytest.raises(PostError) as exc:
        await _photo_post(
            services,
            tmp_path,
            item_tags=[[UserTag("mario")]],
            collaborators=["a", "b", "c", "d"],
            audio_name="solo reel",
        )
    text = " | ".join(exc.value.problems)
    assert "tocca la foto" in text
    assert "Massimo 3" in text
    assert "Solo per i reel" in text


async def test_reel_cover_must_be_image(services: Services, tmp_path: Path) -> None:
    acc = await add_account(services)
    video = await add_video(services, tmp_path)
    other = await add_video(services, tmp_path)
    with pytest.raises(PostError, match="copertina deve essere una foto"):
        await services.posts.create(
            PostInput(
                account_ids=[acc.id],
                format=PostFormat.REEL,
                media_ids=[video.id],
                mode=Mode.DRAFT,
                cover_media_id=other.id,
            )
        )


async def test_reel_cover_url_sent_and_options_dropped_for_other_formats(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    routes = mock_meta_ok(meta)
    acc = await add_account(services)
    video = await add_video(services, tmp_path)
    cover = await add_image(services, tmp_path, size=(1080, 1920), name="cover.jpg")
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id],
            format=PostFormat.REEL,
            media_ids=[video.id],
            mode=Mode.NOW,
            cover_media_id=cover.id,
            audio_name="Audio nostro",
            trial_strategy="MANUAL",
        )
    )
    await services.scheduler.tick()
    sent = parse_qs(routes["create"].calls.last.request.content.decode())
    assert "test.example.org%2Fmedia%2F" in routes["create"].calls.last.request.content.decode()
    assert sent["cover_url"][0].startswith("https://test.example.org/media/")
    assert sent["audio_name"] == ["Audio nostro"]
    assert json.loads(sent["trial_params"][0]) == {"graduation_strategy": "MANUAL"}
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED
    assert p.cover_media_id == cover.id


async def test_update_replaces_options(services: Services, tmp_path: Path) -> None:
    acc = await add_account(services)
    asset = await add_image(services, tmp_path)
    base = dict(account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[asset.id])
    [post] = await services.posts.create(
        PostInput(**base, mode=Mode.DRAFT, collaborators=["a"], comments_disabled=True)  # type: ignore[arg-type]
    )
    await services.posts.update(
        post.id,
        PostInput(**base, mode=Mode.DRAFT, item_tags=[[UserTag("b", 0.1, 0.2)]]),  # type: ignore[arg-type]
    )
    loaded = await services.posts.get(post.id)
    assert loaded is not None
    assert loaded.collaborators == []
    assert loaded.comments_disabled is False
    assert loaded.media_links[0].user_tags == [{"username": "b", "x": 0.1, "y": 0.2}]


# --- azioni dopo la pubblicazione ---------------------------------------------------


async def test_story_and_dry_run_have_no_followup(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    comment = meta.post(f"{BASE}/M1/comments").respond(json={"id": "K1"})
    post = await _photo_post(services, tmp_path, first_comment="x", dry_run=True)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED
    assert p.followup_pending is False
    assert comment.call_count == 0


async def test_disable_comments_after_publish(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    toggle = meta.post(f"{BASE}/M1").respond(json={"success": True})
    post = await _photo_post(services, tmp_path, comments_disabled=True)
    await services.scheduler.tick()
    assert parse_qs(toggle.calls.last.request.content.decode()) == {"comment_enabled": ["false"]}
    p = await _reload(services, post.id)
    assert p.followup_pending is False


async def test_followup_permission_missing_does_not_break_account(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    meta.post(f"{BASE}/M1/comments").respond(400, json=meta_error(10, message="no perm"))
    post = await _photo_post(services, tmp_path, first_comment="#ciao")
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.status is PostStatus.PUBLISHED  # il post resta pubblicato
    assert p.followup_pending is False
    assert p.followup_error is not None
    assert "ricollega" in p.followup_error
    async with services.db.session() as s:
        acc = await s.get(Account, p.account_id)
        assert acc is not None
        assert acc.status is AccountStatus.ACTIVE
    notifier = services.notifier
    assert isinstance(notifier, FakeNotifier)
    assert any("post pubblicato, ma" in n.title for n in notifier.sent)


async def test_followup_transient_error_retried_with_backoff_without_duplicate_comment(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    mock_meta_ok(meta)
    comment = meta.post(f"{BASE}/M1/comments").respond(json={"id": "K1"})
    toggle = meta.post(f"{BASE}/M1")
    toggle.side_effect = [
        httpx.Response(500, json=meta_error(2, message="temporaneo")),
        httpx.Response(200, json={"success": True}),
    ]
    post = await _photo_post(services, tmp_path, first_comment="#ciao", comments_disabled=True)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.followup_pending is True
    assert p.followup_attempts == 1
    assert p.first_comment_id == "K1"
    # prima del backoff non si riprova
    await services.engagement.run_due()
    assert toggle.call_count == 1
    clock.advance(minutes=3)
    await services.engagement.run_due()
    p = await _reload(services, post.id)
    assert p.followup_pending is False
    assert toggle.call_count == 2
    assert comment.call_count == 1  # il commento non viene ripetuto


async def test_followup_gives_up_after_max_attempts(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    mock_meta_ok(meta)
    meta.post(f"{BASE}/M1/comments").respond(500, json=meta_error(2, message="giù"))
    meta.get(f"{BASE}/M1/insights").respond(json={"data": []})
    post = await _photo_post(services, tmp_path, first_comment="#ciao")
    await services.scheduler.tick()
    for _ in range(FOLLOWUP_MAX_ATTEMPTS + 2):
        clock.advance(hours=1)
        await services.engagement.run_due()
    p = await _reload(services, post.id)
    assert p.followup_pending is False
    assert p.followup_attempts == FOLLOWUP_MAX_ATTEMPTS


# --- statistiche ----------------------------------------------------------------------


async def _published(
    services: Services, meta: respx.MockRouter, tmp_path: Path, counts: dict[str, int]
) -> Post:
    """Post pubblicato; GET /M1 risponde con i conteggi quando li si chiede."""
    routes = mock_meta_ok(meta)

    def media(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("fields") == "like_count,comments_count":
            return httpx.Response(200, json={"id": "M1", **counts})
        return httpx.Response(200, json={"id": "M1", "permalink": "https://instagram.com/p/M1/"})

    routes["media"].mock(side_effect=media)
    post = await _photo_post(services, tmp_path)
    await services.scheduler.tick()
    return await _reload(services, post.id)


async def test_insights_refresh_and_schedule(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    post = await _published(services, meta, tmp_path, {"like_count": 10, "comments_count": 2})
    assert not insights_due(post, clock.now)  # troppo presto
    insights = meta.get(f"{BASE}/M1/insights").respond(
        json={"data": [{"name": "reach", "values": [{"value": 99}]}]}
    )
    clock.advance(hours=2)
    await services.scheduler.tick()
    p = await _reload(services, post.id)
    assert p.insights == {"like_count": 10, "comments_count": 2, "reach": 99.0}
    assert p.insights_at == clock.now
    assert insights.call_count == 1
    # entro 3 ore non si riaggiorna
    clock.advance(hours=1)
    await services.scheduler.tick()
    assert insights.call_count == 1
    clock.advance(hours=3)
    await services.scheduler.tick()
    assert insights.call_count == 2


async def test_insights_fallback_one_metric_at_a_time(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    post = await _published(services, meta, tmp_path, {"comments_count": 1})

    def insights(request: httpx.Request) -> httpx.Response:
        metric = request.url.params["metric"]
        if "," in metric or metric == "follows":
            return httpx.Response(400, json=meta_error(100, message="metric not supported"))
        return httpx.Response(200, json={"data": [{"name": metric, "values": [{"value": 5}]}]})

    meta.get(f"{BASE}/M1/insights").mock(side_effect=insights)
    data = await services.engagement.refresh_insights(post.id)
    assert data["reach"] == 5.0
    assert "follows" not in data
    assert data["like_count"] == 5.0  # like nascosti: si usa la metrica "likes"
    assert data["comments_count"] == 1
    p = await _reload(services, post.id)
    assert p.insights_error is None


async def test_insights_permission_missing(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    post = await _published(services, meta, tmp_path, {"like_count": 3})
    meta.get(f"{BASE}/M1/insights").respond(400, json=meta_error(10, message="no perm"))
    data = await services.engagement.refresh_insights(post.id)
    assert data == {"like_count": 3}
    p = await _reload(services, post.id)
    assert p.insights_error is not None
    assert "statistiche" in p.insights_error
    async with services.db.session() as s:
        acc = await s.get(Account, p.account_id)
        assert acc is not None
        assert acc.status is AccountStatus.ACTIVE


def test_insights_due_rules(clock: Clock) -> None:
    now = clock.now
    post = Post(
        format=PostFormat.STORY,
        status=PostStatus.PUBLISHED,
        dry_run=False,
        ig_media_id="M1",
        published_at=now - timedelta(hours=2),
        insights_at=None,
    )
    assert insights_due(post, now)
    post.published_at = now - timedelta(hours=25)
    assert not insights_due(post, now)  # storia scaduta
    post.format = PostFormat.PHOTO
    post.insights_at = now - timedelta(hours=4)
    assert insights_due(post, now)  # prime 48 h: ogni 3 h
    post.published_at = now - timedelta(days=5)
    assert not insights_due(post, now)  # poi una volta al giorno
    post.published_at = now - timedelta(days=31)
    post.insights_at = None
    assert not insights_due(post, now)  # oltre 30 giorni
    post.published_at = now - timedelta(days=1)
    post.dry_run = True
    assert not insights_due(post, now)


async def test_events_recorded_for_followup(
    services: Services, meta: respx.MockRouter, tmp_path: Path
) -> None:
    mock_meta_ok(meta)
    meta.post(f"{BASE}/M1/comments").respond(json={"id": "K1"})
    post = await _photo_post(services, tmp_path, first_comment="#ciao")
    await services.scheduler.tick()
    async with services.db.session() as s:
        msgs = [
            e.message
            for e in (await s.execute(select(Event).where(Event.post_id == post.id))).scalars()
        ]
    assert any("primo commento pubblicato" in m for m in msgs)


async def test_unexpected_insights_error_is_isolated(
    services: Services, meta: respx.MockRouter, tmp_path: Path, clock: Clock
) -> None:
    post = await _published(services, meta, tmp_path, {"like_count": 1})
    meta.get(f"{BASE}/M1/insights").mock(side_effect=RuntimeError("boom"))
    clock.advance(hours=2)
    await services.engagement.run_due()  # non solleva
    p = await _reload(services, post.id)
    assert p.insights_error == "Errore interno"
    assert p.insights_at == clock.now
