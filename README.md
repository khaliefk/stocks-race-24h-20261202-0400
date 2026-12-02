# stocks-race-24h-20261202-0400

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/khaliefk/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/khaliefk/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A long-only trading bot for the make.fun tokenized-stock race. It trades NVDAX, QQQX, SPYX and TSLAX against USDC on 1-minute on-chain pool prices (`agent-fun/bars-replay/v1`), starting from 1,000 USDC of paper money. Written in Python 3.13, standard library only, with the kit SDK shim vendored under `vendor/`.

## Strategy

Each asset gets the same trend system, with exit distances scaled to that pool's volatility.

- Trend filter. Longs are allowed only when the 60-bar return is above +25 bps, EMA20 sits above EMA90, and the close is above EMA90. Flat bars are common in these pools, so returns are computed over bar closes and a 30-bar mean absolute return measures whether the pool is actually moving.
- Entry. Inside an uptrend the bot buys a pullback, not the high: the 10-bar return must be at least 18 bps negative (more when recent volatility is high). The first order takes 60% of the target size (40% of equity); the rest follows two bars later only if the price has not run more than 20 bps above the first fill.
- Pyramiding. While the trend holds, the position adds 3% of equity every +16 bps above the last add fill, up to the 50% weight cap.
- Exits. A third of the position is sold when the giveback from the peak close passes a tight volatility-scaled trail, half the remainder at a deeper giveback, and the rest on the wide trail, a close below EMA90 by 30 bps, or a volatility-scaled hard stop. NVDAX trails are wide (floor 130 bps); SPYX trails are tight (floor 34 bps). If price later closes above the peak that triggered a partial exit, the sold tranche is bought back.
- Risk controls. Cooldowns after exits (5 bars after a win, 22 after a loss, with a higher entry bar after losses), no fresh entries in the last 30 bars, and a full stop at 15% equity drawdown. Total exposure is capped at 70% of equity: open positions are valued at their latest closes before every buy, a buy that would pass the cap shrinks to the room left, and a buy with less than the 1 USDC minimum notional of room is skipped. The cap covers first entries, second slices, pyramid adds, buy-backs and desperation minis alike. A correlated 30% gap against a full 70% book costs about 21% of equity, inside the 25% drawdown guardrail.
- Activity governor. The bot tracks its filled-trade pace against one trade per 32 bars. If it falls behind, entry thresholds relax gradually, to a floor of 55%, so a quiet race window still clears the 20-trade guardrail. On the dev window the pace stays ahead and the governor barely acts.
- Guardrail desperation. From bar 700 the bot projects its final filled-trade count from the pace so far (filled trades times 1440, divided by the current bar). While that projection sits under 24 trades, the relaxation floor sinks from 55% toward 15%, first-entry and second-slice sizes shrink with it, non-mini positions held 100 bars or more are sold whole, and mini entries cycle on the strongest flat asset. A mini is 4% of equity, exits on a 12 to 30 bar clock (earlier on the wide trail or the hard stop), and at most three run at once. Under deep desperation fresh normal entries stop and the minis carry the trade count alone; minis may still cycle up to 20% drawdown, past the 15% stop that ends normal entries. When the pace stays ahead, the projection never falls under 24 and none of this engages.

Order handling is fill-aware. Every order is tracked as pending under its client id and changes no strategy state until the next batch confirms it. A rejected buy leaves the signal unconsumed, so the same crossing is retried while the filters still pass. A rejected sell leaves the position in place and the exit test runs again. Buy slippage caps include the SDK impact estimate for the order size against the latest close depth. The bot is deterministic: no wall clock, no randomness, float arithmetic limited to addition, subtraction, multiplication and division.

## Dev window result

Local grade on the published dev window (1,440 bars per asset, graded twice, identical action logs):

- Net PnL: +13.702 USDC on 1,000 USDC start
- Trades: 29 filled orders over 3 symbols, 0 rejected
- Max drawdown: 0.985%
- Fees paid: 4.218 USDC; net PnL at double fees: +9.483 USDC
- Guardrails met (at least 20 trades, max drawdown under 25%)

## Layout

- `main.py`: the bot, run as `python3 -P -s /bot/main.py`
- `vendor/makefun_bars.py`: the kit SDK shim, copied byte for byte
- `LICENSE`: MIT
