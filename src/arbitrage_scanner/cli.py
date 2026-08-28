from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from decimal import Decimal
from pathlib import Path

from .config import load_config
from .service import ScannerService
from .storage import Storage


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arb-scanner",
        description="Cross-exchange public-data arbitrage scanner",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Run continuously")
    run_parser.add_argument("--config", default="config.toml")

    once_parser = subparsers.add_parser("once", help="Perform one full scan")
    once_parser.add_argument("--config", default="config.toml")
    once_parser.add_argument("--json", action="store_true", dest="as_json")

    report_parser = subparsers.add_parser("report", help="Summarize recorded candidates")
    report_parser.add_argument("--config", default="config.toml")
    report_parser.add_argument("--hours", type=float, default=24.0)
    report_parser.add_argument("--limit", type=int, default=20)

    subparsers.add_parser(
        "paper-report", help="Show the persistent paper account and realized PnL"
    ).add_argument("--config", default="config.toml")
    return parser


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


async def command_once(config_path: str, as_json: bool) -> int:
    config = load_config(config_path)
    configure_logging(config.log_level)
    service = ScannerService(config)
    try:
        result = await service.scan_once()
        if as_json:
            print(
                json.dumps(
                    {
                        "quotes": result.quotes,
                        "candidates": result.candidates,
                        "errors": result.errors,
                        "opportunities": [item.to_jsonable() for item in result.opportunities],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"Quotes: {result.quotes}; candidates: {result.candidates}; "
                f"recorded: {result.recorded}; alertable: {result.alertable}; "
                f"errors: {result.errors}"
            )
            for item in result.opportunities[:20]:
                print(
                    f"{item.kind.value:10} {item.pair:12} "
                    f"{item.buy_exchange:8}->{item.sell_exchange:8} "
                    f"N={item.notional_used:>9.2f} net={item.net_bps:>8.2f}bps "
                    f"pnl={item.net_profit:>9.4f}"
                )
        return 0 if result.quotes else 2
    finally:
        await service.close()


async def command_run(config_path: str) -> int:
    config = load_config(config_path)
    configure_logging(config.log_level)
    service = ScannerService(config)
    try:
        await service.run_forever()
    finally:
        await service.close()
    return 0


def command_report(config_path: str, hours: float, limit: int) -> int:
    config = load_config(config_path)
    storage = Storage(config.database_path)
    try:
        rows = storage.report(hours=hours, limit=limit)
    finally:
        storage.close()
    if not rows:
        print(f"No recorded candidates in the last {hours:g} hours.")
        return 0
    print(
        "kind       pair         route                 obs  median bps  max bps  "
        "median pnl  max pnl  max age"
    )
    for row in rows:
        route = f"{row.buy_exchange}->{row.sell_exchange}"
        print(
            f"{row.kind:10} {row.pair:12} {route:21} {row.observations:4d} "
            f"{row.median_net_bps:10.2f} {row.max_net_bps:8.2f} "
            f"{row.median_profit:11.4f} {row.max_profit:8.4f} "
            f"{row.max_age_seconds:7.0f}s"
        )
    print("Observations are overlapping snapshots and must not be summed as realized PnL.")
    return 0


def command_paper_report(config_path: str) -> int:
    config = load_config(config_path)
    storage = Storage(config.database_path)
    try:
        storage.ensure_paper_account(config.paper.initial_balance)
        stats = storage.paper_stats()
    finally:
        storage.close()
    elapsed_hours = Decimal(str(max(0.0, time.time() - stats.started_at))) / Decimal(
        "3600"
    )
    print(
        f"balance=${stats.balance:.2f} realized=${stats.realized_pnl:+.4f} "
        f"available=${stats.available_capital:.2f} reserved=${stats.reserved_capital:.2f}"
    )
    print(
        f"open={stats.open_trades} closed={stats.closed_trades} "
        f"wins={stats.wins} losses={stats.losses} runtime={elapsed_hours:.2f}h"
    )
    if (
        elapsed_hours >= config.paper.projection_min_hours
        and stats.closed_trades >= config.paper.projection_min_trades
        and elapsed_hours > 0
    ):
        monthly_pnl = stats.realized_pnl / (elapsed_hours / Decimal("24")) * Decimal(
            "30"
        )
        monthly_pct = monthly_pnl / stats.initial_balance * Decimal("100")
        print(
            f"naive_30d_projection=${monthly_pnl:+.2f} ({monthly_pct:+.2f}%)"
        )
    else:
        print("naive_30d_projection=INSUFFICIENT_DATA (requires 24h and 5 closes)")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "once":
            return asyncio.run(command_once(args.config, args.as_json))
        if args.command == "run":
            return asyncio.run(command_run(args.config))
        if args.command == "report":
            return command_report(args.config, args.hours, args.limit)
        if args.command == "paper-report":
            return command_paper_report(args.config)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except (FileNotFoundError, ValueError) as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
