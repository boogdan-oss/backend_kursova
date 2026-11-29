"""Процес збору даних: `python -m app.workers.collector`."""

import asyncio
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog

from app.collectors.base import ExchangeAdapter, ExchangeBlocked, ExchangeError
from app.collectors.registry import aclose_adapters, available_exchanges, get_adapter
from app.collectors.scheduler import CollectScheduler, Pair
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.settings import Settings
from app.db.models import ExchangeStatus
from app.db.repositories.market import (
    find_markets,
    markets_listed_at,
    set_exchange_status,
    tracked_pairs,
)
from app.db.session import SessionLocal, engine
from app.domain import CollectorStatus
from app.pubsub import close_redis, get_redis
from app.services.alert_service import AlertDispatcher
from app.services.collect_service import MarketStatsTracker, collect_task, refresh_markets
from app.services.collector_state import publish_status, wanted_pairs
from app.services.opportunity_service import OpportunityScanner
from app.services.storage_service import GIB, StorageGuard
from app.services.telegram_service import TelegramClient, poll_updates

IDLE_SEC = 0.1
FAILURE_PAUSE_SEC = 5.0
PRIORITIES_INTERVAL_SEC = 2.0
STATUS_INTERVAL_SEC = 5.0
PROGRESS_INTERVAL_SEC = 30.0
MARKETS_CHECK_INTERVAL_SEC = 600.0
MARKETS_MAX_AGE = timedelta(days=1)
OPPORTUNITIES_INTERVAL_SEC = 30.0
STORAGE_CHECK_INTERVAL_SEC = 300.0
STORAGE_FULL_PAUSE_SEC = 60.0
NEVER_FETCHED = datetime.min.replace(tzinfo=UTC)
POPULAR_MIN_OFFERS = 20
WATCHDOG_INTERVAL_SEC = 30.0
WATCHDOG_EXIT_CODE = 1

log = structlog.get_logger()


def parse_pairs(values: list[str]) -> set[Pair]:
    """["USDT/UAH"] → {("USDT", "UAH")}."""
    pairs = (value.upper().split("/", 1) for value in values)
    return {(pair[0], pair[1]) for pair in pairs if len(pair) == 2}


