from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.domain.enums import MediaKind, PostFormat, PublishStep
from app.domain.timeutil import utcnow
from app.meta import errors as e
from app.meta.options import UserTag
from app.meta.publisher import (
    MediaItem,
    Publisher,
    PublishRequest,
    PublishState,
    check_request,
    count_hashtags,
)
from tests.meta_fakes import BASE, IG_USER, TOKEN, make_client, meta_error

IMG = MediaItem(MediaKind.IMAGE, "https://app.example/media/2026/12/a.jpg?exp=1&sig=x")
IMG2 = MediaItem(MediaKind.IMAGE, "https://app.example/media/2026/12/b.jpg?exp=1&sig=x")
VID = MediaItem(MediaKind.VIDEO, "https://app.example/media/2026/12/v.mp4?exp=1&sig=x")


@dataclass
class FakeTime:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s

    def clock(self) -> float:
        return self.now


@dataclass
class Progress:
    states: list[PublishState] = field(default_factory=list)

    async def __call__(self, st: PublishState) -> None:
        self.states.append(st)

    @property
    def steps(self) -> list[PublishStep]:
        return [s.step for s in self.states]


@pytest.fixture
def ft() -> FakeTime:
    return FakeTime()


@pytest.fixture
async def publisher(ft: FakeTime) -> AsyncIterator[Publisher]:
    async with httpx.AsyncClient() as http:
        yield Publisher(
            make_client(http),
            poll_intervals_s=(2, 5),
            container_timeout_s=60,
            sleep=ft.sleep,
            clock=ft.clock,
        )


def req(
    fmt: PostFormat = PostFormat.PHOTO, media: tuple[MediaItem, ...] = (IMG,), **kw: object
) -> PublishRequest:
    return PublishRequest(
        post_id=1,
        ig_user_id=IG_USER,
        token=TOKEN,
        format=fmt,
        media=media,
        caption=str(kw.pop("caption", "Ciao #rap")),
        **kw,
    )  # type: ignore[arg-type]


def mock_account(quota_usage: int = 0, quota_total: int = 100) -> None:
    respx.get(f"{BASE}/{IG_USER}").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    respx.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
        json={
            "data": [
                {
                    "quota_usage": quota_usage,
                    "config": {"quota_total": quota_total, "quota_duration": 86400},
                }
            ]
        }
    )


def mock_publish(media_id: str = "M1") -> respx.Route:
    route = respx.post(f"{BASE}/{IG_USER}/media_publish").respond(json={"id": media_id})
    respx.get(f"{BASE}/{media_id}").respond(
        json={"id": media_id, "permalink": f"https://www.instagram.com/p/{media_id}/"}
    )
    return route


def form(route: respx.Route, i: int = -1) -> dict[str, list[str]]:
    return parse_qs(route.calls[i].request.content.decode())


# --- percorsi felici ----------------------------------------------------------------


@respx.mock
async def test_photo_happy_path(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    pub = mock_publish()
    progress = Progress()
    result = await publisher.publish(req(), on_progress=progress)
    assert result.media_id == "M1"
    assert result.permalink == "https://www.instagram.com/p/M1/"
    assert form(create) == {"image_url": [IMG.url], "caption": ["Ciao #rap"]}
    assert form(pub) == {"creation_id": ["C1"]}
    assert progress.steps == [
        PublishStep.CONTAINER_CREATED,
        PublishStep.CONTAINER_READY,
        PublishStep.PUBLISH_SENT,
        PublishStep.DONE,
    ]
    assert progress.states[2].publish_sent_at is not None


@respx.mock
async def test_reel_polls_until_finished(publisher: Publisher, ft: FakeTime) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").mock(
        side_effect=[httpx.Response(200, json={"status_code": "IN_PROGRESS"})] * 3
        + [httpx.Response(200, json={"status_code": "FINISHED"})]
    )
    mock_publish()
    result = await publisher.publish(
        req(PostFormat.REEL, (VID,), share_to_feed=False, is_ai_generated=True)
    )
    assert result.media_id == "M1"
    assert form(create) == {
        "media_type": ["REELS"],
        "video_url": [VID.url],
        "caption": ["Ciao #rap"],
        "share_to_feed": ["false"],
        "is_ai_generated": ["true"],
    }
    assert ft.sleeps == [2, 5, 5]


