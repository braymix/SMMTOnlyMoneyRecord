"""Loop dello scheduler: un task asyncio avviato nel lifespan di FastAPI.

Ogni `SCHEDULER_INTERVAL_S` (o subito, se svegliato da "Pubblica ora"):
  1. heartbeat in `scheduler_state` (dashboard e /health);
  2. post scaduti (o con lock scaduto) -> PublishRunner, uno alla volta;
  3. azioni dopo la pubblicazione (primo commento...) e aggiornamento delle statistiche;
  4. ogni 6 ore rinnovo dei token, ogni giorno pulizia dei media.
Lo stop aspetta che il passo in corso finisca.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.config import Settings
from app.db.models import SchedulerState
from app.db.session import Database
from app.domain.timeutil import utcnow
from app.logs import get_logger
from app.scheduler.lock import find_due
from app.scheduler.runner import PublishRunner, RunResult

log = get_logger("scheduler")

TOKEN_REFRESH_EVERY = timedelta(hours=6)
MEDIA_PURGE_EVERY = timedelta(hours=24)
STATE_ID = 1


@dataclass
class TickReport:
    results: list[RunResult] = field(default_factory=list)
    skipped: int = 0
    jobs: list[str] = field(default_factory=list)


class Scheduler:
    def __init__(
        self,
        db: Database,
        runner: PublishRunner,
        settings: Settings,
        *,
        refresh_tokens: Callable[[], Awaitable[object]] | None = None,
        purge_media: Callable[[], Awaitable[object]] | None = None,
        engagement: Callable[[], Awaitable[object]] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._runner = runner
        self._s = settings
        self._refresh_tokens = refresh_tokens
        self._purge_media = purge_media
        self._engagement = engagement
        self._clock = clock
        self.instance_id = str(uuid.uuid4())
        self._wake = asyncio.Event()
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def wake(self) -> None:
        """Pubblica ora: non aspettare il prossimo intervallo."""
        self._wake.set()

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._loop(), name="ig-autopost-scheduler")
        log.info("scheduler_started", instance_id=self.instance_id)

    async def stop(self, grace_s: float = 30) -> None:
        if self._task is None:
            return
        self._stopping.set()
        self._wake.set()
        try:
            await asyncio.wait_for(self._task, grace_s)
        except TimeoutError:
            self._task.cancel()
        self._task = None
        log.info("scheduler_stopped")

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            # Si azzera PRIMA del giro: uno stop o un "Pubblica ora" arrivati durante il giro
            # non vanno persi (il prossimo wait ritorna subito).
            self._wake.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler_tick_failed")
            if self._stopping.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._s.scheduler_interval_s)

    async def tick(self) -> TickReport:
        started = time.monotonic()
        now = self._clock()
        report = TickReport()
        async with self._db.session() as s:
            due = await find_due(s, now, self._s.scheduler_batch)
        for post_id in due:
            if self._stopping.is_set():
                break
            result = await self._runner.run(post_id)
            if result is None:
                report.skipped += 1
            else:
                report.results.append(result)
        if self._engagement and not self._stopping.is_set():
            try:
                await self._engagement()
            except Exception:
                log.exception("engagement_job_failed")
        await self._periodic_jobs(report)
        await self._heartbeat(now, int((time.monotonic() - started) * 1000))
        return report

    async def _periodic_jobs(self, report: TickReport) -> None:
        now = self._clock()
        async with self._db.session() as s:
            state = await s.get(SchedulerState, STATE_ID)
            last_refresh = state.last_token_refresh_at if state else None
            last_purge = state.last_media_purge_at if state else None
        if self._refresh_tokens and (
            last_refresh is None or now - last_refresh >= TOKEN_REFRESH_EVERY
        ):
            try:
                await self._refresh_tokens()
                report.jobs.append("refresh_tokens")
            except Exception:
                log.exception("token_refresh_job_failed")
            await self._save_state(last_token_refresh_at=now)
        if self._purge_media and (last_purge is None or now - last_purge >= MEDIA_PURGE_EVERY):
            try:
                await self._purge_media()
                report.jobs.append("purge_media")
            except Exception:
                log.exception("media_purge_job_failed")
            await self._save_state(last_media_purge_at=now)

    async def _heartbeat(self, at: datetime, duration_ms: int) -> None:
        await self._save_state(
            instance_id=self.instance_id, last_tick_at=at, last_tick_duration_ms=duration_ms
        )

    async def _save_state(self, **values: object) -> None:
        async with self._db.session() as s:
            state = await s.get(SchedulerState, STATE_ID)
            if state is None:
                state = SchedulerState(id=STATE_ID)
                s.add(state)
            for k, v in values.items():
                setattr(state, k, v)
            await s.commit()


async def scheduler_status(db: Database, now: datetime | None = None) -> dict[str, object]:
    """Per dashboard e /health: ultimo tick e se lo scheduler sembra vivo."""
    now = now or utcnow()
    async with db.session() as s:
        state = await s.get(SchedulerState, STATE_ID)
    if state is None or state.last_tick_at is None:
        return {"alive": False, "last_tick_at": None, "seconds_ago": None}
    ago = (now - state.last_tick_at).total_seconds()
    return {
        "alive": ago < 120,
        "last_tick_at": state.last_tick_at,
        "seconds_ago": int(ago),
        "last_tick_duration_ms": state.last_tick_duration_ms,
    }
