# Wishlist & Alerts — Manual Test Plan

Checklist for testing issue #21 before merging. Tick items as you go.
All commands run inside the web container (`market-mind-web-1`) via `docker exec`.

> Tip: take a DB backup before step 0 (`make backup`). Everything below writes to the DB.

> **Run on 2026-12-08 (by Claude):** items marked *(copy)* were checked with the branch code against a throwaway
> Postgres restored from a `pg_dump` of live, with email captured in memory and Telegram disabled, so no real
> messages were sent and the live DB wasn't written to. Read-only items (dry runs, migrations) were checked on live.
> Items still unticked need you (a real inbox, a Telegram bot, the crontab, or eyes on the page).

---

## 0. Deploy

- [x] Image built with the branch and container restarted
- [x] Migrations applied. The container's entrypoint runs `migrate --noinput` on every start, so no manual step is needed. Verify with:
  `docker exec market-mind-web-1 python manage.py showmigrations alerts research` (`alerts 0001_initial` and `research 0016_financialmetrics_price_history` marked `[X]`)
- [x] After rebuilding with the metric-comparison change: `alerts 0002_alertcondition_compare_metric` shows `[X]` in `showmigrations alerts`
- [x] After rebuilding with the uniform-conditions change: `alerts 0003_uniform_conditions` shows `[X]`, and:
  - [x] "BUY ASAP" now reads `Dividend yield > 5-year average yield` (was "Yield vs its 5y average > 0") and Test now gives the same matches as before: old and new formula agree on all 29 symbols
  - [x] No "Dividend not covered" rule was added for you (you already have "Company out of FCF"); the other two users each got one
- [x] `docker exec market-mind-web-1 python manage.py migrate --check` exits with no output (nothing pending)
- [x] App loads, no errors in `docker logs market-mind-web-1`
- [x] Sidebar shows a new **Alerts** section: Wishlist, Alert Rules, Alert History
- [x] Account panel shows a **Notification settings** button

## 1. Data layer (new FinancialMetrics fields)

- [x] `docker exec market-mind-web-1 python manage.py update_financial_metrics --all` completes. Note how long it takes compared with before (it now does one extra yfinance call per stock): 2 min, it's fine.
- [x] Admin → Financial Metrics: `current_price`, `price_date`, `week52_low`, `week52_high`, `current_yield` and `avg_yield_5y` are filled for most stocks
- [x] Spot-check 3–4 stocks against a site you trust (e.g. Seeking Alpha / Koyfin):
  - [x] 52-week low/high match
  - [x] 5y average yield is in the right ballpark (KO ≈ 2.9%, O ≈ 5.2%). Expect it to read **about 1.5–3.5% higher** than trailing-12-month sites. That gap is intended; see DIVIDEND_AUTOMATION.md → "Current yield & 5-year average yield"
- [x] A stock that split recently (e.g. SCHD 3:1) has a sensible 5y average yield (≈ 3.4%, not ⅓ or 3× that)
- [x] An ETF has `avg_yield_5y` filled
- [x] A stock with under 3 years of history has `avg_yield_5y` empty (on purpose)
- [x] A non-dividend stock: price fields filled, yield fields empty, no crash
- [x] **Regression:** the **Sync dividends** button on a portfolio still works, and is no slower than before (it skips the history download)
- [x] **Regression:** portfolio detail, position detail and the combined view still render correctly

## 2. Wishlist

- [x] Add a stock that's already in the DB (e.g. one you own): it appears instantly with the **owned** badge
- [x] Add a stock that's never been tracked: it takes a few seconds and arrives with metrics filled
- [x] Add an invalid symbol (e.g. `ZZZZZZ`): you get an error message and nothing is created
- [x] Add a symbol with a broker-style suffix (e.g. `EGLN.UK`, `GBSE.IT`): the error suggests the Yahoo symbol (`EGLN.L`, `GBSE.MI`), and adding that works
- [x] Adding the same symbol twice shows "already on your wishlist"
- [x] Lower-case input (`ko`) is saved as `KO`
- [x] Edit a note → Save → it persists after a reload
- [x] Remove → confirm dialog → item gone
- [x] 52w percentile badge colours: green ≤ 33, red ≥ 67, grey in between
- [x] "vs avg" is green with a `+` when the yield is above its 5y average
- [x] Stale or missing data shows the orange reason under the symbol, and "—" in the cells
- [x] The empty wishlist shows the empty state
- [x] Narrow (mobile-width) window: the table scrolls sideways and nothing breaks

