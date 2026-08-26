from __future__ import annotations

import unittest
from decimal import Decimal

from arbitrage_scanner.exchanges.binance import BinanceClient
from arbitrage_scanner.exchanges.bybit import BybitClient
from arbitrage_scanner.exchanges.mexc import MexcClient
from arbitrage_scanner.exchanges.okx import OkxClient
from arbitrage_scanner.models import MarketKind, Quote


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)

    async def get_json(self, url, params=None):
        if not self.responses:
            raise AssertionError(f"Unexpected request: {url}")
        return self.responses.pop(0)


class RouteHTTP:
    def __init__(self, routes):
        self.routes = routes

    async def get_json(self, url, params=None):
        for fragment, response in self.routes.items():
            if fragment in url:
                return response
        raise AssertionError(f"Unexpected request: {url} params={params}")


class ExchangeParsingTests(unittest.IsolatedAsyncioTestCase):
    async def test_binance_excludes_inactive_and_wrong_quote_markets(self) -> None:
        http = RouteHTTP(
            {
                "/ticker/bookTicker": [
                    {"symbol": "QNTUSDT", "bidPrice": "63", "bidQty": "10", "askPrice": "64", "askQty": "10"},
                    {"symbol": "BTCUSDT", "bidPrice": "100", "bidQty": "10", "askPrice": "101", "askQty": "10"},
                ],
                "/exchangeInfo": {
                    "symbols": [
                        {"symbol": "QNTUSDT", "status": "BREAK", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
                        {"symbol": "BTCUSDT", "status": "TRADING", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
                        {"symbol": "QNTUSDC", "status": "TRADING", "quoteAsset": "USDC", "contractType": "PERPETUAL"},
                    ]
                },
                "/premiumIndex": [],
                "/fundingInfo": [],
            }
        )
        client = BinanceClient(http, ("*",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(set(quotes), {"BTC"})

    async def test_binance_filters_symbols(self) -> None:
        http = FakeHTTP(
            [[
                {
                    "symbol": "BTCUSDT",
                    "bidPrice": "100",
                    "bidQty": "2",
                    "askPrice": "101",
                    "askQty": "3",
                },
                {
                    "symbol": "UNKNOWNUSDT",
                    "bidPrice": "1",
                    "bidQty": "1",
                    "askPrice": "2",
                    "askQty": "1",
                },
            ]]
        )
        client = BinanceClient(http, ("BTC",), "USDT", 60)
        quotes = await client.fetch_spot_quotes()
        self.assertEqual(list(quotes), ["BTC"])
        self.assertEqual(quotes["BTC"].ask, Decimal("101"))

    async def test_auto_discovery_filters_leveraged_and_excluded_tokens(self) -> None:
        rows = []
        for symbol in ("BTCUSDT", "JUPUSDT", "BTC3LUSDT", "SCAMUSDT"):
            rows.append(
                {
                    "symbol": symbol,
                    "bidPrice": "1",
                    "bidQty": "100",
                    "askPrice": "1.01",
                    "askQty": "100",
                }
            )
        client = BinanceClient(FakeHTTP([rows]), ("*",), "USDT", 60, ("SCAM",))
        quotes = await client.fetch_spot_quotes()
        self.assertEqual(set(quotes), {"BTC", "JUP"})

    async def test_binance_perp_funding_interval(self) -> None:
        http = RouteHTTP(
            {
                "/ticker/bookTicker": [
                    {
                        "symbol": "BTCUSDT",
                        "bidPrice": "100",
                        "bidQty": "2",
                        "askPrice": "101",
                        "askQty": "3",
                    }
                ],
                "/premiumIndex": [
                    {
                        "symbol": "BTCUSDT",
                        "lastFundingRate": "0.0002",
                        "nextFundingTime": "1000",
                    }
                ],
                "/fundingInfo": [
                    {"symbol": "BTCUSDT", "fundingIntervalHours": 4}
                ],
            }
        )
        client = BinanceClient(http, ("BTC",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(quotes["BTC"].funding_rate, Decimal("0.0002"))
        self.assertEqual(quotes["BTC"].funding_interval_hours, Decimal("4"))

    async def test_bybit_converts_funding_minutes_to_hours(self) -> None:
        http = RouteHTTP(
            {
                "/instruments-info": {
                    "retCode": 0,
                    "result": {
                        "list": [{"symbol": "BTCUSDT", "fundingInterval": "240"}]
                    },
                },
                "/tickers": {
                    "retCode": 0,
                    "result": {
                        "list": [
                            {
                                "symbol": "BTCUSDT",
                                "bid1Price": "100",
                                "bid1Size": "2",
                                "ask1Price": "101",
                                "ask1Size": "3",
                                "fundingRate": "0.0001",
                                "nextFundingTime": "1000",
                            }
                        ]
                    },
                },
            }
        )
        client = BybitClient(http, ("BTC",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(quotes["BTC"].funding_interval_hours, Decimal("4"))

    async def test_okx_loads_contract_value(self) -> None:
        http = RouteHTTP(
            {
                "/public/funding-rate": {
                    "code": "0",
                    "data": [
                        {
                            "fundingRate": "0.0001",
                            "fundingTime": "1000",
                            "nextFundingTime": "14401000",
                        }
                    ],
                },
                "/public/instruments": {
                    "code": "0",
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "ctVal": "0.01",
                            "ctMult": "1",
                        }
                    ],
                },
                "/market/tickers": {
                    "code": "0",
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "bidPx": "100",
                            "bidSz": "20",
                            "askPx": "101",
                            "askSz": "30",
                            "ts": "1000",
                        }
                    ],
                },
            }
        )
        client = OkxClient(http, ("BTC",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(quotes["BTC"].quantity_multiplier, Decimal("0.01"))
        self.assertEqual(quotes["BTC"].bid_size, Decimal("0.20"))

    async def test_okx_excludes_tradfi_ticker_collisions(self) -> None:
        http = RouteHTTP(
            {
                "/public/instruments": {
                    "code": "0",
                    "data": [
                        {
                            "instId": "QNT-USDT-SWAP",
                            "ctVal": "1",
                            "ctMult": "1",
                            "state": "live",
                            "settleCcy": "USDT",
                            "ctType": "linear",
                            "instCategory": "3",
                        },
                        {
                            "instId": "BTC-USDT-SWAP",
                            "ctVal": "0.01",
                            "ctMult": "1",
                            "state": "live",
                            "settleCcy": "USDT",
                            "ctType": "linear",
                            "instCategory": "1",
                        },
                    ],
                },
                "/market/tickers": {
                    "code": "0",
                    "data": [
                        {"instId": "QNT-USDT-SWAP", "bidPx": "54", "bidSz": "100", "askPx": "54.1", "askSz": "100"},
                        {"instId": "BTC-USDT-SWAP", "bidPx": "100", "bidSz": "100", "askPx": "101", "askSz": "100"},
                    ],
                },
            }
        )
        client = OkxClient(http, ("*",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(set(quotes), {"BTC"})

    async def test_mexc_loads_contract_value(self) -> None:
        http = RouteHTTP(
            {
                "/contract/funding_rate/": {
                    "success": True,
                    "data": {
                        "fundingRate": "0.0001",
                        "collectCycle": 8,
                        "nextSettleTime": 1000,
                    },
                },
                "/contract/detail": {
                    "success": True,
                    "data": [{"symbol": "BTC_USDT", "contractSize": "0.001"}],
                },
                "/contract/ticker": {
                    "success": True,
                    "data": [
                        {
                            "symbol": "BTC_USDT",
                            "bid1": "100",
                            "bid1Size": "20",
                            "ask1": "101",
                            "ask1Size": "30",
                            "fundingRate": "0.0001",
                            "timestamp": 1000,
                        }
                    ],
                },
            }
        )
        client = MexcClient(http, ("BTC",), "USDT", 60)
        quotes = await client.fetch_perp_quotes()
        self.assertEqual(quotes["BTC"].quantity_multiplier, Decimal("0.001"))
        self.assertEqual(quotes["BTC"].ask_size, Decimal("0.030"))

    async def test_contract_multiplier_is_applied_to_book(self) -> None:
        http = FakeHTTP([])
        client = MexcClient(http, ("BTC",), "USDT", 60)
        quote = Quote(
            exchange="mexc",
            market=MarketKind.PERP,
            base="BTC",
            quote="USDT",
            venue_symbol="BTC_USDT",
            bid=Decimal("100"),
            ask=Decimal("101"),
            bid_size=Decimal("10"),
            ask_size=Decimal("10"),
            received_at=0,
            quantity_multiplier=Decimal("0.001"),
        )
        book = client.build_book(quote, [["100", "20"]], [["101", "30"]])
        self.assertEqual(book.bids[0].quantity, Decimal("0.020"))
        self.assertEqual(book.asks[0].quantity, Decimal("0.030"))


if __name__ == "__main__":
    unittest.main()