async def pause(stop: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def run_every(
    stop: asyncio.Event, seconds: float, step: Callable[[], Awaitable[None]]
) -> None:
    """Періодичний крок: збій одного проходу не зупиняє наступні."""
    while not stop.is_set():
        try:
            await step()
        except Exception as exc:
            log.error("collector.step_failed", step=step.__name__, error=repr(exc))
        await pause(stop, seconds)


@dataclass(slots=True)
class CollectorCounters:
    requests_ok: int = 0
    requests_failed: int = 0
    rows_written: int = 0


class ExchangeCollector:
    """Збір однієї біржі. Темп задає rate limiter адаптера, порядок — планувальник."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        settings: Settings,
        stop: asyncio.Event,
        tracker: MarketStatsTracker,
        scanner: OpportunityScanner,
        storage: StorageGuard,
    ) -> None:
        self.adapter = adapter
        self.scheduler = CollectScheduler(
            adapter.name, settings.collector_min_refresh_sec, POPULAR_MIN_OFFERS
        )
        self.counters = CollectorCounters()
        self._tracker = tracker
        self._scanner = scanner
        self._storage = storage
        self._settings = settings
        self._stop = stop
        self._priority_pairs = parse_pairs(settings.collector_priority_pairs)
        self._started_at = datetime.now(UTC)
        self._exchange_status: ExchangeStatus | None = None
        self.last_activity = time.monotonic()

    def stalled_for(self, now: float) -> float:
        """Скільки секунд жоден воркер біржі не повертався до черги; 0 — працює чи чекає навмисно.

        Воркер оновлює last_activity на кожному колі: і після задачі, і коли черга порожня,
        і на паузі через повний диск. Застаріти воно може лише тоді, коли всі воркери застрягли
        всередині збору. Пауза rate limiter (Retry-After, кулдаун) — теж навмисне очікування.
        """
        if self.adapter.limiter.state != "ok":
            self.last_activity = now
            return 0.0
        return max(now - self.last_activity, 0.0)

    async def run(self) -> None:
        await asyncio.gather(
            *(self._worker() for _ in range(self._settings.collector_concurrency)),
            run_every(self._stop, PRIORITIES_INTERVAL_SEC, self.update_priorities),
            run_every(self._stop, MARKETS_CHECK_INTERVAL_SEC, self.update_markets),
            run_every(self._stop, STATUS_INTERVAL_SEC, self.report_status),
            run_every(self._stop, PROGRESS_INTERVAL_SEC, self._log_progress),
        )

    async def _worker(self) -> None:
        while not self._stop.is_set():
            self.last_activity = time.monotonic()
            if self._storage.full:
                await pause(self._stop, STORAGE_FULL_PAUSE_SEC)
                continue
            task = self.scheduler.next_task()
            if task is None:
                await pause(self._stop, IDLE_SEC)
                continue

            offers_count = None
            try:
                offers_count = await collect_task(self.adapter, task, self._tracker)
            except ExchangeBlocked as exc:
                self.counters.requests_failed += 1
                log.warning(
                    "collector.blocked",
                    exchange=self.adapter.name,
                    detail=exc.detail,
                    rps=self.adapter.limiter.rps,
                    ceiling=self.adapter.limiter.ceiling,
                    pause_sec=round(self.adapter.limiter.paused_for_sec, 1),
                )
            except ExchangeError as exc:
                self.counters.requests_failed += 1
                log.warning("collector.fetch_failed", task=str(task), detail=exc.detail)
            except Exception as exc:
                self.counters.requests_failed += 1
                log.error("collector.task_failed", task=str(task), error=repr(exc))
                await pause(self._stop, FAILURE_PAUSE_SEC)
            else:
                self.counters.requests_ok += 1
                self.counters.rows_written += offers_count
            finally:
                self.scheduler.finish(task, offers_count)

    async def update_priorities(self) -> None:
        async with SessionLocal() as session:
            tracked = await tracked_pairs(session)
        wanted = await wanted_pairs(get_redis())
        active = self._scanner.active_pairs()
        self.scheduler.set_high(self._priority_pairs | tracked | wanted | active)

    async def update_markets(self) -> None:
        """Довідник бірж раз на добу; згодом це перейде в Celery Beat (розділ 3)."""
        listed_at = await self._load_known_pairs()
        if listed_at is None or datetime.now(UTC) - listed_at > MARKETS_MAX_AGE:
            count = await refresh_markets(self.adapter)
            log.info("collector.markets_refreshed", exchange=self.adapter.name, pairs=count)
            await self._load_known_pairs()

    async def _load_known_pairs(self) -> datetime | None:
        async with SessionLocal() as session:
            markets = await find_markets(session, self.adapter.name)
            listed_at = await markets_listed_at(session, self.adapter.name)
        oldest_first = sorted(markets, key=lambda market: market.buy_fetched_at or NEVER_FETCHED)
        self.scheduler.add_pairs((market.asset, market.fiat) for market in oldest_first)
        return listed_at

    async def report_status(self) -> None:
        limiter = self.adapter.limiter
        await publish_status(
            get_redis(),
            CollectorStatus(
                exchange=self.adapter.name,
                rps=limiter.rps,
                rps_ceiling=limiter.ceiling,
                limiter_state=limiter.state,
                paused_for_sec=round(limiter.paused_for_sec, 1),
                tasks=self.scheduler.counts(),
                requests_ok=self.counters.requests_ok,
                requests_failed=self.counters.requests_failed,
                rows_written=self.counters.rows_written,
                started_at=self._started_at,
                updated_at=datetime.now(UTC),
            ),
        )
        status = ExchangeStatus.DEGRADED if limiter.state == "cooldown" else ExchangeStatus.ACTIVE
        if status != self._exchange_status:
            async with SessionLocal() as session, session.begin():
                await set_exchange_status(session, self.adapter.name, status)
            self._exchange_status = status
            log.warning("collector.exchange_status", exchange=self.adapter.name, status=status)

    async def _log_progress(self) -> None:
        log.info(
            "collector.progress",
            exchange=self.adapter.name,
            rps=self.adapter.limiter.rps,
            state=self.adapter.limiter.state,
            ok=self.counters.requests_ok,
            failed=self.counters.requests_failed,
            rows=self.counters.rows_written,
            tasks=self.scheduler.counts(),
        )


def hard_exit(code: int) -> None:
    """Вихід без очікування задач, але з уже записаними логами."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def stalled_exchanges(
    collectors: list[ExchangeCollector], limit_sec: float, now: float
) -> dict[str, float]:
    """Біржі, чиї воркери довше за limit_sec не повертались до черги."""
    stalled = {collector.adapter.name: collector.stalled_for(now) for collector in collectors}
    return {name: round(sec) for name, sec in stalled.items() if sec > limit_sec}