@respx.mock
async def test_story_has_no_caption(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    await publisher.publish(req(PostFormat.STORY, (VID,)))
    assert form(create) == {"media_type": ["STORIES"], "video_url": [VID.url]}


@respx.mock
async def test_carousel_children_then_parent(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").mock(
        side_effect=[httpx.Response(200, json={"id": cid}) for cid in ("K1", "K2", "K3", "P1")]
    )
    respx.get(f"{BASE}/K1").respond(json={"status_code": "FINISHED"})
    respx.get(f"{BASE}/K2").respond(json={"status_code": "FINISHED"})
    respx.get(f"{BASE}/K3").mock(
        side_effect=[
            httpx.Response(200, json={"status_code": "IN_PROGRESS"}),
            httpx.Response(200, json={"status_code": "FINISHED"}),
        ]
    )
    respx.get(f"{BASE}/P1").respond(json={"status_code": "FINISHED"})
    pub = mock_publish()
    progress = Progress()
    await publisher.publish(
        req(PostFormat.CAROUSEL, (IMG, IMG2, VID), is_ai_generated=True), on_progress=progress
    )
    assert form(create, 0) == {"is_carousel_item": ["true"], "image_url": [IMG.url]}
    assert form(create, 2) == {
        "is_carousel_item": ["true"],
        "media_type": ["VIDEO"],
        "video_url": [VID.url],
    }
    # is_ai_generated solo sul padre: sui figli darebbe errore.
    assert form(create, 3) == {
        "media_type": ["CAROUSEL"],
        "children": ["K1,K2,K3"],
        "caption": ["Ciao #rap"],
        "is_ai_generated": ["true"],
    }
    assert form(pub) == {"creation_id": ["P1"]}
    assert progress.states[0].step is PublishStep.CHILDREN_CREATED
    assert progress.states[0].children_ids == ("K1", "K2", "K3")


# --- errori ---------------------------------------------------------------------------


@respx.mock
async def test_container_error_is_permanent(publisher: Publisher) -> None:
    mock_account()
    respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "ERROR", "status": "Error: 2207026"})
    pub = mock_publish()
    with pytest.raises(e.MetaContainerError, match="2207026") as err:
        await publisher.publish(req())
    assert not err.value.retryable
    assert not pub.called


@respx.mock
async def test_container_expired_and_timeout(publisher: Publisher, ft: FakeTime) -> None:
    mock_account()
    respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "EXPIRED"})
    with pytest.raises(e.MetaContainerExpiredError):
        await publisher.publish(req())
    respx.get(f"{BASE}/C1").respond(json={"status_code": "IN_PROGRESS"})
    with pytest.raises(e.MetaContainerTimeoutError) as err:
        await publisher.publish(req(PostFormat.REEL, (VID,)))
    assert err.value.retryable
    assert ft.now >= 60


@respx.mock
async def test_quota_exhausted_defers_without_creating(publisher: Publisher) -> None:
    mock_account(quota_usage=100, quota_total=100)
    create = respx.post(f"{BASE}/{IG_USER}/media")
    with pytest.raises(e.MetaQuotaError) as err:
        await publisher.publish(req())
    assert err.value.extra == {"quota_usage": 100, "quota_total": 100}
    assert not create.called


@respx.mock
async def test_token_for_other_account_is_permission_error(publisher: Publisher) -> None:
    respx.get(f"{BASE}/{IG_USER}").respond(json={"user_id": "999", "username": "altro"})
    with pytest.raises(e.MetaPermissionError, match="altro"):
        await publisher.publish(req())


@respx.mock
async def test_expired_token_surfaces(publisher: Publisher) -> None:
    respx.get(f"{BASE}/{IG_USER}").respond(400, json=meta_error(190))
    with pytest.raises(e.MetaTokenError):
        await publisher.publish(req())


@respx.mock
async def test_verify_is_cached(publisher: Publisher, ft: FakeTime) -> None:
    me = respx.get(f"{BASE}/{IG_USER}").respond(json={"user_id": IG_USER})
    await publisher.verify_account(IG_USER, TOKEN)
    await publisher.verify_account(IG_USER, TOKEN)
    assert me.call_count == 1
    ft.now += 601
    await publisher.verify_account(IG_USER, TOKEN)
    assert me.call_count == 2
    publisher.forget(IG_USER)
    await publisher.verify_account(IG_USER, TOKEN)
    assert me.call_count == 3


@respx.mock
async def test_permalink_failure_does_not_fail_publish(publisher: Publisher) -> None:
    mock_account()
    respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    respx.post(f"{BASE}/{IG_USER}/media_publish").respond(json={"id": "M1"})
    respx.get(f"{BASE}/M1").respond(500, json=meta_error(1))
    result = await publisher.publish(req())
    assert result.media_id == "M1"
    assert result.permalink is None


