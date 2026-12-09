from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import respx
from PIL import Image

from app.domain.enums import PostFormat, PostStatus
from app.domain.timeutil import utc_to_local, utcnow
from app.services.container import Services
from app.services.importer import Importer, ImportFormatError, parse_records
from tests.integration.conftest import add_account


def importer(sv: Services, *, local: bool = True) -> Importer:
    return Importer(sv.db, sv.posts, sv.media, sv.http, allow_local_paths=local)


def future_local(days: int = 2, hour: int = 18) -> str:
    d = utc_to_local(utcnow() + timedelta(days=days))
    return d.replace(hour=hour, minute=30).strftime("%Y-%m-%d %H:%M")


def make_media(tmp: Path) -> None:
    Image.new("RGB", (1080, 1350), (10, 20, 30)).save(tmp / "a.jpg", "JPEG")
    Image.new("RGB", (1080, 1080), (40, 50, 60)).save(tmp / "b.jpg", "JPEG")


async def test_yaml_plan_and_apply(services: Services, tmp_path: Path) -> None:
    await add_account(services, name="Gruppo", username="gruppo")
    await add_account(services, ig_user_id="2", name="Michele", username="michele")
    make_media(tmp_path)
    content = f"""
timezone: Europe/Rome
posts:
  - account: gruppo
    format: photo
    at: {future_local()}
    caption: "Fuori ora! #rap"
    media: [a.jpg]
  - account: [gruppo, "@michele"]
    format: carousel
    at: {future_local(3)}
    media: [a.jpg, b.jpg]
    dry_run: true
"""
    imp = importer(services)
    plan = await imp.plan(content, "yaml", tmp_path)
    assert plan.ok, [r.errors for r in plan.rows]
    assert [len(r.account_ids) for r in plan.rows] == [1, 2]
    result = await imp.apply(plan)
    assert len(result.created_post_ids) == 3
    post = await services.posts.get(result.created_post_ids[0])
    assert post is not None
    assert post.status is PostStatus.SCHEDULED
    assert utc_to_local(post.scheduled_at).strftime("%H:%M") == "18:30"  # type: ignore[arg-type]
    last = await services.posts.get(result.created_post_ids[-1])
    assert last is not None
    assert last.format is PostFormat.CAROUSEL
    assert last.dry_run


async def test_csv_with_errors_reported_per_row(services: Services, tmp_path: Path) -> None:
    await add_account(services, name="Gruppo", username="gruppo")
    make_media(tmp_path)
    content = (
        "account;format;scheduled_at;caption;media\n"
        f"gruppo;photo;{future_local()};ok;a.jpg\n"
        f"sconosciuto;video;{future_local()};x;a.jpg\n"
        "gruppo;photo;2026-03-29 02:30;x;a.jpg\n"
        "gruppo;reel;2020-01-01 10:00;x;manca.mp4\n"
        "gruppo;photo;;x;\n"
    )
    plan = await importer(services).plan(content, "csv", tmp_path)
    assert not plan.ok
    errors = {r.line: " | ".join(r.errors) for r in plan.rows}
    assert errors[2] == ""
    assert "sconosciuto" in errors[3]
    assert "formato «video»" in errors[3]
    assert "non esiste" in errors[4]
    assert "passato" in errors[5]
    assert "manca.mp4" in errors[5]
    assert "data e ora mancanti" in errors[6]
    assert "nessun media" in errors[6]
    with pytest.raises(ImportFormatError, match="Correggi"):
        await importer(services).apply(plan)


async def test_web_import_only_https(
    services: Services, tmp_path: Path, meta: respx.MockRouter
) -> None:
    await add_account(services, name="Gruppo", username="gruppo")
    make_media(tmp_path)
    meta.get("https://cdn.example/foto.jpg").respond(200, content=(tmp_path / "a.jpg").read_bytes())
    content = f"""posts:
  - {{account: gruppo, format: photo, at: "{future_local()}", media: [a.jpg]}}
  - {{account: gruppo, format: photo, at: "{future_local()}", media: ["http://insecure/x.jpg"]}}
  - {{account: gruppo, format: photo, at: "{future_local()}", media: ["https://cdn.example/foto.jpg"]}}
"""
    plan = await importer(services, local=False).plan(content, "yml")
    assert "solo URL https" in plan.rows[0].errors[0]
    assert "https" in plan.rows[1].errors[0]
    assert plan.rows[2].ok
    plan.rows = plan.rows[2:]
    result = await importer(services, local=False).apply(plan)
    assert len(result.created_post_ids) == 1


async def test_apply_is_all_or_nothing(
    services: Services, tmp_path: Path, meta: respx.MockRouter
) -> None:
    await add_account(services, name="Gruppo", username="gruppo")
    make_media(tmp_path)
    Image.new("RGB", (1080, 1920), (1, 1, 1)).save(tmp_path / "tall.jpg", "JPEG")
    content = f"""posts:
  - {{account: gruppo, format: photo, at: "{future_local()}", media: [a.jpg]}}
  - {{account: gruppo, format: photo, at: "{future_local()}", media: [tall.jpg]}}
"""
    imp = importer(services)
    plan = await imp.plan(content, "yaml", tmp_path)
    assert plan.ok  # le proporzioni si scoprono solo leggendo il file
    with pytest.raises(ImportFormatError, match="troppo verticali"):
        await imp.apply(plan)
    from sqlalchemy import func, select

    from app.db.models import Post

    async with services.db.session() as s:
        assert (await s.execute(select(func.count(Post.id)))).scalar() == 0

    meta.get("https://cdn.example/404.jpg").respond(404)
    plan = await imp.plan(
        f'posts: [{{account: gruppo, format: photo, at: "{future_local()}", media: ["https://cdn.example/404.jpg"]}}]',
        "yaml",
    )
    with pytest.raises(ImportFormatError, match="HTTP 404"):
        await imp.apply(plan)


@pytest.mark.parametrize(
    ("content", "kind", "match"),
    [
        ("posts: [", "yaml", "YAML non valido"),
        ("foo: bar", "yaml", "posts"),
        ("posts: [1, 2]", "yaml", "oggetto"),
        ("nome,data\nx,y\n", "csv", "account"),
        ("x", "txt", "Formato non supportato"),
    ],
)
def test_parse_errors(content: str, kind: str, match: str) -> None:
    with pytest.raises(ImportFormatError, match=match):
        parse_records(content, kind)


def test_parse_list_yaml() -> None:
    rows, tz = parse_records("- {account: a}\n- {account: b}\n", "yaml")
    assert [r["account"] for r in rows] == ["a", "b"]
    assert tz is None


async def test_empty_and_too_many(services: Services) -> None:
    with pytest.raises(ImportFormatError, match="non contiene"):
        await importer(services).plan("posts: []", "yaml")
    rows = "\n".join("  - {account: x}" for _ in range(501))
    with pytest.raises(ImportFormatError, match="Troppe"):
        await importer(services).plan(f"posts:\n{rows}", "yaml")
