from __future__ import annotations

import pytest

from app.domain.enums import MediaKind, PostFormat
from app.meta.options import (
    ItemOptions,
    PostOptions,
    UserTag,
    check_options,
    item_params,
    parse_usernames,
    tags_from_json,
    valid_username,
)

IMG = MediaKind.IMAGE
VID = MediaKind.VIDEO


def test_parse_usernames_dedup_and_separators() -> None:
    assert parse_usernames("@Mario, lucia  @mario;anna\n") == ["Mario", "lucia", "anna"]
    assert parse_usernames(["@a", " b ", ""]) == ["a", "b"]
    assert parse_usernames("") == []


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("mario.rossi_92", True),
        ("a" * 30, True),
        ("a" * 31, False),
        ("mario rossi", False),
        (".mario", False),
        ("ma..rio", False),
        ("mario!", False),
        ("", False),
    ],
)
def test_valid_username(name: str, ok: bool) -> None:
    assert valid_username(name) is ok


def test_tags_from_json_skips_garbage() -> None:
    raw = [{"username": "@a", "x": 0.2, "y": 0.3}, {"username": ""}, "x", {"username": "b"}]
    assert tags_from_json(raw) == [UserTag("a", 0.2, 0.3), UserTag("b")]
    assert tags_from_json("nope") == []


def test_clean_options_pass() -> None:
    items = [ItemOptions(IMG, (UserTag("mario", 0.5, 0.5),), "Due persone al mare")]
    opts = PostOptions(collaborators=("lucia",), first_comment="#estate", comments_disabled=True)
    assert check_options(PostFormat.PHOTO, items, opts) == []


def test_feed_image_tag_needs_position_story_does_not() -> None:
    items = [ItemOptions(IMG, (UserTag("mario"),))]
    assert any("tocca la foto" in p for p in check_options(PostFormat.PHOTO, items, PostOptions()))
    assert check_options(PostFormat.STORY, items, PostOptions()) == []
    # video: solo username
    assert check_options(PostFormat.REEL, [ItemOptions(VID, (UserTag("m"),))], PostOptions()) == []


def test_tag_problems() -> None:
    tags = (
        UserTag("a", 0.1, 0.1),
        UserTag("A", 0.2, 0.2),
        UserTag("b c", 0.3, 0.3),
        UserTag("d", 1.5, 0),
    )
    problems = check_options(
        PostFormat.CAROUSEL, [ItemOptions(IMG, tags), ItemOptions(IMG)], PostOptions()
    )
    text = " | ".join(problems)
    assert "Elemento 1: @A è taggato due volte" in text
    assert "username non valido" in text
    assert "fuori dalla foto" in text
    many = tuple(UserTag(f"u{i}", 0.5, 0.5) for i in range(21))
    assert (
        "massimo 20" in check_options(PostFormat.PHOTO, [ItemOptions(IMG, many)], PostOptions())[0]
    )


def test_alt_text_rules() -> None:
    assert check_options(PostFormat.REEL, [ItemOptions(VID, alt_text="x")], PostOptions())
    assert check_options(PostFormat.STORY, [ItemOptions(IMG, alt_text="x")], PostOptions())
    long = [ItemOptions(IMG, alt_text="x" * 1001)]
    assert "troppo lungo" in check_options(PostFormat.PHOTO, long, PostOptions())[0]


def test_collaborators_rules() -> None:
    img = [ItemOptions(IMG)]
    assert "storie" in check_options(PostFormat.STORY, img, PostOptions(collaborators=("a",)))[0]
    four = PostOptions(collaborators=("a", "b", "c", "d"))
    assert "Massimo 3" in check_options(PostFormat.PHOTO, img, four)[0]
    bad = PostOptions(collaborators=("ok", "no way"))
    assert "non valido" in check_options(PostFormat.PHOTO, img, bad)[0]


def test_comment_rules() -> None:
    img = [ItemOptions(IMG)]
    assert check_options(PostFormat.STORY, img, PostOptions(first_comment="ciao"))
    assert check_options(PostFormat.STORY, img, PostOptions(comments_disabled=True))
    assert check_options(PostFormat.PHOTO, img, PostOptions(first_comment="x" * 2201))


def test_reel_only_options() -> None:
    img = [ItemOptions(IMG)]
    opts = PostOptions(has_cover=True, audio_name="a", trial_strategy="MANUAL", thumb_offset_ms=0)
    [problem] = check_options(PostFormat.PHOTO, img, opts)
    assert problem.startswith("Solo per i reel: copertina")
    vid = [ItemOptions(VID)]
    assert check_options(PostFormat.REEL, vid, opts) == []
    assert check_options(PostFormat.REEL, vid, PostOptions(thumb_offset_ms=-1))
    over = check_options(
        PostFormat.REEL, vid, PostOptions(thumb_offset_ms=31_000), video_duration_s=30
    )
    assert "oltre la fine" in over[0]
    assert check_options(PostFormat.REEL, vid, PostOptions(trial_strategy="BOH"))
    assert check_options(PostFormat.REEL, vid, PostOptions(audio_name="x" * 201))


def test_item_params() -> None:
    tags = (UserTag("a", 0.12345, 0.5), UserTag("b"))
    assert item_params(PostFormat.PHOTO, IMG, tags, "alt") == {
        "user_tags": [{"username": "a", "x": 0.1235, "y": 0.5}, {"username": "b"}],
        "alt_text": "alt",
    }
    # video: niente posizione né alt text
    assert item_params(PostFormat.REEL, VID, tags, "alt") == {
        "user_tags": [{"username": "a"}, {"username": "b"}]
    }
    # storia con foto: posizione sì, alt text no
    assert item_params(PostFormat.STORY, IMG, tags[:1], "alt") == {
        "user_tags": [{"username": "a", "x": 0.1235, "y": 0.5}]
    }
    assert item_params(PostFormat.PHOTO, IMG, (), "") == {}
