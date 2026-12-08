# Wishlist & Alerts

Stop staring at tickers: put companies on a wishlist, describe *your* entry
conditions once, and get one digest each morning (email and/or Telegram) when
they start holding — for wishlist companies, your holdings, or both.

These alerts report conditions you defined. They are not investment advice.

---

## Daily pipeline

| Time | Job | What it does |
|---|---|---|
| 9:00 | `scripts/update_financial_metrics.sh` | Refreshes `FinancialMetrics` for every active stock, now including `current_price`, `week52_low/high`, `current_yield` and `avg_yield_5y` from one ~6y yfinance history pull per stock |
| 9:30 | `scripts/run_alerts.sh` → `manage.py run_alerts` | Evaluates every user's rules + warnings against the DB and sends one digest per user |

Register the second one with `make setup-cron-alerts`. Logs go to `backups/alerts.log`.

The alert engine only reads the DB — no yfinance calls — so it's fast and the
rule editor's **Test now** can use the same code safely. Everything is based on
the previous market close; this is a daily system, not real-time.

`manage.py run_alerts --dry-run [--user NAME]` prints what would fire without
saving state or sending anything.

## Metrics available to rules

Grouped as the rule editor shows them:

| Group | Metric | Meaning |
|---|---|---|
| Price & valuation | Price | Last close, in the stock's own currency |
| | 52-week low / high | From daily lows/highs over the last 365 days |
| | 52-week range position (0–100) | `0` = at the 52-week low, `100` = at the high. `≤ 33` = low third of the range |
| | My average cost | Quantity-weighted across all your portfolios; owned stocks only |
| | P/E ratio | Trailing P/E |
| Dividend yield | Dividend yield (%) | Forward yield at the last close (see below) |
| | 5-year average yield (%) | Daily forward yield averaged over 5 years |
| | My best buy yield (%) | Highest `buy_yield` across your BUY transactions; owned stocks only |
| Dividend safety & growth | Payout ratio (%) | Yahoo's `payoutRatio` (dividends ÷ earnings) |
| | FCF payout ratio (%) | Dividends paid ÷ free cash flow, both from the cash flow statement: trailing 12 months (last 4 quarters), or the latest annual statement if a quarter is missing. Empty when FCF is negative or not reported (most ETFs) |
| | 5-year dividend growth (%) | Annualised (CAGR) |
| | Chowder number | Yield + 5-year dividend growth |

Yields use a **forward basis**, the same as Buy Yield: the latest regular
dividend × payments per year ÷ price. That makes them read about 1.5–3.5%
higher than websites that use trailing-twelve-months yields. It's
deliberate, so that current yield and the 5y average compare like-for-like.
The full method and the measured differences are in
[DIVIDEND_AUTOMATION.md](DIVIDEND_AUTOMATION.md#current-yield--5-year-average-yield-forward-basis).

## Rules

A rule = conditions combined with **ALL** or **ANY**, a **scope** (wishlist,
portfolio, both, or one symbol) and a **cooldown**.

### Conditions

Every condition has the same shape, **metric · operator · target**, where the
target is either:

- **a number**: `P/E ratio < 20`, `52-week range position ≤ 33`
- **another metric, optionally shifted by an offset**, either relative (`%`)
  or in the metric's own unit (`pts` for yields and payouts, `amount` for prices):

| Condition | Meaning |
|---|---|
| `Dividend yield > 5-year average yield` | Yield above its average by any amount |
| `Dividend yield > 5-year average yield + 10%` | At least 10% above its average (3.0% → above 3.3%) |
| `Dividend yield ≥ My best buy yield + 0.5 pts` | At least half a point above your best buy |
| `Price ≤ My average cost − 10%` | At least 10% below what you paid |
| `FCF payout ratio < Payout ratio` | |

There are no "X vs Y" metrics: a comparison is always written as one metric
against another. Only like-for-like metrics can be compared, so a yield is
never compared with a price:

| Group | Metrics |
|---|---|
| Yields | Dividend yield, 5-year average yield, My best buy yield |
| Prices | Price, 52-week low, 52-week high, My average cost |
| Payout | Payout ratio, FCF payout ratio |

If either side is unknown (e.g. "My best buy yield" for a stock you don't own),
the condition counts as missing data, not as a non-match.

Users can't invent metrics: adding a new one is a small code change
(`METRIC_CATEGORIES`, and `COMPARE_GROUPS` if it should be comparable, in
`alerts/metrics.py`, plus filling it in `build_snapshots`). Creating rules
never needs a migration.

### How rules fire

- **Fires on the transition only.** `AlertState` remembers whether a rule
  currently holds for each symbol; it fires when that flips false → true, not
  every day it stays true.
- **Cooldown** (default 7 days): after firing, a rule stays silent for that
  symbol for this long even if the conditions flicker off and on.
- **Missing or stale data never counts as a match.** Metrics older than 5 days
  (or price data older than 5 days) are treated as unknown. A rule that can't
  be evaluated leaves its state untouched, so a one-day data gap neither
  re-arms nor fires it, and the digest lists it under "couldn't evaluate"
  with what was missing (e.g. `SCHD: no Chowder number`, or
  `ATO: My best buy yield: you don't own it`).
- Editing a rule's conditions resets its state, so it re-evaluates fresh.

For owned stocks, every alert adds your current yield vs your best buy yield
(across all portfolios). Wishlist notes are quoted back in the alert.

## Dividend events (owned stocks)

These watch dividend announcements rather than daily numbers, so they're
on/off switches instead of conditions. Turn them on or off at the bottom of
the **Alert Rules** page:

| Event | Fires when | Reported |
|---|---|---|
| Dividend cut | Latest regular payment (split-adjusted, includes already-declared future ones) is >1% below the previous, within the last 120 days | Once per cut |
| Dividend freeze | The last *frequency + 1* regular payments are equal (5× quarterly, 13× monthly, 3× semi-annual, 2× annual) — no raise in over a year | Once per streak |
| Ex-dividend soon (off by default) | An ex-date falls within N days | Once per ex-date |

Cut and freeze are skipped for ETFs, whose distributions vary by design.

"Payout above 100%" used to be a built-in warning; it's now an ordinary rule,
available as the **Dividend not covered** preset (portfolio scope,
`Payout ratio > 100` ANY `FCF payout ratio > 100`, 30-day cooldown).

**Notification settings** (Account → Notification settings) only holds the
delivery channels below.

## Delivery

One digest per user per run, on each enabled channel. Events that fail to send
(e.g. SMTP down) are retried by the next runs for up to 3 days. Alerts created
while a channel was switched off are never sent on it, so turning a channel
back on doesn't deliver a backlog.

**Email** uses the existing `EMAIL_*` settings.

**Telegram** (optional):

1. Message [@BotFather](https://t.me/BotFather) → `/newbot`, then copy the token and the bot's username.
2. Add to `.env`: `TELEGRAM_BOT_TOKEN=...` and `TELEGRAM_BOT_USERNAME=...` (without the `@`), then restart.
3. Each user: **Notification settings → Connect Telegram** → open the link → press **Start** → **Verify**.

Linking polls the Bot API's `getUpdates` for the `/start <token>` message, so
no webhook or extra public endpoint is needed. Don't point a webhook at the bot:
`getUpdates` stops working when one is set.
