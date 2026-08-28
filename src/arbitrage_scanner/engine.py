from __future__ import annotations

import itertools
import time
from collections import defaultdict
from decimal import Decimal
from typing import Iterable

from .config import ScannerConfig
from .identity import AssetIdentityRegistry
from .models import (
    BPS,
    ONE,
    ZERO,
    Candidate,
    MarketKind,
    Opportunity,
    OpportunityKind,
    OrderBook,
    Quote,
)


class OpportunityEngine:
    def __init__(self, config: ScannerConfig) -> None:
        self.config = config
        self.identities = AssetIdentityRegistry(
            config.asset_identity_overrides,
            config.ambiguous_symbols,
        )

    def find_candidates(self, quotes: Iterable[Quote]) -> list[Candidate]:
        groups: dict[tuple[MarketKind, str, str], list[Quote]] = defaultdict(list)
        now = time.time()
        for quote in quotes:
            if now - quote.received_at > self.config.stale_after_seconds:
                continue
            groups[(quote.market, quote.base, quote.quote)].append(quote)

        candidates: dict[str, Candidate] = {}
        for (market, _base, _quote), items in groups.items():
            if (
                market == MarketKind.SPOT
                and _base.upper() in self.config.blocked_spot_symbols
            ):
                continue
            for buy, sell in itertools.permutations(items, 2):
                if buy.exchange == sell.exchange or buy.ask <= ZERO or sell.bid <= ZERO:
                    continue
                same_asset, identity_verified = self.identities.compare(buy, sell)
                if not same_asset:
                    continue
                asset_verified = identity_verified or self.config.asset_verified(_base)
                price_gap_bps = (sell.bid / buy.ask - ONE) * BPS
                if price_gap_bps > self.config.max_candidate_gross_bps:
                    # Extreme discrepancies in an automatically discovered
                    # universe are usually stale markets or ticker collisions.
                    continue
                top_book_notional = min(
                    buy.ask * buy.ask_size,
                    sell.bid * sell.bid_size,
                )
                if top_book_notional < self.config.min_top_book_notional:
                    continue
                funding_bps = self.projected_funding_bps(buy, sell)

                if market == MarketKind.SPOT:
                    if price_gap_bps < self.config.candidate_gross_bps:
                        continue
                    candidate = Candidate(
                        kind=OpportunityKind.SPOT_SPOT,
                        buy=buy,
                        sell=sell,
                        approximate_score_bps=self._approximate_net_bps(
                            OpportunityKind.SPOT_SPOT, buy, sell, price_gap_bps, ZERO
                        ),
                        asset_verified=asset_verified,
                    )
                    candidates[candidate.key] = candidate
                    continue

                if price_gap_bps >= self.config.candidate_gross_bps:
                    candidate = Candidate(
                        kind=OpportunityKind.PERP_GAP,
                        buy=buy,
                        sell=sell,
                        approximate_score_bps=self._approximate_net_bps(
                            OpportunityKind.PERP_GAP,
                            buy,
                            sell,
                            price_gap_bps,
                            ZERO,
                        ),
                        # Convergence time is unknown, so a price-gap alert does
                        # not assume that today's funding persists for 24 hours.
                        funding_projection_bps=ZERO,
                        asset_verified=asset_verified,
                    )
                    candidates[candidate.key] = candidate

                if self.config.markets.funding and funding_bps >= self.config.candidate_gross_bps:
                    approximate = self._approximate_net_bps(
                        OpportunityKind.FUNDING,
                        buy,
                        sell,
                        price_gap_bps,
                        funding_bps,
                    )
                    if approximate >= self.config.record_min_net_bps:
                        candidate = Candidate(
                            kind=OpportunityKind.FUNDING,
                            buy=buy,
                            sell=sell,
                            approximate_score_bps=approximate,
                            funding_projection_bps=funding_bps,
                            asset_verified=asset_verified,
                        )
                        candidates[candidate.key] = candidate

        ranked = sorted(
            candidates.values(), key=lambda item: item.approximate_score_bps, reverse=True
        )
        selected: list[Candidate] = []
        per_pair: dict[tuple[OpportunityKind, str], int] = defaultdict(int)
        for candidate in ranked:
            group = (candidate.kind, candidate.buy.pair)
            if per_pair[group] >= self.config.max_routes_per_pair:
                continue
            selected.append(candidate)
            per_pair[group] += 1
            if len(selected) >= self.config.max_depth_candidates_per_scan:
                break
        return selected

    def projected_funding_bps(self, buy: Quote, sell: Quote) -> Decimal:
        """Projected long-cheap/short-expensive funding for the configured horizon.

        A positive funding rate is treated as paid by longs and received by shorts.
        Current rates are only a scenario input; they are not assumed guaranteed.
        """
        if buy.funding_rate is None or sell.funding_rate is None:
            return ZERO
        buy_interval = buy.funding_interval_hours or Decimal("8")
        sell_interval = sell.funding_interval_hours or Decimal("8")
        if buy_interval <= ZERO or sell_interval <= ZERO:
            return ZERO
        hourly_net = sell.funding_rate / sell_interval - buy.funding_rate / buy_interval
        return hourly_net * self.config.funding_holding_hours * BPS

    def _approximate_net_bps(
        self,
        kind: OpportunityKind,
        buy: Quote,
        sell: Quote,
        price_gap_bps: Decimal,
        funding_bps: Decimal,
    ) -> Decimal:
        buy_fee = self.config.fee_bps(buy.exchange, buy.market.value)
        sell_fee = self.config.fee_bps(sell.exchange, sell.market.value)
        if kind == OpportunityKind.SPOT_SPOT:
            costs = (
                buy_fee
                + sell_fee
                + self.config.rebalance_bps
                + self.config.safety_buffer_bps
            )
            return price_gap_bps - costs
        costs = (
            Decimal("2") * (buy_fee + sell_fee)
            + self.config.perp_expected_close_slippage_bps
            + self.config.safety_buffer_bps
        )
        return price_gap_bps + funding_bps - costs

    def evaluate(
        self,
        candidate: Candidate,
        buy_book: OrderBook,
        sell_book: OrderBook,
        requested_notional: Decimal,
        age_seconds: Decimal = ZERO,
    ) -> Opportunity | None:
        if candidate.buy.quote != candidate.sell.quote:
            return None
        if (
            buy_book.exchange != candidate.buy.exchange
            or sell_book.exchange != candidate.sell.exchange
            or buy_book.market != candidate.buy.market
            or sell_book.market != candidate.sell.market
            or buy_book.venue_symbol != candidate.buy.venue_symbol
            or sell_book.venue_symbol != candidate.sell.venue_symbol
        ):
            return None
        now = time.time()
        if (
            now - buy_book.received_at > self.config.stale_after_seconds
            or now - sell_book.received_at > self.config.stale_after_seconds
        ):
            return None
        if (
            not buy_book.asks
            or not buy_book.bids
            or not sell_book.asks
            or not sell_book.bids
            or buy_book.bids[0].price >= buy_book.asks[0].price
            or sell_book.bids[0].price >= sell_book.asks[0].price
        ):
            return None
        bought = buy_base_for_quote(buy_book, requested_notional)
        if bought is None:
            return None
        base_quantity, buy_cost = bought
        sold = sell_base_for_quote(sell_book, base_quantity)
        if sold is None:
            return None
        sell_proceeds = sold
        if buy_cost <= ZERO or sell_proceeds <= ZERO or base_quantity <= ZERO:
            return None

        buy_vwap = buy_cost / base_quantity
        sell_vwap = sell_proceeds / base_quantity
        gross_bps = (sell_proceeds / buy_cost - ONE) * BPS

        buy_fee_rate = self.config.fee_bps(
            candidate.buy.exchange, candidate.buy.market.value
        ) / BPS
        sell_fee_rate = self.config.fee_bps(
            candidate.sell.exchange, candidate.sell.market.value
        ) / BPS
        fees = buy_cost * buy_fee_rate + sell_proceeds * sell_fee_rate

        if candidate.kind == OpportunityKind.SPOT_SPOT:
            other_cost_rate = (
                self.config.rebalance_bps + self.config.safety_buffer_bps
            ) / BPS
            other_cost = buy_cost * other_cost_rate
        else:
            estimated_close_fees = buy_cost * (buy_fee_rate + sell_fee_rate)
            close_and_safety_rate = (
                self.config.perp_expected_close_slippage_bps
                + self.config.safety_buffer_bps
            ) / BPS
            other_cost = estimated_close_fees + buy_cost * close_and_safety_rate

        funding_projection = buy_cost * candidate.funding_projection_bps / BPS
        net_profit = sell_proceeds - buy_cost - fees - other_cost + funding_projection
        fee_bps = fees / buy_cost * BPS
        other_cost_bps = other_cost / buy_cost * BPS
        net_bps = net_profit / buy_cost * BPS
        capital_required = buy_cost * Decimal("2")
        return_on_capital_bps = net_profit / capital_required * BPS

        return Opportunity(
            observed_at=time.time(),
            kind=candidate.kind,
            pair=candidate.buy.pair,
            buy_exchange=candidate.buy.exchange,
            sell_exchange=candidate.sell.exchange,
            buy_symbol=candidate.buy.venue_symbol,
            sell_symbol=candidate.sell.venue_symbol,
            notional_requested=requested_notional,
            notional_used=buy_cost,
            base_quantity=base_quantity,
            buy_vwap=buy_vwap,
            sell_vwap=sell_vwap,
            gross_bps=gross_bps,
            fee_bps=fee_bps,
            other_cost_bps=other_cost_bps,
            funding_projection_bps=candidate.funding_projection_bps,
            net_bps=net_bps,
            net_profit=net_profit,
            age_seconds=age_seconds,
            asset_verified=candidate.asset_verified,
            capital_required=capital_required,
            return_on_capital_bps=return_on_capital_bps,
        )


