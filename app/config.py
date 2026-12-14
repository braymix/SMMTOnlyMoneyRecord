"""Configurazione da variabili d'ambiente / `.env` (pydantic-settings).

Tutti i secret sono `SecretStr`: non compaiono in `repr()`, nei log o nelle eccezioni.
In produzione (`APP_ENV=prod`) l'app rifiuta di partire con secret mancanti o d'esempio.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnv(StrEnum):
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class MediaBackend(StrEnum):
    LOCAL = "local"
    S3 = "s3"


class MetaLogin(StrEnum):
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"


# Valori segnaposto usati in .env.example: in prod sono rifiutati.
_PLACEHOLDER_MARKERS = ("CAMBIAMI", "CHANGEME", "changeme", "xxx", "ESEMPIO")

_REQUIRED_IN_PROD = (
    "admin_password_hash",
    "session_secret",
    "token_encryption_key",
    "media_signing_key",
    "meta_app_id",
    "meta_app_secret",
    "vapid_public_key",
    "vapid_private_key",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- app ---------------------------------------------------------------
    app_host: str = "localhost:8000"
    app_env: AppEnv = AppEnv.DEV
    log_level: str = "INFO"
    default_timezone: str = "Europe/Rome"
    dry_run: bool = False

    # --- secret ------------------------------------------------------------
    admin_password_hash: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    # Una o più chiavi Fernet separate da virgola: la prima cifra, tutte decifrano
    # (rotazione con MultiFernet).
    token_encryption_key: SecretStr = SecretStr("")
    media_signing_key: SecretStr = SecretStr("")

    # --- database ----------------------------------------------------------
    database_url: str = "sqlite+aiosqlite:///./data/app.db"
    data_dir: str = "./data"

    # --- Meta --------------------------------------------------------------
    meta_app_id: str = ""
    meta_app_secret: SecretStr = SecretStr("")
    meta_api_version: str = "v27.0"
    meta_login: MetaLogin = MetaLogin.INSTAGRAM
    # Accesso unificato (app Meta recenti): META_LOGIN=facebook usa il dialog
    # facebook.com con client_id = App ID Facebook e config_id = ID della
    # configurazione Instagram mostrata nel dashboard.
    meta_ig_config_id: str = ""
    meta_container_timeout_s: int = Field(default=600, ge=30)
    meta_http_timeout_s: float = Field(default=30.0, gt=0)
    # Polling dello stato dei container: Meta consiglia ~1 volta al minuto per max 5 min;
    # le foto sono pronte in pochi secondi, quindi si parte veloci e si rallenta.
    meta_poll_intervals_s: tuple[float, ...] = (2, 3, 5, 10, 20, 30, 60)

    # --- scheduler ---------------------------------------------------------
    scheduler_enabled: bool = True
    scheduler_interval_s: int = Field(default=30, ge=5)
    scheduler_batch: int = Field(default=5, ge=1)
    publish_max_attempts: int = Field(default=5, ge=1)
    retry_base_s: int = Field(default=60, ge=1)
    retry_max_s: int = Field(default=3600, ge=1)
    lock_ttl_s: int = Field(default=900, ge=60)
    token_refresh_days_before: int = Field(default=10, ge=1)
    quota_fallback_defer_s: int = Field(default=1800, ge=60)

    # --- media -------------------------------------------------------------
    media_backend: MediaBackend = MediaBackend.LOCAL
    media_retention_days: int = Field(default=7, ge=1)
    # Controllo HEAD dell'URL pubblico prima di pubblicare. In locale (localhost) Meta non
    # raggiungerebbe comunque i file: lì si può disattivare.
    media_url_check: bool = True
    media_url_ttl_s: int = Field(default=86400, ge=300)
    max_upload_mb: int = Field(default=300, ge=1)
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: SecretStr = SecretStr("")
    s3_secret_access_key: SecretStr = SecretStr("")
    s3_region: str = "auto"

    # --- notifiche ---------------------------------------------------------
    vapid_public_key: str = ""
    vapid_private_key: SecretStr = SecretStr("")
    vapid_subject: str = "mailto:admin@example.invalid"
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""

    # --- sicurezza web -----------------------------------------------------
    session_max_age_s: int = Field(default=7 * 24 * 3600, ge=300)
    login_max_attempts: int = Field(default=5, ge=1)
    login_window_s: int = Field(default=900, ge=60)
    # Tetto delle voci per-IP in memoria nel rate limiter del login: impedisce che un
    # client con X-Forwarded-For falsi faccia crescere la mappa all'infinito.
    login_limiter_max_keys: int = Field(default=10_000, ge=100)
    # Tetto globale dei login falliti in un'ora (tutti gli IP insieme).
    login_global_max_attempts: int = Field(default=20, ge=1)
    # Upload contemporanei: limita la pressione su disco durante la copia dei file.
    max_concurrent_uploads: int = Field(default=2, ge=1)

    @field_validator("meta_api_version")
    @classmethod
    def _api_version_format(cls, v: str) -> str:
        if not (v.startswith("v") and v[1:].replace(".", "", 1).isdigit()):
            raise ValueError("META_API_VERSION deve essere nella forma vNN.N (es. v27.0)")
        return v

    @field_validator("app_host")
    @classmethod
    def _host_without_scheme(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if "://" in v:
            raise ValueError(
                "APP_HOST è solo l'hostname, senza https:// "
                "(es. igautopost.185-91-127-214.sslip.io)"
            )
        return v

    @model_validator(mode="after")
    def _prod_requires_real_secrets(self) -> Self:
        if self.app_env is not AppEnv.PROD:
            return self
        problems: list[str] = []
        for name in _REQUIRED_IN_PROD:
            raw = getattr(self, name)
            value = raw.get_secret_value() if isinstance(raw, SecretStr) else str(raw)
            if not value:
                problems.append(f"{name.upper()} mancante")
            elif any(m in value for m in _PLACEHOLDER_MARKERS):
                problems.append(f"{name.upper()} contiene ancora il valore d'esempio")
        if self.app_host.startswith("localhost"):
            problems.append("APP_HOST non configurato")
        if self.meta_login is MetaLogin.FACEBOOK and not self.meta_ig_config_id:
            problems.append("META_LOGIN=facebook richiede META_IG_CONFIG_ID")
        if self.media_backend is MediaBackend.S3 and not (self.s3_bucket and self.s3_endpoint_url):
            problems.append("MEDIA_BACKEND=s3 richiede S3_BUCKET e S3_ENDPOINT_URL")
        if problems:
            raise ValueError("configurazione di produzione non valida: " + "; ".join(problems))
        return self

    # --- derivati ----------------------------------------------------------
    @property
    def is_prod(self) -> bool:
        return self.app_env is AppEnv.PROD

    @property
    def public_base_url(self) -> str:
        scheme = "http" if self.app_host.startswith(("localhost", "127.0.0.1")) else "https"
        return f"{scheme}://{self.app_host}"

    @property
    def oauth_redirect_uri(self) -> str:
        return f"{self.public_base_url}/auth/meta/callback"

    @property
    def meta_graph_base(self) -> str:
        host = (
            "graph.instagram.com"
            if self.meta_login is MetaLogin.INSTAGRAM
            else "graph.facebook.com"
        )
        return f"https://{host}/{self.meta_api_version}"

    @property
    def fernet_keys(self) -> list[str]:
        raw = self.token_encryption_key.get_secret_value()
        return [k.strip() for k in raw.split(",") if k.strip()]

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token.get_secret_value() and self.telegram_chat_id)

    @property
    def push_enabled(self) -> bool:
        return bool(self.vapid_public_key and self.vapid_private_key.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
