from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from arbitrage_scanner.config import (
    ExchangeSettings,
    MarketSettings,
    ScannerConfig,
)
from arbitrage_scanner.engine import (
    OpportunityEngine,
    buy_base_for_quote,
    sell_base_for_quote,
)
from arbitrage_scanner.models import (
    BookLevel,
    Candidate,
    MarketKind,
    OpportunityKind,
    OrderBook,
    Quote,
)


D = Decimal


def make_config(database_path: Path | None = None) -> ScannerConfig:
    return ScannerConfig(
        quote_currency="USDT",
        symbols=("BTC", "ETH"),
        notional_buckets=(D("100"), D("500")),
        poll_interval_seconds=3,
        http_timeout_seconds=2,
        http_retries=0,
        stale_after_seconds=30,
        candidate_gross_bps=D("10"),
        max_depth_candidates_per_scan=20,
        min_alert_net_bps=D("5"),
        record_min_net_bps=D("-20"),
        alert_cooldown_seconds=300,
        alert_improvement_bps=D("5"),
        rebalance_bps=D("5"),
        safety_buffer_bps=D("5"),
        perp_expected_close_slippage_bps=D("4"),
        funding_holding_hours=D("24"),
        funding_refresh_seconds=60,
        database_path=database_path or Path("test.sqlite3"),
        log_level="INFO",
        markets=MarketSettings(spot=True, perpetual=True, funding=True),
        exchanges={
            "alpha": ExchangeSettings(True, D("10"), D("5")),
            "beta": ExchangeSettings(True, D("10"), D("5")),
        },
    )


def quote(
    exchange: str,
    market: MarketKind,
    bid: str,
    ask: str,
    funding: str | None = None,
    interval: str = "8",
) -> Quote:
    return Quote(
        exchange=exchange,
        market=market,
        base="BTC",
        quote="USDT",
        venue_symbol="BTCUSDT",
        bid=D(bid),
        ask=D(ask),
        bid_size=D("10"),
        ask_size=D("10"),
        received_at=time.time(),
        funding_rate=D(funding) if funding is not None else None,
        funding_interval_hours=D(interval),
    )


def book(exchange: str, market: MarketKind, bids, asks) -> OrderBook:
    return OrderBook(
        exchange=exchange,
        market=market,
        venue_symbol="BTCUSDT",
        bids=tuple(BookLevel(D(str(p)), D(str(q))) for p, q in bids),
        asks=tuple(BookLevel(D(str(p)), D(str(q))) for p, q in asks),
        received_at=time.time(),
    )


class OrderBookMathTests(unittest.TestCase):
    def test_walks_multiple_levels(self) -> None:
        buy_book = book(
            "alpha",
            MarketKind.SPOT,
            bids=[("99", "5")],
            asks=[("100", "1"), ("110", "1")],
        )
        base, cost = buy_base_for_quote(buy_book, D("155")) or (None, None)
        self.assertEqual(base, D("1.5"))
        self.assertEqual(cost, D("155"))

        sell_book = book(
            "beta",
            MarketKind.SPOT,
            bids=[("105", "1"), ("104", "1")],
            asks=[("106", "5")],
        )
        self.assertEqual(sell_base_for_quote(sell_book, D("1.5")), D("157"))

    def test_rejects_insufficient_depth(self) -> None:
        shallow = book(
            "alpha",
            MarketKind.SPOT,
            bids=[("99", "1")],
            asks=[("100", "0.1")],
        )
        self.assertIsNone(buy_base_for_quote(shallow, D("100")))
        self.assertIsNone(sell_base_for_quote(shallow, D("2")))


