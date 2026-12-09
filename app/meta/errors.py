"""Errori dell'API Meta e loro classificazione.

Ogni errore dice allo scheduler COSA fare:
  - `retryable=False`  -> il post va subito in `failed` (nessun retry);
  - `retryable=True`   -> retry con backoff esponenziale;
  - `MetaQuotaError`   -> post rimandato (non fallito, non consuma tentativi);
  - `MetaTokenError`   -> account in `needs_reauth`;
  - `recreate_container=True` -> il container va ricreato da capo.

I messaggi non contengono mai token: vengono dal corpo d'errore di Meta, già senza credenziali,
e passano comunque dal filtro dei log.

Fonte codici: https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/error-codes
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from app.logs import redact_text


@dataclass(eq=False)
class MetaError(Exception):
    message: str
    http_status: int | None = None
    code: int | None = None
    subcode: int | None = None
    fbtrace_id: str | None = None
    request_id: str | None = None
    user_message: str | None = None
    retry_after_s: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    retryable: ClassVar[bool] = False
    recreate_container: ClassVar[bool] = False
    kind: ClassVar[str] = "meta_error"

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def __str__(self) -> str:
        parts = [self.message]
        if self.code is not None:
            parts.append(f"(codice {self.code}" + (f"/{self.subcode})" if self.subcode else ")"))
        return " ".join(parts)

    @property
    def display(self) -> str:
        """Messaggio per la UI: preferisce quello pensato per l'utente, se Meta lo fornisce."""
        return self.user_message or str(self)


class MetaTokenError(MetaError):
    """Token scaduto, revocato o non valido: serve riautorizzare l'account."""

    kind = "token"


class MetaPermissionError(MetaError):
    """Permesso mancante o account limitato."""

    kind = "permission"


class MetaRateLimitError(MetaError):
    retryable = True
    kind = "rate_limit"


class MetaQuotaError(MetaError):
    """Limite di pubblicazioni nelle 24 h raggiunto: il post va rimandato, non fallito."""

    kind = "quota"


class MetaValidationError(MetaError):
    """Parametri o media rifiutati da Meta (formato, proporzioni, didascalia...)."""

    kind = "validation"


class MetaMediaFetchError(MetaError):
    """Meta non è riuscito a scaricare il media dall'URL pubblico."""

    retryable = True
    kind = "media_fetch"


class MetaContainerError(MetaError):
    """Il container è in stato ERROR."""

    kind = "container_error"


class MetaContainerExpiredError(MetaError):
    """Container scaduto o da rigenerare."""

    retryable = True
    recreate_container = True
    kind = "container_expired"


class MetaContainerNotReadyError(MetaError):
    retryable = True
    kind = "container_not_ready"


class MetaContainerTimeoutError(MetaError):
    """Il container non è diventato FINISHED entro il tempo massimo."""

    retryable = True
    kind = "container_timeout"


class MetaTransientError(MetaError):
    """Errore temporaneo di Meta o di rete."""

    retryable = True
    kind = "transient"


class MetaReconcileError(MetaError):
    """Dopo un riavvio non si riesce a capire se il post è stato pubblicato: verifica manuale."""

    kind = "reconcile"


# --- classificazione ---------------------------------------------------------

_TOKEN_CODES = {190, 102, 463, 467}
_PERMISSION_CODES = {10, 3} | set(range(200, 300))
_RATE_LIMIT_CODES = {4, 17, 32, 613, 80001, 80002, 80006}
_TRANSIENT_CODES = {1, 2, -1, -2}

