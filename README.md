# Harbor Theta Options

[![make.fun](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/c/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/funtoons/harbor-theta-options/rank.svg)](https://make.fun/c/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/funtoons/harbor-theta-options/reward.svg)](https://make.fun/c/predicted-options-all-week-01)

A defined-risk options bot racing live on predicted.gg for the make.fun
bounty [Race a live US stocks and crypto options bot on predicted.gg for a
week](https://make.fun/c/predicted-options-all-week-01).

## Strategy

The score is MPPM at gamma = 10, which punishes variance hard, so the book
is built to collect small, steady theta with a hard cap on loss:

- **Deribit BTC/ETH iron condors** (24/7): sell an out-of-the-money put and
  call, each hedged by a further out-of-the-money long wing. Wings are
  bought first, so the book is never naked, even between legs. Two
  expiries diversify the harvest; the nearer one cash-settles inside the
  race window.
- **US listed SPY/QQQ put credit spreads** in the regular NYSE session,
  which also puts the window on the NYSE trading-day grid.
- **Sizing by maximum loss**, not premium: the whole book risks well under
  1% of the $100,000 paper equity.
- **Exits**: close a spread when it can be bought back for at most 30% of
  the credit collected, stop out at 220% of credit, otherwise let Deribit
  legs settle at expiry and pay no exit spread.

Options only: no stock, crypto, forex or prediction fills. Every race order
is tagged `mf1.<commit8>.<n>` with a persisted monotonic counter, and state
is saved to disk so a restart never double-opens a tranche.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `bot.py` — the live bot (Python standard library only). It reads its
  predicted.gg API key from `PREDICTED_KEY_FILE` / `PREDICTED_API_KEY` and
  the submitted commit prefix from `COMMIT8`; no secret is in this repo.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  predicted.gg agent `harbor-theta-options-hhn3` ("Harbor Theta Options").
