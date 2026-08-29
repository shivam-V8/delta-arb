# obdelta — Order Book Delta Scalping Engine (Binance USDT-M Futures)

Configurable signal engine + paper trader built on the order-book-delta research: multi-level OFI (Cont–Kukanov–Stoikov), queue imbalance, weighted-mid microprice, CVD from aggressor flags, regime-filtered strategy rules with triple-barrier exits.

## Layout
```
config.yaml                  # EVERYTHING tunable lives here
src/obdelta/
  book.py                    # local L2 book, official futures diff-sync (U/u/pu)
  feed.py                    # combined ws stream: depth@100ms + aggTrade, auto-resync
  signals.py                 # multi-level OFI, imbalance, microprice, CVD, vol regime, z-scores
  strategy.py                # 3 modes: ofi_momentum | ofi_reversion | cvd_divergence
  paper.py                   # paper broker, TP/SL/time-stop, fee accounting
  recorder.py                # logs every signal bar -> data/*.csv
  main.py                    # entrypoint
analysis/validate_signals.py # Stage-1: forward-return regression + threshold sweep
```

## Run
```bash
pip install -r requirements.txt
python -m obdelta.main config.yaml        # from repo root with src on path:
# or: PYTHONPATH=src python -m obdelta.main config.yaml
```
It connects to Binance futures public streams (no API key needed for paper mode), syncs the book, and starts printing signal bars, entries, and exits. Every bar is logged to `data/` regardless of whether trades fire — **let it record for a few days before touching thresholds.**

## Workflow (do not skip stages)
1. **Record** — run paper mode for days, accumulate `data/*.csv`.
2. **Validate** — `python analysis/validate_signals.py data/*.csv`. You want small-but-significant predictive R² (~0.005–0.05) at 1–5 bar horizons. R² > 0.10 means a look-ahead bug, not alpha.
3. **Tune** — adjust `config.yaml` thresholds based on the sweep, re-run paper.
4. **Realistic backtest** — port the rule to [hftbacktest](https://github.com/nkaz001/hftbacktest) with Tardis.dev L2 data, measured latency, and a queue model, before any live capital.
5. **Live micro-pilot** — smallest size, maker orders, compare real fills vs sim.

## Honest caveats (read before believing any P&L number)
- The paper fill model has **no latency and no queue simulation**. `taker` mode is mildly optimistic; `maker_join` mode is an *upper bound*, not an estimate.
- At base-tier taker fees (~10 bps round trip) the taker version of these signals is expected to lose. The validation script makes this visible on purpose. The real game is maker execution — which this paper broker cannot honestly simulate.
- Signals decay in seconds. If your loop or connection is slow, thresholds tuned on recorded data won't transfer.
- One symbol instance shares nothing with others; multi-symbol is just a config list.

## Extending
- New strategy mode: add `_my_mode()` in `strategy.py` + a config block, set `strategy.mode`.
- Hyperliquid feed: implement a `feed.py` sibling emitting the same `("book"/"trade", ev)` events — everything downstream is venue-agnostic.
- Live execution: deliberately not wired. Add an executor that mirrors `PaperBroker`'s interface once Stages 1–4 pass.
