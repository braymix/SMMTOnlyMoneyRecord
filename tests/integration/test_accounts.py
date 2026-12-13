from __future__ import annotations

from datetime import timedelta

import pytest
import respx
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.auth.crypto import TokenCipher
from app.db.models import Account, Event
from app.domain.enums import AccountStatus, AccountType
from app.domain.timeutil import utcnow
from app.services.accounts import AccountError, find_account
from app.services.container import Services
from tests.integration.conftest import add_account
from tests.meta_fakes import BASE, IG_USER, TOKEN_VALUE, meta_error

SHORT = "https://api.instagram.com/oauth/access_token"
LONG = "https://graph.instagram.com/access_token"
REFRESH = "https://graph.instagram.com/refresh_access_token"
PERMS = "instagram_business_basic,instagram_business_content_publish"


def mock_oauth(
    meta: respx.MockRouter, *, perms: str = PERMS, account_type: str = "BUSINESS"
) -> None:
    meta.post(SHORT).respond(
        json={
            "data": [
                {
                    "access_token": "IGAAshort0123456789abcdef",
                    "user_id": IG_USER,
                    "permissions": perms,
                }
            ]
        }
    )
    meta.get(LONG).respond(
        json={
            "access_token": "IGAAlonglived0123456789abcdef",
            "token_type": "bearer",
            "expires_in": 5184000,
        }
    )
    meta.get(f"{BASE}/me").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": account_type}
    )


async def _account(sv: Services, account_id: int) -> Account:
    async with sv.db.session() as s:
        acc = await s.get(Account, account_id)
        assert acc is not None
        return acc


async def test_connect_creates_then_updates(services: Services, meta: respx.MockRouter) -> None:
    mock_oauth(meta)
    acc = (
        await services.accounts.connect_from_code(
            "CODE", "https://test.example.org/auth/meta/callback"
        )
    )[0]
    stored = await _account(services, acc.id)
    assert stored.username == "gruppo"
    assert stored.account_type is AccountType.BUSINESS
    assert "IGAAlonglived" not in stored.token_encrypted
    assert services.accounts.token_of(stored).reveal() == "IGAAlonglived0123456789abcdef"
    assert stored.token_expires_at is not None
    assert stored.token_expires_at > utcnow() + timedelta(days=59)
    assert stored.timezone == "Europe/Rome"
    again = (
        await services.accounts.connect_from_code(
            "CODE2", "https://test.example.org/auth/meta/callback"
        )
    )[0]
    assert again.id == acc.id
    async with services.db.session() as s:
        assert len((await s.execute(select(Account))).scalars().all()) == 1
        messages = [e.message for e in (await s.execute(select(Event))).scalars()]
    assert "Account @gruppo collegato" in messages
    assert "Account @gruppo ricollegato" in messages


async def test_connect_rejects_missing_scopes_and_personal(
    services: Services, meta: respx.MockRouter
) -> None:
    mock_oauth(meta, perms="instagram_business_basic")
    with pytest.raises(AccountError, match="instagram_business_content_publish"):
        await services.accounts.connect_from_code("C", "https://x/cb")
    meta.post(SHORT).respond(
        json={"access_token": "IGAAshort0123456789abcdef", "user_id": IG_USER, "permissions": PERMS}
    )
    meta.get(f"{BASE}/me").respond(
        json={"user_id": IG_USER, "username": "privato", "account_type": "PERSONAL"}
    )
    with pytest.raises(AccountError, match="Business/Creator"):
        await services.accounts.connect_from_code("C", "https://x/cb")


async def test_verify_ok_and_token_error(services: Services, meta: respx.MockRouter) -> None:
    acc = await add_account(services, status=AccountStatus.NEEDS_REAUTH)
    meta.get(f"{BASE}/{IG_USER}").respond(
        json={"user_id": IG_USER, "username": "gruppo", "account_type": "BUSINESS"}
    )
    meta.get(f"{BASE}/{IG_USER}/content_publishing_limit").respond(
        json={"data": [{"quota_usage": 3, "config": {"quota_total": 50}}]}
    )
    check = await services.accounts.verify(acc.id)
    assert check.ok
    assert check.limit is not None
    assert check.limit.remaining == 47
    assert (await _account(services, acc.id)).status is AccountStatus.ACTIVE

    meta.get(f"{BASE}/{IG_USER}").respond(400, json=meta_error(190))
    check = await services.accounts.verify(acc.id)
    assert not check.ok
    assert (await _account(services, acc.id)).status is AccountStatus.NEEDS_REAUTH
    assert any("ricollega" in n.title for n in services.notifier.sent)  # type: ignore[attr-defined]


async def test_verify_wrong_owner_and_meta_error(
    services: Services, meta: respx.MockRouter
) -> None:
    acc = await add_account(services)
    meta.get(f"{BASE}/{IG_USER}").respond(json={"user_id": "other"})
    check = await services.accounts.verify(acc.id)
    assert not check.ok
    assert "altro account" in check.message
    meta.get(f"{BASE}/{IG_USER}").respond(500, json=meta_error(2))
    assert not (await services.accounts.verify(acc.id)).ok
    assert (await _account(services, acc.id)).status is AccountStatus.ACTIVE


