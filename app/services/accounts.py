"""Account Instagram: collegamento OAuth, verifica permessi, rinnovo token.

Il token in chiaro esiste solo in memoria (SecretToken), cifrato nel database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import SecretToken, TokenCipher
from app.db.models import Account
from app.db.session import Database
from app.domain.enums import AccountStatus, AccountType, EventKind, EventLevel
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.meta.client import PUBLISH_SCOPES, InstagramClient, PublishingLimit
from app.meta.errors import MetaError, MetaTokenError
from app.services.events import record_event
from app.services.notify import Notification, Notifier

log = get_logger("accounts")

# Meta: un long-lived token si può rinnovare solo se ha almeno 24 ore.
MIN_TOKEN_AGE = timedelta(hours=24)


class AccountError(Exception):
    pass


class AccountNotFoundError(AccountError):
    """Account inesistente: le route la mappano su 404 senza fare string matching."""


@dataclass(frozen=True)
class AccountCheck:
    ok: bool
    message: str
    username: str = ""
    account_type: AccountType = AccountType.UNKNOWN
    limit: PublishingLimit | None = None
    missing_scopes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RefreshReport:
    refreshed: int = 0
    failed: int = 0
    skipped: int = 0


class AccountService:
    def __init__(
        self,
        db: Database,
        client: InstagramClient,
        cipher: TokenCipher,
        notifier: Notifier,
        *,
        refresh_days_before: int = 10,
        default_timezone: str = "Europe/Rome",
    ) -> None:
        self._db = db
        self._client = client
        self._cipher = cipher
        self._notifier = notifier
        self._refresh_before = timedelta(days=refresh_days_before)
        self._tz = default_timezone

    def token_of(self, account: Account) -> SecretToken:
        return self._cipher.decrypt(account.token_encrypted)

    # --- OAuth ----------------------------------------------------------------------

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        return self._client.authorize_url(redirect_uri, state)

    async def connect_from_code(self, code: str, redirect_uri: str) -> list[Account]:
        """Completa il flusso OAuth: code -> short -> long-lived -> profili -> account salvati.

        Login Instagram classico: un solo profilo (/me). Accesso unificato (Facebook Login
        for Business): tutti gli account Instagram assegnati all'utente Facebook.
        """
        short = await self._client.exchange_code(code, redirect_uri)
        missing = [s for s in PUBLISH_SCOPES if short.permissions and s not in short.permissions]
        if missing:
            raise AccountError(
                "Permessi non concessi: " + ", ".join(missing) + ". Ripeti il collegamento "
                "e lascia attive tutte le autorizzazioni."
            )
        long = await self._client.exchange_long_lived(short.token)
        if self._client.unified:
            # Accesso unificato: gli account assegnati nella console Meta sono il gate;
            # su graph.facebook.com account_type non è leggibile, quindi non filtriamo qui.
            profiles = await self._client.get_assigned_profiles(long.token)
            professional = profiles
        else:
            profiles = [await self._client.get_profile(long.token)]
            professional = [
                p
                for p in profiles
                if p.account_type
                in (AccountType.BUSINESS, AccountType.MEDIA_CREATOR, AccountType.CREATOR)
            ]
        if not professional:
            nomi = ", ".join(f"@{p.username or p.ig_user_id}" for p in profiles) or "nessuno"
            raise AccountError(
                f"{nomi}: nessun account Business/Creator — la pubblicazione via API lo richiede"
            )
        now = utcnow()
        saved: list[Account] = []
        async with self._db.session() as s:
            for profile in professional:
                account = (
                    await s.execute(select(Account).where(Account.ig_user_id == profile.ig_user_id))
                ).scalar_one_or_none()
                created = account is None
                if account is None:
                    account = Account(
                        name=profile.username or profile.ig_user_id,
                        ig_user_id=profile.ig_user_id,
                        timezone=self._tz,
                        created_at=now,
                    )
                    s.add(account)
                account.username = profile.username
                account.account_type = profile.account_type
                account.token_encrypted = self._cipher.encrypt(long.token)
                account.token_last4 = long.token.last4
                account.token_expires_at = long.expires_at
                account.token_refreshed_at = now
                account.scopes = list(short.permissions or PUBLISH_SCOPES)
                account.status = AccountStatus.ACTIVE
                account.status_reason = ""
                account.last_checked_at = now
                await s.flush()
                record_event(
                    s,
                    EventKind.AUTH,
                    f"Account @{profile.username} {'collegato' if created else 'ricollegato'}",
                    account_id=account.id,
                )
                saved.append(account)
            await s.commit()
        for account in saved:
            log.info("account_connected", account_id=account.id, username=account.username)
        return saved

    # --- verifica ---------------------------------------------------------------------

    async def verify(self, account_id: int) -> AccountCheck:
        """Pulsante "verifica permessi": token valido, account giusto, scope, limite 24h."""
        async with self._db.session() as s:
            account = await _get(s, account_id)
            token = self.token_of(account)
            ig_user_id = account.ig_user_id
            scopes = tuple(account.scopes or ())
        missing = tuple(sc for sc in PUBLISH_SCOPES if scopes and sc not in scopes)
        try:
            # Con id leggiamo /{ig-user-id}: su graph.facebook.com (accesso unificato)
            # /me restituirebbe l'utente Facebook, non l'account Instagram.
            profile = await self._client.get_profile(token, ig_user_id=ig_user_id)
            if profile.ig_user_id != ig_user_id:
                raise AccountError("il token appartiene a un altro account")
            limit = await self._client.get_publishing_limit(ig_user_id, token)
        except MetaTokenError as exc:
            await self.mark_needs_reauth(account_id, exc.display)
            return AccountCheck(ok=False, message=f"Token non valido: {exc.display}")
        except (MetaError, AccountError) as exc:
            msg = exc.display if isinstance(exc, MetaError) else str(exc)
            async with self._db.session() as s:
                record_event(
                    s,
                    EventKind.AUTH,
                    f"Verifica fallita: {msg}",
                    level=EventLevel.WARNING,
                    account_id=account_id,
                )
                await s.commit()
            return AccountCheck(ok=False, message=msg)
        async with self._db.session() as s:
            account = await _get(s, account_id)
            account.username = profile.username
            account.account_type = profile.account_type
            account.last_checked_at = utcnow()
            if account.status is AccountStatus.NEEDS_REAUTH:
                account.status = AccountStatus.ACTIVE
                account.status_reason = ""
            record_event(
                s,
                EventKind.AUTH,
                "Permessi verificati",
                account_id=account_id,
                data={"quota_usage": limit.quota_usage, "quota_total": limit.quota_total},
            )
            await s.commit()
        ok = not missing
        return AccountCheck(
            ok=ok,
            message="Tutto a posto" if ok else "Mancano permessi: " + ", ".join(missing),
            username=profile.username,
            account_type=profile.account_type,
            limit=limit,
            missing_scopes=missing,
        )

    async def mark_needs_reauth(self, account_id: int, reason: str) -> None:
        async with self._db.session() as s:
            account = await _get(s, account_id)
            already = account.status is AccountStatus.NEEDS_REAUTH
            account.status = AccountStatus.NEEDS_REAUTH
            account.status_reason = reason
            if not already:
                record_event(
                    s,
                    EventKind.TOKEN,
                    f"Account @{account.username} da ricollegare: {reason}",
                    level=EventLevel.ERROR,
                    account_id=account_id,
                )
            username = account.username
            await s.commit()
        if not already:
            await self._notifier.send(
                Notification(
                    title=f"⚠️ @{username}: ricollega l'account",
                    body="Il token Instagram non è più valido. Apri Account e ricollegalo.",
                    url="/accounts",
                    tag=f"token-{account_id}",
                )
            )

    async def set_enabled(self, account_id: int, enabled: bool) -> Account:
        """Disattiva/riattiva un account (i post già in coda non partono finché è disattivato)."""
        async with self._db.session() as s:
            account = await _get(s, account_id)
            if enabled:
                if account.status is AccountStatus.DISABLED:
                    account.status = AccountStatus.ACTIVE
                    account.status_reason = ""
            else:
                account.status = AccountStatus.DISABLED
                account.status_reason = "Disattivato manualmente"
            record_event(
                s,
                EventKind.AUTH,
                f"Account @{account.username} {'riattivato' if enabled else 'disattivato'}",
                account_id=account_id,
            )
            await s.commit()
            return account

    async def rename(self, account_id: int, name: str) -> Account:
        name = name.strip()
        if not name or len(name) > 100:
            raise AccountError("Il nome deve avere da 1 a 100 caratteri")
        async with self._db.session() as s:
            account = await _get(s, account_id)
            account.name = name
            await s.commit()
            return account

    # --- rinnovo token -------------------------------------------------------------------

    async def refresh_expiring(self, now: datetime | None = None) -> RefreshReport:
        now = now or utcnow()
        horizon = now + self._refresh_before
        async with self._db.session() as s:
            accounts = (
                (
                    await s.execute(
                        select(Account).where(
                            Account.status == AccountStatus.ACTIVE,
                            or_(
                                Account.token_expires_at.is_(None),
                                Account.token_expires_at <= horizon,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        refreshed = failed = skipped = 0
        for account in accounts:
            last = account.token_refreshed_at or account.created_at
            if last > now - MIN_TOKEN_AGE:
                skipped += 1
                continue
            if account.token_expires_at is not None and account.token_expires_at <= now:
                await self.mark_needs_reauth(account.id, "token scaduto")
                failed += 1
                continue
            try:
                grant = await self._client.refresh_long_lived(self.token_of(account))
            except MetaTokenError as exc:
                await self.mark_needs_reauth(account.id, exc.display)
                failed += 1
                continue
            except MetaError as exc:
                log.warning("token_refresh_failed", account_id=account.id, error=str(exc))
                async with self._db.session() as s:
                    record_event(
                        s,
                        EventKind.TOKEN,
                        f"Rinnovo token non riuscito, riprovo più tardi: {exc.display}",
                        level=EventLevel.WARNING,
                        account_id=account.id,
                    )
                    await s.commit()
                failed += 1
                continue
            async with self._db.session() as s:
                acc = await _get(s, account.id)
                acc.token_encrypted = self._cipher.encrypt(grant.token)
                acc.token_last4 = grant.token.last4
                acc.token_expires_at = grant.expires_at
                acc.token_refreshed_at = now
                record_event(s, EventKind.TOKEN, "Token rinnovato", account_id=acc.id)
                await s.commit()
            refreshed += 1
        return RefreshReport(refreshed=refreshed, failed=failed, skipped=skipped)

    async def rotate_encryption(self) -> int:
        """Ricifra tutti i token con la chiave primaria (dopo aver aggiunto una chiave nuova)."""
        async with self._db.session() as s:
            accounts = (await s.execute(select(Account))).scalars().all()
            for account in accounts:
                account.token_encrypted = self._cipher.rotate(account.token_encrypted)
            await s.commit()
            return len(accounts)


async def _get(s: AsyncSession, account_id: int) -> Account:
    account = await s.get(Account, account_id)
    if account is None:
        raise AccountNotFoundError(f"account {account_id} inesistente")
    return account


async def find_account(s: AsyncSession, ref: str) -> Account | None:
    """Cerca per nome (senza maiuscole), username (anche con @) o ig_user_id."""
    ref = ref.strip()
    key = ref.removeprefix("@").lower()
    accounts = (await s.execute(select(Account))).scalars().all()
    for a in accounts:
        if key in (a.name.lower(), a.username.lower()) or ref == a.ig_user_id:
            return a
    return None