## 3. Alert rules — editor

- [x] Each preset button creates a rule and opens it in the editor:
  - [x] Yield above its 5y average
  - [x] Low third of its 52-week range
  - [x] Both combined
- [x] New rule: add and remove condition rows (you can't remove the last one)
- [x] The Symbol field only appears when "A single symbol" is selected
- [x] Single-symbol rule for a stock not yet in the DB: saving fetches it; an invalid symbol shows an error
- [x] Validation errors keep what you typed:
  - [x] no name
  - [x] no conditions
  - [x] non-number value
- [x] Edit an existing rule: values show cleanly (`33`, not `33.0000`)
- [x] Pause / Enable toggles; a paused rule looks faded and is skipped by the engine
- [x] Delete removes the rule; its past events stay in History, still showing the rule name
- [x] Metric dropdown is grouped: **Price & valuation**, **Dividend yield**, **Dividend safety & growth**
- [x] A new rule starts as `Dividend yield > 5-year average yield`
- [x] Choosing another metric as the target shows `+ [offset] [% | pts]` (`amount` instead of `pts` for prices); choosing "a number" hides them *(JS run in jsdom on the real page)*
- [x] `Dividend yield > 5-year average yield + 10 %` matches only stocks at least 10% above their average (check one by hand): 7 matches, all agree with the hand calculation, e.g. MCD 2.72% > 2.35% × 1.10 = 2.585% *(copy)*
- [x] `Price ≤ My average cost − 10 %` (negative offset) shows as `My average cost − 10%` in the rules list
- [x] **Dividend not covered** preset creates a Portfolio / ANY / 30-day rule with both payout conditions

## 4. Alert rules — "Test now"

- [x] Shows "X of Y companies match today", with matches first, then missing data, then non-matches
- [x] Each metric column is green when it passes and orange when the data is missing *(logic checked in the code; needs your eyes)*
- [x] Works on an **unsaved** rule (change a value, press Test, without saving)
- [x] Scopes behave correctly:
  - [x] Wishlist only
  - [x] Portfolio only
  - [x] Both
  - [x] Single symbol
- [x] ALL vs ANY gives different results on the same conditions (9 vs 13 matches)
- [x] "My average cost" only has values for owned stocks
- [x] A comparison column shows both sides (e.g. `3.30% vs 3.00%`)
- [x] `Dividend yield > My best buy yield` on a wishlist-only stock shows "missing data", not "no"
- [x] Testing sends nothing and creates nothing (History stays empty)

## 5. Engine — dry run first

- [x] `docker exec market-mind-web-1 python manage.py run_alerts --dry-run` lists what would fire for each user, plus "couldn't evaluate" lines
- [x] `docker exec market-mind-web-1 python manage.py run_alerts --dry-run --user <you>` limits it to you
- [x] After a dry run: History is still empty, nothing was sent, and Admin → Alert states is empty

## 6. Engine — real run & firing behaviour

- [x] `docker exec market-mind-web-1 python manage.py run_alerts`: you receive **one** summary (not one per stock) and History shows the events *(copy: one email per user)*
- [x] The first run fires every rule that's already true (expected)
- [x] **Run it again right away: nothing new fires** (the "nothing to send" status)
- [x] Owned stock alerts include "current yield X% vs your best buy yield Y%"
- [x] Wishlist alerts quote your note
- [x] Re-arm test:
  1. Edit a rule so it matches nothing → run (state resets to false)
  2. Edit it back so it matches → run → it fires again

  Note: saving a rule resets its state, so step 2 fires even without step 1.
- [x] Cooldown test (needs a few days, or the Django shell): a rule that flips false → true within its cooldown does **not** re-fire
- [x] Missing data: a stock with stale metrics appears under "couldn't evaluate" in the summary and doesn't fire

## 7. Dividend events (owned stocks only)

- [x] The switches are at the bottom of **Alert Rules** (Dividend events), and Notification settings only shows channels
- [x] Saving the switches keeps them after a reload; saving Notification settings doesn't change them
- [x] **Dividend not covered** rule: an owned stock with payout above 100% (or temporarily edited in admin) fires once; run again → silent; the same stock only on the wishlist → nothing
- [x] **Dividend freeze:** a holding with 5+ equal quarterly payments fires once; running again stays silent (CMCSA, NKE)
- [x] **Dividend cut:** a holding whose latest payment dropped within the last 120 days fires once *(copy: simulated with a declared −20% KO dividend)*
- [x] **Variable payers (BHP etc.):** check how noisy the cut warnings are; tell me if the 1% tolerance needs changing: none of your non-ETF holdings has a single >1% drop in 5 years of history, so no noise today. Revisit if you buy a variable payer
- [x] ETFs never get cut or freeze warnings
- [x] **Ex-dividend:** enable it with N days → a holding with an ex-date in that window fires once per ex-date
- [x] Turning each switch off stops it

## 8. Email

- [x] Notification settings → **Send test email** arrives (check spam)
- [x] Digest subject lists the symbols, e.g. `[Market Mind] 3 alerts: KO, O, PEP`
- [x] The body ends with the History link (`SITE_URL/alerts/history/`) and the disclaimer
- [x] Untick "Email digest" → run → no email
- [x] User with no email address: the test button is disabled and runs don't crash

## 9. Telegram

- [ ] Create a bot with @BotFather; set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_BOT_USERNAME` (without `@`) in `.env`; restart
- [x] Before the env vars are set, the settings page shows the "isn't set up on this server" message
- [ ] **Connect Telegram** → open the link → press Start → **Verify** → "connected", and a ✅ message arrives in Telegram
- [ ] Pressing Verify *before* pressing Start shows the "didn't find your /start message" error
- [ ] **Send test** arrives
- [ ] A run delivers the summary to Telegram; History shows the "Telegram" marker
- [x] A long summary (many alerts) is split into several messages without cutting an alert in half (120 alerts → 5 messages, each ≤ 4,096 chars, no alert split; needs a real bot to see it arrive)
- [ ] Disconnect → the checkbox is disabled and nothing is sent
- [ ] Second user links their own Telegram → each gets only their own alerts

## 10. Multi-user isolation

- [x] User B can't see user A's wishlist, rules or history
- [x] Opening `/alerts/rules/<A's rule id>/edit/` as user B returns 404
- [x] A's rules never evaluate B's portfolio

## 11. Failure handling

- [x] Break the SMTP password temporarily → run → event saved, "email failed" in the log → fix it → next run sends the pending events (retried for up to 3 days)
- [x] Wrong Telegram token → errors are shown, nothing crashes (email still sent)

## 12. Cron

- [ ] `make setup-cron-alerts` registers the job; running it twice says "already registered"
- [ ] `crontab -l` shows the alerts job **after** the 9:00 metrics job
- [ ] The next morning, `backups/alerts.log` shows a run with a line per user
- [ ] The metrics job finished before the alerts job started (compare the timestamps in `financial_metrics.log` and `alerts.log`)

## 13. Docs

- [x] `ALERTS.md` matches how it actually behaves
- [x] The README links to it

---

## Notes / bugs found

| # | Area | What happened | Expected |
|---|---|---|---|
| 1 | Data (existing metric) | **FCF payout ratio is wrong for some stocks**: MSFT 972%, WMT 170%. It uses Yahoo's `info.freeCashflow`, which gives MSFT $3.0B; the cash flow statement says $67B (real ratio ≈ 39%, WMT ≈ 50%). Makes "Dividend not covered" fire falsely for MSFT/WMT, for you and Divin3 | **Fixed:** dividends paid ÷ FCF from the cash flow statement (TTM, annual fallback): MSFT 45%, WMT 57%, KO 79%. Takes effect after the next 9:00 metrics run on the new image |
| 2 | Your rule | "BUY ASAP" (ALL) includes `My best buy yield < Dividend yield`, which only exists for owned stocks, so it can never fire for wishlist companies (ATO is always "couldn't evaluate") | **Yours to decide:** split that condition into a portfolio-only rule if you want wishlist alerts. The digest now says why: `ATO: My best buy yield: you don't own it` |
| 3 | Digest | "Couldn't evaluate" says only "missing data" and lists every ETF every day (ETFs have no Chowder/payout) | **Fixed:** the digest names what's missing, e.g. `SCHD: no Chowder number` |
| 4 | Digest | The label "Position in 52-week range (0 = low, 100 = high)" is long inside alert text | **Fixed:** now "52-week range position"; the editor shows it as "(0–100)" |
| 5 | Delivery (minor) | With email off and no Telegram, events are still queued and arrive if a channel is turned back on within 3 days | **Fixed:** each channel remembers when it was switched on, and older alerts are never sent on it. Failed sends are still retried for 3 days (migration `0004_channel_enabled_at`) |
