"""Client dell'API Instagram (Instagram API con Instagram Login).

- Il token viaggia nell'header `Authorization: Bearer`, mai nella query string delle chiamate
  Graph. Fanno eccezione gli endpoint OAuth di scambio/refresh, che Meta vuole in query
  o nel form: lì l'URL non viene mai loggato.
- Ogni richiesta ha un `request_id` e viene loggata senza query string né corpo.
- Le risposte d'errore diventano eccezioni tipizzate (`app.meta.errors`).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from app.auth.crypto import SecretToken
from app.domain.enums import AccountType
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.meta.errors import MetaError, MetaTransientError, classify_error

log = get_logger("meta")

GRAPH_IG_HOST = "https://graph.instagram.com"
OAUTH_AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
OAUTH_TOKEN_URL = "https://api.instagram.com/oauth/access_token"  # noqa: S105 - è un URL
# Accesso unificato (Facebook Login for Business): il dialog OAuth è quello di
# Facebook con client_id = App ID e config_id = ID configurazione Instagram.
FB_DIALOG_URL = "https://www.facebook.com"

PUBLISH_SCOPES = ("instagram_business_basic", "instagram_business_content_publish")
# Facoltativi: servono per primo commento / commenti disattivati e per le statistiche.
COMMENTS_SCOPE = "instagram_business_manage_comments"
INSIGHTS_SCOPE = "instagram_business_manage_insights"
OPTIONAL_SCOPES = (COMMENTS_SCOPE, INSIGHTS_SCOPE)
REQUESTED_SCOPES = PUBLISH_SCOPES + OPTIONAL_SCOPES


class ContainerStatus:
    EXPIRED = "EXPIRED"
    ERROR = "ERROR"
    FINISHED = "FINISHED"
    IN_PROGRESS = "IN_PROGRESS"
    PUBLISHED = "PUBLISHED"


@dataclass(frozen=True, slots=True)
class Profile:
    ig_user_id: str
    username: str
    account_type: AccountType
    name: str = ""


@dataclass(frozen=True, slots=True)
class PublishingLimit:
    quota_usage: int
    quota_total: int
    quota_duration_s: int

    @property
    def remaining(self) -> int:
        return max(self.quota_total - self.quota_usage, 0)

    @property
    def exhausted(self) -> bool:
        return self.quota_usage >= self.quota_total


@dataclass(frozen=True, slots=True)
class ContainerState:
    status_code: str
    status: str | None = None


@dataclass(frozen=True, slots=True)
class MediaInfo:
    id: str
    permalink: str | None = None
    timestamp: str | None = None
    caption: str | None = None


@dataclass(frozen=True, slots=True)
class TokenGrant:
    token: SecretToken
    expires_at: datetime | None
    user_id: str | None = None
    permissions: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return f"TokenGrant(user_id={self.user_id!r}, expires_at={self.expires_at!r})"


def parse_account_type(raw: str | None) -> AccountType:
    value = (raw or "").upper()
    for t in AccountType:
        if t.value == value:
            return t
    return AccountType.UNKNOWN


class InstagramClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_version: str,
        app_id: str = "",
        app_secret: str = "",
        graph_host: str = GRAPH_IG_HOST,
        config_id: str = "",
    ) -> None:
        self._http = http
        self._api_version = api_version
        self._base = f"{graph_host.rstrip('/')}/{api_version}"
        self._graph_host = graph_host.rstrip("/")
        self._app_id = app_id
        self._app_secret = app_secret
        self._config_id = config_id

    @property
    def unified(self) -> bool:
        """True con accesso unificato (config_id presente): dialog Facebook + graph.facebook.com."""
        return bool(self._config_id)

    # --- trasporto -----------------------------------------------------------

    async def _request(
        self,
        method: str,
        url: str,
        *,
        token: SecretToken | None = None,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        log_path: str | None = None,
    ) -> Any:
        request_id = str(uuid.uuid4())
        headers = {"X-Request-Id": request_id}
        if token is not None:
            headers["Authorization"] = f"Bearer {token.reveal()}"
        path_for_log = log_path or httpx.URL(url).path
        started = time.monotonic()
        try:
            resp = await self._http.request(method, url, params=params, data=data, headers=headers)
        except httpx.TimeoutException as exc:
            log.warning("meta_timeout", request_id=request_id, method=method, path=path_for_log)
            raise MetaTransientError(
                f"Timeout verso Meta ({type(exc).__name__})", request_id=request_id
            ) from None
        except httpx.HTTPError as exc:
            log.warning(
                "meta_network_error", request_id=request_id, method=method, path=path_for_log
            )
            raise MetaTransientError(
                f"Errore di rete verso Meta ({type(exc).__name__})", request_id=request_id
            ) from None
        duration_ms = int((time.monotonic() - started) * 1000)
        log.info(
            "meta_call",
            request_id=request_id,
            method=method,
            path=path_for_log,
            status=resp.status_code,
            duration_ms=duration_ms,
            fbtrace_id=resp.headers.get("x-fb-trace-id"),
            app_usage=resp.headers.get("x-app-usage"),
            buc_usage=resp.headers.get("x-business-use-case-usage"),
        )
        try:
            body: Any = resp.json()
        except ValueError:
            body = None
        if resp.is_error or (isinstance(body, dict) and "error" in body):
            raise classify_error(
                resp.status_code,
                body,
                request_id=request_id,
                retry_after_s=_retry_after(resp),
            )
        if body is None:
            raise MetaTransientError(
                f"Risposta non JSON da Meta (HTTP {resp.status_code})",
                http_status=resp.status_code,
                request_id=request_id,
            )
        return body

    def _url(self, path: str) -> str:
        return f"{self._base}/{path.lstrip('/')}"

    # --- account -------------------------------------------------------------

    async def get_profile(self, token: SecretToken, ig_user_id: str | None = None) -> Profile:
        # Senza id: /me (login Instagram classico). Con id: /{ig-user-id}, che su
        # graph.facebook.com (accesso unificato) è l'unico modo per leggere il profilo IG.
        # Su graph.facebook.com il campo account_type non esiste (errore #100): in modo
        # unificato chiediamo solo id,username,name.
        path = ig_user_id or "me"
        if ig_user_id is None:
            fields = "user_id,username,account_type,name"
        elif self.unified:
            fields = "id,username,name"
        else:
            fields = "id,username,account_type,name"
        body = await self._request(
            "GET",
            self._url(path),
            token=token,
            params={"fields": fields},
        )
        data = _unwrap(body)
        user_id = str(data.get("user_id") or data.get("id") or "")
        if not user_id:
            raise MetaError(f"Risposta /{path} senza user_id")
        return Profile(
            ig_user_id=user_id,
            username=str(data.get("username", "")),
            account_type=parse_account_type(data.get("account_type")),
            name=str(data.get("name", "")),
        )

    async def get_assigned_profiles(self, token: SecretToken) -> list[Profile]:
        """Accesso unificato: account Instagram assegnati all'utente Facebook loggato."""
        body = await self._request(
            "GET",
            self._url("me/assigned_instagram_accounts"),
            token=token,
            params={"fields": "id"},
        )
        items = body.get("data") if isinstance(body, dict) else None
        profiles: list[Profile] = []
        for item in items or []:
            if isinstance(item, dict) and item.get("id"):
                profiles.append(await self.get_profile(token, ig_user_id=str(item["id"])))
        return profiles

    async def get_publishing_limit(self, ig_user_id: str, token: SecretToken) -> PublishingLimit:
        body = await self._request(
            "GET",
            self._url(f"{ig_user_id}/content_publishing_limit"),
            token=token,
            params={"fields": "quota_usage,config"},
        )
        data = _unwrap(body)
        config = data.get("config") or {}
        return PublishingLimit(
            quota_usage=int(data.get("quota_usage", 0)),
            quota_total=int(config.get("quota_total", 50)),
            quota_duration_s=int(config.get("quota_duration", 86400)),
        )

    # --- pubblicazione -------------------------------------------------------

    async def create_container(
        self, ig_user_id: str, token: SecretToken, params: Mapping[str, Any]
    ) -> str:
        body = await self._request(
            "POST", self._url(f"{ig_user_id}/media"), token=token, data=_form(params)
        )
        container_id = str(_unwrap(body).get("id") or "")
        if not container_id:
            raise MetaError("Meta non ha restituito l'id del container")
        return container_id

    async def get_container_status(self, container_id: str, token: SecretToken) -> ContainerState:
        body = await self._request(
            "GET",
            self._url(container_id),
            token=token,
            params={"fields": "status_code,status"},
        )
        data = _unwrap(body)
        return ContainerState(
            status_code=str(data.get("status_code") or ""), status=data.get("status")
        )

    async def publish(self, ig_user_id: str, token: SecretToken, creation_id: str) -> str:
        body = await self._request(
            "POST",
            self._url(f"{ig_user_id}/media_publish"),
            token=token,
            data={"creation_id": creation_id},
        )
        media_id = str(_unwrap(body).get("id") or "")
        if not media_id:
            raise MetaError("Meta non ha restituito l'id del media pubblicato")
        return media_id

    # --- dopo la pubblicazione (permesso instagram_business_manage_comments) ----

    async def create_comment(self, media_id: str, token: SecretToken, message: str) -> str:
        body = await self._request(
            "POST", self._url(f"{media_id}/comments"), token=token, data={"message": message}
        )
        comment_id = str(_unwrap(body).get("id") or "")
        if not comment_id:
            raise MetaError("Meta non ha restituito l'id del commento")
        return comment_id

    async def set_comments_enabled(self, media_id: str, token: SecretToken, enabled: bool) -> None:
        await self._request(
            "POST",
            self._url(media_id),
            token=token,
            data={"comment_enabled": "true" if enabled else "false"},
        )

    # --- statistiche (permesso instagram_business_manage_insights) ------------

    async def get_media_counts(self, media_id: str, token: SecretToken) -> dict[str, int]:
        """like_count / comments_count (like_count manca se il proprietario li nasconde)."""
        body = await self._request(
            "GET", self._url(media_id), token=token, params={"fields": "like_count,comments_count"}
        )
        data = _unwrap(body)
        return {k: int(data[k]) for k in ("like_count", "comments_count") if k in data}

    async def get_media_insights(
        self, media_id: str, token: SecretToken, metrics: tuple[str, ...]
    ) -> dict[str, float]:
        body = await self._request(
            "GET",
            self._url(f"{media_id}/insights"),
            token=token,
            params={"metric": ",".join(metrics)},
        )
        out: dict[str, float] = {}
        for item in body.get("data") or []:
            if not isinstance(item, dict) or "name" not in item:
                continue
            value = _metric_value(item)
            if value is not None:
                out[str(item["name"])] = value
        return out

    async def get_media(self, media_id: str, token: SecretToken) -> MediaInfo:
        body = await self._request(
            "GET",
            self._url(media_id),
            token=token,
            params={"fields": "id,permalink,timestamp,caption"},
        )
        return _media_info(_unwrap(body))

    async def list_recent_media(
        self, ig_user_id: str, token: SecretToken, limit: int = 10
    ) -> list[MediaInfo]:
        body = await self._request(
            "GET",
            self._url(f"{ig_user_id}/media"),
            token=token,
            params={"fields": "id,permalink,timestamp,caption", "limit": limit},
        )
        return [_media_info(m) for m in (body.get("data") or []) if isinstance(m, dict)]

    # --- OAuth (Instagram Login) ---------------------------------------------

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        query = urlencode(
            {
                "client_id": self._app_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": ",".join(REQUESTED_SCOPES),
                "state": state,
            }
        )
        if self.unified:
            # Accesso unificato: dialog di Facebook Login for Business con la
            # configurazione Instagram (config_id) dell'app.
            query = urlencode(
                {
                    "client_id": self._app_id,
                    "config_id": self._config_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": ",".join(REQUESTED_SCOPES),
                    "state": state,
                }
            )
            return f"{FB_DIALOG_URL}/{self._api_version}/dialog/oauth?{query}"
        return f"{OAUTH_AUTHORIZE_URL}?{query}"

    async def exchange_code(self, code: str, redirect_uri: str) -> TokenGrant:
        """code -> token short-lived (1 h)."""
        # Instagram a volte aggiunge '#_' in coda al code nel redirect.
        code = code.removesuffix("#_")
        if self.unified:
            return await self._exchange_code_fb(code, redirect_uri)
        body = await self._request(
            "POST",
            OAUTH_TOKEN_URL,
            data={
                "client_id": self._app_id,
                "client_secret": self._app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": code,
            },
            log_path="/oauth/access_token",
        )
        data = _unwrap(body)
        perms = data.get("permissions") or ()
        if isinstance(perms, str):
            perms = tuple(p.strip() for p in perms.split(",") if p.strip())
        return TokenGrant(
            token=SecretToken(str(data["access_token"])),
            expires_at=utcnow() + timedelta(hours=1),
            user_id=str(data.get("user_id")) if data.get("user_id") else None,
            permissions=tuple(perms),
        )

    async def _exchange_code_fb(self, code: str, redirect_uri: str) -> TokenGrant:
        """Accesso unificato: scambio code su graph.facebook.com/oauth/access_token."""
        body = await self._request(
            "GET",
            self._url("oauth/access_token"),
            params={
                "client_id": self._app_id,
                "client_secret": self._app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                "code": code,
            },
            log_path="/oauth/access_token",
        )
        data = _unwrap(body)
        token = SecretToken(str(data["access_token"]))
        expires_in = data.get("expires_in")
        # Facebook non restituisce i permessi nello scambio: li leggiamo con debug_token.
        perms = await self._granted_scopes(token)
        return TokenGrant(
            token=token,
            expires_at=(
                utcnow() + timedelta(seconds=int(expires_in))
                if expires_in
                else utcnow() + timedelta(hours=1)
            ),
            permissions=perms,
        )

    async def _granted_scopes(self, token: SecretToken) -> tuple[str, ...]:
        try:
            body = await self._request(
                "GET",
                self._url("debug_token"),
                params={
                    "input_token": token.reveal(),
                    "access_token": f"{self._app_id}|{self._app_secret}",
                },
                log_path="/debug_token",
            )
            data = _unwrap(body)
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                data = data["data"]
            scopes = data.get("granted_scopes") or [] if isinstance(data, dict) else []
            return tuple(str(s) for s in scopes)
        except MetaError:
            return ()

    async def exchange_long_lived(self, short: SecretToken) -> TokenGrant:
        """short-lived -> long-lived (60 giorni)."""
        if self.unified:
            body = await self._request(
                "GET",
                self._url("oauth/access_token"),
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self._app_id,
                    "client_secret": self._app_secret,
                    "fb_exchange_token": short.reveal(),
                },
                log_path="/oauth/access_token",
            )
            return _grant(body)
        body = await self._request(
            "GET",
            f"{self._graph_host}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self._app_secret,
                "access_token": short.reveal(),
            },
            log_path="/access_token",
        )
        return _grant(body)

    async def refresh_long_lived(self, token: SecretToken) -> TokenGrant:
        """Rinnova un long-lived (deve avere almeno 24 h e non essere scaduto)."""
        if self.unified:
            # Facebook non ha un endpoint di refresh: si ri-scambia il token (valido 60 giorni).
            return await self.exchange_long_lived(token)
        body = await self._request(
            "GET",
            f"{self._graph_host}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": token.reveal()},
            log_path="/refresh_access_token",
        )
        return _grant(body)


