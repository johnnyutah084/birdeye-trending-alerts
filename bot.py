"""
Birdeye Trending Token Monitor — BIP Competition Sprint 4 Bot.

Polls the Birdeye `/defi/token_trending` endpoint (Solana chain), and pushes a
Discord embed alert whenever a token enters the Top 3 trending list, subject to
a 60-minute per-token cooldown (in-memory).

Architecture:
    BirdeyeClient      — async HTTP client w/ exponential backoff (429 / 5xx).
    NotificationEngine — Discord webhook delivery using rich Embeds.
    Orchestrator       — main poll loop, in-memory cooldown state, heartbeat log.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import sys
from dataclasses import dataclass
from typing import Any

import aiohttp
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

BIRDEYE_API_KEY = os.getenv("BIRDEYE_API_KEY", "").strip()
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

BIRDEYE_TRENDING_URL = "https://public-api.birdeye.so/defi/token_trending"
BIRDEYE_CHAIN = "solana"

# Birdeye public tier free plan — 1 req/sec. We poll once every POLL_INTERVAL_S.
POLL_INTERVAL_S = 5.0
TOP_N = 3
COOLDOWN_S = 60 * 60  # 60 minutes per-token de-dup window
REQUEST_TIMEOUT_S = 15.0
MAX_BACKOFF_S = 60.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("birdeye_bot")


# ---------------------------------------------------------------------------
# Birdeye client
# ---------------------------------------------------------------------------


class BirdeyeClient:
    """Async client for Birdeye public API with exponential backoff."""

    def __init__(self, api_key: str, session: aiohttp.ClientSession) -> None:
        self._api_key = api_key
        self._session = session
        self._headers = {
            "X-API-KEY": api_key,
            "x-chain": BIRDEYE_CHAIN,
            "accept": "application/json",
        }

    async def fetch_trending(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch the trending token list. Retries with exp. backoff on 429/5xx."""
        params = {
            "sort_by": "rank",
            "sort_type": "asc",
            "offset": 0,
            "limit": limit,
        }
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self._session.get(
                    BIRDEYE_TRENDING_URL,
                    headers=self._headers,
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
                ) as resp:
                    status = resp.status
                    if status == 200:
                        payload = await resp.json()
                        tokens = (payload.get("data") or {}).get("tokens") or []
                        return tokens
                    if status == 429 or 500 <= status < 600:
                        delay = self._backoff(attempt)
                        body = await resp.text()
                        log.warning(
                            "Birdeye HTTP %s (attempt %d). Backing off %.2fs. Body: %s",
                            status, attempt, delay, body[:200],
                        )
                        await asyncio.sleep(delay)
                        continue
                    body = await resp.text()
                    log.error("Birdeye HTTP %s (non-retryable). Body: %s", status, body[:200])
                    return []
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                delay = self._backoff(attempt)
                log.warning(
                    "Birdeye network error (%s) attempt %d. Backing off %.2fs.",
                    exc.__class__.__name__, attempt, delay,
                )
                await asyncio.sleep(delay)

    @staticmethod
    def _backoff(attempt: int) -> float:
        base = min(MAX_BACKOFF_S, 2 ** min(attempt, 6))
        return base + random.uniform(0, 1.0)


# ---------------------------------------------------------------------------
# Discord notifier
# ---------------------------------------------------------------------------


@dataclass
class TrendingToken:
    address: str
    symbol: str
    name: str
    rank: int
    price: float
    volume_24h_usd: float
    logo_uri: str | None

    @classmethod
    def from_api(cls, raw: dict[str, Any], fallback_rank: int) -> "TrendingToken":
        return cls(
            address=str(raw.get("address") or ""),
            symbol=str(raw.get("symbol") or "?"),
            name=str(raw.get("name") or raw.get("symbol") or "Unknown"),
            rank=int(raw.get("rank") or fallback_rank),
            price=float(raw.get("price") or 0.0),
            volume_24h_usd=float(raw.get("volume24hUSD") or raw.get("volume24h") or 0.0),
            logo_uri=raw.get("logoURI"),
        )

    @property
    def chart_url(self) -> str:
        return f"https://birdeye.so/token/{self.address}?chain={BIRDEYE_CHAIN}"


