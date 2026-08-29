"""Binance USDT-M futures market data feed.

Combined stream: <symbol>@depth@<speed>ms + <symbol>@aggTrade.
Maintains a synced local book per the official futures procedure and
pushes (kind, payload) tuples into an asyncio queue for the strategy loop.
Auto-resyncs on gap detection or disconnect.
"""
from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import websockets

from .book import OrderBook

log = logging.getLogger("feed")


class BinanceFuturesFeed:
    def __init__(self, cfg: dict, symbol: str, out_q: asyncio.Queue):
        ex = cfg["exchange"]
        self.symbol = symbol.lower()
        self.ws_url = (
            f"{ex['ws_base']}/stream?streams="
            f"{self.symbol}@depth@{ex['depth_speed_ms']}ms/{self.symbol}@aggTrade"
        )
        self.rest_base = ex["rest_base"]
        self.book = OrderBook(ex["depth_levels"])
        self.out_q = out_q
        self._buffer: list[dict] = []

    async def _snapshot(self, session: aiohttp.ClientSession) -> None:
        url = f"{self.rest_base}/fapi/v1/depth?symbol={self.symbol.upper()}&limit=1000"
        async with session.get(url) as r:
            r.raise_for_status()
            snap = await r.json()
        self.book.apply_snapshot(snap)
        # drain buffered diffs
        for ev in self._buffer:
            if ev["u"] >= snap["lastUpdateId"]:
                if not self.book.apply_diff(ev):
                    log.warning("%s buffered diff gap, will resync", self.symbol)
                    break
        self._buffer.clear()
        log.info("%s book synced @ %s", self.symbol, snap["lastUpdateId"])

    async def run(self) -> None:
        while True:
            try:
                async with aiohttp.ClientSession() as session:
                    async with websockets.connect(self.ws_url, ping_interval=20) as ws:
                        self.book.synced = False
                        self._buffer.clear()
                        snap_task = asyncio.create_task(self._delayed_snapshot(session))
                        async for raw in ws:
                            msg = json.loads(raw)
                            data = msg.get("data", msg)
                            et = data.get("e")
                            if et == "depthUpdate":
                                await self._on_depth(data)
                            elif et == "aggTrade":
                                await self.out_q.put(("trade", {
                                    "ts": data["T"],
                                    "price": float(data["p"]),
                                    "qty": float(data["q"]),
                                    "buyer_is_maker": data["m"],
                                }))
                        snap_task.cancel()
            except Exception as e:  # noqa: BLE001
                log.error("%s feed error: %r — reconnecting in 2s", self.symbol, e)
                await asyncio.sleep(2)

    async def _delayed_snapshot(self, session: aiohttp.ClientSession) -> None:
        await asyncio.sleep(1.0)  # let diff buffer fill first, per sync procedure
        try:
            await self._snapshot(session)
        except Exception as e:  # noqa: BLE001
            log.error("%s snapshot failed: %r", self.symbol, e)

    async def _on_depth(self, ev: dict) -> None:
        if not self.book.synced:
            self._buffer.append(ev)
            if len(self._buffer) > 5000:
                self._buffer = self._buffer[-1000:]
            return
        if not self.book.apply_diff(ev):
            log.warning("%s book gap — resync", self.symbol)
            # trigger resync by buffering from now on; snapshot on next loop
            self._buffer.clear()
            async with aiohttp.ClientSession() as s:
                await self._snapshot(s)
            return
        bids, asks = self.book.top_levels(self.book.depth_levels)
        if bids and asks:
            await self.out_q.put(("book", {"ts": ev["E"], "bids": bids, "asks": asks}))
