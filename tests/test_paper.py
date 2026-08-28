from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from arbitrage_scanner.config import (
    ExchangeSettings,
    MarketSettings,
    PaperSettings,
    ScannerConfig,
)
from arbitrage_scanner.models import (
    BookLevel,
    MarketKind,
    Opportunity,
    OpportunityKind,
    OrderBook,
)
from arbitrage_scanner.paper import PaperTrader
from arbitrage_scanner.storage import Storage


D = Decimal


def make_config(path: Path) -> ScannerConfig:
    return ScannerConfig(
        quote_currency="USDT",
        symbols=("BTC",),
        notional_buckets=(D("450"),),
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
        markets=MarketSettings(spot=False, perpetual=True, funding=False),
        exchanges={
            "alpha": ExchangeSettings(True, D("10"), D("5")),
            "beta": ExchangeSettings(True, D("10"), D("5")),
        },
        paper=PaperSettings(
            initial_balance=D("1000"),
            notional_per_leg=D("450"),
            entry_min_net_bps=D("100"),
            entry_min_age_seconds=10,
            exit_gap_bps=D("20"),
            extra_slippage_bps=D("3"),
            summary_interval_seconds=60,
        ),
    )


def opportunity() -> Opportunity:
    return Opportunity(
        observed_at=1000,
        kind=OpportunityKind.PERP_GAP,
        pair="BTC/USDT",
        buy_exchange="alpha",
        sell_exchange="beta",
        buy_symbol="BTCUSDT",
        sell_symbol="BTCUSDT",
        notional_requested=D("450"),
        notional_used=D("450"),
        base_quantity=D("4.5"),
        buy_vwap=D("100"),
        sell_vwap=D("102"),
        gross_bps=D("200"),
        fee_bps=D("10"),
        other_cost_bps=D("17"),
        funding_projection_bps=D("0"),
        net_bps=D("173"),
        net_profit=D("7.785"),
        age_seconds=D("15"),
        asset_verified=True,
        capital_required=D("900"),
        return_on_capital_bps=D("86.5"),
    )


def closing_books() -> dict[tuple[str, MarketKind, str], OrderBook]:
    return {
        ("alpha", MarketKind.PERP, "BTCUSDT"): OrderBook(
            exchange="alpha",
            market=MarketKind.PERP,
            venue_symbol="BTCUSDT",
            bids=(BookLevel(D("101"), D("10")),),
            asks=(BookLevel(D("101.1"), D("10")),),
            received_at=1010,
        ),
        ("beta", MarketKind.PERP, "BTCUSDT"): OrderBook(
            exchange="beta",
            market=MarketKind.PERP,
            venue_symbol="BTCUSDT",
            bids=(BookLevel(D("101"), D("10")),),
            asks=(BookLevel(D("101.1"), D("10")),),
            received_at=1010,
        ),
    }


class PaperTraderTests(unittest.TestCase):
    def test_opens_persists_and_closes_converged_trade(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "paper.sqlite3")
            trader = PaperTrader(make_config(storage.path), storage)
            opened = trader.process([opportunity()], {}, now=1000)
            self.assertEqual(opened.opened, 1)
            self.assertEqual(storage.paper_stats().open_trades, 1)

            closed = trader.process([], closing_books(), now=1010)
            stats = storage.paper_stats()
            self.assertEqual(closed.closed, 1)
            self.assertEqual(stats.open_trades, 0)
            self.assertEqual(stats.closed_trades, 1)
            self.assertGreater(stats.realized_pnl, D("0"))
            storage.close()


if __name__ == "__main__":
    unittest.main()
