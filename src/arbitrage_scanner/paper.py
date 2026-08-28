from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from .config import ScannerConfig
from .engine import buy_quote_for_base, sell_base_for_quote
from .models import BPS, ONE, ZERO, MarketKind, Opportunity, OpportunityKind, OrderBook, Quote
from .storage import PaperStats, PaperTrade, Storage


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PaperCycle:
    opened: int = 0
    closed: int = 0


class PaperTrader:
    """Depth-aware, persistence-backed simulation for two-legged perp gaps.

    It never calls a private API and cannot place an order. Both legs are
    treated as independently taker-filled from the public books, with an extra
    configurable slippage penalty on every fill.
    """

    def __init__(self, config: ScannerConfig, storage: Storage) -> None:
        self.config = config
        self.settings = config.paper
        self.storage = storage
        self._open: list[PaperTrade] = []
        self._cooldowns: dict[str, float] = {}
        self._last_summary_at = 0.0
        if self.settings.enabled:
            storage.ensure_paper_account(self.settings.initial_balance)
            self._open = storage.load_open_paper_trades()
            self._cooldowns = storage.paper_route_cooldowns()

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    def required_quotes(self, quotes: Iterable[Quote]) -> list[Quote]:
        if not self.enabled or not self._open:
            return []
        wanted = {
            (trade.long_exchange, trade.long_symbol) for trade in self._open
        } | {
            (trade.short_exchange, trade.short_symbol) for trade in self._open
        }
        return [
            quote
            for quote in quotes
            if quote.market == MarketKind.PERP
            and (quote.exchange, quote.venue_symbol) in wanted
        ]

    def process(
        self,
        opportunities: Iterable[Opportunity],
        books: dict[tuple[str, MarketKind, str], OrderBook],
        *,
        now: float | None = None,
    ) -> PaperCycle:
        if not self.enabled:
            return PaperCycle()
        timestamp = time.time() if now is None else now
        closed = self._mark_and_close(books, timestamp)
        opened = self._open_new(opportunities, timestamp)
        self._log_summary(timestamp)
        return PaperCycle(opened=opened, closed=closed)

    def stats(self) -> PaperStats | None:
        if not self.enabled:
            return None
        return self.storage.paper_stats()

    def _mark_and_close(
        self,
        books: dict[tuple[str, MarketKind, str], OrderBook],
        now: float,
    ) -> int:
        closed = 0
        still_open: list[PaperTrade] = []
        slip = self.settings.extra_slippage_bps / BPS
        for trade in self._open:
            long_book = books.get(
                (trade.long_exchange, MarketKind.PERP, trade.long_symbol)
            )
            short_book = books.get(
                (trade.short_exchange, MarketKind.PERP, trade.short_symbol)
            )
            if long_book is None or short_book is None:
                still_open.append(trade)
                continue
            long_proceeds_raw = sell_base_for_quote(long_book, trade.base_quantity)
            short_cover_raw = buy_quote_for_base(short_book, trade.base_quantity)
            if long_proceeds_raw is None or short_cover_raw is None:
                still_open.append(trade)
                continue

            long_proceeds = long_proceeds_raw * (ONE - slip)
            short_cover = short_cover_raw * (ONE + slip)
            long_exit_price = long_proceeds / trade.base_quantity
            short_exit_price = short_cover / trade.base_quantity
            current_gap_bps = (short_exit_price / long_exit_price - ONE) * BPS
            held_seconds = now - trade.opened_at

            reason: str | None = None
            if current_gap_bps <= self.settings.exit_gap_bps:
                reason = "CONVERGED"
            elif current_gap_bps >= (
                trade.initial_gap_bps + self.settings.stop_widening_bps
            ):
                reason = "GAP_STOP"
            elif held_seconds >= self.settings.max_hold_seconds:
                reason = "MAX_HOLD"

            if reason is None:
                still_open.append(trade)
                continue

            long_fee_rate = self.config.fee_bps(
                trade.long_exchange, MarketKind.PERP.value
            ) / BPS
            short_fee_rate = self.config.fee_bps(
                trade.short_exchange, MarketKind.PERP.value
            ) / BPS
            exit_fees = long_proceeds * long_fee_rate + short_cover * short_fee_rate
            price_pnl = (
                long_proceeds
                - trade.long_entry_notional
                + trade.short_entry_notional
                - short_cover
            )
            pnl = price_pnl - trade.entry_fees - exit_fees
            self.storage.close_paper_trade(
                trade,
                closed_at=now,
                reason=reason,
                long_exit_price=long_exit_price,
                short_exit_price=short_exit_price,
                exit_fees=exit_fees,
                pnl=pnl,
            )
            self._cooldowns[trade.route_key] = now
            closed += 1
            LOGGER.info(
                "PAPER_CLOSE strategy=perp_gap trade_id=%s pair=%s "
                "long=%s short=%s reason=%s entry_gap_bps=%.2f "
                "exit_gap_bps=%.2f pnl=%+.4f hold_s=%.0f",
                trade.trade_id,
                trade.pair,
                trade.long_exchange,
                trade.short_exchange,
                reason,
                trade.initial_gap_bps,
                current_gap_bps,
                pnl,
                held_seconds,
            )
        self._open = still_open
        return closed

    def _open_new(self, opportunities: Iterable[Opportunity], now: float) -> int:
        stats = self.storage.paper_stats()
        room = self.settings.max_open_trades - stats.open_trades
        if room <= 0:
            return 0

        grouped: dict[str, Opportunity] = {}
        target = self.settings.notional_per_leg
        for item in opportunities:
            if item.kind != OpportunityKind.PERP_GAP:
                continue
            if item.net_bps < self.settings.entry_min_net_bps:
                continue
            if item.age_seconds < Decimal(str(self.settings.entry_min_age_seconds)):
                continue
            if self.settings.require_asset_verified and not item.asset_verified:
                continue
            if item.notional_used < target * Decimal("0.5"):
                continue
            if item.notional_used > target * Decimal("1.05"):
                continue
            route = self._route_key(item)
            previous = grouped.get(route)
            if previous is None or abs(item.notional_used - target) < abs(
                previous.notional_used - target
            ):
                grouped[route] = item

        open_routes = {trade.route_key for trade in self._open}
        ranked = sorted(grouped.items(), key=lambda pair: pair[1].net_bps, reverse=True)
        opened = 0
        slip = self.settings.extra_slippage_bps / BPS
        available = stats.available_capital
        for route, item in ranked:
            if opened >= room:
                break
            if route in open_routes:
                continue
            last_closed = self._cooldowns.get(route)
            if (
                last_closed is not None
                and now - last_closed < self.settings.cooldown_seconds
            ):
                continue

            long_entry_price = item.buy_vwap * (ONE + slip)
            short_entry_price = item.sell_vwap * (ONE - slip)
            long_notional = item.base_quantity * long_entry_price
            short_notional = item.base_quantity * short_entry_price
            allocated = long_notional + short_notional
            long_fee_rate = self.config.fee_bps(
                item.buy_exchange, MarketKind.PERP.value
            ) / BPS
            short_fee_rate = self.config.fee_bps(
                item.sell_exchange, MarketKind.PERP.value
            ) / BPS
            entry_fees = long_notional * long_fee_rate + short_notional * short_fee_rate
            if allocated + entry_fees > available:
                continue
            initial_gap = (short_entry_price / long_entry_price - ONE) * BPS
            trade = PaperTrade(
                trade_id=uuid.uuid4().hex[:12],
                route_key=route,
                opened_at=now,
                pair=item.pair,
                long_exchange=item.buy_exchange,
                short_exchange=item.sell_exchange,
                long_symbol=item.buy_symbol,
                short_symbol=item.sell_symbol,
                base_quantity=item.base_quantity,
                long_entry_price=long_entry_price,
                short_entry_price=short_entry_price,
                long_entry_notional=long_notional,
                short_entry_notional=short_notional,
                entry_fees=entry_fees,
                initial_gap_bps=initial_gap,
                allocated_capital=allocated,
                asset_verified=item.asset_verified,
            )
            self.storage.save_open_paper_trade(trade)
            self._open.append(trade)
            open_routes.add(route)
            available -= allocated
            opened += 1
            LOGGER.info(
                "PAPER_OPEN strategy=perp_gap trade_id=%s pair=%s "
                "long=%s[%s] short=%s[%s] capital=%.2f per_leg=%.2f "
                "entry_gap_bps=%.2f signal_net_bps=%.2f %s",
                trade.trade_id,
                trade.pair,
                trade.long_exchange,
                trade.long_symbol,
                trade.short_exchange,
                trade.short_symbol,
                trade.allocated_capital,
                item.notional_used,
                trade.initial_gap_bps,
                item.net_bps,
                "VERIFIED" if item.asset_verified else "CHECK_TOKEN",
            )
        return opened

    def _log_summary(self, now: float) -> None:
        if now - self._last_summary_at < self.settings.summary_interval_seconds:
            return
        self._last_summary_at = now
        stats = self.storage.paper_stats()
        elapsed_hours = Decimal(str(max(0.0, now - stats.started_at))) / Decimal("3600")
        projection = "INSUFFICIENT_DATA"
        if (
            elapsed_hours >= self.settings.projection_min_hours
            and stats.closed_trades >= self.settings.projection_min_trades
            and elapsed_hours > ZERO
        ):
            elapsed_days = elapsed_hours / Decimal("24")
            monthly_pnl = stats.realized_pnl / elapsed_days * Decimal("30")
            monthly_pct = monthly_pnl / stats.initial_balance * Decimal("100")
            projection = f"{monthly_pnl:+.2f}USD/{monthly_pct:+.2f}pct"
        LOGGER.info(
            "PAPER_SUMMARY strategy=perp_gap balance=%.2f available=%.2f "
            "reserved=%.2f open=%d closed=%d wins=%d losses=%d "
            "realized_pnl=%+.4f runtime_h=%.2f monthly_projection=%s",
            stats.balance,
            stats.available_capital,
            stats.reserved_capital,
            stats.open_trades,
            stats.closed_trades,
            stats.wins,
            stats.losses,
            stats.realized_pnl,
            elapsed_hours,
            projection,
        )

    @staticmethod
    def _route_key(item: Opportunity) -> str:
        return "|".join(
            (
                item.pair,
                item.buy_exchange,
                item.buy_symbol,
                item.sell_exchange,
                item.sell_symbol,
            )
        )
