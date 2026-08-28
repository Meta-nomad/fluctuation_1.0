from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .models import Opportunity


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS opportunity_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at REAL NOT NULL,
    kind TEXT NOT NULL,
    pair TEXT NOT NULL,
    buy_exchange TEXT NOT NULL,
    sell_exchange TEXT NOT NULL,
    buy_symbol TEXT NOT NULL,
    sell_symbol TEXT NOT NULL,
    notional_requested TEXT NOT NULL,
    notional_used TEXT NOT NULL,
    base_quantity TEXT NOT NULL,
    buy_vwap TEXT NOT NULL,
    sell_vwap TEXT NOT NULL,
    gross_bps TEXT NOT NULL,
    fee_bps TEXT NOT NULL,
    other_cost_bps TEXT NOT NULL,
    funding_projection_bps TEXT NOT NULL,
    net_bps TEXT NOT NULL,
    net_profit TEXT NOT NULL,
    age_seconds TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_opportunity_time
    ON opportunity_observations(observed_at);
CREATE INDEX IF NOT EXISTS idx_opportunity_route
    ON opportunity_observations(kind, pair, buy_exchange, sell_exchange);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at REAL NOT NULL,
    quote_count INTEGER NOT NULL,
    candidate_count INTEGER NOT NULL,
    opportunity_count INTEGER NOT NULL,
    error_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    initial_balance TEXT NOT NULL,
    balance TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_trades (
    trade_id TEXT PRIMARY KEY,
    route_key TEXT NOT NULL,
    status TEXT NOT NULL,
    opened_at REAL NOT NULL,
    closed_at REAL,
    pair TEXT NOT NULL,
    long_exchange TEXT NOT NULL,
    short_exchange TEXT NOT NULL,
    long_symbol TEXT NOT NULL,
    short_symbol TEXT NOT NULL,
    base_quantity TEXT NOT NULL,
    long_entry_price TEXT NOT NULL,
    short_entry_price TEXT NOT NULL,
    long_entry_notional TEXT NOT NULL,
    short_entry_notional TEXT NOT NULL,
    entry_fees TEXT NOT NULL,
    initial_gap_bps TEXT NOT NULL,
    allocated_capital TEXT NOT NULL,
    asset_verified INTEGER NOT NULL,
    close_reason TEXT,
    long_exit_price TEXT,
    short_exit_price TEXT,
    exit_fees TEXT,
    pnl TEXT,
    holding_seconds TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_trade_status
    ON paper_trades(status, opened_at);
CREATE INDEX IF NOT EXISTS idx_paper_trade_route
    ON paper_trades(route_key, opened_at);
"""


@dataclass(frozen=True, slots=True)
class ReportRow:
    kind: str
    pair: str
    buy_exchange: str
    sell_exchange: str
    observations: int
    median_net_bps: float
    max_net_bps: float
    median_profit: float
    max_profit: float
    median_age_seconds: float
    max_age_seconds: float


@dataclass(frozen=True, slots=True)
class PaperTrade:
    trade_id: str
    route_key: str
    opened_at: float
    pair: str
    long_exchange: str
    short_exchange: str
    long_symbol: str
    short_symbol: str
    base_quantity: Decimal
    long_entry_price: Decimal
    short_entry_price: Decimal
    long_entry_notional: Decimal
    short_entry_notional: Decimal
    entry_fees: Decimal
    initial_gap_bps: Decimal
    allocated_capital: Decimal
    asset_verified: bool


@dataclass(frozen=True, slots=True)
class PaperStats:
    started_at: float
    initial_balance: Decimal
    balance: Decimal
    open_trades: int
    closed_trades: int
    wins: int
    losses: int
    reserved_capital: Decimal

    @property
    def realized_pnl(self) -> Decimal:
        return self.balance - self.initial_balance

    @property
    def available_capital(self) -> Decimal:
        return self.balance - self.reserved_capital


class Storage:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.executescript(SCHEMA)
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def save_opportunities(self, opportunities: list[Opportunity]) -> None:
        if not opportunities:
            return
        rows = []
        for item in opportunities:
            payload = item.to_jsonable()
            rows.append(
                (
                    item.observed_at,
                    item.kind.value,
                    item.pair,
                    item.buy_exchange,
                    item.sell_exchange,
                    item.buy_symbol,
                    item.sell_symbol,
                    str(item.notional_requested),
                    str(item.notional_used),
                    str(item.base_quantity),
                    str(item.buy_vwap),
                    str(item.sell_vwap),
                    str(item.gross_bps),
                    str(item.fee_bps),
                    str(item.other_cost_bps),
                    str(item.funding_projection_bps),
                    str(item.net_bps),
                    str(item.net_profit),
                    str(item.age_seconds),
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                )
            )
        with self._lock:
            self._connection.executemany(
                """
                INSERT INTO opportunity_observations (
                    observed_at, kind, pair, buy_exchange, sell_exchange,
                    buy_symbol, sell_symbol, notional_requested, notional_used,
                    base_quantity, buy_vwap, sell_vwap, gross_bps, fee_bps,
                    other_cost_bps, funding_projection_bps, net_bps, net_profit,
                    age_seconds, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                rows,
            )
            self._connection.commit()

    def save_scan_run(
        self,
        quote_count: int,
        candidate_count: int,
        opportunity_count: int,
        error_count: int,
    ) -> None:
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO scan_runs
                (observed_at, quote_count, candidate_count, opportunity_count, error_count)
                VALUES (?,?,?,?,?)
                """,
                (time.time(), quote_count, candidate_count, opportunity_count, error_count),
            )
            self._connection.commit()

    def ensure_paper_account(self, initial_balance: Decimal) -> None:
        now = time.time()
        with self._lock:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO paper_account
                (id, started_at, updated_at, initial_balance, balance)
                VALUES (1,?,?,?,?)
                """,
                (now, now, str(initial_balance), str(initial_balance)),
            )
            self._connection.commit()

    def load_open_paper_trades(self) -> list[PaperTrade]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT trade_id, route_key, opened_at, pair,
                       long_exchange, short_exchange, long_symbol, short_symbol,
                       base_quantity, long_entry_price, short_entry_price,
                       long_entry_notional, short_entry_notional, entry_fees,
                       initial_gap_bps, allocated_capital, asset_verified
                FROM paper_trades
                WHERE status = 'OPEN'
                ORDER BY opened_at ASC
                """
            ).fetchall()
        return [
            PaperTrade(
                trade_id=row[0],
                route_key=row[1],
                opened_at=float(row[2]),
                pair=row[3],
                long_exchange=row[4],
                short_exchange=row[5],
                long_symbol=row[6],
                short_symbol=row[7],
                base_quantity=Decimal(row[8]),
                long_entry_price=Decimal(row[9]),
                short_entry_price=Decimal(row[10]),
                long_entry_notional=Decimal(row[11]),
                short_entry_notional=Decimal(row[12]),
                entry_fees=Decimal(row[13]),
                initial_gap_bps=Decimal(row[14]),
                allocated_capital=Decimal(row[15]),
                asset_verified=bool(row[16]),
            )
            for row in rows
        ]

    def save_open_paper_trade(self, trade: PaperTrade) -> None:
        payload = {
            "trade_id": trade.trade_id,
            "route_key": trade.route_key,
            "pair": trade.pair,
            "long_exchange": trade.long_exchange,
            "short_exchange": trade.short_exchange,
            "quantity": str(trade.base_quantity),
            "entry_gap_bps": str(trade.initial_gap_bps),
            "allocated_capital": str(trade.allocated_capital),
            "asset_verified": trade.asset_verified,
        }
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO paper_trades (
                    trade_id, route_key, status, opened_at, pair,
                    long_exchange, short_exchange, long_symbol, short_symbol,
                    base_quantity, long_entry_price, short_entry_price,
                    long_entry_notional, short_entry_notional, entry_fees,
                    initial_gap_bps, allocated_capital, asset_verified,
                    payload_json
                ) VALUES (?,?, 'OPEN', ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    trade.trade_id,
                    trade.route_key,
                    trade.opened_at,
                    trade.pair,
                    trade.long_exchange,
                    trade.short_exchange,
                    trade.long_symbol,
                    trade.short_symbol,
                    str(trade.base_quantity),
                    str(trade.long_entry_price),
                    str(trade.short_entry_price),
                    str(trade.long_entry_notional),
                    str(trade.short_entry_notional),
                    str(trade.entry_fees),
                    str(trade.initial_gap_bps),
                    str(trade.allocated_capital),
                    int(trade.asset_verified),
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            self._connection.commit()

    def close_paper_trade(
        self,
        trade: PaperTrade,
        *,
        closed_at: float,
        reason: str,
        long_exit_price: Decimal,
        short_exit_price: Decimal,
        exit_fees: Decimal,
        pnl: Decimal,
    ) -> None:
        holding_seconds = Decimal(str(max(0.0, closed_at - trade.opened_at)))
        payload = {
            "trade_id": trade.trade_id,
            "route_key": trade.route_key,
            "close_reason": reason,
            "long_exit_price": str(long_exit_price),
            "short_exit_price": str(short_exit_price),
            "fees": str(trade.entry_fees + exit_fees),
            "pnl": str(pnl),
            "holding_seconds": str(holding_seconds),
        }
        with self._lock:
            self._connection.execute(
                """
                UPDATE paper_trades
                SET status='CLOSED', closed_at=?, close_reason=?,
                    long_exit_price=?, short_exit_price=?, exit_fees=?, pnl=?,
                    holding_seconds=?, payload_json=?
                WHERE trade_id=? AND status='OPEN'
                """,
                (
                    closed_at,
                    reason,
                    str(long_exit_price),
                    str(short_exit_price),
                    str(exit_fees),
                    str(pnl),
                    str(holding_seconds),
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    trade.trade_id,
                ),
            )
            self._connection.execute(
                """
                UPDATE paper_account
                SET balance = CAST(balance AS REAL) + ?, updated_at=?
                WHERE id=1
                """,
                (float(pnl), closed_at),
            )
            self._connection.commit()

    def paper_stats(self) -> PaperStats:
        with self._lock:
            account = self._connection.execute(
                """
                SELECT started_at, initial_balance, balance
                FROM paper_account WHERE id=1
                """
            ).fetchone()
            if account is None:
                raise RuntimeError("paper account is not initialized")
            counts = self._connection.execute(
                """
                SELECT
                    SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status='CLOSED' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status='CLOSED' AND CAST(pnl AS REAL) > 0 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status='CLOSED' AND CAST(pnl AS REAL) <= 0 THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' THEN CAST(allocated_capital AS REAL) ELSE 0 END), 0)
                FROM paper_trades
                """
            ).fetchone()
        return PaperStats(
            started_at=float(account[0]),
            initial_balance=Decimal(account[1]),
            balance=Decimal(account[2]),
            open_trades=int(counts[0] or 0),
            closed_trades=int(counts[1] or 0),
            wins=int(counts[2] or 0),
            losses=int(counts[3] or 0),
            reserved_capital=Decimal(str(counts[4] or 0)),
        )

    def paper_route_cooldowns(self) -> dict[str, float]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT route_key, MAX(closed_at)
                FROM paper_trades
                WHERE status='CLOSED'
                GROUP BY route_key
                """
            ).fetchall()
        return {str(route): float(closed_at) for route, closed_at in rows}

    def prune(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        with self._lock:
            self._connection.execute(
                "DELETE FROM opportunity_observations WHERE observed_at < ?", (cutoff,)
            )
            self._connection.execute("DELETE FROM scan_runs WHERE observed_at < ?", (cutoff,))
            self._connection.commit()

    def report(self, hours: float, limit: int = 20) -> list[ReportRow]:
        since = time.time() - hours * 3600
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT kind, pair, buy_exchange, sell_exchange,
                       net_bps, net_profit, age_seconds
                FROM opportunity_observations
                WHERE observed_at >= ?
                ORDER BY observed_at ASC
                """,
                (since,),
            ).fetchall()
        grouped: dict[
            tuple[str, str, str, str], tuple[list[float], list[float], list[float]]
        ] = {}
        for kind, pair, buy, sell, net_bps, net_profit, age_seconds in rows:
            values = grouped.setdefault((kind, pair, buy, sell), ([], [], []))
            values[0].append(float(net_bps))
            values[1].append(float(net_profit))
            values[2].append(float(age_seconds))
        report_rows = [
            ReportRow(
                kind=key[0],
                pair=key[1],
                buy_exchange=key[2],
                sell_exchange=key[3],
                observations=len(values[0]),
                median_net_bps=statistics.median(values[0]),
                max_net_bps=max(values[0]),
                median_profit=statistics.median(values[1]),
                max_profit=max(values[1]),
                median_age_seconds=statistics.median(values[2]),
                max_age_seconds=max(values[2]),
            )
            for key, values in grouped.items()
        ]
        return sorted(report_rows, key=lambda row: row.max_net_bps, reverse=True)[:limit]
