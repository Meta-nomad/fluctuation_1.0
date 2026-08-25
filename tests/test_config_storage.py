from __future__ import annotations

import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path

from arbitrage_scanner.config import load_config
from arbitrage_scanner.models import Opportunity, OpportunityKind
from arbitrage_scanner.storage import Storage


class ConfigTests(unittest.TestCase):
    def test_loads_relative_database_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.toml"
            config_path.write_text(
                """
symbols=["BTC"]
notional_buckets=[100]
database_path="data/test.sqlite3"
[markets]
spot=true
perpetual=false
funding=false
[exchanges.a]
enabled=true
spot_taker_bps=10
perp_taker_bps=5
[exchanges.b]
enabled=true
spot_taker_bps=10
perp_taker_bps=5
""",
                encoding="utf-8",
            )
            config = load_config(config_path)
            self.assertEqual(config.database_path, root / "data/test.sqlite3")
            self.assertEqual(config.symbols, ("BTC",))

    def test_auto_discovery_and_alert_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.toml"
            config_path.write_text(
                """
symbols=["*"]
trusted_symbols=["BTC"]
notional_buckets=[100]
unverified_alert_min_net_bps=100
[markets]
spot=true
perpetual=false
funding=false
[exchanges.a]
enabled=true
spot_taker_bps=10
perp_taker_bps=5
[exchanges.b]
enabled=true
spot_taker_bps=10
perp_taker_bps=5
""",
                encoding="utf-8",
            )
            config = load_config(config_path)
            self.assertTrue(config.auto_discover)
            self.assertTrue(config.asset_verified("BTC"))
            self.assertFalse(config.asset_verified("RARE"))
            self.assertEqual(config.alert_threshold_bps("RARE"), Decimal("100"))


class StorageTests(unittest.TestCase):
    def test_round_trip_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "test.sqlite3")
            item = Opportunity(
                observed_at=time.time(),
                kind=OpportunityKind.SPOT_SPOT,
                pair="BTC/USDT",
                buy_exchange="alpha",
                sell_exchange="beta",
                buy_symbol="BTCUSDT",
                sell_symbol="BTCUSDT",
                notional_requested=Decimal("1000"),
                notional_used=Decimal("1000"),
                base_quantity=Decimal("10"),
                buy_vwap=Decimal("100"),
                sell_vwap=Decimal("100.5"),
                gross_bps=Decimal("50"),
                fee_bps=Decimal("20"),
                other_cost_bps=Decimal("10"),
                funding_projection_bps=Decimal("0"),
                net_bps=Decimal("20"),
                net_profit=Decimal("2"),
                age_seconds=Decimal("3"),
            )
            storage.save_opportunities([item])
            rows = storage.report(hours=1)
            storage.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].observations, 1)
            self.assertEqual(rows[0].max_net_bps, 20.0)
            self.assertEqual(rows[0].max_age_seconds, 3.0)


if __name__ == "__main__":
    unittest.main()
