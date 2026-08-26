from __future__ import annotations

import time
from abc import ABC, abstractmethod
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from arbitrage_scanner.http_client import HTTPClient
from arbitrage_scanner.models import BookLevel, MarketKind, OrderBook, Quote, ZERO


class ExchangeParseError(RuntimeError):
    pass


class ExchangeClient(ABC):
    name: str

    def __init__(
        self,
        http: HTTPClient,
        symbols: tuple[str, ...],
        quote_currency: str,
        funding_refresh_seconds: float,
        excluded_symbols: tuple[str, ...] = (),
    ) -> None:
        self.http = http
        self.symbols = frozenset(symbols)
        self.auto_discover = not self.symbols or "*" in self.symbols
        self.excluded_symbols = frozenset(item.upper() for item in excluded_symbols)
        self.quote_currency = quote_currency
        self.funding_refresh_seconds = funding_refresh_seconds

    @abstractmethod
    async def fetch_spot_quotes(self) -> dict[str, Quote]:
        raise NotImplementedError

    @abstractmethod
    async def fetch_perp_quotes(self) -> dict[str, Quote]:
        raise NotImplementedError

    @abstractmethod
    async def fetch_order_book(self, quote: Quote) -> OrderBook:
        raise NotImplementedError

    def include_base(self, base: str) -> bool:
        normalized = base.upper().strip()
        if not normalized or normalized == self.quote_currency:
            return False
        if normalized in self.excluded_symbols:
            return False
        if not self.auto_discover:
            return normalized in self.symbols
        # Common exchange-issued leveraged tokens. UP/DOWN require at least a
        # three-character underlying prefix so legitimate short tickers such as
        # JUP are not discarded.
        leveraged_suffixes = ("3L", "3S", "5L", "5S", "BULL", "BEAR")
        if normalized.endswith(leveraged_suffixes):
            return False
        for suffix in ("UP", "DOWN"):
            if normalized.endswith(suffix) and len(normalized[: -len(suffix)]) >= 3:
                return False
        return len(normalized) <= 32 and normalized.replace("_", "").isalnum()

    @staticmethod
    def now() -> float:
        return time.time()

    @staticmethod
    def dec(value: Any, default: Decimal = ZERO) -> Decimal:
        if value in (None, ""):
            return default
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return default

    def build_book(
        self,
        quote: Quote,
        bids: Iterable[Iterable[Any]],
        asks: Iterable[Iterable[Any]],
    ) -> OrderBook:
        parsed_bids = tuple(
            BookLevel(self.dec(level[0]), self.dec(level[1]) * quote.quantity_multiplier)
            for level in bids
            if len(level) >= 2 and self.dec(level[0]) > ZERO and self.dec(level[1]) > ZERO
        )
        parsed_asks = tuple(
            BookLevel(self.dec(level[0]), self.dec(level[1]) * quote.quantity_multiplier)
            for level in asks
            if len(level) >= 2 and self.dec(level[0]) > ZERO and self.dec(level[1]) > ZERO
        )
        if not parsed_bids or not parsed_asks:
            raise ExchangeParseError(
                f"{self.name} returned an empty {quote.market} book for {quote.venue_symbol}"
            )
        best_bid = max(item.price for item in parsed_bids)
        best_ask = min(item.price for item in parsed_asks)
        if best_bid >= best_ask:
            raise ExchangeParseError(
                f"{self.name} returned a crossed {quote.market} book for "
                f"{quote.venue_symbol}: bid={best_bid} ask={best_ask}"
            )
        return OrderBook(
            exchange=self.name,
            market=quote.market,
            venue_symbol=quote.venue_symbol,
            bids=tuple(sorted(parsed_bids, key=lambda item: item.price, reverse=True)),
            asks=tuple(sorted(parsed_asks, key=lambda item: item.price)),
            received_at=self.now(),
        )
