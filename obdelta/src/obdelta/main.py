"""Entrypoint: python -m obdelta.main [config.yaml]

Per symbol: feed task -> event queue -> signal engine -> strategy -> broker.
Paper mode only until execution.paper is flipped AND you've done offline validation.
Live execution is deliberately stubbed — wire it only after Stage 1-3 (see README).
"""
from __future__ import annotations

import asyncio
import logging
import sys

import yaml

from .feed import BinanceFuturesFeed
from .paper import PaperBroker
from .recorder import Recorder
from .signals import SignalEngine
from .strategy import Strategy


async def run_symbol(cfg: dict, symbol: str) -> None:
    q: asyncio.Queue = asyncio.Queue(maxsize=50_000)
    feed = BinanceFuturesFeed(cfg, symbol, q)
    engine = SignalEngine(cfg)
    strat = Strategy(cfg)
    broker = PaperBroker(cfg)
    rec = Recorder(cfg, symbol)

    if not cfg["execution"]["paper"]:
        raise SystemExit("Live execution not wired. Set execution.paper: true. Read the README.")

    feed_task = asyncio.create_task(feed.run())
    log = logging.getLogger(symbol)
    log.info("running mode=%s order_type=%s", cfg["strategy"]["mode"], cfg["execution"]["order_type"])

    try:
        while True:
            kind, ev = await q.get()
            if kind == "trade":
                engine.on_trade(ev["ts"], ev["qty"], ev["buyer_is_maker"])
            elif kind == "book":
                bids, asks = ev["bids"], ev["asks"]
                bb_px, ba_px = bids[0][0], asks[0][0]
                broker.on_tick(ev["ts"], bb_px, ba_px)
                bar = engine.on_book(ev["ts"], bids, asks)
                if bar is not None:
                    rec.on_bar(bar)
                    side = strat.decide(bar, broker.position)
                    if side != 0:
                        broker.enter(side, ev["ts"], bb_px, ba_px)
    finally:
        feed_task.cancel()
        rec.flush()


async def main() -> None:
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    with open(cfg_path) as f:
        cfg = yaml.safe_load(f)
    logging.basicConfig(
        level=getattr(logging, cfg["log"]["level"]),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    await asyncio.gather(*(run_symbol(cfg, s) for s in cfg["exchange"]["symbols"]))


if __name__ == "__main__":
    asyncio.run(main())
