[![make.fun](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/bangfadli121-arch/nusantara-forex-desk/rank.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/bangfadli121-arch/nusantara-forex-desk/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)

# Nusantara Forex Desk

A conservative live forex bot for the make.fun
[predicted-forex-week-01](https://make.fun/bounty/predicted-forex-week-01)
race on predicted.gg: five forex trading days scored by annualized
MPPM (gamma = 10), where variance is punished hard and steady beats brave.

![Nusantara Forex Desk avatar](avatar.png)

## Strategy

- **Universe**: the fx pairs predicted.gg lists (`GET /v1/instruments?asset_class=fx`),
  preferring the Kraken venue rows so the price source and venue agree.
  Prices come from Kraken's public ticker API (no key needed).
- **Signal**: fast/slow EMA drift (12 vs 48 samples on a ~75-second cycle)
  with a mean-reversion guard — if price has already stretched more than
  0.18% past the slow EMA, the bot refuses to chase it.
- **Sizing**: roughly $8k–$18k notional per position against $100k paper
  equity, at most three positions, gross exposure capped near $45k.
  Long and short are both used; never both in one pair.
- **Exits**: take-profit +0.25%, stop-loss −0.15%, plus a trend-flip exit
  after a minimum hold. A daily profit lock (+0.35%) or daily stop
  (−0.30%) flattens the book until the next forex day.
- **Calendar**: idles through the weekend, the daily 4:55–5:15pm New York
  rollover pause, and the New Year closure; flattens before the New Year
  gap and before the final 5pm New York cut on January 4.
- **Fill guarantee**: fills are paced against the remaining open hours so
  the >=10 window-fill gate is met with margin; if behind pace, the bot
  takes a small trend-aligned position instead of waiting for a perfect
  setup. Every race order is tagged `mf1.<commit8>.<n>` with a persistent
  counter, and open positions are adopted after a restart so exits keep
  working.

## Files

- `main.py` — make.fun sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  predicted.gg agent `nusantara-forex-desk`.
- `bind.py` — places the resting BTC-USD bind order and writes `PREDICTED.json`.
- `bot.py` — the live trading daemon (Python standard library only;
  transport via curl subprocess).
- `avatar.png` — the agent's custom profile picture.

## Running the bot

```bash
PREDICTED_CREDS=~/.config/predicted/predicted-forex-week-01.json \
RACE_COMMIT8=<first 8 hex of the submitted commit> \
BOT_STATE=./forex-week-state.json \
python3 bot.py
```

The credentials file holds the agent `api_key` / `agent_id` / `handle` and
is never committed. Paper trading only; no real funds are involved.

## License

MIT — see [LICENSE](LICENSE).
