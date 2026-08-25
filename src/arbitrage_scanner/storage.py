from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
from dataclasses import dataclass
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
