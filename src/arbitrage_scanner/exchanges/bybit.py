from __future__ import annotations

import time
from decimal import Decimal

from arbitrage_scanner.models import MarketKind, OrderBook, Quote, ZERO

from .base import ExchangeClient, ExchangeParseError


class BybitClient(ExchangeClient):
    name = "bybit"
    BASE = "https://api.bybit.com"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._funding_intervals: dict[str, Decimal] = {}
        self._intervals_loaded_at = 0.0

    async def _load_funding_intervals(self) -> None:
        if time.time() - self._intervals_loaded_at < 3600 and self._funding_intervals:
            return
        payload = await self.http.get_json(
            f"{self.BASE}/v5/market/instruments-info",
            {"category": "linear", "limit": 1000},
        )
        items = payload.get("result", {}).get("list", []) if isinstance(payload, dict) else []
        for item in items:
            symbol = str(item.get("symbol", ""))
            minutes = self.dec(item.get("fundingInterval"))
            if minutes > ZERO:
                self._funding_intervals[symbol] = minutes / Decimal("60")
        self._intervals_loaded_at = time.time()

    async def _fetch_tickers(self, category: str) -> list[dict]:
        payload = await self.http.get_json(
            f"{self.BASE}/v5/market/tickers", {"category": category}
        )
        if not isinstance(payload, dict) or int(payload.get("retCode", -1)) != 0:
            raise ExchangeParseError(f"Bybit returned an invalid {category} ticker response")
        return payload.get("result", {}).get("list", [])

    def _parse_quotes(self, items: list[dict], market: MarketKind) -> dict[str, Quote]:
        received = self.now()
        result: dict[str, Quote] = {}
        for item in items:
            symbol = str(item.get("symbol", ""))
            if not symbol.endswith(self.quote_currency):
                continue
            base = symbol[: -len(self.quote_currency)]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bid1Price")), self.dec(item.get("ask1Price"))
            if bid <= ZERO or ask <= ZERO:
                continue
            funding_rate = None
            funding_interval = None
            next_time = None
            if market == MarketKind.PERP:
                raw_funding = item.get("fundingRate")
                funding_rate = self.dec(raw_funding) if raw_funding not in (None, "") else None
                funding_interval = self._funding_intervals.get(symbol, Decimal("8"))
                raw_next = item.get("nextFundingTime")
                next_time = int(raw_next) if raw_next not in (None, "") else None
            result[base] = Quote(
                exchange=self.name,
                market=market,
                base=base,
                quote=self.quote_currency,
                venue_symbol=symbol,
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bid1Size")),
                ask_size=self.dec(item.get("ask1Size")),
                received_at=received,
                funding_rate=funding_rate,
                funding_interval_hours=funding_interval,
                next_funding_time_ms=next_time,
            )
        return result

    async def fetch_spot_quotes(self) -> dict[str, Quote]:
        return self._parse_quotes(await self._fetch_tickers("spot"), MarketKind.SPOT)

    async def fetch_perp_quotes(self) -> dict[str, Quote]:
        try:
            await self._load_funding_intervals()
        except Exception:
            # The scanner can still use the conservative default interval.
            pass
        return self._parse_quotes(await self._fetch_tickers("linear"), MarketKind.PERP)

    async def fetch_order_book(self, quote: Quote) -> OrderBook:
        category = "spot" if quote.market == MarketKind.SPOT else "linear"
        payload = await self.http.get_json(
            f"{self.BASE}/v5/market/orderbook",
            {"category": category, "symbol": quote.venue_symbol, "limit": 50},
        )
        if not isinstance(payload, dict) or int(payload.get("retCode", -1)) != 0:
            raise ExchangeParseError("Bybit returned an invalid order book")
        data = payload.get("result", {})
        return self.build_book(quote, data.get("b", []), data.get("a", []))