def buy_base_for_quote(
    book: OrderBook, quote_budget: Decimal
) -> tuple[Decimal, Decimal] | None:
    """Walk asks and return (base quantity, actual quote cost)."""
    remaining = quote_budget
    base_quantity = ZERO
    spent = ZERO
    for level in book.asks:
        if remaining <= ZERO:
            break
        available_cost = level.price * level.quantity
        take_cost = min(remaining, available_cost)
        take_base = take_cost / level.price
        spent += take_cost
        base_quantity += take_base
        remaining -= take_cost
    tolerance = max(Decimal("0.00000001"), quote_budget * Decimal("0.000000001"))
    if remaining > tolerance:
        return None
    return base_quantity, spent


def sell_base_for_quote(book: OrderBook, base_quantity: Decimal) -> Decimal | None:
    """Walk bids and return quote proceeds for an exact base quantity."""
    remaining = base_quantity
    proceeds = ZERO
    for level in book.bids:
        if remaining <= ZERO:
            break
        take_base = min(remaining, level.quantity)
        proceeds += take_base * level.price
        remaining -= take_base
    tolerance = max(Decimal("0.000000000001"), base_quantity * Decimal("0.000000001"))
    if remaining > tolerance:
        return None
    return proceeds


def buy_quote_for_base(book: OrderBook, base_quantity: Decimal) -> Decimal | None:
    """Walk asks and return quote cost for an exact base quantity."""
    remaining = base_quantity
    cost = ZERO
    for level in book.asks:
        if remaining <= ZERO:
            break
        take_base = min(remaining, level.quantity)
        cost += take_base * level.price
        remaining -= take_base
    tolerance = max(Decimal("0.000000000001"), base_quantity * Decimal("0.000000001"))
    if remaining > tolerance:
        return None
    return cost
