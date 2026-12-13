from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from app.domain.enums import AccountStatus, PostFormat, PostStatus, PublishStep
from app.services.container import Services
from app.services.posts import Mode, PostError, PostInput
from tests.integration.conftest import Clock, add_account, add_image, add_video


async def test_caption_limits_rejected_at_create(
    services: Services, tmp_path: Path, clock: Clock
) -> None:
    """Didascalia >2200 caratteri o >30 hashtag: errore subito, non a publish-time."""
    acc = await add_account(services)
    img = await add_image(services, tmp_path)
    when = clock.now + timedelta(days=1)
    base = {
        "account_ids": [acc.id],
        "format": PostFormat.PHOTO,
        "media_ids": [img.id],
        "scheduled_at": when,
    }
    with pytest.raises(PostError, match="troppo lunga"):
        await services.posts.create(PostInput(**base, caption="x" * 2201))  # type: ignore[arg-type]
    with pytest.raises(PostError, match="Troppi hashtag"):
        await services.posts.create(
            PostInput(**base, caption=" ".join(["#tag"] * 31))  # type: ignore[arg-type]
        )


async def test_create_multi_account_batch(services: Services, tmp_path: Path, clock: Clock) -> None:
    a1 = await add_account(services)
    a2 = await add_account(services, ig_user_id="2", name="Pagina", username="pagina")
    img = await add_image(services, tmp_path)
    when = clock.now + timedelta(days=1)
    posts = await services.posts.create(
        PostInput(
            account_ids=[a1.id, a2.id, a1.id],
            format=PostFormat.PHOTO,
            media_ids=[img.id],
            caption="ciao",
            scheduled_at=when,
        )
    )
    assert len(posts) == 2
    assert len({p.batch_id for p in posts}) == 1
    assert all(p.status is PostStatus.SCHEDULED and p.scheduled_at == when for p in posts)


@pytest.mark.parametrize(
    ("fmt", "media", "when_h", "mode", "match"),
    [
        (PostFormat.CAROUSEL, "one_image", 1, Mode.SCHEDULE, "da 2 a 10"),
        (PostFormat.PHOTO, "tall_image", 1, Mode.SCHEDULE, "troppo verticali"),
        (PostFormat.REEL, "one_image", 1, Mode.SCHEDULE, "Reel richiede un video"),
        (PostFormat.PHOTO, "one_image", -1, Mode.SCHEDULE, "nel passato"),
        (PostFormat.PHOTO, "one_image", None, Mode.SCHEDULE, "data e ora"),
        (PostFormat.PHOTO, "dup", 1, Mode.SCHEDULE, "due volte"),
        (PostFormat.PHOTO, "none", 1, Mode.SCHEDULE, "almeno un file"),
        (PostFormat.CAROUSEL, "with_vertical_video", 1, Mode.SCHEDULE, "Proporzioni 9:16"),
    ],
)
async def test_validation_errors(
    services: Services,
    tmp_path: Path,
    clock: Clock,
    fmt: PostFormat,
    media: str,
    when_h: int | None,
    mode: Mode,
    match: str,
) -> None:
    acc = await add_account(services)
    img = await add_image(services, tmp_path)
    tall = await add_image(
        services, tmp_path, size=(1080, 1920), name="tall.jpg", color=(90, 200, 90)
    )
    vid = await add_video(services, tmp_path)
    ids = {
        "one_image": [img.id],
        "tall_image": [tall.id],
        "dup": [img.id, img.id],
        "none": [],
        "with_vertical_video": [img.id, vid.id],
    }[media]
    when = clock.now + timedelta(hours=when_h) if when_h is not None else None
    with pytest.raises(PostError, match=match):
        await services.posts.create(
            PostInput(account_ids=[acc.id], format=fmt, media_ids=ids, scheduled_at=when, mode=mode)
        )


