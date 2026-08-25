from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any


def _d(value: Any) -> Decimal:
    return Decimal(str(value))


@dataclass(frozen=True, slots=True)
class ExchangeSettings:
    enabled: bool
    spot_taker_bps: Decimal
    perp_taker_bps: Decimal


@dataclass(frozen=True, slots=True)
class MarketSettings:
    spot: bool
    perpetual: bool
    funding: bool


@dataclass(frozen=True, slots=True)
class ScannerConfig:
    quote_currency: str
    symbols: tuple[str, ...]
    notional_buckets: tuple[Decimal, ...]
    poll_interval_seconds: float
    http_timeout_seconds: float
    http_retries: int
    stale_after_seconds: float
    candidate_gross_bps: Decimal
    max_depth_candidates_per_scan: int
    min_alert_net_bps: Decimal
    record_min_net_bps: Decimal
    alert_cooldown_seconds: int
    alert_improvement_bps: Decimal
    rebalance_bps: Decimal
    safety_buffer_bps: Decimal
    perp_expected_close_slippage_bps: Decimal
    funding_holding_hours: Decimal
    funding_refresh_seconds: float
    database_path: Path
    log_level: str
    markets: MarketSettings
    exchanges: dict[str, ExchangeSettings]

    def fee_bps(self, exchange: str, market: str) -> Decimal:
        settings = self.exchanges[exchange]
        if market == "spot":
            return settings.spot_taker_bps
        return settings.perp_taker_bps


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(path: str | Path) -> ScannerConfig:
    config_path = Path(path).resolve()
    if not config_path.exists():
        raise FileNotFoundError(
            f"Configuration not found: {config_path}. Copy config.example.toml to config.toml."
        )
    load_dotenv(config_path.parent / ".env")
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    exchange_settings: dict[str, ExchangeSettings] = {}
    for name, values in raw.get("exchanges", {}).items():
        exchange_settings[name.lower()] = ExchangeSettings(
            enabled=bool(values.get("enabled", True)),
            spot_taker_bps=_d(values.get("spot_taker_bps", 10)),
            perp_taker_bps=_d(values.get("perp_taker_bps", 6)),
        )

    if not exchange_settings:
        raise ValueError("At least one [exchanges.NAME] section is required")

    market_raw = raw.get("markets", {})
    database_path = Path(raw.get("database_path", "data/arbitrage.sqlite3"))
    if not database_path.is_absolute():
        database_path = (config_path.parent / database_path).resolve()

    config = ScannerConfig(
        quote_currency=str(raw.get("quote_currency", "USDT")).upper(),
        symbols=tuple(str(item).upper() for item in raw.get("symbols", [])),
        notional_buckets=tuple(_d(item) for item in raw.get("notional_buckets", [])),
        poll_interval_seconds=float(raw.get("poll_interval_seconds", 3)),
        http_timeout_seconds=float(raw.get("http_timeout_seconds", 8)),
        http_retries=int(raw.get("http_retries", 2)),
        stale_after_seconds=float(raw.get("stale_after_seconds", 12)),
        candidate_gross_bps=_d(raw.get("candidate_gross_bps", 10)),
        max_depth_candidates_per_scan=int(raw.get("max_depth_candidates_per_scan", 24)),
        min_alert_net_bps=_d(raw.get("min_alert_net_bps", 5)),
        record_min_net_bps=_d(raw.get("record_min_net_bps", -20)),
        alert_cooldown_seconds=int(raw.get("alert_cooldown_seconds", 300)),
        alert_improvement_bps=_d(raw.get("alert_improvement_bps", 5)),
        rebalance_bps=_d(raw.get("rebalance_bps", 5)),
        safety_buffer_bps=_d(raw.get("safety_buffer_bps", 5)),
        perp_expected_close_slippage_bps=_d(
            raw.get("perp_expected_close_slippage_bps", 4)
        ),
        funding_holding_hours=_d(raw.get("funding_holding_hours", 24)),
        funding_refresh_seconds=float(raw.get("funding_refresh_seconds", 60)),
        database_path=database_path,
        log_level=str(raw.get("log_level", "INFO")).upper(),
        markets=MarketSettings(
            spot=bool(market_raw.get("spot", True)),
            perpetual=bool(market_raw.get("perpetual", True)),
            funding=bool(market_raw.get("funding", True)),
        ),
        exchanges=exchange_settings,
    )
    _validate(config)
    return config


def _validate(config: ScannerConfig) -> None:
    if not config.symbols:
        raise ValueError("symbols must not be empty")
    if not config.notional_buckets or any(item <= 0 for item in config.notional_buckets):
        raise ValueError("notional_buckets must contain positive values")
    if config.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if config.max_depth_candidates_per_scan < 1:
        raise ValueError("max_depth_candidates_per_scan must be at least 1")
    if sum(1 for item in config.exchanges.values() if item.enabled) < 2:
        raise ValueError("Enable at least two exchanges for cross-exchange scanning")