class OpportunityMathTests(unittest.TestCase):
    def test_rejects_confirmed_same_ticker_collision(self) -> None:
        config = replace(
            make_config(),
            symbols=("*",),
            ambiguous_symbols=("AI",),
            exchanges={
                "binance": ExchangeSettings(True, D("10"), D("5")),
                "okx": ExchangeSettings(True, D("10"), D("5")),
            },
        )
        engine = OpportunityEngine(config)
        binance_ai = replace(
            quote("binance", MarketKind.SPOT, "0.0183", "0.0184"),
            base="AI",
            venue_symbol="AIUSDT",
        )
        okx_ai = replace(
            quote("okx", MarketKind.SPOT, "0.0201", "0.0202"),
            base="AI",
            venue_symbol="AI-USDT",
        )
        self.assertEqual(engine.find_candidates([binance_ai, okx_ai]), [])

    def test_accepts_matching_explicit_asset_identities(self) -> None:
        config = replace(
            make_config(),
            symbols=("*",),
            ambiguous_symbols=("AI",),
            exchanges={
                "mexc": ExchangeSettings(True, D("10"), D("5")),
                "okx": ExchangeSettings(True, D("10"), D("5")),
            },
        )
        engine = OpportunityEngine(config)
        mexc_ai = replace(
            quote("mexc", MarketKind.SPOT, "0.0200", "0.0201"),
            base="AI",
            venue_symbol="AIUSDT",
        )
        okx_ai = replace(
            quote("okx", MarketKind.SPOT, "0.0210", "0.0211"),
            base="AI",
            venue_symbol="AI-USDT",
        )
        candidates = engine.find_candidates([mexc_ai, okx_ai])
        self.assertEqual(len(candidates), 1)
        self.assertTrue(candidates[0].asset_verified)

    def test_blocked_transfer_asset_only_disables_spot(self) -> None:
        config = replace(make_config(), blocked_spot_symbols=("BTC",))
        engine = OpportunityEngine(config)
        spot = [
            quote("alpha", MarketKind.SPOT, "99.9", "100"),
            quote("beta", MarketKind.SPOT, "101", "101.1"),
        ]
        perp = [
            quote("alpha", MarketKind.PERP, "99.9", "100"),
            quote("beta", MarketKind.PERP, "101", "101.1"),
        ]
        self.assertEqual(engine.find_candidates(spot), [])
        self.assertEqual(len(engine.find_candidates(perp)), 1)

    def test_never_compares_usdt_with_usdc(self) -> None:
        engine = OpportunityEngine(make_config())
        usdt = quote("alpha", MarketKind.PERP, "99", "100")
        usdc = Quote(
            exchange="beta",
            market=MarketKind.PERP,
            base="BTC",
            quote="USDC",
            venue_symbol="BTCUSDC",
            bid=D("120"),
            ask=D("121"),
            bid_size=D("10"),
            ask_size=D("10"),
            received_at=time.time(),
        )
        self.assertEqual(engine.find_candidates([usdt, usdc]), [])

    def test_spot_costs_and_profit(self) -> None:
        engine = OpportunityEngine(make_config())
        buy_quote = quote("alpha", MarketKind.SPOT, "99.9", "100")
        sell_quote = quote("beta", MarketKind.SPOT, "100.6", "100.7")
        candidate = Candidate(
            kind=OpportunityKind.SPOT_SPOT,
            buy=buy_quote,
            sell=sell_quote,
            approximate_score_bps=D("20"),
        )
        result = engine.evaluate(
            candidate,
            book("alpha", MarketKind.SPOT, [("99.9", "20")], [("100", "20")]),
            book("beta", MarketKind.SPOT, [("100.6", "20")], [("100.7", "20")]),
            D("1000"),
        )
        self.assertIsNotNone(result)
        assert result is not None
        # Gross 60 bps - approximately 20 bps fees - 10 bps rebalance/safety.
        # Sell commission is charged on proceeds, so the exact result is 29.94 bps.
        self.assertAlmostEqual(float(result.net_bps), 29.94, places=2)
        self.assertAlmostEqual(float(result.net_profit), 2.994, places=3)
        self.assertEqual(result.capital_required, D("2000"))
        self.assertAlmostEqual(float(result.return_on_capital_bps), 14.97, places=2)

    def test_funding_normalizes_different_intervals(self) -> None:
        engine = OpportunityEngine(make_config())
        long_quote = quote("alpha", MarketKind.PERP, "99", "100", "0.0001", "8")
        short_quote = quote("beta", MarketKind.PERP, "100", "101", "0.0002", "4")
        # Short receives 0.02%/4h, long pays 0.01%/8h. Over 24 hours:
        # (0.0002/4 - 0.0001/8)*24 = 0.0009 = 9 bps.
        self.assertEqual(engine.projected_funding_bps(long_quote, short_quote), D("9"))

    def test_candidate_discovery(self) -> None:
        engine = OpportunityEngine(make_config())
        candidates = engine.find_candidates(
            [
                quote("alpha", MarketKind.SPOT, "99.9", "100"),
                quote("beta", MarketKind.SPOT, "100.5", "100.6"),
            ]
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].buy.exchange, "alpha")
        self.assertEqual(candidates[0].sell.exchange, "beta")


if __name__ == "__main__":
    unittest.main()
