from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import structlog

from app.auth.crypto import SecretToken
from app.domain.enums import AccountType
from app.domain.timeutil import utcnow
from app.logs import configure_logging
from app.meta import errors as e
from app.meta.client import InstagramClient, parse_account_type
from tests.meta_fakes import BASE, IG_USER, TOKEN, TOKEN_VALUE, make_client, meta_error


@pytest.fixture
async def client() -> AsyncIterator[InstagramClient]:
    async with httpx.AsyncClient() as http:
        yield make_client(http)


@respx.mock
async def test_profile_uses_bearer_header_not_query(client: InstagramClient) -> None:
    route = respx.get(f"{BASE}/me").respond(
        json={
            "user_id": IG_USER,
            "username": "gruppo",
            "account_type": "Business",
            "id": "app-scoped",
        }
    )
    profile = await client.get_profile(TOKEN)
    assert profile.ig_user_id == IG_USER
    assert profile.account_type is AccountType.BUSINESS
    req = route.calls.last.request
    assert req.headers["authorization"] == f"Bearer {TOKEN_VALUE}"
    assert TOKEN_VALUE not in str(req.url)


@respx.mock
async def test_profile_wrapped_in_data_and_missing_id(client: InstagramClient) -> None:
    respx.get(f"{BASE}/me").respond(
        json={"data": [{"user_id": "42", "username": "x", "account_type": "Media_Creator"}]}
    )
    assert (await client.get_profile(TOKEN)).account_type is AccountType.MEDIA_CREATOR
    respx.get(f"{BASE}/me").respond(json={"username": "x"})
    with pytest.raises(e.MetaError, match="user_id"):
        await client.get_profile(TOKEN)


def test_parse_account_type() -> None:
    assert parse_account_type("business") is AccountType.BUSINESS
    assert parse_account_type(None) is AccountType.UNKNOWN
    assert parse_account_type("PERSONAL") is AccountType.UNKNOWN


@respx.mock
async def test_publishing_limit(client: InstagramClient) -> None:
    respx.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
        json={"data": [{"quota_usage": 49, "config": {"quota_total": 50, "quota_duration": 86400}}]}
    )
    lim = await client.get_publishing_limit(IG_USER, TOKEN)
    assert (lim.quota_usage, lim.quota_total, lim.remaining, lim.exhausted) == (49, 50, 1, False)
    respx.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
        json={"data": [{"quota_usage": 100, "config": {"quota_total": 100}}]}
    )
    lim = await client.get_publishing_limit(IG_USER, TOKEN)
    assert lim.exhausted
    assert lim.remaining == 0


@respx.mock
async def test_create_container_form_encoding(client: InstagramClient) -> None:
    route = respx.post(f"{BASE}/{IG_USER}/media").respond(json={"id": "C1"})
    cid = await client.create_container(
        IG_USER,
        TOKEN,
        {"media_type": "CAROUSEL", "children": ["a", "b"], "share_to_feed": True, "skip": None},
    )
    assert cid == "C1"
    form = parse_qs(route.calls.last.request.content.decode())
    assert form == {"media_type": ["CAROUSEL"], "children": ["a,b"], "share_to_feed": ["true"]}
    respx.post(f"{BASE}/{IG_USER}/media").respond(json={})
    with pytest.raises(e.MetaError, match="container"):
        await client.create_container(IG_USER, TOKEN, {})


@respx.mock
async def test_status_publish_media(client: InstagramClient) -> None:
    respx.get(f"{BASE}/C1").respond(json={"status_code": "IN_PROGRESS", "id": "C1"})
    assert (await client.get_container_status("C1", TOKEN)).status_code == "IN_PROGRESS"
    pub = respx.post(f"{BASE}/{IG_USER}/media_publish").respond(json={"id": "M1"})
    assert await client.publish(IG_USER, TOKEN, "C1") == "M1"
    assert parse_qs(pub.calls.last.request.content.decode()) == {"creation_id": ["C1"]}
    respx.get(f"{BASE}/M1").respond(json={"id": "M1", "permalink": "https://instagram.com/p/x"})
    assert (await client.get_media("M1", TOKEN)).permalink == "https://instagram.com/p/x"
    respx.get(f"{BASE}/{IG_USER}/media").respond(
        json={"data": [{"id": "M1", "caption": "c"}, "junk"]}
    )
    recent = await client.list_recent_media(IG_USER, TOKEN)
    assert [m.id for m in recent] == ["M1"]
    respx.post(f"{BASE}/{IG_USER}/media_publish").respond(json={})
    with pytest.raises(e.MetaError):
        await client.publish(IG_USER, TOKEN, "C1")


