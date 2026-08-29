"""Local mock Binance USDT-M futures exchange for smoke-running obdelta offline.

Serves the two endpoints the engine's feed needs, on localhost:
  ws://127.0.0.1:8765/stream?streams=...   combined stream (depthUpdate + aggTrade)
  http://127.0.0.1:8766/fapi/v1/depth      REST order-book snapshot

Emits a random-walk market with correct futures diff sequencing (monotonic
update ids, pu = previous u) so the engine's official book-sync procedure is
exercised for real. Periodic directional bursts (one-sided depth adds plus
aggressive trade flow) push OFI/CVD z-scores over the ofi_momentum entry
thresholds so the paper broker visibly trades.

Simulated time runs faster than wall clock (TIME_ACCEL) — timestamps advance
STEP_MS per tick while the loop sleeps STEP_MS / TIME_ACCEL. The engine keys
bars, cooldowns and time-stops off event timestamps, so it follows sim time.

Usage: python sim/mock_exchange.py
"""
from __future__ import annotations

import asyncio
import json
import random
import time

import websockets
from aiohttp import web

SYMBOL = "btcusdt"
WS_PORT = 8765
REST_PORT = 8766

TICK = 0.1                 # price tick
STEP_MS = 100              # sim ms per depth diff (matches depth_speed_ms)
TIME_ACCEL = 10.0          # sim time vs wall clock
LEVELS = 30                # book levels per side (> engine's depth_levels=20)
STEP_PX_STD = 2.0          # random-walk std per step, in USD (~0.4 bps @ 50k)

BURST_EVERY_S = 90         # sim seconds between directional bursts
BURST_LEN_S = 8            # burst duration, sim seconds
BURST_DRIFT = 1.5          # extra directional drift per step during burst, USD


class Market:
    def __init__(self) -> None:
        self.fair = 50_000.0
        self.uid = 1_000_000
        self.ts = int(time.time() * 1000)
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.burst_dir = 0
        self.burst_until = 0
        self.next_burst = self.ts + BURST_EVERY_S * 1000
        self._rebuild_full()

    # ---------- book construction ----------
    def _px(self, side: int, i: int) -> float:
        base = self.fair - side * TICK  # side=+1 bids below fair, -1 asks above
        return round((base - side * i * TICK) / TICK) * TICK

    def _base_qty(self) -> float:
        return round(random.uniform(0.5, 8.0), 3)

    def _rebuild_full(self) -> None:
        self.bids = {self._px(+1, i): self._base_qty() for i in range(LEVELS)}
        self.asks = {self._px(-1, i): self._base_qty() for i in range(LEVELS)}

    def _window(self, side: int) -> set[float]:
        return {self._px(side, i) for i in range(LEVELS)}

    # ---------- one sim step ----------
    def step(self) -> tuple[dict, list[dict]]:
        """Advance one STEP_MS tick; return (depthUpdate event, aggTrade events)."""
        self.ts += STEP_MS

        # burst scheduling
        if self.burst_dir == 0 and self.ts >= self.next_burst:
            self.burst_dir = random.choice([-1, 1])
            self.burst_until = self.ts + BURST_LEN_S * 1000
        elif self.burst_dir != 0 and self.ts >= self.burst_until:
            self.burst_dir = 0
            self.next_burst = self.ts + BURST_EVERY_S * 1000

        # price walk
        self.fair += random.gauss(0.0, STEP_PX_STD) + self.burst_dir * BURST_DRIFT

        prev_bids, prev_asks = dict(self.bids), dict(self.asks)

        # keep exactly the LEVELS-deep window around the new fair price
        for side, book in ((+1, self.bids), (-1, self.asks)):
            window = self._window(side)
            for p in [p for p in book if p not in window]:
                del book[p]
            for p in window:
                if p not in book:
                    book[p] = self._base_qty()

        # random churn on a few levels
        for book in (self.bids, self.asks):
            for p in random.sample(list(book), k=4):
                book[p] = self._base_qty()

        # burst pressure: build the pushing side's top, thin the other side
        if self.burst_dir != 0:
            grow, shrink = (self.bids, self.asks) if self.burst_dir > 0 else (self.asks, self.bids)
            gside = +1 if self.burst_dir > 0 else -1
            for i in range(5):
                gp = self._px(gside, i)
                sp = self._px(-gside, i)
                grow[gp] = min(50.0, grow[gp] + random.uniform(1.0, 4.0))
                shrink[sp] = max(0.2, shrink[sp] - random.uniform(0.5, 2.0))

        # depth diff: absolute qtys for changed levels, 0 for departed prices
        def diff(prev: dict, cur: dict) -> list[list[str]]:
            out = []
            for p in prev.keys() | cur.keys():
                q = cur.get(p, 0.0)
                if prev.get(p) != cur.get(p):
                    out.append([f"{p:.1f}", f"{q:.3f}"])
            return out

        n = random.randint(3, 9)  # id range covered by this event
        ev = {
            "e": "depthUpdate", "E": self.ts, "T": self.ts, "s": SYMBOL.upper(),
            "U": self.uid + 1, "u": self.uid + n, "pu": self.uid,
            "b": diff(prev_bids, self.bids),
            "a": diff(prev_asks, self.asks),
        }
        self.uid += n

        # trades at the touch; flow biased hard during bursts
        trades = []
        p_buy = 0.5 + 0.38 * self.burst_dir
        for _ in range(random.randint(0, 3) + (2 if self.burst_dir else 0)):
            is_buy = random.random() < p_buy
            px = min(self.asks) if is_buy else max(self.bids)
            trades.append({
                "e": "aggTrade", "E": self.ts, "T": self.ts, "s": SYMBOL.upper(),
                "p": f"{px:.1f}",
                "q": f"{random.lognormvariate(-2.2, 1.0):.3f}",
                "m": not is_buy,  # buyer is maker <=> aggressive sell
            })
        return ev, trades

    def snapshot(self) -> dict:
        return {
            "lastUpdateId": self.uid,
            "E": self.ts, "T": self.ts,
            "bids": [[f"{p:.1f}", f"{q:.3f}"] for p, q in sorted(self.bids.items(), reverse=True)],
            "asks": [[f"{p:.1f}", f"{q:.3f}"] for p, q in sorted(self.asks.items())],
        }


async def main() -> None:
    mkt = Market()
    clients: set = set()

    async def ws_handler(ws) -> None:
        clients.add(ws)
        try:
            await ws.wait_closed()
        finally:
            clients.discard(ws)

    async def depth_handler(_req: web.Request) -> web.Response:
        return web.json_response(mkt.snapshot())

    app = web.Application()
    app.router.add_get("/fapi/v1/depth", depth_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", REST_PORT).start()

    async with websockets.serve(ws_handler, "127.0.0.1", WS_PORT):
        print(f"mock exchange up  ws://127.0.0.1:{WS_PORT}  http://127.0.0.1:{REST_PORT}  accel={TIME_ACCEL}x")
        depth_stream = f"{SYMBOL}@depth@{STEP_MS}ms"
        trade_stream = f"{SYMBOL}@aggTrade"
        while True:
            ev, trades = mkt.step()
            frames = [json.dumps({"stream": depth_stream, "data": ev})]
            frames += [json.dumps({"stream": trade_stream, "data": t}) for t in trades]
            dead = []
            for ws in clients:
                try:
                    for f in frames:
                        await ws.send(f)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                clients.discard(ws)
            await asyncio.sleep(STEP_MS / 1000.0 / TIME_ACCEL)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
