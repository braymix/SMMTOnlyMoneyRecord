"""Fuso orario: UTC nel database, `Europe/Rome` (o il fuso dell'account) solo in input/output.

Ora legale:
  - orario inesistente (es. 2026-03-29 02:30 a Roma): rifiutato con NonExistentTimeError;
  - orario ambiguo (es. 2026-10-25 02:30 a Roma, capita due volte): si usa la PRIMA
    occorrenza (fold=0, ancora in ora legale) e `local_to_utc` lo segnala con `ambiguous=True`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Europe/Rome"


class NonExistentTimeError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LocalConversion:
    utc: datetime
    ambiguous: bool


def utcnow() -> datetime:
    return datetime.now(UTC)


def zone(name: str = DEFAULT_TZ) -> ZoneInfo:
    return ZoneInfo(name)


def ensure_utc(dt: datetime) -> datetime:
    """Normalizza a datetime aware in UTC. Un naive viene RIFIUTATO: è sempre un bug."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime naive non ammesso: serve un fuso esplicito")
    return dt.astimezone(UTC)


def local_to_utc(local: datetime, tz: str = DEFAULT_TZ) -> LocalConversion:
    """Interpreta un datetime naive come ora locale di `tz` e lo converte in UTC."""
    if local.tzinfo is not None:
        raise ValueError("local_to_utc vuole un datetime naive (ora locale)")
    z = zone(tz)
    first = local.replace(tzinfo=z, fold=0)
    second = local.replace(tzinfo=z, fold=1)
    # Orario inesistente: andata e ritorno UTC non restituisce lo stesso orario locale.
    roundtrip = first.astimezone(UTC).astimezone(z).replace(tzinfo=None)
    if roundtrip != local:
        raise NonExistentTimeError(
            f"{local:%d/%m/%Y %H:%M} non esiste a {tz} (cambio all'ora legale): "
            "scegli un orario prima o dopo"
        )
    ambiguous = first.utcoffset() != second.utcoffset()
    return LocalConversion(utc=first.astimezone(UTC), ambiguous=ambiguous)


def parse_local(value: str, tz: str = DEFAULT_TZ) -> LocalConversion:
    """Accetta 'YYYY-MM-DD HH:MM', 'YYYY-MM-DDTHH:MM[:SS]' (input HTML datetime-local, CSV, YAML).

    Se la stringa contiene già un offset (es. '...+02:00' o 'Z') viene rispettato.
    """
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"data/ora non valida: {value!r} (formato atteso AAAA-MM-GG HH:MM)"
        ) from exc
    if parsed.tzinfo is not None:
        return LocalConversion(utc=parsed.astimezone(UTC), ambiguous=False)
    return local_to_utc(parsed, tz)


def utc_to_local(dt: datetime, tz: str = DEFAULT_TZ) -> datetime:
    return ensure_utc(dt).astimezone(zone(tz))


def format_local(dt: datetime | None, tz: str = DEFAULT_TZ, fmt: str = "%d/%m/%Y %H:%M") -> str:
    if dt is None:
        return "—"
    return utc_to_local(dt, tz).strftime(fmt)


def local_day_bounds_utc(day: date, tz: str = DEFAULT_TZ) -> tuple[datetime, datetime]:
    """Inizio (incluso) e fine (esclusa) di un giorno locale, in UTC. Gestisce giorni da 23/25 h."""
    z = zone(tz)
    start = datetime.combine(day, time.min, tzinfo=z)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=z)
    return start.astimezone(UTC), end.astimezone(UTC)
