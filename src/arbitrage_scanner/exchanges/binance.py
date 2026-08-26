from __future__ import annotations

import asyncio
from decimal import Decimal

from arbitrage_scanner.models import MarketKind, OrderBook, Quote, ZERO

from .base import ExchangeClient, ExchangeParseError


class BinanceClient(ExchangeClient):
    name = "binance"
    SPOT_BASE = "https://api.binance.com"
    PERP_BASE = "https://fapi.binance.com"

    @staticmethod
    def _active_spot_symbols(payload: object, quote_currency: str) -> set[str]:
        if not isinstance(payload, dict):
            return set()
        return {
            str(item.get("symbol", ""))
            for item in payload.get("symbols", [])
            if str(item.get("status", "")).upper() == "TRADING"
            and str(item.get("quoteAsset", "")).upper() == quote_currency
            and bool(item.get("isSpotTradingAllowed", True))
        }

    @staticmethod
    def _active_perp_symbols(payload: object, quote_currency: str) -> set[str]:
        if not isinstance(payload, dict):
            return set()
        return {
            str(item.get("symbol", ""))
            for item in payload.get("symbols", [])
            if str(item.get("status", "")).upper() == "TRADING"
            and str(item.get("contractType", "")).upper() == "PERPETUAL"
            and str(item.get("quoteAsset", "")).upper() == quote_currency
        }

    async def fetch_spot_quotes(self) -> dict[str, Quote]:
        payload = await self.http.get_json(f"{self.SPOT_BASE}/api/v3/ticker/bookTicker")
        try:
            instruments = await self.http.get_json(f"{self.SPOT_BASE}/api/v3/exchangeInfo")
            active_symbols = self._active_spot_symbols(instruments, self.quote_currency)
        except Exception:
            active_symbols = set()
        received = self.now()
        result: dict[str, Quote] = {}
        for item in payload if isinstance(payload, list) else [payload]:
            symbol = str(item.get("symbol", ""))
            if active_symbols and symbol not in active_symbols:
                continue
            if not symbol.endswith(self.quote_currency):
                continue
            base = symbol[: -len(self.quote_currency)]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bidPrice")), self.dec(item.get("askPrice"))
            if bid <= ZERO or ask <= ZERO:
                continue
            result[base] = Quote(
                exchange=self.name,
                market=MarketKind.SPOT,
                base=base,
                quote=self.quote_currency,
                venue_symbol=symbol,
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bidQty")),
                ask_size=self.dec(item.get("askQty")),
                received_at=received,
            )
        return result

    async def fetch_perp_quotes(self) -> dict[str, Quote]:
        books_task = self.http.get_json(f"{self.PERP_BASE}/fapi/v1/ticker/bookTicker")
        funding_task = self.http.get_json(f"{self.PERP_BASE}/fapi/v1/premiumIndex")
        info_task = self.http.get_json(f"{self.PERP_BASE}/fapi/v1/fundingInfo")
        instruments_task = self.http.get_json(f"{self.PERP_BASE}/fapi/v1/exchangeInfo")
        books, funding, info, instruments = await asyncio.gather(
            books_task, funding_task, info_task, instruments_task, return_exceptions=True
        )
        if isinstance(books, Exception):
            raise books
        funding_items = [] if isinstance(funding, Exception) else funding
        info_items = [] if isinstance(info, Exception) else info
        active_symbols = (
            set()
            if isinstance(instruments, Exception)
            else self._active_perp_symbols(instruments, self.quote_currency)
        )
        funding_map = {
            str(item.get("symbol")): item
            for item in (funding_items if isinstance(funding_items, list) else [funding_items])
        }
        interval_map = {
            str(item.get("symbol")): self.dec(item.get("fundingIntervalHours"), Decimal("8"))
            for item in (info_items if isinstance(info_items, list) else [info_items])
        }
        received = self.now()
        result: dict[str, Quote] = {}
        for item in books if isinstance(books, list) else [books]:
            symbol = str(item.get("symbol", ""))
            if active_symbols and symbol not in active_symbols:
                continue
            if not symbol.endswith(self.quote_currency):
                continue
            base = symbol[: -len(self.quote_currency)]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bidPrice")), self.dec(item.get("askPrice"))
            if bid <= ZERO or ask <= ZERO:
                continue
            funding_item = funding_map.get(symbol, {})
            next_time = funding_item.get("nextFundingTime")
            result[base] = Quote(
                exchange=self.name,
                market=MarketKind.PERP,
                base=base,
                quote=self.quote_currency,
                venue_symbol=symbol,
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bidQty")),
                ask_size=self.dec(item.get("askQty")),
                received_at=received,
                funding_rate=self.dec(funding_item.get("lastFundingRate"))
                if funding_item
                else None,
                funding_interval_hours=interval_map.get(symbol, Decimal("8")),
                next_funding_time_ms=int(next_time) if next_time not in (None, "") else None,
            )
        return result

    async def fetch_order_book(self, quote: Quote) -> OrderBook:
        if quote.market == MarketKind.SPOT:
            url = f"{self.SPOT_BASE}/api/v3/depth"
        else:
            url = f"{self.PERP_BASE}/fapi/v1/depth"
        payload = await self.http.get_json(
            url, {"symbol": quote.venue_symbol, "limit": 100}
        )
        if not isinstance(payload, dict):
            raise ExchangeParseError("Binance returned an invalid order book")
        return self.build_book(quote, payload.get("bids", []), payload.get("asks", []))
