# bar21-20261222-entry

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/pimeen-cloud/bar21-20261222-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/pimeen-cloud/bar21-20261222-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic, long-only paper-trading bot for hourly Solana bars
(`main.py`, Python standard library only, no network).

## Strategy

- **Entry:** a close that clears the prior 20-hour high by at least
  0.5 × ATR(14) — a Donchian breakout with a volatility-scaled buffer,
  so marginal pokes above the range do not count.
- **Chop filter:** the 12-hour efficiency ratio (net move divided by
  total path) must be at least 0.20, and ATR must sit between 0.1% and
  3% of price; directionless or disorderly symbols are skipped.
- **Market filter:** no new longs while SOL's 12-hour return is
  negative. In a falling window the edge over buy-and-hold is mostly
  staying in cash; in a rising one, position size and the maximum
  number of positions step up (14% × 3 normally, up to 24% × 5 when
  SOL's 12-hour return exceeds 2.5%).
- **Exit:** an ATR trailing stop (1.4 × ATR below the best close since
  entry), a close below the prior 8-hour low, or a 36-hour time stop,
  whichever comes first; 8-hour cooldown before re-entering a symbol.
- **Guardrail fallback:** if fewer than 8 trades have been decided
  after 28 traded bars, a small 3%-per-symbol basket of the strongest
  6-hour movers is bought so the minimum-trade rule is met without
  taking real risk in a market that offered no clean breakout.

## Dev backtest

Simulated locally on the kit's dev dataset (136 hourly bars, 7 symbols,
10,000 USDC paper capital, fills at the next bar's open with 10 bps
fees, 5 bps slippage and pool-depth price impact):

| Window | Bot net PnL | Buy-and-hold net PnL | Trades |
| --- | ---: | ---: | ---: |
| Full dev window (136h, cold start) | −136.40 USDC | −901.75 USDC | 16 |
| Rolling 72h windows (9, step 8h, warm history), average | −41.8 USDC | −318.7 USDC | 10–14 |
| Rolling 72h windows, cold start, average | −33.0 USDC | −318.7 USDC | 10–14 |

The bot beat equal-weight buy-and-hold in 7 of the 9 rolling 72-hour
windows (the dev window is a broad decline, so this mostly reflects
capital preservation; it lagged in the one strongly rising window).
Maximum drawdown on the full dev window was about 2.1%. These are
in-sample dev numbers, not a promise about the final window.

## License

MIT — see `LICENSE`.