async def watchdog(
    stop: asyncio.Event,
    collectors: list[ExchangeCollector],
    limit_sec: float,
    exit_process: Callable[[int], None] = hard_exit,
) -> None:
    """Зависання збору → завершити процес, щоб Docker (restart: unless-stopped) підняв його знову.

    Вихід жорсткий: якщо воркери застрягли в запиті чи в БД, звичайне завершення теж повисне.
    """
    while not stop.is_set():
        await pause(stop, WATCHDOG_INTERVAL_SEC)
        stalled = stalled_exchanges(collectors, limit_sec, time.monotonic())
        if stalled and not stop.is_set():
            log.error("collector.watchdog_restart", stalled_sec=stalled, limit_sec=limit_sec)
            exit_process(WATCHDOG_EXIT_CODE)
            return


async def run() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)

    names = [name for name in settings.exchanges if name in available_exchanges()]
    skipped = sorted(set(settings.exchanges) - set(names))
    if skipped:
        log.warning("collector.exchanges_skipped", exchanges=skipped, reason="немає адаптера")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    log.info("collector.startup", exchanges=names)
    telegram = TelegramClient(settings.telegram_bot_token) if settings.telegram_bot_token else None
    if telegram is None:
        log.warning("collector.telegram_disabled", reason="TELEGRAM_BOT_TOKEN не заданий")
    alerts = AlertDispatcher(telegram)
    tracker = MarketStatsTracker()
    scanner = OpportunityScanner(
        tracker, parse_pairs(settings.collector_priority_pairs), alerts=alerts
    )
    budget = int(settings.collector_storage_gb_per_exchange * len(names) * GIB)
    min_free = int(settings.collector_min_free_disk_gb * GIB)
    storage = StorageGuard(budget, min_free_bytes=min_free)
    log.info(
        "collector.storage_budget",
        budget_gb=round(budget / GIB, 1),
        min_free_gb=settings.collector_min_free_disk_gb,
        exchanges=len(names),
    )
    collectors = [
        ExchangeCollector(get_adapter(name), settings, stop, tracker, scanner, storage)
        for name in names
    ]
    background = [
        run_every(stop, OPPORTUNITIES_INTERVAL_SEC, scanner.scan),
        run_every(stop, STORAGE_CHECK_INTERVAL_SEC, storage.enforce),
    ]
    background_names = ["opportunities", "storage"]
    if settings.collector_watchdog_sec > 0:
        background.append(watchdog(stop, collectors, settings.collector_watchdog_sec))
        background_names.append("watchdog")
    if telegram is not None:
        background.append(poll_updates(stop, telegram, get_redis))
        background_names.append("telegram")
    try:
        results = await asyncio.gather(
            *(collector.run() for collector in collectors),
            *background,
            return_exceptions=True,
        )
        for name, result in zip([*names, *background_names], results, strict=True):
            if isinstance(result, Exception):
                log.error("collector.exchange_crashed", exchange=name, error=repr(result))
    finally:
        await alerts.drain()
        if telegram is not None:
            await telegram.aclose()
        await aclose_adapters()
        await close_redis()
        await engine.dispose()
        log.info("collector.shutdown")


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(run())