class NotificationEngine:
    """Posts trending-token alerts to a Discord webhook."""

    def __init__(self, webhook_url: str, session: aiohttp.ClientSession) -> None:
        self._webhook_url = webhook_url
        self._session = session

    async def send_alert(self, token: TrendingToken) -> None:
        embed = {
            "title": f"🚀 #{token.rank} Trending on Solana — {token.symbol}",
            "description": f"**{token.name}** has entered the Birdeye Top {TOP_N}.",
            "url": token.chart_url,
            "color": 0xF5A623,
            "fields": [
                {"name": "Symbol", "value": f"`{token.symbol}`", "inline": True},
                {"name": "Current Price", "value": _fmt_price(token.price), "inline": True},
                {"name": "24h Volume", "value": _fmt_usd(token.volume_24h_usd), "inline": True},
                {"name": "Address", "value": f"`{token.address}`", "inline": False},
                {"name": "Chart", "value": f"[Open on Birdeye]({token.chart_url})", "inline": False},
            ],
            "footer": {"text": "Birdeye BIP Sprint 4 — Trending Monitor"},
        }
        if token.logo_uri:
            embed["thumbnail"] = {"url": token.logo_uri}

        payload = {"username": "Birdeye Trending Bot", "embeds": [embed]}
        attempt = 0
        while True:
            attempt += 1
            try:
                async with self._session.post(
                    self._webhook_url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
                ) as resp:
                    if resp.status in (200, 204):
                        log.info("Discord alert sent: %s (rank %d)", token.symbol, token.rank)
                        return
                    if resp.status == 429:
                        retry_after = 2.0
                        try:
                            data = await resp.json()
                            retry_after = float(data.get("retry_after", retry_after))
                        except Exception:
                            pass
                        log.warning("Discord 429 — retrying in %.2fs", retry_after)
                        await asyncio.sleep(retry_after)
                        continue
                    if 500 <= resp.status < 600:
                        delay = min(MAX_BACKOFF_S, 2 ** min(attempt, 6))
                        log.warning("Discord %s — backoff %.2fs", resp.status, delay)
                        await asyncio.sleep(delay)
                        continue
                    body = await resp.text()
                    log.error("Discord webhook error %s: %s", resp.status, body[:200])
                    return
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                delay = min(MAX_BACKOFF_S, 2 ** min(attempt, 6))
                log.warning("Discord network error %s — backoff %.2fs", exc.__class__.__name__, delay)
                await asyncio.sleep(delay)


def _fmt_usd(v: float) -> str:
    if v >= 1_000_000_000:
        return f"${v / 1_000_000_000:.2f}B"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v / 1_000:.2f}K"
    return f"${v:,.2f}"


def _fmt_price(v: float) -> str:
    if v == 0:
        return "$0"
    if v < 0.0001:
        return f"${v:.10f}".rstrip("0").rstrip(".")
    if v < 1:
        return f"${v:.6f}"
    return f"${v:,.4f}"


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class Orchestrator:
    """Main poll loop. Owns in-memory cooldown state."""

    def __init__(self, client: BirdeyeClient, notifier: NotificationEngine) -> None:
        self._client = client
        self._notifier = notifier
        # address -> monotonic timestamp of last alert
        self._last_alerted: dict[str, float] = {}
        self._call_count = 0
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        log.info("Shutdown requested.")
        self._stop.set()

    async def run(self) -> None:
        log.info(
            "Birdeye Trending Bot starting. poll=%.1fs top_n=%d cooldown=%ds",
            POLL_INTERVAL_S, TOP_N, COOLDOWN_S,
        )
        while not self._stop.is_set():
            cycle_start = asyncio.get_event_loop().time()
            try:
                await self._tick()
            except Exception:
                log.exception("Unhandled error in poll cycle — loop continues.")

            elapsed = asyncio.get_event_loop().time() - cycle_start
            sleep_for = max(0.0, POLL_INTERVAL_S - elapsed)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
            except asyncio.TimeoutError:
                pass
        log.info("Birdeye Trending Bot stopped. Total successful API calls: %d", self._call_count)

    async def _tick(self) -> None:
        tokens_raw = await self._client.fetch_trending(limit=max(TOP_N, 20))
        if not tokens_raw:
            log.info("Heartbeat: poll returned 0 tokens (no successful data).")
            return

        self._call_count += 1
        log.info(
            "Heartbeat #%d: Birdeye API call OK — %d tokens received.",
            self._call_count, len(tokens_raw),
        )

        now = asyncio.get_event_loop().time()
        top = [TrendingToken.from_api(t, i + 1) for i, t in enumerate(tokens_raw[:TOP_N])]

        for token in top:
            if not token.address:
                continue
            last = self._last_alerted.get(token.address)
            if last is not None and (now - last) < COOLDOWN_S:
                continue
            self._last_alerted[token.address] = now
            await self._notifier.send_alert(token)

        # Garbage-collect cooldown entries older than the window.
        stale = [k for k, ts in self._last_alerted.items() if (now - ts) > COOLDOWN_S]
        for k in stale:
            self._last_alerted.pop(k, None)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


async def _amain() -> int:
    if not BIRDEYE_API_KEY:
        log.error("BIRDEYE_API_KEY missing in environment / .env")
        return 2
    if not DISCORD_WEBHOOK_URL:
        log.error("DISCORD_WEBHOOK_URL missing in environment / .env")
        return 2

    connector = aiohttp.TCPConnector(limit=10)
    async with aiohttp.ClientSession(connector=connector) as session:
        client = BirdeyeClient(BIRDEYE_API_KEY, session)
        notifier = NotificationEngine(DISCORD_WEBHOOK_URL, session)
        orch = Orchestrator(client, notifier)

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, orch.request_stop)
            except NotImplementedError:
                pass

        await orch.run()
    return 0


def main() -> None:
    try:
        rc = asyncio.run(_amain())
    except KeyboardInterrupt:
        rc = 0
    sys.exit(rc)


if __name__ == "__main__":
    main()
