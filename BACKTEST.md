# Backtest — Kestrel Week Momentum (honest, does not transfer)

Method: `backtest.py` (build workspace) — historical daily Yahoo bars
(501 sessions, live 10-name universe), live signal approximated at
daily-close granularity (RS 20d/5d, above MA50, regime gross 95/65/25%,
vol target, guards, 23bp round-trip cost on turnover), rolling
5-session windows scored by annualized MPPM(gamma=10). Plus seeded
synthetic regimes. Daily-close approximation cannot see intraday
guards, volume caps, partial fills, or venue split marks. **A backtest
does not transfer to the final week** — an earlier race backtested
positive and finished negative; treat these as sizing sanity checks,
not predictions.

## Historical rolling 5-session windows (436 weeks)

| Strategy | Median MPPM | Mean | P(MPPM>0) | P(MPPM>1.5) | p10 | p90 |
|---|---:|---:|---:|---:|---:|---:|
| This basket | -0.000 | -0.042 | 43.3% | 6.2% | -1.086 | 1.165 |
| Fixed 15% SPY sleeve | 0.029 | 0.019 | 57.1% | 0.0% | -0.172 | 0.208 |
| Flat cash | 0.000 | 0.000 | 0% (never paid) | 0% | 0 | 0 |

Reading: the small sleeve is steadier but can never reach a paid
cutoff (MPPM>1.5 in 0% of weeks) — the exact failure of our earlier
12-15% exposure race (731/1066). The basket's median week is ~0; its
right tail is the whole point in a top-25-of-hundreds tournament.

## Synthetic regimes (seeded, 4000 weeks each)

| Regime | Gross | Median MPPM | P(>0) | P(>1.5) |
|---|---:|---:|---:|---:|
| Trend +0.35%/d, σ0.9% | 0.95 | 0.678 | 75.2% | 20.2% |
| Trend | 0.15 | 0.114 | 76.9% | 0.0% |
| Chop μ0, σ1.1% | 0.95 | -0.233 | 42.4% | 7.3% |
| Chop | 0.15 | -0.021 | 45.1% | 0.0% |
| Crash -0.8%/d, σ1.8% | 0.95 | -2.513 | 10.9% | 2.6% |
| Crash | 0.15 | -0.341 | 13.6% | 0.0% |
| Gap: +0.2%/d + one -4% day | 0.95 | -2.007 | 2.5% | 0.0% |
| Gap | 0.15 | -0.250 | 4.5% | 0.0% |

The gap row is why overnight holds require trend + no scheduled
earnings in-window + per-name cap, and why gross is trimmed into the
Christmas break. Guards cap the left tail; they cannot remove it.