async def test_refresh_expiring(services: Services, meta: respx.MockRouter) -> None:
    due = await add_account(
        services,
        ig_user_id="1",
        name="due",
        username="due",
        expires_in_days=5,
        refreshed_days_ago=55,
    )
    fresh = await add_account(
        services,
        ig_user_id="2",
        name="fresca",
        username="fresca",
        expires_in_days=5,
        refreshed_days_ago=0.5,
    )
    far = await add_account(
        services, ig_user_id="3", name="lontana", username="lontana", expires_in_days=40
    )
    expired = await add_account(
        services,
        ig_user_id="4",
        name="scaduta",
        username="scaduta",
        expires_in_days=-1,
        refreshed_days_ago=61,
    )
    route = meta.get(REFRESH).respond(
        json={"access_token": "IGAArefreshed0123456789abcdef", "expires_in": 5184000}
    )
    report = await services.accounts.refresh_expiring()
    assert (report.refreshed, report.skipped, report.failed) == (1, 1, 1)
    assert route.call_count == 1
    refreshed = await _account(services, due.id)
    assert services.accounts.token_of(refreshed).reveal() == "IGAArefreshed0123456789abcdef"
    assert refreshed.token_expires_at is not None
    assert refreshed.token_expires_at > utcnow() + timedelta(days=59)
    assert (await _account(services, fresh.id)).token_last4 == TOKEN_VALUE[-4:]
    assert (await _account(services, far.id)).token_last4 == TOKEN_VALUE[-4:]
    assert (await _account(services, expired.id)).status is AccountStatus.NEEDS_REAUTH


async def test_refresh_errors(services: Services, meta: respx.MockRouter) -> None:
    acc = await add_account(services, expires_in_days=3, refreshed_days_ago=57)
    meta.get(REFRESH).respond(500, json=meta_error(2))
    report = await services.accounts.refresh_expiring()
    assert report.failed == 1
    assert (await _account(services, acc.id)).status is AccountStatus.ACTIVE  # si riproverà
    meta.get(REFRESH).respond(400, json=meta_error(190))
    await services.accounts.refresh_expiring()
    assert (await _account(services, acc.id)).status is AccountStatus.NEEDS_REAUTH


async def test_rotate_encryption(services: Services) -> None:
    acc = await add_account(services)
    old_key = services.settings.fernet_keys[0]
    new_key = Fernet.generate_key().decode()
    services.accounts._cipher = TokenCipher([new_key, old_key])
    assert await services.accounts.rotate_encryption() == 1
    stored = await _account(services, acc.id)
    assert TokenCipher([new_key]).decrypt(stored.token_encrypted).reveal() == TOKEN_VALUE


async def test_find_account(services: Services) -> None:
    await add_account(services, name="Gruppo Rap", username="gruppo_rap")
    async with services.db.session() as s:
        for ref in ("gruppo rap", "@gruppo_rap", "GRUPPO_RAP", IG_USER):
            assert (await find_account(s, ref)) is not None
        assert await find_account(s, "nessuno") is None


FBB = "https://graph.facebook.com/v27.0"


async def test_connect_unified_saves_all_assigned(
    services: Services, meta: respx.MockRouter
) -> None:
    import httpx

    from app.meta.client import InstagramClient

    fb = InstagramClient(
        httpx.AsyncClient(),
        api_version="v27.0",
        app_id="fbapp",
        app_secret="fbsec",
        graph_host="https://graph.facebook.com",
        config_id="cfg1",
    )
    services.accounts._client = fb

    def oauth(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        if p.get("grant_type") == "authorization_code":
            return httpx.Response(200, json={"access_token": "FBshort", "expires_in": 3600})
        return httpx.Response(200, json={"access_token": "FBlong", "expires_in": 5184000})

    meta.get(f"{FBB}/oauth/access_token").mock(side_effect=oauth)
    meta.get(f"{FBB}/debug_token").respond(
        json={
            "data": {
                "granted_scopes": [
                    "instagram_business_basic",
                    "instagram_business_content_publish",
                ]
            }
        }
    )
    meta.get(f"{FBB}/me/assigned_instagram_accounts").respond(
        json={"data": [{"id": "111"}, {"id": "222"}]}
    )
    meta.get(f"{FBB}/111").respond(
        json={"id": "111", "username": "uno", "account_type": "BUSINESS"}
    )
    meta.get(f"{FBB}/222").respond(json={"id": "222", "username": "due", "account_type": "CREATOR"})
    accs = await services.accounts.connect_from_code("CODE", "https://x/cb")
    assert [a.username for a in accs] == ["uno", "due"]
    async with services.db.session() as s:
        rows = (await s.execute(select(Account))).scalars().all()
    assert {a.ig_user_id for a in rows} == {"111", "222"}
    for a in rows:
        assert services.accounts.token_of(a).reveal() == "FBlong"