# --- helpers -------------------------------------------------------------------


def _unwrap(body: Any) -> dict[str, Any]:
    """Alcune risposte (OAuth, /me) sono avvolte in {"data": [ {...} ]}."""
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict) and len(body) == 1:
            return data[0]
        return body
    raise MetaError("Risposta Meta inattesa")


def _grant(body: Any) -> TokenGrant:
    data = _unwrap(body)
    expires_in = data.get("expires_in")
    return TokenGrant(
        token=SecretToken(str(data["access_token"])),
        expires_at=utcnow() + timedelta(seconds=int(expires_in)) if expires_in else None,
    )


def _safe_permalink(value: Any) -> str | None:
    """Il permalink arriva da Meta ma finisce in un href del template: solo https, oppure None."""
    if not isinstance(value, str) or not value:
        return None
    return value if urlsplit(value).scheme == "https" else None


def _media_info(data: dict[str, Any]) -> MediaInfo:
    return MediaInfo(
        id=str(data.get("id", "")),
        permalink=_safe_permalink(data.get("permalink")),
        timestamp=data.get("timestamp"),
        caption=data.get("caption"),
    )


def _metric_value(item: Mapping[str, Any]) -> float | None:
    """Gli insights arrivano come `values: [{value}]` o `total_value: {value}`."""
    total = item.get("total_value")
    if isinstance(total, dict) and isinstance(total.get("value"), int | float):
        return float(total["value"])
    values = item.get("values")
    if isinstance(values, list) and values and isinstance(values[-1], dict):
        v = values[-1].get("value")
        if isinstance(v, int | float):
            return float(v)
    return None


def _form(params: Mapping[str, Any]) -> dict[str, str]:
    """Parametri form per Meta: oggetti e liste di oggetti/username in JSON, id in CSV."""
    out: dict[str, str] = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, dict) or (
            isinstance(v, list | tuple)
            and (k in _JSON_LIST_PARAMS or any(isinstance(x, dict) for x in v))
        ):
            out[k] = json.dumps(list(v) if isinstance(v, tuple) else v, separators=(",", ":"))
        elif isinstance(v, list | tuple):
            out[k] = ",".join(str(x) for x in v)
        else:
            out[k] = str(v)
    return out


# Liste che Meta vuole come array JSON anche quando contengono solo stringhe.
_JSON_LIST_PARAMS = frozenset({"collaborators", "user_tags"})


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after")
    try:
        return float(raw) if raw else None
    except ValueError:
        return None