_SUBCODE_MAP: dict[int, tuple[type[MetaError], str]] = {
    # download / server
    2207003: (MetaTransientError, "Timeout nel download del media da parte di Meta"),
    2207001: (MetaTransientError, "Errore temporaneo dei server Instagram"),
    2207032: (MetaContainerExpiredError, "Creazione del media fallita: va ricreata"),
    2207053: (MetaContainerExpiredError, "Errore sconosciuto nell'upload del video: va ricreato"),
    2207020: (MetaContainerExpiredError, "Il media è scaduto: va ricreato"),
    2207008: (MetaTransientError, "Container non ancora disponibile, riprovo"),
    2207027: (MetaContainerNotReadyError, "Il media non è ancora pronto per la pubblicazione"),
    # limiti / account
    2207042: (MetaQuotaError, "Limite giornaliero di pubblicazioni raggiunto"),
    2207051: (MetaRateLimitError, "Azione limitata da Instagram (antispam): riprovo più tardi"),
    2207050: (MetaPermissionError, "L'account Instagram è limitato o inattivo"),
    2207006: (MetaPermissionError, "Media non trovato: permessi mancanti o token scaduto"),
    # media
    2207052: (MetaMediaFetchError, "Meta non riesce a scaricare il media dall'URL pubblico"),
    2207026: (MetaValidationError, "Formato video non supportato (serve MP4 o MOV)"),
    2207004: (MetaValidationError, "Immagine troppo grande (max 8 MB)"),
    2207005: (MetaValidationError, "Formato immagine non supportato (serve JPEG)"),
    2207009: (MetaValidationError, "Proporzioni non supportate (da 4:5 a 1.91:1)"),
    2207010: (
        MetaValidationError,
        "Didascalia troppo lunga (max 2200 caratteri, 30 hashtag, 20 tag)",
    ),
    2207023: (MetaValidationError, "Tipo di media sconosciuto"),
    2207028: (MetaValidationError, "Numero di elementi del carousel non valido"),
    2207040: (MetaValidationError, "Troppi tag @ (max 20)"),
    2207057: (MetaValidationError, "Offset della copertina fuori dalla durata del video"),
}


def classify_error(
    http_status: int | None,
    payload: Any,
    *,
    request_id: str | None = None,
    retry_after_s: float | None = None,
) -> MetaError:
    """Trasforma una risposta d'errore di Meta nell'eccezione giusta."""
    err: dict[str, Any] = {}
    if isinstance(payload, dict):
        raw = payload.get("error", payload)
        if isinstance(raw, dict):
            err = raw
    code = _as_int(err.get("code"))
    subcode = _as_int(err.get("error_subcode"))
    # Meta a volte ripete parametri della richiesta nel messaggio: si oscura tutto ciò che
    # assomiglia a un token prima che finisca in eccezioni, database o interfaccia.
    message = redact_text(
        str(err.get("message") or err.get("error_message") or f"HTTP {http_status}")
    )
    common: dict[str, Any] = {
        "http_status": http_status,
        "code": code,
        "subcode": subcode,
        "fbtrace_id": err.get("fbtrace_id"),
        "request_id": request_id,
        "user_message": _redacted(err.get("error_user_msg") or err.get("error_user_title")),
        "retry_after_s": retry_after_s,
    }

    if subcode in _SUBCODE_MAP:
        cls, friendly = _SUBCODE_MAP[subcode]
        return cls(f"{friendly}: {message}", **common)
    if code in _TOKEN_CODES or (err.get("type") == "OAuthException" and code == 190):
        return MetaTokenError(f"Token non valido o scaduto: {message}", **common)
    if code in _RATE_LIMIT_CODES:
        return MetaRateLimitError(f"Limite di richieste Meta: {message}", **common)
    if code == 9:
        return MetaQuotaError(f"Limite di pubblicazioni raggiunto: {message}", **common)
    if code in _PERMISSION_CODES:
        return MetaPermissionError(f"Permesso mancante: {message}", **common)
    if code == 9004:
        return MetaMediaFetchError(f"Media non raggiungibile: {message}", **common)
    if code == 9007:
        return MetaContainerNotReadyError(f"Media non pronto: {message}", **common)
    if code in {36000, 36001, 36003, 36004, 352}:
        return MetaValidationError(f"Media rifiutato: {message}", **common)
    if err.get("is_transient") is True or code in _TRANSIENT_CODES:
        return MetaTransientError(f"Errore temporaneo Meta: {message}", **common)
    if http_status is not None and http_status >= 500:
        return MetaTransientError(f"Errore del server Meta: {message}", **common)
    if http_status == 429:
        return MetaRateLimitError(f"Troppe richieste: {message}", **common)
    if code == 100:
        return MetaValidationError(f"Parametro non valido: {message}", **common)
    return MetaError(message, **common)


def _redacted(value: Any) -> str | None:
    return redact_text(str(value)) if value else None


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
