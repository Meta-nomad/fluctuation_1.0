from __future__ import annotations

import logging
import os
import time
from decimal import Decimal

from .http_client import HTTPClient
from .models import Opportunity


LOGGER = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(
        self,
        http: HTTPClient,
        cooldown_seconds: int,
        improvement_bps: Decimal,
    ) -> None:
        self.http = http
        self.cooldown_seconds = cooldown_seconds
        self.improvement_bps = improvement_bps
        self.token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.enabled = bool(self.token and self.chat_id)
        self._last_alert: dict[str, tuple[float, Decimal]] = {}

    async def notify(self, opportunity: Opportunity) -> bool:
        if not self.enabled or not self._should_send(opportunity):
            return False
        text = self.format_message(opportunity)
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            await self.http.post_json(
                url,
                {
                    "chat_id": self.chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
        except Exception as error:
            LOGGER.warning("Telegram notification failed: %s", error)
            return False
        self._last_alert[opportunity.key] = (time.time(), opportunity.net_bps)
        return True

    def _should_send(self, opportunity: Opportunity) -> bool:
        previous = self._last_alert.get(opportunity.key)
        if previous is None:
            return True
        sent_at, previous_bps = previous
        return (
            time.time() - sent_at >= self.cooldown_seconds
            or opportunity.net_bps - previous_bps >= self.improvement_bps
        )

    @staticmethod
    def format_message(item: Opportunity) -> str:
        names = {
            "spot_spot": "SPOT–SPOT",
            "perp_gap": "PERP–PERP",
            "funding": "FUNDING",
        }
        identity = (
            "Актив: проверенный список"
            if item.asset_verified
            else "⚠️ Актив не проверен: сверить contract address и сети"
        )
        return "\n".join(
            (
                f"{names[item.kind.value]} · {item.pair}",
                identity,
                f"Купить: {item.buy_exchange.upper()} [{item.buy_symbol}] @ {item.buy_vwap:.8f}",
                f"Продать: {item.sell_exchange.upper()} [{item.sell_symbol}] @ {item.sell_vwap:.8f}",
                f"Объём: {item.notional_used:.2f} USDT",
                f"Грязный гэп: {item.gross_bps / Decimal('100'):.3f}%",
                f"Funding-сценарий: {item.funding_projection_bps / Decimal('100'):.3f}%",
                f"Расчётный чистый: {item.net_bps / Decimal('100'):.3f}%",
                f"Расчётная прибыль: {item.net_profit:.2f} USDT",
                f"Требуемый капитал (консервативно): {item.capital_required:.2f} USDT",
                f"Доход на общий капитал: {item.return_on_capital_bps / Decimal('100'):.3f}%",
                f"Сигнал наблюдается: {item.age_seconds:.0f} сек.",
                "Теневой расчёт — не команда на сделку.",
            )
        )
