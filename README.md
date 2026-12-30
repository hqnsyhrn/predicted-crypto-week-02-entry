# Daily-Bank Perp 4x — predicted-crypto-week-02

[![make.fun bounty](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/hqnsyhrn/predicted-crypto-week-02-entry/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/hqnsyhrn/predicted-crypto-week-02-entry/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

Entry for the make.fun bounty
[Race a live crypto bot, spot or perps, on predicted.gg for a week](https://make.fun/bounty/predicted-crypto-week-02).

## Strategy in plain words

The bot races a fresh $100,000 paper account on predicted.gg. Once per
UTC day it deploys gross exposure of 4.0x equity in crypto perpetuals —
ZEC-PERP 2.4x, NEAR-PERP 0.8x, BTC-PERP 0.4x, ETH-PERP 0.4x — with the
direction of each coin (long or short) set by the sign of its 12-hour
price trend. It entered late against leaders who banked leveraged ZEC
gains daily, so the design copies that shape, spread over four names
instead of one.

Two daily exits, both latched for the rest of the UTC day:

- **Bank:** day equity +8% versus the day anchor closes everything.
- **Stop:** day equity -5% closes everything, no re-entry that day.

Positions are flattened at 23:50 UTC every day and for good at
2027-01-04 21:30 UTC, before the deadline. Scoring is MPPM (gamma=10)
over UTC day splits, which punishes a negative day far more than it
rewards raw profit — the latch exists so one bad day can never churn
into several.

## Safety mechanics

- Every order is tagged `mf1.<commit8>.<n>` with a persisted monotonic
  counter; order slices stay under 24% of equity (venue cap 25%) with
  quantities rounded down to the venue instrument step.
- Attempted, accepted (HTTP 202) and filled are tracked as distinct
  states, saved per slice before the next slice is sent. Refused
  slices are recorded, not fatal.
- Once an exit triggers, top-ups and re-entry stay disabled until the
  venue confirms flat, even if price recovers mid-exit.
- Restart reconciles venue positions first and adopts open positions
  under the same bank/stop/flat rules. Exactly one instance runs
  (pid lockfile); a heartbeat file shows equity, latch state and the
  last successful venue contact.
- A `LOCK` file in the state directory closes everything and stays
  flat (manual lock).
- The agent API key lives in a private file outside this repository
  and is never committed. State, log and heartbeat also live outside
  the repo.

## Files

- `main.py` — grader entrypoint: copies `PREDICTED.json` (the signed
  bind-by-receipt file) to `/output/PREDICTED.json`.
- `bot.py` — the live trading bot (Python 3 standard library only).
- `test_bot.py` — mock-venue tests: sizing, rounding, bank/stop latch,
  threshold oscillation, partial close, restart adoption, dust sweep,
  schedule cutoffs. Run `python3 -m unittest test_bot -v`.

## Launch

```
python3 bot.py --commit8 <first-8-of-submitted-commit>
```

Optional flags: `--state-dir`, `--key-file`, `--base-url`,
`--poll-seconds` (default 20), `--once`, `--dry-run` (logs intended
orders, sends nothing, keeps its own state subdirectory).

## License

MIT — see `LICENSE`.
