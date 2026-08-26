from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from arbitrage_scanner.config import (
    ExchangeSettings,
    MarketSettings,
    ScannerConfig,
)
from arbitrage_scanner.models import BookLevel, MarketKind, OrderBook, Quote
from arbitrage_scanner.service import ScannerService


D = Decimal


class FakeVenue:
    def __init__(self, name: str, bid: str, ask: str) -> None:
        self.name = name
        self._quote = Quote(
            exchange=name,
            market=MarketKind.SPOT,
            base="BTC",
            quote="USDT",
            venue_symbol="BTCUSDT",
            bid=D(bid),
            ask=D(ask),
            bid_size=D("100"),
            ask_size=D("100"),
            received_at=time.time(),
        )

    async def fetch_spot_quotes(self):
        return {"BTC": self._quote}

    async def fetch_perp_quotes(self):
        return {}

    async def fetch_order_book(self, quote):
        return OrderBook(
            exchange=self.name,
            market=MarketKind.SPOT,
            venue_symbol="BTCUSDT",
            bids=(BookLevel(self._quote.bid, D("100")),),
            asks=(BookLevel(self._quote.ask, D("100")),),
            received_at=time.time(),
        )


def config(path: Path) -> ScannerConfig:
    return ScannerConfig(
        quote_currency="USDT",
        symbols=("BTC",),
        notional_buckets=(D("100"), D("500")),
        poll_interval_seconds=3,
        http_timeout_seconds=2,
        http_retries=0,
        stale_after_seconds=30,
        candidate_gross_bps=D("10"),
        max_depth_candidates_per_scan=10,
        min_alert_net_bps=D("5"),
        record_min_net_bps=D("-20"),
        alert_cooldown_seconds=300,
        alert_improvement_bps=D("5"),
        rebalance_bps=D("5"),
        safety_buffer_bps=D("5"),
        perp_expected_close_slippage_bps=D("4"),
        funding_holding_hours=D("24"),
        funding_refresh_seconds=60,
        database_path=path,
        log_level="INFO",
        markets=MarketSettings(spot=True, perpetual=False, funding=False),
        exchanges={
            "binance": ExchangeSettings(True, D("10"), D("5")),
            "bybit": ExchangeSettings(True, D("10"), D("5")),
        },
    )


class ServiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_spot_is_measured_but_not_alertable(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ",
            {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
        ):
            guarded = replace(
                config(Path(directory) / "scan.sqlite3"),
                symbols=("*",),
                trusted_symbols=(),
                min_alert_net_bps=D("1"),
                unverified_alert_min_net_bps=D("1"),
                allow_unverified_spot_alerts=False,
            )
            service = ScannerService(guarded)
            service.clients = {
                "binance": FakeVenue("binance", "99.9", "100"),
                "bybit": FakeVenue("bybit", "102", "102.1"),
            }
            try:
                result = await service.scan_once()
                self.assertGreater(len(result.opportunities), 0)
                self.assertFalse(result.opportunities[0].asset_verified)
                self.assertEqual(result.alertable, 0)
            finally:
                await service.close()

    async def test_full_scan_records_depth_adjusted_opportunities(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ",
            {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
        ):
            service = ScannerService(config(Path(directory) / "scan.sqlite3"))
            service.clients = {
                "binance": FakeVenue("binance", "99.9", "100"),
                "bybit": FakeVenue("bybit", "100.6", "100.7"),
            }
            try:
                result = await service.scan_once()
                self.assertEqual(result.quotes, 2)
                self.assertEqual(result.candidates, 1)
                self.assertEqual(len(result.opportunities), 2)
                self.assertGreater(result.opportunities[0].net_profit, D("0"))
                report = service.storage.report(hours=1)
                self.assertEqual(report[0].observations, 2)
            finally:
                await service.close()

    async def test_persistence_gate_prevents_first_tick_recording(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ",
            {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
        ):
            gated = replace(
                config(Path(directory) / "scan.sqlite3"),
                min_record_age_seconds=10,
                min_alert_age_seconds=10,
            )
            service = ScannerService(gated)
            service.clients = {
                "binance": FakeVenue("binance", "99.9", "100"),
                "bybit": FakeVenue("bybit", "100.6", "100.7"),
            }
            try:
                result = await service.scan_once()
                self.assertEqual(len(result.opportunities), 2)
                self.assertEqual(result.recorded, 0)
                self.assertEqual(service.storage.report(hours=1), [])
            finally:
                await service.close()


if __name__ == "__main__":
    unittest.main()
