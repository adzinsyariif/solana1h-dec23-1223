# Solana 1H Momentum Paper Bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/adzinsyariif/solana1h-dec23-1223/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/adzinsyariif/solana1h-dec23-1223/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic paper-trading bot for make.fun's `solana-bars-1h` template
(`agent-fun/bars-replay/v1`, ranked by `net_pnl` over the forward 72 hourly
bars). Paper money only; no real funds are traded.

## Strategy

- Ranks every symbol by a risk-adjusted momentum score: 3/6/12/24-bar
  returns plus EMA trend, penalised by realised volatility and distance
  below the recent high. Names below their 13-bar EMA are never bought.
- Holds at most the top four positive-score names (concentration versus
  the equal-weight buy-and-hold house baseline), sized inverse to
  volatility under the per-symbol weight cap.
- Scales total exposure by market breadth: near fully invested when most
  symbols trend up, mostly cash when they do not — capital protection in
  downtrends is how it aims to beat buy-and-hold.
- Hard loss stop (-7% from cost) and trailing stop (-8% from peak close)
  checked every bar, with a 12-bar re-entry cooldown after a stop.
- Rebalances every six bars with score hysteresis and no small top-ups,
  to avoid overtrading against the 10 bps fee plus slippage.
- With no warm-up history it seeds liquid names (SOL, WETH, JITOSOL, RAY)
  at half exposure on the first tradable bar, then rotates by score.

## Running

The entrypoint is `main.py` (Python 3, standard library only). It speaks
newline-delimited JSON on stdin/stdout: one `hello`, one `batch` per bar,
one `reply` per batch echoing its `seq`, then `done`. No network, no
clock, no randomness — identical bars give byte-identical replies.
