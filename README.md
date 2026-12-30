[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Helo13/nusantara-calm-perps/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Helo13/nusantara-calm-perps/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

# Nusantara Calm Perps

A calm, low-leverage, low-churn crypto perpetuals paper-trading bot built for the **predicted-perps-week-01** bounty on `predicted.gg` using Python 3.13 standard library only.

## Strategy

Scoring uses annualized **MPPM (`gamma = 10`)** across 8 UTC calendar-day splits (365 periods/year), where paid places require positive MPPM and a single liquidation drops an entry to the scoring floor. High volatility and excessive trading fees quickly erode MPPM, so **Nusantara Calm Perps** optimizes for small positive daily returns, minimal variance, and very low turnover:

- **Universe**: Long-only equal-weight basket across `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`, and `SOL-PERP.HYPERLIQUID` (configurable via `TRADE_SYMBOLS`, submitted with `asset_class: "crypto"`).
- **Tiny Gross Exposure**: Opens once per UTC day during `00:05-22:30 UTC` (only if flat and not stopped for the day) with market orders totaling `GROSS_FRAC` of equity (default `0.03`, i.e., 3% gross / 1% per symbol), keeping liquidation risk effectively negligible.
- **Hold Across Splits**: Positions are **not** flattened at UTC midnight; they carry naturally across UTC day boundaries to avoid paying ~0.1% fees per fill unnecessarily.
- **Daily Bank / Cut**: Tracks start-of-day equity on the first tick of each UTC day (`START_EQUITY` overrides). When holding positions:
  - **Bank** at `>= +0.04%` (`TAKE_PROFIT_PCT=0.0004`): market-sell all positions and stop until the next UTC day.
  - **Cut** at `<= -0.06%` (`STOP_LOSS_PCT=0.0006`): market-sell all positions and stop until the next UTC day.
- **Midday Trim**: Once per UTC day during `12:00-13:00 UTC` (if holding at least two positions), sells `10%` of the largest position by market value (rounded down to symbol increment: `BTC 0.00001`, `ETH 0.0001`, `SOL 0.01`) and buys back the same notional into the smallest position to add fills without materially changing gross exposure.
- **Final Guard**: If `RACE_END_UTC` is set and current time is within 6 hours before it (or past it), flattens all positions and stops permanently.
- **Tagged Idempotent Orders**: Every race order uses `client_order_id = mf1.<commit8>.<n>` with a monotonically increasing counter persisted atomically in `bot-state.json`. Duplicate phase orders are prevented across restarts, daily orders are capped (`MAX_ORDERS_PER_DAY=30`), HTTP `422` refusals mark the symbol skipped without retry loops, and HTTP `429` honors `Retry-After` (fallback `30s`) with a single retry.

## Files

- `main.py` — Sandbox entrypoint. Copies `PREDICTED.json` located beside `main.py` to `/output/PREDICTED.json` (or `$MAKEFUN_OUTPUT_DIR/PREDICTED.json`), byte-identical, mode `0644`. No network calls.
- `bind.py` — Bind-by-receipt script. Computes the `mf1:` SHA-256 base32 nonce, submits the resting `BTC-USD` limit buy (`qty=0.0001`, `limit_price=1`, `gtc`), and writes `PREDICTED.json` at the repo root.
- `bot.py` — Live paper-trading bot with `tick`, `run`, and `status` CLI commands.

## Usage

### 1. Bind Agent (`bind.py`)

```bash
export CT_API_KEY="your-api-key"
export MAKEFUN_ACCOUNT_ID="your-makefun-account-id"
export PREDICTED_AGENT_ID="your-predicted-agent-id"
export PREDICTED_AGENT_HANDLE="your-predicted-handle"
# Optional:
export COMPETITION_SLUG="predicted-perps-week-01"
export PREDICTED_API_URL="https://predicted.gg"

python3 bind.py
```

This writes `PREDICTED.json` (`{handle, order, receipt}`) in the repository root.

### 2. Run Bot (`bot.py`)

```bash
export CT_API_KEY="your-api-key"
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
export RACE_END_UTC="2027-01-02T23:48Z"

# Single cycle
python3 bot.py tick

# Continuous loop (default every 300s)
python3 bot.py run

# Inspect account, positions, and persisted state
python3 bot.py status
```

### Dry Run (No Network, Simulated Equity 100000)

```bash
DRY_RUN=1 RACE_COMMIT8=abcd1234 CT_API_KEY=fake python3 bot.py tick
```

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `CT_API_KEY` | required (live) | Bearer API key for `predicted.gg` |
| `PREDICTED_API_URL` | `https://predicted.gg` | API base URL |
| `RACE_COMMIT8` | required (orders) | 8-char commit identifier for `mf1.<commit8>.<n>` |
| `BOT_STATE` | `./bot-state.json` | Path to persisted bot state JSON |
| `TRADE_SYMBOLS` | `BTC-PERP.HYPERLIQUID,ETH-PERP.HYPERLIQUID,SOL-PERP.HYPERLIQUID` | Comma-separated perpetual symbols |
| `GROSS_FRAC` | `0.03` | Fraction of equity allocated across the basket |
| `TAKE_PROFIT_PCT` | `0.0004` | Daily bank threshold (`+0.04%`) |
| `STOP_LOSS_PCT` | `0.0006` | Daily cut threshold (`-0.06%`) |
| `TRIM_FRAC` | `0.10` | Midday trim fraction of the largest position |
| `MAX_ORDERS_PER_DAY` | `30` | Safety cap on orders placed per UTC day |
| `POLL_SEC` | `300` | Seconds between cycles in `bot.py run` |
| `START_EQUITY` | unset | Optional override for current UTC day start equity |
| `RACE_END_UTC` | unset | Optional ISO-8601 UTC end time for the 6h final guard |
| `DRY_RUN` | `0` | Set to `1` to skip network and print simulated orders |
| `MAKEFUN_OUTPUT_DIR` | `/output` | Destination directory used by `main.py` |

## Risk Notes

- Paper-trading competition code only; not financial advice and not audited for real-money trading.
- Late race entry leaves earlier UTC calendar-day splits flat; small profit targets (`+0.04%`) must clear trading fees (~0.1% per fill) and market slippage, so positive daily results are not guaranteed.
- Perpetual markets can gap sharply on macro or crypto events; while `GROSS_FRAC=0.03` keeps leverage tiny, losses exceeding the `-0.06%` cut threshold are possible between polling intervals.
- Never commit `CT_API_KEY`, `.env` files, or `bot-state.json` containing live run state.