@respx.mock
@pytest.mark.parametrize(
    ("status", "body", "cls"),
    [
        (400, meta_error(190, message="Error validating access token"), e.MetaTokenError),
        (
            400,
            meta_error(10, message="Application does not have permission"),
            e.MetaPermissionError,
        ),
        (400, meta_error(4, message="Application request limit reached"), e.MetaRateLimitError),
        (400, meta_error(9004, 2207052), e.MetaMediaFetchError),
        (200, meta_error(100), e.MetaValidationError),  # errore con HTTP 200
        (503, None, e.MetaTransientError),
    ],
)
async def test_error_mapping(
    client: InstagramClient, status: int, body: object, cls: type[e.MetaError]
) -> None:
    respx.post(f"{BASE}/{IG_USER}/media").mock(
        return_value=httpx.Response(status, json=body, headers={"retry-after": "7"})
        if body is not None
        else httpx.Response(status, text="oops")
    )
    with pytest.raises(cls) as err:
        await client.create_container(IG_USER, TOKEN, {"image_url": "https://x/a.jpg"})
    assert err.value.request_id
    assert TOKEN_VALUE not in str(err.value)


@respx.mock
async def test_non_json_success_is_transient(client: InstagramClient) -> None:
    respx.get(f"{BASE}/me").respond(200, text="<html>")
    with pytest.raises(e.MetaTransientError, match="non JSON"):
        await client.get_profile(TOKEN)


@respx.mock
async def test_timeout_and_network_errors_are_transient(client: InstagramClient) -> None:
    respx.get(f"{BASE}/me").mock(side_effect=httpx.ReadTimeout("t"))
    with pytest.raises(e.MetaTransientError, match="Timeout"):
        await client.get_profile(TOKEN)
    respx.get(f"{BASE}/me").mock(side_effect=httpx.ConnectError("c"))
    with pytest.raises(e.MetaTransientError, match="rete"):
        await client.get_profile(TOKEN)


def test_authorize_url(client: InstagramClient) -> None:
    url = client.authorize_url("https://h.example/auth/meta/callback", "STATE123")
    parts = urlsplit(url)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}"
        == "https://www.instagram.com/oauth/authorize"
    )
    q = parse_qs(parts.query)
    assert q["scope"] == [
        "instagram_business_basic,instagram_business_content_publish,"
        "instagram_business_manage_comments,instagram_business_manage_insights"
    ]
    assert q["state"] == ["STATE123"]
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["app123"]


@respx.mock
async def test_oauth_exchange_flow(client: InstagramClient) -> None:
    short = respx.post("https://api.instagram.com/oauth/access_token").respond(
        json={
            "data": [
                {
                    "access_token": "IGAAshorttoken0123456789xyz",
                    "user_id": 42,
                    "permissions": "instagram_business_basic,instagram_business_content_publish",
                }
            ]
        }
    )
    grant = await client.exchange_code("CODE#_", "https://h/cb")
    assert grant.user_id == "42"
    assert grant.permissions == ("instagram_business_basic", "instagram_business_content_publish")
    form = parse_qs(short.calls.last.request.content.decode())
    assert form["code"] == ["CODE"]
    assert form["grant_type"] == ["authorization_code"]
    assert "IGAAshort" not in repr(grant)

    long = respx.get("https://graph.instagram.com/access_token").respond(
        json={
            "access_token": "IGAAlongtoken0123456789xyz",
            "token_type": "bearer",
            "expires_in": 5184000,
        }
    )
    lg = await client.exchange_long_lived(grant.token)
    assert lg.token.reveal() == "IGAAlongtoken0123456789xyz"
    assert lg.expires_at is not None
    assert abs(lg.expires_at - (utcnow() + timedelta(days=60))) < timedelta(minutes=1)
    assert long.calls.last.request.url.params["grant_type"] == "ig_exchange_token"

    respx.get("https://graph.instagram.com/refresh_access_token").respond(
        json={"access_token": "IGAArefreshed0123456789xyz", "expires_in": 5184000}
    )
    rf = await client.refresh_long_lived(SecretToken("IGAAlongtoken0123456789xyz"))
    assert rf.token.reveal() == "IGAArefreshed0123456789xyz"