async def test_account_problems(services: Services, tmp_path: Path) -> None:
    img = await add_image(services, tmp_path)
    disabled = await add_account(services, status=AccountStatus.DISABLED)
    with pytest.raises(PostError) as err:
        await services.posts.create(
            PostInput(
                account_ids=[disabled.id, 999],
                format=PostFormat.PHOTO,
                media_ids=[img.id, 12345],
                mode=Mode.NOW,
            )
        )
    text = str(err.value)
    assert "disattivato" in text
    assert "999 inesistente" in text
    assert "Media 12345" in text
    reauth = await add_account(
        services, ig_user_id="9", name="r", username="r", status=AccountStatus.NEEDS_REAUTH
    )
    data = PostInput(
        account_ids=[reauth.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.DRAFT
    )
    await services.posts.create(data)
    assert any("ricollegato" in w for w in data.warnings)
    with pytest.raises(PostError, match="almeno un account"):
        await services.posts.create(
            PostInput(account_ids=[], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.NOW)
        )


async def test_story_and_reel_warnings(services: Services, tmp_path: Path) -> None:
    acc = await add_account(services)
    square_video = await add_video(services, tmp_path, width=1080, height=1080)
    data = PostInput(
        account_ids=[acc.id], format=PostFormat.REEL, media_ids=[square_video.id], mode=Mode.NOW
    )
    await services.posts.create(data)
    assert any("9:16" in w for w in data.warnings)


async def test_update_cancel_retry_publish_now(
    services: Services, tmp_path: Path, clock: Clock
) -> None:
    acc = await add_account(services)
    img = await add_image(services, tmp_path)
    img2 = await add_image(services, tmp_path, name="b.jpg", color=(30, 30, 200))
    [post] = await services.posts.create(
        PostInput(
            account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.DRAFT
        )
    )
    assert post.status is PostStatus.DRAFT

    when = clock.now + timedelta(hours=3)
    updated = await services.posts.update(
        post.id,
        PostInput(
            account_ids=[],
            format=PostFormat.CAROUSEL,
            media_ids=[img2.id, img.id],
            caption="nuova",
            scheduled_at=when,
        ),
    )
    assert updated.status is PostStatus.SCHEDULED
    assert [link.media_asset_id for link in updated.media_links] == [img2.id, img.id]
    assert updated.caption == "nuova"

    now_post = await services.posts.publish_now(post.id)
    assert now_post.scheduled_at == clock.now

    cancelled = await services.posts.cancel(post.id)
    assert cancelled.status is PostStatus.CANCELLED
    with pytest.raises(PostError, match="non è modificabile"):
        await services.posts.update(
            post.id,
            PostInput(account_ids=[], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.NOW),
        )
    with pytest.raises(PostError, match="non si può annullare"):
        await services.posts.cancel(post.id)
    with pytest.raises(PostError, match="transizione"):
        await services.posts.retry(post.id)
    with pytest.raises(PostError, match="non si può pubblicare"):
        await services.posts.publish_now(post.id)
    with pytest.raises(PostError, match="inesistente"):
        await services.posts.cancel(424242)


async def test_retry_resets_publish_state(services: Services, tmp_path: Path) -> None:
    acc = await add_account(services)
    img = await add_image(services, tmp_path)
    [post] = await services.posts.create(
        PostInput(account_ids=[acc.id], format=PostFormat.PHOTO, media_ids=[img.id], mode=Mode.NOW)
    )
    async with services.db.session() as s:
        p = await s.get(type(post), post.id)
        assert p is not None
        p.status = PostStatus.FAILED
        p.attempts = 5
        p.container_id = "OLD"
        p.publish_step = PublishStep.PUBLISH_SENT
        p.last_error_message = "boom"
        await s.commit()
    retried = await services.posts.retry(post.id)
    assert retried.status is PostStatus.SCHEDULED
    assert (
        retried.attempts,
        retried.container_id,
        retried.publish_step,
        retried.last_error_message,
    ) == (0, None, PublishStep.NONE, None)
    assert (await services.posts.get(post.id)) is not None
    assert (await services.posts.get(999)) is None
