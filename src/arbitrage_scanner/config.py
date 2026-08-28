from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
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
class PaperSettings:
    enabled: bool = True
    initial_balance: Decimal = Decimal("1000")
    notional_per_leg: Decimal = Decimal("450")
    entry_min_net_bps: Decimal = Decimal("100")
    entry_min_age_seconds: float = 10.0
    exit_gap_bps: Decimal = Decimal("20")
    stop_widening_bps: Decimal = Decimal("150")
    max_hold_seconds: int = 3600
    max_open_trades: int = 2
    cooldown_seconds: int = 1800
    extra_slippage_bps: Decimal = Decimal("3")
    summary_interval_seconds: int = 60
    projection_min_hours: Decimal = Decimal("24")
    projection_min_trades: int = 5
    require_asset_verified: bool = False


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
    excluded_symbols: tuple[str, ...] = ()
    trusted_symbols: tuple[str, ...] = ()
    min_top_book_notional: Decimal = Decimal("0")
    max_candidate_gross_bps: Decimal = Decimal("100000")
    max_routes_per_pair: int = 100
    min_alert_age_seconds: float = 0.0
    min_record_age_seconds: float = 0.0
    record_interval_seconds: float = 0.0
    unverified_alert_min_net_bps: Decimal = Decimal("100")
    retention_days: int = 45
    ambiguous_symbols: tuple[str, ...] = ("AI",)
    blocked_spot_symbols: tuple[str, ...] = ()
    asset_identity_overrides: dict[str, str] | None = None
    allow_unverified_spot_alerts: bool = False
    paper: PaperSettings = field(default_factory=PaperSettings)

    def fee_bps(self, exchange: str, market: str) -> Decimal:
        settings = self.exchanges[exchange]
        if market == "spot":
            return settings.spot_taker_bps
        return settings.perp_taker_bps

    @property
    def auto_discover(self) -> bool:
        return not self.symbols or "*" in self.symbols

    def asset_verified(self, base: str) -> bool:
        # A manually configured universe is treated as user-reviewed. In the
        # automatic universe only the explicit trusted list is considered safe
        # enough for the normal alert threshold.
        return (not self.auto_discover) or base.upper() in self.trusted_symbols

    def alert_threshold_bps(self, base: str) -> Decimal:
        if self.asset_verified(base):
            return self.min_alert_net_bps
        return max(self.min_alert_net_bps, self.unverified_alert_min_net_bps)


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

    paper_raw = raw.get("paper", {})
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
        excluded_symbols=tuple(
            str(item).upper() for item in raw.get("excluded_symbols", [])
        ),
        trusted_symbols=tuple(
            str(item).upper() for item in raw.get("trusted_symbols", [])
        ),
        min_top_book_notional=_d(raw.get("min_top_book_notional", 0)),
        max_candidate_gross_bps=_d(raw.get("max_candidate_gross_bps", 100000)),
        max_routes_per_pair=int(raw.get("max_routes_per_pair", 100)),
        min_alert_age_seconds=float(raw.get("min_alert_age_seconds", 0)),
        min_record_age_seconds=float(raw.get("min_record_age_seconds", 0)),
        record_interval_seconds=float(raw.get("record_interval_seconds", 0)),
        unverified_alert_min_net_bps=_d(
            raw.get("unverified_alert_min_net_bps", 100)
        ),
        retention_days=int(raw.get("retention_days", 45)),
        ambiguous_symbols=tuple(
            str(item).upper() for item in raw.get("ambiguous_symbols", ["AI"])
        ),
        blocked_spot_symbols=tuple(
            str(item).upper() for item in raw.get("blocked_spot_symbols", [])
        ),
        asset_identity_overrides={
            str(key): str(value)
            for key, value in raw.get("asset_identities", {}).items()
        },
        allow_unverified_spot_alerts=bool(
            raw.get("allow_unverified_spot_alerts", False)
        ),
        paper=PaperSettings(
            enabled=bool(paper_raw.get("enabled", True)),
            initial_balance=_d(paper_raw.get("initial_balance", 1000)),
            notional_per_leg=_d(paper_raw.get("notional_per_leg", 450)),
            entry_min_net_bps=_d(paper_raw.get("entry_min_net_bps", 100)),
            entry_min_age_seconds=float(
                paper_raw.get("entry_min_age_seconds", 10)
            ),
            exit_gap_bps=_d(paper_raw.get("exit_gap_bps", 20)),
            stop_widening_bps=_d(paper_raw.get("stop_widening_bps", 150)),
            max_hold_seconds=int(paper_raw.get("max_hold_seconds", 3600)),
            max_open_trades=int(paper_raw.get("max_open_trades", 2)),
            cooldown_seconds=int(paper_raw.get("cooldown_seconds", 1800)),
            extra_slippage_bps=_d(paper_raw.get("extra_slippage_bps", 3)),
            summary_interval_seconds=int(
                paper_raw.get("summary_interval_seconds", 60)
            ),
            projection_min_hours=_d(
                paper_raw.get("projection_min_hours", 24)
            ),
            projection_min_trades=int(
                paper_raw.get("projection_min_trades", 5)
            ),
            require_asset_verified=bool(
                paper_raw.get("require_asset_verified", False)
            ),
        ),
    )
    _validate(config)
    return config


def _validate(config: ScannerConfig) -> None:
    if not config.notional_buckets or any(item <= 0 for item in config.notional_buckets):
        raise ValueError("notional_buckets must contain positive values")
    if config.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    if config.max_depth_candidates_per_scan < 1:
        raise ValueError("max_depth_candidates_per_scan must be at least 1")
    if config.max_routes_per_pair < 1:
        raise ValueError("max_routes_per_pair must be at least 1")
    if config.max_candidate_gross_bps <= config.candidate_gross_bps:
        raise ValueError("max_candidate_gross_bps must exceed candidate_gross_bps")
    if min(
        config.min_alert_age_seconds,
        config.min_record_age_seconds,
        config.record_interval_seconds,
    ) < 0:
        raise ValueError("observation timing values must not be negative")
    if config.retention_days < 1:
        raise ValueError("retention_days must be at least 1")
    if sum(1 for item in config.exchanges.values() if item.enabled) < 2:
        raise ValueError("Enable at least two exchanges for cross-exchange scanning")
    paper = config.paper
    if paper.initial_balance <= 0 or paper.notional_per_leg <= 0:
        raise ValueError("paper balances and notionals must be positive")
    if paper.notional_per_leg * 2 > paper.initial_balance:
        raise ValueError("paper.notional_per_leg needs two funded legs")
    if min(
        paper.entry_min_age_seconds,
        paper.max_hold_seconds,
        paper.cooldown_seconds,
        paper.summary_interval_seconds,
    ) < 0:
        raise ValueError("paper timing values must not be negative")
    if paper.max_open_trades < 1 or paper.projection_min_trades < 1:
        raise ValueError("paper trade limits must be positive")
