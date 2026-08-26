from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from arbitrage_scanner.models import MarketKind, OrderBook, Quote, ZERO

from .base import ExchangeClient, ExchangeParseError


class MexcClient(ExchangeClient):
    name = "mexc"
    SPOT_BASE = "https://api.mexc.com"
    PERP_BASE = "https://contract.mexc.com"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._funding_cache: dict[str, tuple[Decimal | None, Decimal, int | None]] = {}
        self._funding_loaded_at = 0.0
        self._contract_sizes: dict[str, Decimal] = {}
        self._active_perp_symbols: set[str] = set()
        self._active_spot_symbols: set[str] = set()
        self._contract_sizes_loaded_at = 0.0

    async def _refresh_contract_sizes(self) -> None:
        if time.time() - self._contract_sizes_loaded_at < 3600 and self._contract_sizes:
            return
        payload = await self.http.get_json(f"{self.PERP_BASE}/api/v1/contract/detail")
        if isinstance(payload, dict) and payload.get("success", False):
            data = payload.get("data", [])
            for item in data if isinstance(data, list) else [data]:
                symbol = str(item.get("symbol", ""))
                state = str(item.get("state", "0")).upper()
                if state not in {"0", "1", "TRADING", "ENABLED", "ONLINE"}:
                    continue
                self._active_perp_symbols.add(symbol)
                size = self.dec(item.get("contractSize"))
                if size > ZERO:
                    self._contract_sizes[symbol] = size
        self._contract_sizes_loaded_at = time.time()

    async def _refresh_spot_instruments(self) -> None:
        payload = await self.http.get_json(f"{self.SPOT_BASE}/api/v3/exchangeInfo")
        items = payload.get("symbols", []) if isinstance(payload, dict) else []
        self._active_spot_symbols = {
            str(item.get("symbol", ""))
            for item in items
            if str(item.get("quoteAsset", "")).upper() == self.quote_currency
            and str(item.get("status", "ENABLED")).upper()
            in {"1", "TRADING", "ENABLED", "ONLINE"}
            and bool(item.get("isSpotTradingAllowed", True))
        }

    async def _refresh_funding(self) -> None:
        # The bulk ticker already carries current rates for most contracts.
        # Avoid one request per symbol in the automatically discovered universe.
        if self.auto_discover:
            return
        if time.time() - self._funding_loaded_at < self.funding_refresh_seconds:
            return

        async def fetch(base: str) -> tuple[str, tuple[Decimal | None, Decimal, int | None]]:
            symbol = f"{base}_{self.quote_currency}"
            payload = await self.http.get_json(
                f"{self.PERP_BASE}/api/v1/contract/funding_rate/{symbol}"
            )
            data = payload.get("data", {}) if isinstance(payload, dict) else {}
            rate = self.dec(data.get("fundingRate")) if data else None
            interval = self.dec(data.get("collectCycle"), Decimal("8"))
            next_time = data.get("nextSettleTime")
            return symbol, (
                rate,
                interval if interval > ZERO else Decimal("8"),
                int(next_time) if next_time not in (None, "") else None,
            )

        results = await asyncio.gather(
            *(fetch(base) for base in sorted(self.symbols)), return_exceptions=True
        )
        for result in results:
            if not isinstance(result, Exception):
                symbol, values = result
                self._funding_cache[symbol] = values
        self._funding_loaded_at = time.time()

    async def fetch_spot_quotes(self) -> dict[str, Quote]:
        payload = await self.http.get_json(f"{self.SPOT_BASE}/api/v3/ticker/bookTicker")
        try:
            await self._refresh_spot_instruments()
        except Exception:
            self._active_spot_symbols = set()
        received = self.now()
        result: dict[str, Quote] = {}
        for item in payload if isinstance(payload, list) else [payload]:
            symbol = str(item.get("symbol", ""))
            if self._active_spot_symbols and symbol not in self._active_spot_symbols:
                continue
            if not symbol.endswith(self.quote_currency):
                continue
            base = symbol[: -len(self.quote_currency)]
            if not self.include_base(base):
                continue
            bid = self.dec(item.get("bidPrice") or item.get("bid"))
            ask = self.dec(item.get("askPrice") or item.get("ask"))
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
        await asyncio.gather(
            self._refresh_funding(), self._refresh_contract_sizes(), return_exceptions=True
        )
        payload = await self.http.get_json(f"{self.PERP_BASE}/api/v1/contract/ticker")
        if not isinstance(payload, dict) or not payload.get("success", False):
            raise ExchangeParseError("MEXC returned an invalid contract ticker response")
        data = payload.get("data", [])
        items = data if isinstance(data, list) else [data]
        received = self.now()
        result: dict[str, Quote] = {}
        for item in items:
            symbol = str(item.get("symbol", ""))
            if self._active_perp_symbols and symbol not in self._active_perp_symbols:
                continue
            suffix = f"_{self.quote_currency}"
            if not symbol.endswith(suffix):
                continue
            base = symbol[: -len(suffix)]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bid1")), self.dec(item.get("ask1"))
            if bid <= ZERO or ask <= ZERO:
                continue
            cached_rate, interval, next_time = self._funding_cache.get(
                symbol, (None, Decimal("8"), None)
            )
            raw_ticker_rate = item.get("fundingRate")
            funding_rate = (
                self.dec(raw_ticker_rate)
                if raw_ticker_rate not in (None, "")
                else cached_rate
            )
            timestamp = item.get("timestamp")
            result[base] = Quote(
                exchange=self.name,
                market=MarketKind.PERP,
                base=base,
                quote=self.quote_currency,
                venue_symbol=symbol,
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bid1Size") or item.get("bidSize"))
                * self._contract_sizes.get(symbol, Decimal("1")),
                ask_size=self.dec(item.get("ask1Size") or item.get("askSize"))
                * self._contract_sizes.get(symbol, Decimal("1")),
                received_at=received,
                quantity_multiplier=self._contract_sizes.get(symbol, Decimal("1")),
                exchange_timestamp_ms=int(timestamp) if timestamp not in (None, "") else None,
                funding_rate=funding_rate,
                funding_interval_hours=interval,
                next_funding_time_ms=next_time,
            )
        return result

    async def fetch_order_book(self, quote: Quote) -> OrderBook:
        if quote.market == MarketKind.SPOT:
            payload = await self.http.get_json(
                f"{self.SPOT_BASE}/api/v3/depth",
                {"symbol": quote.venue_symbol, "limit": 100},
            )
            if not isinstance(payload, dict):
                raise ExchangeParseError("MEXC returned an invalid spot order book")
            bids, asks = payload.get("bids", []), payload.get("asks", [])
        else:
            payload = await self.http.get_json(
                f"{self.PERP_BASE}/api/v1/contract/depth/{quote.venue_symbol}",
                {"limit": 100},
            )
            if not isinstance(payload, dict) or not payload.get("success", False):
                raise ExchangeParseError("MEXC returned an invalid contract order book")
            data = payload.get("data", {})
            bids, asks = data.get("bids", []), data.get("asks", [])
        return self.build_book(quote, bids, asks)
