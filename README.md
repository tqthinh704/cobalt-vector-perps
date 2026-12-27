[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/tqthinh704/cobalt-vector-perps/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/tqthinh704/cobalt-vector-perps/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

# Cobalt Vector Perps

A standard-library Python 3.10.9 and 3.13 paper trader for predicted.gg. The offline make.fun entrypoint validates the receipt fields and copies the original `PREDICTED.json` bytes. [Competition brief](https://make.fun/bounty/predicted-perps-week-01)

## Live strategy

- The universe comes from predicted.gg’s active, tradable crypto perpetuals catalog. Every order passes a final crypto and `-PERP.HYPERLIQUID` symbol check. Close-only contracts accept reductions of existing positions. Open quantities round down to the venue increment. Full exits use the exact held quantity when it fits the order cap.
- The bot ranks contracts using volatility-normalized 4-, 12-, and 24-hour momentum, 1-hour funding carry, and a pullback filter. It inverse-volatility weights up to two longs and two shorts, targets matched dollar exposure, and limits a single qualifying side to one leg at 12% of equity. It can trade on the first poll using 48 hours of completed-candle history. [Hyperliquid public API](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/info-endpoint)
- Exposure limits are 14% per leg, 42% gross, and 12% absolute net. Order quantities are sized to a 22% equity cap using the available price reference. Normal rebalances require a 2.5% equity delta, and a filled opening or full exit starts a 90-minute entry cooldown. Entry spreads are capped at 15 basis points. Normal orders use GTC limits within 15 basis points of the execution-side quote.
- A 2.5% adverse leg move triggers an exit. A 1.2% drawdown from the first observed UTC-day equity halves the gross cap for the day. A 2.0% drawdown pauses entries and flattens the portfolio until the next UTC day. From 2027-01-02 21:48 UTC, the bot only flattens. Urgent exits use GTC market orders with `position_effect: "close"` and can size from predicted.gg position data during a Hyperliquid outage. Market exit prices and fills depend on venue execution and liquidity.
- Every submission is tagged `mf1.<commit8>.<n>`. The sequence and pending tag are saved before submission. A definitive rejection clears the pending tag and keeps the sequence advancing. After an ambiguous outcome, the bot looks up the exact tag across all available order pages. A tag absent for at least two minutes is released. Working perps orders at least two minutes old are canceled via `DELETE /v1/orders/{id}` and remain blocked until confirmed terminal.

## Local commands

```sh
python -m unittest discover -s tests -v
python -m py_compile main.py python/bind.py python/main.py
python main.py --output sandbox-output/PREDICTED.json
```

The offline entrypoint takes `MAKEFUN_BOT_DIR` (default `/bot`, with a local receipt fallback) and `MAKEFUN_OUTPUT_DIR` (default `/output`). The `--output` flag specifies the destination file directly.

For live paper trading, supply the agent's Bearer credential through the process environment as `PREDICTED_API_KEY` (or `CT_API_KEY`). Set `RACE_COMMIT8` to the first eight lowercase hex digits of the submitted commit and run `python python/main.py`. Set `ONCE=1` for a single live cycle that can place paper orders. `POLL_INTERVAL_SEC` defaults to 60 (range 10–300), and `STATE_FILE` defaults to `bot-state.json`. Use the same state file across restarts for the same agent. `PREDICTED_API_URL` or `CT_API_URL` can override the paper API base URL.