@respx.mock
async def test_logs_never_contain_token(
    client: InstagramClient, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging("INFO", json=True)
    respx.get(f"{BASE}/me").respond(json={"user_id": IG_USER}, headers={"x-fb-trace-id": "T1"})
    respx.get("https://graph.instagram.com/refresh_access_token").respond(
        json={"access_token": "IGAAnewtoken0123456789abcdef", "expires_in": 10}
    )
    respx.post(f"{BASE}/{IG_USER}/media").respond(
        400, json=meta_error(190, message=f"bad token {TOKEN_VALUE}")
    )
    await client.get_profile(TOKEN)
    await client.refresh_long_lived(TOKEN)
    with pytest.raises(e.MetaTokenError) as err:
        await client.create_container(IG_USER, TOKEN, {})
    assert TOKEN_VALUE not in str(err.value)
    assert TOKEN_VALUE not in err.value.display
    out = capsys.readouterr().out
    assert TOKEN_VALUE not in out
    assert "IGAAnewtoken" not in out
    lines = [json.loads(line) for line in out.strip().splitlines() if line.startswith("{")]
    calls = [line for line in lines if line.get("event") == "meta_call"]
    assert {c["path"] for c in calls} >= {"/v27.0/me", "/refresh_access_token"}
    assert all(c["request_id"] for c in calls)
    structlog.reset_defaults()


# --- opzioni, commenti, statistiche ---------------------------------------------------


def test_form_encodes_tags_and_collaborators_as_json() -> None:
    from app.meta.client import _form

    out = _form(
        {
            "user_tags": [{"username": "a", "x": 0.5, "y": 0.25}],
            "collaborators": ["b", "c"],
            "trial_params": {"graduation_strategy": "MANUAL"},
            "children": ["C1", "C2"],
            "share_to_feed": False,
            "skip": None,
        }
    )
    assert json.loads(out["user_tags"]) == [{"username": "a", "x": 0.5, "y": 0.25}]
    assert json.loads(out["collaborators"]) == ["b", "c"]
    assert json.loads(out["trial_params"]) == {"graduation_strategy": "MANUAL"}
    assert out["children"] == "C1,C2"
    assert out["share_to_feed"] == "false"
    assert "skip" not in out


@respx.mock
async def test_create_comment_and_disable_comments(client: InstagramClient) -> None:
    comment = respx.post(f"{BASE}/M1/comments").respond(json={"id": "K1"})
    toggle = respx.post(f"{BASE}/M1").respond(json={"success": True})
    assert await client.create_comment("M1", TOKEN, "#tag primo") == "K1"
    await client.set_comments_enabled("M1", TOKEN, enabled=False)
    assert parse_qs(comment.calls.last.request.content.decode()) == {"message": ["#tag primo"]}
    assert parse_qs(toggle.calls.last.request.content.decode()) == {"comment_enabled": ["false"]}
    # il token resta nell'header
    assert TOKEN_VALUE not in str(comment.calls.last.request.url)
    assert comment.calls.last.request.headers["authorization"] == f"Bearer {TOKEN_VALUE}"


@respx.mock
async def test_create_comment_without_id_is_an_error(client: InstagramClient) -> None:
    respx.post(f"{BASE}/M1/comments").respond(json={})
    with pytest.raises(e.MetaError):
        await client.create_comment("M1", TOKEN, "x")


@respx.mock
async def test_media_counts_and_insights(client: InstagramClient) -> None:
    respx.get(f"{BASE}/M1").respond(json={"id": "M1", "comments_count": 4})
    route = respx.get(f"{BASE}/M1/insights").respond(
        json={
            "data": [
                {"name": "reach", "period": "lifetime", "values": [{"value": 120}]},
                {"name": "views", "total_value": {"value": 300}},
                {"name": "broken", "values": []},
                {"nope": 1},
            ]
        }
    )
    assert await client.get_media_counts("M1", TOKEN) == {"comments_count": 4}
    got = await client.get_media_insights("M1", TOKEN, ("reach", "views", "broken"))
    assert got == {"reach": 120.0, "views": 300.0}
    assert route.calls.last.request.url.params["metric"] == "reach,views,broken"


FB_BASE = "https://graph.facebook.com/v27.0"


@pytest.fixture
async def fb_client() -> AsyncIterator[InstagramClient]:
    async with httpx.AsyncClient() as http:
        yield InstagramClient(
            http,
            api_version="v27.0",
            app_id="fbapp123",
            app_secret="fbsecret",
            graph_host="https://graph.facebook.com",
            config_id="cfg123",
        )


def test_authorize_url_unified_uses_facebook_dialog(fb_client: InstagramClient) -> None:
    url = fb_client.authorize_url("https://h.example/auth/meta/callback", "STATE123")
    parts = urlsplit(url)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}"
        == "https://www.facebook.com/v27.0/dialog/oauth"
    )
    q = parse_qs(parts.query)
    assert q["client_id"] == ["fbapp123"]
    assert q["config_id"] == ["cfg123"]
    assert q["response_type"] == ["code"]
    assert q["redirect_uri"] == ["https://h.example/auth/meta/callback"]
    assert "instagram_business_content_publish" in q["scope"][0]


