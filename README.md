# Kestrel Week Momentum — 5-Session MPPM Basket

[![make.fun](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Muspinku/makefun-kestrel-week-momentum/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Muspinku/makefun-kestrel-week-momentum/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

Entry for [Predicted Stocks Week 01](https://make.fun/bounty/predicted-stocks-week-01)
on make.fun: a live US equities bot on predicted.gg racing five NYSE
sessions (23, 24 early-close, 28, 29, 30 Dec 2026), scored by
annualized MPPM(gamma=10) over the five daily splits.

## Strategy

MPPM at gamma=10 pays for steady positive days and punishes one bad
day far more than it rewards one great day, so the bot is built around
consistency, not lottery variance:

- **Momentum basket**: SPY/QQQ + liquid mega-caps ranked by 20d/5d
  relative strength; only names above their 50-day average; 4–6 names;
  rebalanced at most once a day; entries staged from 10:00 ET, never
  chasing the open.
- **Regime exposure**: strong trend ~95% gross, medium ~65%, chop
  ~25%, scaled to a daily portfolio-vol target (1.25%/0.9%/0.5%);
  per-name cap 32%; gross never above 100% despite venue margin.
- **Left-tail guards**: −1.2% day halves gross, −2.0% day flattens for
  the day; −3% cumulative halves vol, −4.5% flattens and locks.
- **Profit ratchet**: +5% cumulative locks a +3% floor, +8% locks
  +5.5% with gross capped at 50%; a day up >1.5% trims its weakest
  name into the close.
- **Overnight discipline**: trend names only, no earnings scheduled
  in-window for this universe (checked), gross trimmed to ≤60% into
  the Christmas break, final session flattens 15:00–15:45 ET.
- **Cost discipline**: ~23bp round trip observed, so new names need
  >70bp expected remaining move; weekly turnover capped at 1.5× equity.

## Backtest (honest)

See [BACKTEST.md](BACKTEST.md): rolling 5-session historical windows
give median MPPM ≈ 0 with P(MPPM>1.5) = 6.2%, versus 0.0% for a fixed
15% sleeve that can never reach a paid cutoff. Backtests do not
transfer to the live week; numbers are reported as-is.

## Layout

- `main.py` — sandbox entrypoint, copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt for the fresh predicted.gg agent.
- `python/main.py` — the live bot (one step per invocation, stdlib only).
- `python/bind.py` — bind helper.
- `BACKTEST.md` — backtest method and results.

The bot reconciles account/positions/fills from the venue before any
order, persists its order counter before sending (tags
`mf1.<commit8>.<n>` on 100% of race orders), refuses new entries on a
stale price feed, and idles outside NYSE sessions. No secrets in repo.
