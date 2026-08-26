from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from arbitrage_scanner.models import MarketKind, OrderBook, Quote, ZERO

from .base import ExchangeClient, ExchangeParseError


class OkxClient(ExchangeClient):
    name = "okx"
    BASE = "https://www.okx.com"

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
        payload = await self.http.get_json(
            f"{self.BASE}/api/v5/public/instruments", {"instType": "SWAP"}
        )
        data = payload.get("data", []) if isinstance(payload, dict) else []
        for item in data:
            symbol = str(item.get("instId", ""))
            parts = symbol.split("-")
            state = str(item.get("state", "live")).lower()
            settle = str(item.get("settleCcy", self.quote_currency)).upper()
            contract_type = str(item.get("ctType", "linear")).lower()
            # OKX reuses crypto-like symbols for TradFi derivatives. For
            # example, QNT-USDT-SWAP can represent QNT equity while QNTUSDT on
            # crypto venues represents Quant. The API documents category 1 as
            # crypto, 3 as stocks, 4 commodities, 5 FX and 6 bonds.
            instrument_category = str(item.get("instCategory", "1"))
            if not (
                len(parts) == 3
                and parts[1] == self.quote_currency
                and parts[2] == "SWAP"
                and state == "live"
                and settle == self.quote_currency
                and contract_type == "linear"
                and instrument_category in {"", "1"}
            ):
                continue
            self._active_perp_symbols.add(symbol)
            contract_value = self.dec(item.get("ctVal"))
            contract_multiplier = self.dec(item.get("ctMult"), Decimal("1"))
            size = contract_value * contract_multiplier
            if size > ZERO:
                self._contract_sizes[symbol] = size
        self._contract_sizes_loaded_at = time.time()

    async def _refresh_spot_instruments(self) -> None:
        payload = await self.http.get_json(
            f"{self.BASE}/api/v5/public/instruments", {"instType": "SPOT"}
        )
        data = payload.get("data", []) if isinstance(payload, dict) else []
        self._active_spot_symbols = {
            str(item.get("instId", ""))
            for item in data
            if str(item.get("state", "live")).lower() == "live"
            and str(item.get("quoteCcy", self.quote_currency)).upper()
            == self.quote_currency
        }

    async def _fetch_tickers(self, inst_type: str) -> list[dict]:
        payload = await self.http.get_json(
            f"{self.BASE}/api/v5/market/tickers", {"instType": inst_type}
        )
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ExchangeParseError(f"OKX returned an invalid {inst_type} ticker response")
        return payload.get("data", [])

    async def _refresh_funding(self) -> None:
        # OKX exposes this endpoint per instrument. Querying every discovered
        # market would create hundreds of requests per refresh, so automatic
        # mode keeps funding unset and focuses on price-gap scanning.
        if self.auto_discover:
            return
        if time.time() - self._funding_loaded_at < self.funding_refresh_seconds:
            return

        async def fetch(base: str) -> tuple[str, tuple[Decimal | None, Decimal, int | None]]:
            symbol = f"{base}-{self.quote_currency}-SWAP"
            payload = await self.http.get_json(
                f"{self.BASE}/api/v5/public/funding-rate", {"instId": symbol}
            )
            data = payload.get("data", []) if isinstance(payload, dict) else []
            if not data:
                return symbol, (None, Decimal("8"), None)
            item = data[0]
            rate = self.dec(item.get("fundingRate"))
            next_time = item.get("nextFundingTime")
            current_time = item.get("fundingTime")
            interval = Decimal("8")
            if next_time not in (None, "") and current_time not in (None, ""):
                difference = Decimal(str(int(next_time) - int(current_time))) / Decimal("3600000")
                if difference > ZERO:
                    interval = difference
            return symbol, (
                rate,
                interval,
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

    def _parse_spot(self, items: list[dict]) -> dict[str, Quote]:
        received = self.now()
        result: dict[str, Quote] = {}
        for item in items:
            parts = str(item.get("instId", "")).split("-")
            if len(parts) != 2 or parts[1] != self.quote_currency:
                continue
            if self._active_spot_symbols and str(item.get("instId")) not in self._active_spot_symbols:
                continue
            base = parts[0]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bidPx")), self.dec(item.get("askPx"))
            if bid <= ZERO or ask <= ZERO:
                continue
            timestamp = item.get("ts")
            result[base] = Quote(
                exchange=self.name,
                market=MarketKind.SPOT,
                base=base,
                quote=self.quote_currency,
                venue_symbol=str(item.get("instId")),
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bidSz")),
                ask_size=self.dec(item.get("askSz")),
                received_at=received,
                exchange_timestamp_ms=int(timestamp) if timestamp not in (None, "") else None,
            )
        return result

    def _parse_perp(self, items: list[dict]) -> dict[str, Quote]:
        received = self.now()
        result: dict[str, Quote] = {}
        for item in items:
            symbol = str(item.get("instId", ""))
            parts = symbol.split("-")
            if len(parts) != 3 or parts[1] != self.quote_currency or parts[2] != "SWAP":
                continue
            if self._active_perp_symbols and symbol not in self._active_perp_symbols:
                continue
            base = parts[0]
            if not self.include_base(base):
                continue
            bid, ask = self.dec(item.get("bidPx")), self.dec(item.get("askPx"))
            if bid <= ZERO or ask <= ZERO:
                continue
            funding_rate, interval, next_time = self._funding_cache.get(
                symbol, (None, Decimal("8"), None)
            )
            timestamp = item.get("ts")
            result[base] = Quote(
                exchange=self.name,
                market=MarketKind.PERP,
                base=base,
                quote=self.quote_currency,
                venue_symbol=symbol,
                bid=bid,
                ask=ask,
                bid_size=self.dec(item.get("bidSz"))
                * self._contract_sizes.get(symbol, Decimal("1")),
                ask_size=self.dec(item.get("askSz"))
                * self._contract_sizes.get(symbol, Decimal("1")),
                received_at=received,
                quantity_multiplier=self._contract_sizes.get(symbol, Decimal("1")),
                exchange_timestamp_ms=int(timestamp) if timestamp not in (None, "") else None,
                funding_rate=funding_rate,
                funding_interval_hours=interval,
                next_funding_time_ms=next_time,
            )
        return result

    async def fetch_spot_quotes(self) -> dict[str, Quote]:
        try:
            await self._refresh_spot_instruments()
        except Exception:
            self._active_spot_symbols = set()
        return self._parse_spot(await self._fetch_tickers("SPOT"))

    async def fetch_perp_quotes(self) -> dict[str, Quote]:
        await asyncio.gather(
            self._refresh_funding(), self._refresh_contract_sizes(), return_exceptions=True
        )
        return self._parse_perp(await self._fetch_tickers("SWAP"))

    async def fetch_order_book(self, quote: Quote) -> OrderBook:
        payload = await self.http.get_json(
            f"{self.BASE}/api/v5/market/books",
            {"instId": quote.venue_symbol, "sz": 50},
        )
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise ExchangeParseError("OKX returned an invalid order book")
        data = payload.get("data", [])
        if not data:
            raise ExchangeParseError("OKX returned an empty order book")
        return self.build_book(quote, data[0].get("bids", []), data[0].get("asks", []))