@pytest.mark.parametrize(
    ("request_", "match"),
    [
        (req(PostFormat.CAROUSEL, (IMG,)), "da 2 a 10"),
        (req(PostFormat.CAROUSEL, (IMG,) * 11), "da 2 a 10"),
        (req(PostFormat.PHOTO, (IMG, IMG2)), "un solo media"),
        (req(PostFormat.PHOTO, (VID,)), "immagine"),
        (req(PostFormat.REEL, (IMG,)), "video"),
        (req(caption="x" * 2201), "troppo lunga"),
        (req(caption=" ".join(f"#t{i}" for i in range(31))), "hashtag"),
    ],
)
def test_check_request(request_: PublishRequest, match: str) -> None:
    with pytest.raises(e.MetaValidationError, match=match):
        check_request(request_)


def test_count_hashtags() -> None:
    assert count_hashtags("ciao #a #b # #c-d testo#no") == 3


# --- ripresa dopo un riavvio ---------------------------------------------------------------


@respx.mock
async def test_resume_publish_sent_found_in_recent_media(publisher: Publisher) -> None:
    mock_account()
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={
            "data": [
                {
                    "id": "M9",
                    "caption": "Ciao #rap",
                    "permalink": "https://www.instagram.com/p/M9/",
                    "timestamp": utcnow().strftime("%Y-%m-%dT%H:%M:%S+0000"),
                }
            ]
        }
    )
    pub = respx.post(f"{BASE}/{IG_USER}/media_publish")
    state = PublishState(step=PublishStep.PUBLISH_SENT, container_id="C1", publish_sent_at=utcnow())
    result = await publisher.publish(req(), state)
    assert result.media_id == "M9"
    assert result.reconciled
    assert not pub.called  # niente doppia pubblicazione


@respx.mock
async def test_resume_publish_sent_not_published_yet_publishes_once(publisher: Publisher) -> None:
    mock_account()
    old = (utcnow() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={"data": [{"id": "OLD", "caption": "Ciao #rap", "timestamp": old}]}
    )
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    pub = mock_publish("M2")
    state = PublishState(step=PublishStep.PUBLISH_SENT, container_id="C1", publish_sent_at=utcnow())
    result = await publisher.publish(req(), state)
    assert result.media_id == "M2"
    assert pub.call_count == 1


@respx.mock
async def test_resume_container_published_but_not_found_needs_manual_check(
    publisher: Publisher,
) -> None:
    mock_account()
    respx.get(f"{BASE}/{IG_USER}/media").respond(json={"data": []})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "PUBLISHED"})
    pub = respx.post(f"{BASE}/{IG_USER}/media_publish")
    with pytest.raises(e.MetaReconcileError, match="verifica"):
        await publisher.publish(
            req(),
            PublishState(
                step=PublishStep.PUBLISH_SENT, container_id="C1", publish_sent_at=utcnow()
            ),
        )
    assert not pub.called


@respx.mock
async def test_resume_container_published_found(publisher: Publisher) -> None:
    mock_account()
    respx.get(f"{BASE}/C1").respond(json={"status_code": "PUBLISHED"})
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={"data": [{"id": "M5", "caption": "Ciao #rap"}]}
    )
    result = await publisher.publish(
        req(), PublishState(step=PublishStep.CONTAINER_READY, container_id="C1")
    )
    assert result.media_id == "M5"
    assert result.reconciled


@respx.mock
async def test_resume_in_progress_waits_then_publishes(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media")
    respx.get(f"{BASE}/C1").mock(
        side_effect=[httpx.Response(200, json={"status_code": "IN_PROGRESS"})] * 2
        + [httpx.Response(200, json={"status_code": "FINISHED"})]
    )
    mock_publish()
    result = await publisher.publish(
        req(PostFormat.REEL, (VID,)),
        PublishState(step=PublishStep.CONTAINER_CREATED, container_id="C1"),
    )
    assert result.media_id == "M1"
    assert not create.called


@respx.mock
async def test_resume_finished_skips_polling(publisher: Publisher, ft: FakeTime) -> None:
    mock_account()
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    progress = Progress()
    await publisher.publish(
        req(), PublishState(step=PublishStep.CONTAINER_CREATED, container_id="C1"), progress
    )
    assert ft.sleeps == []
    assert progress.steps == [
        PublishStep.CONTAINER_READY,
        PublishStep.PUBLISH_SENT,
        PublishStep.DONE,
    ]


@respx.mock
async def test_resume_expired_recreates_from_scratch(publisher: Publisher) -> None:
    mock_account()
    respx.get(f"{BASE}/OLD").respond(json={"status_code": "EXPIRED"})
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "NEW"})
    respx.get(f"{BASE}/NEW").respond(json={"status_code": "FINISHED"})
    pub = mock_publish()
    progress = Progress()
    await publisher.publish(
        req(), PublishState(step=PublishStep.CONTAINER_CREATED, container_id="OLD"), progress
    )
    assert create.call_count == 1
    assert form(pub) == {"creation_id": ["NEW"]}
    assert progress.states[0] == PublishState()