@respx.mock
async def test_oauth_exchange_flow_unified(fb_client: InstagramClient) -> None:
    def oauth(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("grant_type") == "authorization_code":
            assert params["client_id"] == "fbapp123"
            assert params["code"] == "CODE"
            return httpx.Response(
                200, json={"access_token": "FBshort123", "token_type": "bearer", "expires_in": 3600}
            )
        if params.get("grant_type") == "fb_exchange_token":
            return httpx.Response(
                200,
                json={"access_token": "FBlong456", "token_type": "bearer", "expires_in": 5184000},
            )
        return httpx.Response(400, json={"error": {"message": "unexpected"}})

    route = respx.get(f"{FB_BASE}/oauth/access_token").mock(side_effect=oauth)
    respx.get(f"{FB_BASE}/debug_token").respond(
        json={
            "data": {
                "granted_scopes": [
                    "instagram_business_basic",
                    "instagram_business_content_publish",
                ]
            }
        }
    )
    grant = await fb_client.exchange_code("CODE", "https://h/cb")
    assert grant.token.reveal() == "FBshort123"
    assert grant.permissions == ("instagram_business_basic", "instagram_business_content_publish")
    assert grant.expires_at is not None
    assert grant.expires_at > utcnow() + timedelta(minutes=30)
    assert "FBshort123" not in str(route.calls[0].request.url)

    lg = await fb_client.exchange_long_lived(grant.token)
    assert lg.token.reveal() == "FBlong456"
    assert abs(lg.expires_at - (utcnow() + timedelta(days=60))) < timedelta(minutes=1)

    # refresh su Facebook = ri-scambio del token (non esiste ig_refresh_token)
    rf = await fb_client.refresh_long_lived(grant.token)
    assert rf.token.reveal() == "FBlong456"
    assert route.calls[-1].request.url.params["grant_type"] == "fb_exchange_token"


@respx.mock
async def test_assigned_profiles_unified(fb_client: InstagramClient) -> None:
    respx.get(f"{FB_BASE}/me/assigned_instagram_accounts").respond(
        json={"data": [{"id": "111"}, {"id": "222"}]}
    )
    respx.get(f"{FB_BASE}/111").respond(
        json={"id": "111", "username": "uno", "account_type": "BUSINESS"}
    )
    respx.get(f"{FB_BASE}/222").respond(
        json={"id": "222", "username": "due", "account_type": "CREATOR"}
    )
    profiles = await fb_client.get_assigned_profiles(TOKEN)
    assert [p.ig_user_id for p in profiles] == ["111", "222"]
    assert profiles[0].username == "uno"
    assert profiles[0].account_type is AccountType.BUSINESS
    assert profiles[1].account_type is AccountType.CREATOR
