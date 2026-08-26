from __future__ import annotations

from dataclasses import dataclass

from .models import Quote


# Venue symbols are not globally unique. These defaults cover confirmed ticker
# collisions discovered in production logs. Operators can extend/override them
# from config.toml without changing code.
DEFAULT_ASSET_IDENTITIES: dict[str, str] = {
    "binance:spot:AIUSDT": "sleepless-ai",
    "okx:spot:AI-USDT": "gensyn",
    "mexc:spot:AIUSDT": "gensyn",
}


@dataclass(frozen=True, slots=True)
class AssetResolution:
    asset_id: str | None
    authoritative: bool


class AssetIdentityRegistry:
    def __init__(
        self,
        overrides: dict[str, str] | None = None,
        ambiguous_symbols: tuple[str, ...] = (),
    ) -> None:
        self.identities = {
            key.lower(): value.lower()
            for key, value in DEFAULT_ASSET_IDENTITIES.items()
        }
        self.identities.update(
            {key.lower(): value.lower() for key, value in (overrides or {}).items()}
        )
        self.ambiguous_symbols = {item.upper() for item in ambiguous_symbols}

    @staticmethod
    def quote_key(quote: Quote) -> str:
        return ":".join(
            (quote.exchange.lower(), quote.market.value, quote.venue_symbol.upper())
        )

    def resolve(self, quote: Quote) -> AssetResolution:
        explicit = self.identities.get(self.quote_key(quote).lower())
        if explicit:
            return AssetResolution(explicit, True)
        if quote.base.upper() in self.ambiguous_symbols:
            return AssetResolution(None, False)
        return AssetResolution(f"ticker:{quote.base.upper()}", False)

    def compare(self, left: Quote, right: Quote) -> tuple[bool, bool]:
        left_id = self.resolve(left)
        right_id = self.resolve(right)
        if left_id.asset_id is None or right_id.asset_id is None:
            return False, False
        same = left_id.asset_id == right_id.asset_id
        verified = same and left_id.authoritative and right_id.authoritative
        return same, verified