@respx.mock
async def test_resume_container_error(publisher: Publisher) -> None:
    mock_account()
    respx.get(f"{BASE}/C1").respond(json={"status_code": "ERROR"})
    with pytest.raises(e.MetaContainerError):
        await publisher.publish(
            req(), PublishState(step=PublishStep.CONTAINER_CREATED, container_id="C1")
        )


@respx.mock
async def test_resume_children_created_reuses_children(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "P1"})
    for cid in ("K1", "K2", "P1"):
        respx.get(f"{BASE}/{cid}").respond(json={"status_code": "FINISHED"})
    mock_publish()
    await publisher.publish(
        req(PostFormat.CAROUSEL, (IMG, IMG2)),
        PublishState(step=PublishStep.CHILDREN_CREATED, children_ids=("K1", "K2")),
    )
    assert create.call_count == 1
    assert form(create)["children"] == ["K1,K2"]


@respx.mock
async def test_stories_are_never_reconciled_via_media_list(publisher: Publisher) -> None:
    mock_account()
    recent = respx.get(f"{BASE}/{IG_USER}/media")
    respx.get(f"{BASE}/C1").respond(json={"status_code": "PUBLISHED"})
    with pytest.raises(e.MetaReconcileError):
        await publisher.publish(
            req(PostFormat.STORY, (IMG,)),
            PublishState(step=PublishStep.PUBLISH_SENT, container_id="C1"),
        )
    assert not recent.called


# --- dry-run ------------------------------------------------------------------------------------


@respx.mock
async def test_dry_run_makes_no_writes(publisher: Publisher) -> None:
    mock_account(quota_usage=100, quota_total=100)
    create = respx.post(f"{BASE}/{IG_USER}/media")
    pub = respx.post(f"{BASE}/{IG_USER}/media_publish")
    progress = Progress()
    result = await publisher.publish(
        req(PostFormat.CAROUSEL, (IMG, IMG2), dry_run=True), on_progress=progress
    )
    assert result.dry_run
    assert result.media_id.startswith("dryrun_")
    assert "rimandato" in result.warnings[0]
    assert not create.called
    assert not pub.called
    assert progress.steps[-1] is PublishStep.DONE
    for call in respx.calls:
        assert call.request.method == "GET"


# --- opzioni: tag, collaboratori, reel ------------------------------------------------


