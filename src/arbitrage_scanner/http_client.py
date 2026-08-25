from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any


LOGGER = logging.getLogger(__name__)


class HTTPClientError(RuntimeError):
    pass


@dataclass(slots=True)
class HTTPClient:
    timeout_seconds: float = 8.0
    retries: int = 2
    user_agent: str = "crypto-arbitrage-scanner/0.1"

    async def get_json(
        self, url: str, params: dict[str, Any] | None = None
    ) -> Any:
        return await asyncio.to_thread(self._request_json, "GET", url, params, None)

    async def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        return await asyncio.to_thread(self._request_json, "POST", url, None, payload)

    def _request_json(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        payload: dict[str, Any] | None,
    ) -> Any:
        if params:
            encoded = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            url = f"{url}?{encoded}"
        data = None
        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                request = urllib.request.Request(url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    body = response.read().decode("utf-8")
                return json.loads(body)
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                last_error = error
                if attempt >= self.retries:
                    break
                time.sleep(min(0.35 * (2**attempt), 2.0))
        LOGGER.debug("HTTP failure for %s %s: %r", method, url, last_error)
        raise HTTPClientError(f"{method} {url} failed: {last_error}") from last_error

