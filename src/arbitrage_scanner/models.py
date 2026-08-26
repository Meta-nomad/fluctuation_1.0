from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any


ZERO = Decimal("0")
ONE = Decimal("1")
BPS = Decimal("10000")


class MarketKind(StrEnum):
    SPOT = "spot"
    PERP = "perp"


class OpportunityKind(StrEnum):
    SPOT_SPOT = "spot_spot"
    PERP_GAP = "perp_gap"
    FUNDING = "funding"


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Quote:
    exchange: str
    market: MarketKind
    base: str
    quote: str
    venue_symbol: str
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    received_at: float
    # Number of base-asset units represented by one quantity unit in the venue
    # order book. Spot and most linear contracts use 1; some venues publish
    # derivative depth in contracts and require a contract-value multiplier.
    quantity_multiplier: Decimal = ONE
    exchange_timestamp_ms: int | None = None
    funding_rate: Decimal | None = None
    funding_interval_hours: Decimal | None = None
    next_funding_time_ms: int | None = None

    @property
    def pair(self) -> str:
        return f"{self.base}/{self.quote}"


@dataclass(frozen=True, slots=True)
class OrderBook:
    exchange: str
    market: MarketKind
    venue_symbol: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    received_at: float


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: OpportunityKind
    buy: Quote
    sell: Quote
    approximate_score_bps: Decimal
    funding_projection_bps: Decimal = ZERO
    asset_verified: bool = True

    @property
    def key(self) -> str:
        return ":".join(
            (
                self.kind,
                self.buy.pair,
                self.buy.exchange,
                self.buy.venue_symbol,
                self.sell.exchange,
                self.sell.venue_symbol,
            )
        )


@dataclass(frozen=True, slots=True)
class Opportunity:
    observed_at: float
    kind: OpportunityKind
    pair: str
    buy_exchange: str
    sell_exchange: str
    buy_symbol: str
    sell_symbol: str
    notional_requested: Decimal
    notional_used: Decimal
    base_quantity: Decimal
    buy_vwap: Decimal
    sell_vwap: Decimal
    gross_bps: Decimal
    fee_bps: Decimal
    other_cost_bps: Decimal
    funding_projection_bps: Decimal
    net_bps: Decimal
    net_profit: Decimal
    age_seconds: Decimal
    asset_verified: bool = True
    capital_required: Decimal = ZERO
    return_on_capital_bps: Decimal = ZERO

    @property
    def key(self) -> str:
        return ":".join(
            (
                self.kind,
                self.pair,
                self.buy_exchange,
                self.sell_exchange,
                str(self.notional_requested),
            )
        )

    def to_jsonable(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["kind"] = self.kind.value
        for key, value in tuple(payload.items()):
            if isinstance(value, Decimal):
                payload[key] = str(value)
        return payload


def decimal_or_none(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    return Decimal(str(value))


def positive_decimal(value: Any) -> Decimal | None:
    result = decimal_or_none(value)
    if result is None or result <= ZERO:
        return None
    return result