@respx.mock
async def test_photo_with_tags_alt_and_collaborators(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    item = MediaItem(MediaKind.IMAGE, IMG.url, (UserTag("mario", 0.25, 0.75),), "Al mare")
    await publisher.publish(req(media=(item,), collaborators=("lucia", "anna")))
    sent = form(create)
    assert json.loads(sent["user_tags"][0]) == [{"username": "mario", "x": 0.25, "y": 0.75}]
    assert sent["alt_text"] == ["Al mare"]
    assert json.loads(sent["collaborators"][0]) == ["lucia", "anna"]


@respx.mock
async def test_carousel_tags_on_children_collaborators_on_parent(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media")
    create.side_effect = [
        httpx.Response(200, json={"id": "K1"}),
        httpx.Response(200, json={"id": "K2"}),
        httpx.Response(200, json={"id": "P1"}),
    ]
    for cid in ("K1", "K2", "P1"):
        respx.get(f"{BASE}/{cid}").respond(json={"status_code": "FINISHED"})
    mock_publish()
    tagged = MediaItem(MediaKind.IMAGE, IMG.url, (UserTag("mario", 0.5, 0.5),), "alt 1")
    video = MediaItem(MediaKind.VIDEO, VID.url, (UserTag("lucia", 0.1, 0.1),))
    await publisher.publish(req(PostFormat.CAROUSEL, (tagged, video), collaborators=("anna",)))
    child1, child2, parent = (form(create, i) for i in range(3))
    assert json.loads(child1["user_tags"][0]) == [{"username": "mario", "x": 0.5, "y": 0.5}]
    assert child1["alt_text"] == ["alt 1"]
    assert "collaborators" not in child1
    # nei video del carosello il tag non ha posizione
    assert json.loads(child2["user_tags"][0]) == [{"username": "lucia"}]
    assert json.loads(parent["collaborators"][0]) == ["anna"]
    assert "user_tags" not in parent


@respx.mock
async def test_reel_options(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    await publisher.publish(
        req(
            PostFormat.REEL,
            (VID,),
            cover_url="https://app.example/media/cover.jpg?sig=x",
            thumb_offset_ms=1500,
            audio_name="Il nostro audio",
            trial_strategy="SS_PERFORMANCE",
            collaborators=("mario",),
        )
    )
    sent = form(create)
    assert sent["cover_url"] == ["https://app.example/media/cover.jpg?sig=x"]
    assert "thumb_offset" not in sent  # con la copertina Meta lo ignorerebbe
    assert sent["audio_name"] == ["Il nostro audio"]
    assert json.loads(sent["trial_params"][0]) == {"graduation_strategy": "SS_PERFORMANCE"}
    assert json.loads(sent["collaborators"][0]) == ["mario"]


@respx.mock
async def test_reel_thumb_offset_without_cover(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    await publisher.publish(req(PostFormat.REEL, (VID,), thumb_offset_ms=2000))
    assert form(create)["thumb_offset"] == ["2000"]


@respx.mock
async def test_story_tags_without_position(publisher: Publisher) -> None:
    mock_account()
    create = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    respx.get(f"{BASE}/C1").respond(json={"status_code": "FINISHED"})
    mock_publish()
    item = MediaItem(MediaKind.IMAGE, IMG.url, (UserTag("mario"),))
    await publisher.publish(req(PostFormat.STORY, (item,), caption=""))
    sent = form(create)
    assert json.loads(sent["user_tags"][0]) == [{"username": "mario"}]
    assert "caption" not in sent


@pytest.mark.parametrize(
    ("fmt", "media", "kw", "match"),
    [
        (PostFormat.STORY, (IMG,), {"collaborators": ("a",)}, "collaboratori"),
        (PostFormat.PHOTO, (IMG,), {"audio_name": "x"}, "Solo per i reel"),
        (
            PostFormat.PHOTO,
            (MediaItem(MediaKind.IMAGE, IMG.url, (UserTag("a"),)),),
            {},
            "tocca la foto",
        ),
    ],
)
def test_check_request_rejects_bad_options(
    fmt: PostFormat, media: tuple[MediaItem, ...], kw: dict[str, object], match: str
) -> None:
    with pytest.raises(e.MetaValidationError, match=match):
        check_request(req(fmt, media, caption="", **kw))


# --- riconciliazione -----------------------------------------------------------------


def _ts(dt: object) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z")  # type: ignore[attr-defined]


@respx.mock
async def test_find_published_picks_closest_to_publish_sent(publisher: Publisher) -> None:
    """Stessa didascalia su più media: vince quello più vicino all'invio (anti-doppio post)."""
    sent = utcnow()
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={
            "data": [
                {
                    "id": "OLD",
                    "permalink": "https://www.instagram.com/p/OLD/",
                    "timestamp": _ts(sent - timedelta(minutes=1, seconds=30)),
                    "caption": "Ciao #rap",
                },
                {
                    "id": "NEW",
                    "permalink": "https://www.instagram.com/p/NEW/",
                    "timestamp": _ts(sent - timedelta(seconds=10)),
                    "caption": "Ciao #rap",
                },
            ]
        }
    )
    state = PublishState(step=PublishStep.PUBLISH_SENT, publish_sent_at=sent)
    found = await publisher._find_published(req(), state)
    assert found is not None
    assert found.id == "NEW"


@respx.mock
async def test_find_published_ignores_other_captions_and_old_media(publisher: Publisher) -> None:
    sent = utcnow()
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={
            "data": [
                {
                    "id": "ALT",
                    "permalink": "https://www.instagram.com/p/ALT/",
                    "timestamp": _ts(sent - timedelta(seconds=5)),
                    "caption": "un'altra didascalia",
                },
                {
                    "id": "VECCHIO",
                    "permalink": "https://www.instagram.com/p/VECCHIO/",
                    "timestamp": _ts(sent - timedelta(minutes=10)),
                    "caption": "Ciao #rap",
                },
            ]
        }
    )
    state = PublishState(step=PublishStep.PUBLISH_SENT, publish_sent_at=sent)
    assert await publisher._find_published(req(), state) is None
