from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

from .config import ScannerConfig
from .engine import OpportunityEngine
from .exchanges import BinanceClient, BybitClient, MexcClient, OkxClient
from .exchanges.base import ExchangeClient
from .http_client import HTTPClient
from .models import Candidate, MarketKind, Opportunity, OrderBook, Quote
from .notifier import TelegramNotifier
from .paper import PaperTrader
from .storage import Storage


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScanResult:
    quotes: int
    candidates: int
    opportunities: tuple[Opportunity, ...]
    errors: int
    recorded: int = 0
    alertable: int = 0
    paper_opened: int = 0
    paper_closed: int = 0


class ScannerService:
    def __init__(self, config: ScannerConfig) -> None:
        self.config = config
        self.http = HTTPClient(
            timeout_seconds=config.http_timeout_seconds,
            retries=config.http_retries,
        )
        self.clients = self._build_clients()
        self.engine = OpportunityEngine(config)
        self.storage = Storage(config.database_path)
        self.paper = PaperTrader(config, self.storage)
        self.notifier = TelegramNotifier(
            self.http,
            cooldown_seconds=config.alert_cooldown_seconds,
            improvement_bps=config.alert_improvement_bps,
        )
        self._candidate_since: dict[str, float] = {}
        self._last_recorded: dict[str, float] = {}
        self._last_pruned_at = 0.0

    def _build_clients(self) -> dict[str, ExchangeClient]:
        classes = {
            "binance": BinanceClient,
            "bybit": BybitClient,
            "okx": OkxClient,
            "mexc": MexcClient,
        }
        result: dict[str, ExchangeClient] = {}
        for name, settings in self.config.exchanges.items():
            if not settings.enabled:
                continue
            client_class = classes.get(name)
            if client_class is None:
                LOGGER.warning("Unsupported exchange in config: %s", name)
                continue
            result[name] = client_class(
                self.http,
                self.config.symbols,
                self.config.quote_currency,
                self.config.funding_refresh_seconds,
                self.config.excluded_symbols,
            )
        if len(result) < 2:
            raise ValueError("At least two supported exchanges must be enabled")
        return result

    async def close(self) -> None:
        self.storage.close()

    async def fetch_quotes(self) -> tuple[list[Quote], int]:
        jobs: list[tuple[str, str, asyncio.Task]] = []
        for name, client in self.clients.items():
            if self.config.markets.spot:
                jobs.append((name, "spot", asyncio.create_task(client.fetch_spot_quotes())))
            if self.config.markets.perpetual:
                jobs.append((name, "perp", asyncio.create_task(client.fetch_perp_quotes())))

        quotes: list[Quote] = []
        errors = 0
        for name, market, task in jobs:
            try:
                received = await task
                quotes.extend(received.values())
            except Exception as error:
                errors += 1
                LOGGER.warning("%s %s feed failed: %s", name, market, error)
        return quotes, errors

    async def _fetch_books(
        self, candidates: list[Candidate], extra_quotes: list[Quote] | None = None
    ) -> tuple[dict[tuple[str, MarketKind, str], OrderBook], int]:
        requested: dict[tuple[str, MarketKind, str], Quote] = {}
        for candidate in candidates:
            for quote in (candidate.buy, candidate.sell):
                requested[(quote.exchange, quote.market, quote.venue_symbol)] = quote
        for quote in extra_quotes or []:
            requested[(quote.exchange, quote.market, quote.venue_symbol)] = quote

        keys = list(requested)
        tasks = [
            asyncio.create_task(
                self.clients[key[0]].fetch_order_book(requested[key])
            )
            for key in keys
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        books: dict[tuple[str, MarketKind, str], OrderBook] = {}
        errors = 0
        for key, result in zip(keys, results, strict=True):
            if isinstance(result, Exception):
                errors += 1
                LOGGER.debug("Depth request failed for %s: %s", key, result)
            else:
                books[key] = result
        return books, errors

    def _update_candidate_ages(self, candidates: list[Candidate]) -> None:
        now = time.time()
        current = {item.key for item in candidates}
        for key in current:
            self._candidate_since.setdefault(key, now)
        for old_key in tuple(self._candidate_since):
            if old_key not in current:
                del self._candidate_since[old_key]

    async def scan_once(self) -> ScanResult:
        quotes, errors = await self.fetch_quotes()
        candidates = self.engine.find_candidates(quotes)
        self._update_candidate_ages(candidates)
        books, book_errors = await self._fetch_books(
            candidates, self.paper.required_quotes(quotes)
        )
        errors += book_errors

        opportunities: list[Opportunity] = []
        to_record: list[Opportunity] = []
        best_alerts: dict[str, Opportunity] = {}
        now = time.time()
        for candidate in candidates:
            buy_key = (
                candidate.buy.exchange,
                candidate.buy.market,
                candidate.buy.venue_symbol,
            )
            sell_key = (
                candidate.sell.exchange,
                candidate.sell.market,
                candidate.sell.venue_symbol,
            )
            buy_book, sell_book = books.get(buy_key), books.get(sell_key)
            if buy_book is None or sell_book is None:
                continue
            age = Decimal(str(max(0.0, now - self._candidate_since[candidate.key])))
            for notional in self.config.notional_buckets:
                item = self.engine.evaluate(candidate, buy_book, sell_book, notional, age)
                if item is None or item.net_bps < self.config.record_min_net_bps:
                    continue
                opportunities.append(item)
                if (
                    item.age_seconds >= Decimal(str(self.config.min_record_age_seconds))
                    and now - self._last_recorded.get(item.key, 0.0)
                    >= self.config.record_interval_seconds
                ):
                    to_record.append(item)
                    self._last_recorded[item.key] = now
                alert_threshold = self.config.alert_threshold_bps(candidate.buy.base)
                unverified_spot_blocked = (
                    candidate.kind.value == "spot_spot"
                    and not item.asset_verified
                    and not self.config.allow_unverified_spot_alerts
                )
                if (
                    not unverified_spot_blocked
                    and
                    item.net_bps >= alert_threshold
                    and item.age_seconds >= Decimal(str(self.config.min_alert_age_seconds))
                ):
                    previous = best_alerts.get(candidate.key)
                    if previous is None or item.net_profit > previous.net_profit:
                        best_alerts[candidate.key] = item

        self.storage.save_opportunities(to_record)
        self.storage.save_scan_run(
            quote_count=len(quotes),
            candidate_count=len(candidates),
            opportunity_count=len(to_record),
            error_count=errors,
        )
        if now - self._last_pruned_at >= 86400:
            self.storage.prune(self.config.retention_days)
            self._last_pruned_at = now
        if best_alerts:
            await asyncio.gather(
                *(self.notifier.notify(item) for item in best_alerts.values())
            )
        paper_cycle = self.paper.process(opportunities, books, now=now)

        return ScanResult(
            quotes=len(quotes),
            candidates=len(candidates),
            opportunities=tuple(
                sorted(opportunities, key=lambda item: item.net_profit, reverse=True)
            ),
            errors=errors,
            recorded=len(to_record),
            alertable=len(best_alerts),
            paper_opened=paper_cycle.opened,
            paper_closed=paper_cycle.closed,
        )

    async def run_forever(self) -> None:
        LOGGER.info(
            "Scanner started: exchanges=%s universe=%s telegram=%s paper=%s balance=%s",
            ",".join(self.clients),
            "AUTO" if self.config.auto_discover else ",".join(self.config.symbols),
            "on" if self.notifier.enabled else "off",
            "on" if self.paper.enabled else "off",
            self.config.paper.initial_balance,
        )
        while True:
            started = time.monotonic()
            try:
                result = await self.scan_once()
                LOGGER.info(
                    "scan quotes=%d candidates=%d recorded=%d alertable=%d "
                    "paper_opened=%d paper_closed=%d errors=%d",
                    result.quotes,
                    result.candidates,
                    result.recorded,
                    result.alertable,
                    result.paper_opened,
                    result.paper_closed,
                    result.errors,
                )
                for item in result.opportunities[:3]:
                    LOGGER.info(
                        "  %s %s %s[%s]@%s -> %s[%s]@%s N=%s net=%+.2f bps "
                        "PnL=%+.4f age=%.0fs %s",
                        item.kind.value,
                        item.pair,
                        item.buy_exchange,
                        item.buy_symbol,
                        item.buy_vwap,
                        item.sell_exchange,
                        item.sell_symbol,
                        item.sell_vwap,
                        item.notional_used,
                        item.net_bps,
                        item.net_profit,
                        item.age_seconds,
                        "VERIFIED" if item.asset_verified else "CHECK_TOKEN",
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Unexpected scan failure")
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.0, self.config.poll_interval_seconds - elapsed))
