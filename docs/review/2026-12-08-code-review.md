# Forest Bot (forex-bot) code review, 8 December 2026

**Code reviewed:** `lycas1017/lycas-crypto`, commit `b0bc144`, every file under `src/`, the
tests, the config templates, Docker and CI.

**Assumption:** this repository is the program called Forest Bot. The copy on the owner's PC
could not be opened from the cloud session, so any differences in that copy are not covered.

**Overall health:** the code is clean and well organised. 68 tests pass, `ruff` finds nothing,
and `forex-bot demo` runs. The serious problems are all in places no test reaches: what happens
when the network fails halfway through an order, when a close fails, or when two copies run.
Five of the 8 main findings (1, 3, 6, 7 and 8) were reproduced with `docs/review/repro_bugs.py`
against the unchanged code; the output is at the end. Findings 2 and 4 need a real OANDA account
to show, and finding 5 is plain in the code: nothing takes a lock.

Severity: **Critical** can lose real money on its own. **High** can lose money or break
unattended running in a realistic situation. **Medium/Low** are wrong but limited.

---

## Critical

### 1. One signal can become two or three real orders

- **Where:** `src/forex_bot/brokers/oanda.py:84-112` (`OandaClient.request`), used by
  `market_order` at line 176.
- **What happens:** every request is retried up to 3 times after a timeout, a lost connection or
  HTTP 429/500/502/503/504. That includes `POST /orders`. When OANDA fills the order but the reply
  is lost, the bot sends the same order again. Each copy has the full size, so the account carries
  2 or 3 times the risk you configured.
- **Proof:** `bot asked for 1 order; OANDA received 2 and filled 2`.
- **Fix options:**
  - **A (recommended).** Give every order a unique ID in `tradeClientExtensions.id` (for example
    `gold-trend-20261208T1000-1`). Never resend an order automatically. After an unclear failure,
    read the account's open trades and look for that ID: if it is there, the order filled; if not,
    send it once more.
  - **B.** Turn off retries for orders only. Simpler, but after a lost reply the bot does not know
    about a real trade until the next cycle, and DCA acts on a wrong picture in between.
  - Note: OANDA's `CLIENT_ORDER_ID_ALREADY_EXISTS` check covers only *pending* orders ("already
    assigned to another pending Order"), and a market order fills at once. A client ID alone
    therefore does not stop duplicates; the look-up is what makes option A safe.

### 2. A bot's order can close other trades, including ones you opened by hand

- **Where:** `oanda.py:314` sends `"positionFill": "DEFAULT"`. `engine.py:78-96` only *warns*
  when two bots share an instrument. The default `config.yaml` runs `gold-trend` and `gold-dca`
  on the same `XAU_USD`.
- **What happens:** OANDA defines `DEFAULT` as "use REDUCE_FIRST behaviour for non-client hedging
  Accounts". On accounts without hedging (all US accounts, and others where hedging is off), a sell
  from `gold-trend` while `gold-dca` holds a long *closes the DCA trade* instead of opening a short.
  The bot then raises "OANDA did not open a trade" and logs the order as rejected, although the
  account changed. The same happens to a trade you opened yourself, which breaks the README promise
  that bots "never touch trades you open by hand".
- **Fix (recommended):** send orders with `positionFill: OPEN_ONLY` ("only allow Positions to be
  opened or extended"); if a fill ever reports `tradesClosed` or `tradeReduced`, pause that bot
  and alert; refuse to start, instead of warning, when two bots share an instrument on an account
  without hedging. Confirm the exact OANDA reply on a practice account before going live.

### 3. The kill switch can leave trades open for good

- **Where:** `src/forex_bot/engine.py:137-141`.
- **What happens:** "close every bot trade" runs only in the cycle where the kill switch first
  fires. If one close fails (network blip, market closed, rate limit), it is never tried again.
  The kill switch shows ON while the trade stays open and keeps losing. It also runs once per risk
  event, so it can run twice in one cycle when the daily limit fires at the same time.
- **Proof:** equity `7,490 -> 6,990 -> 6,490` over three cycles, kill switch `True`, trade still
  open.
- **Fix (recommended):** store a "close everything" flag in the risk state; every cycle while it
  is set, close whatever bot trades remain; clear it only when none remain; alert on each failed
  attempt (at most once every few minutes).

### 4. DCA trades have no stop loss at OANDA

- **Where:** `src/forex_bot/strategies/dca.py:111-113` (orders without stops) and `dca.py:83-85`
  (the cycle stop is checked by the bot at each candle close).
- **What happens:** the 5% cycle stop works only while the bot is running, and only at each H4
  close. If the PC sleeps, the internet drops or the bot crashes, the DCA position has no
  protection at all. A fast gold drop can run into OANDA's margin closeout. For a bot meant to run
  without you, this is the largest open risk.
- **Fix options:**
  - **A (recommended).** Put a server-side stop on every DCA trade at the cycle's stop price, and
    move all of them when a new order changes the average entry.
  - **B.** A fixed "disaster stop" on each trade (for example twice `stop_loss_pct` from its own
    entry) that never moves. Simpler, less precise.

## High

### 5. Nothing stops two copies of the bot from running

- **Where:** `src/forex_bot/cli.py:237-261` (`_run_engine`) takes no lock.
- **What happens:** starting the bot twice (a double click, a daily scheduler starting a new copy
  while yesterday's is still running, Docker plus a manual start) runs two engines on one account.
  Every signal is traded twice and both copies overwrite one state file.
- **Fix (recommended):** one lock file per account; a second copy exits with a clear message.
  Required before any automatic daily start.

### 6. One bot's error stops every bot for that cycle, and nothing is saved

- **Where:** `engine.py:152-158` catches only `DataError`, `BrokerError` and `ConversionError`.
- **What happens:** any other error (a field missing from a price reply, a bug in one strategy)
  aborts the whole cycle. Bots later in the list do not run and the state is not saved. A bot that
  already traded in that cycle can act on the same candle again after a restart.
- **Proof:** `whole cycle aborted by KeyError: 'closeoutBid'`, `gbp bot ran this cycle: False;
  state file written: False`.
- **Fix (recommended):** catch every error per bot, alert, carry on with the others; save the state
  right after each bot acts.

### 7. `forex-bot reset-risk` does nothing while the bot is running

- **Where:** `cli.py:389-398`.
- **What happens:** the command edits the state file, but the running bot keeps its own copy in
  memory and writes it back on its next cycle. It also leaves the day's start equity unchanged, so
  the daily halt switches straight back on.
- **Proof:** `after reset-risk: False`, `after the bot's next cycle: True`.
- **Fix (recommended):** send the reset to the running bot (through the new menu or Telegram
  control); when the bot is running, the command says so instead of pretending it worked.

### 8. The Telegram bot token is written to the log file

- **Where:** `src/forex_bot/notifier.py:50-52` (the same applies to any network error message).
- **What happens:** when the internet is down, the error text contains the full request URL, and
  the Telegram URL contains the bot token. Anyone who reads `logs/forex_bot.log`, including any
  assistant you share logs with, can take over your Telegram bot.
- **Proof:** `could not send Telegram message: ... url: /bot123456:FAKE-SECRET-TOKEN/sendMessage`.
- **Fix (recommended):** a logging filter that masks secrets (Telegram and OANDA tokens, account
  IDs) in every log line. Needed before an assistant reads any log.

## Medium and low

9. **A corrupt state file in live mode starts fresh** (`state.py:38-44`): the kill switch is
   silently OFF again and the DCA memory is gone. Fix: in live mode refuse to start and alert;
   keep a last-good backup.
10. **No restart when OANDA is unreachable at start-up** (`cli.py:290-313` raises and the process
    exits). Docker restarts it; a Windows double-click does not. Fix: a watchdog that retries with
    growing pauses.
11. **DCA counts a rejected safety order as used** (`dca.py:95-98`): its memory assumes every
    order filled. Fix: count a safety order once its trade appears.
12. **A signal is lost if the order fails right at the candle close** (`engine.py:174` marks the
    candle done before acting). This "never twice" choice is reasonable; keep it, but retry when
    the failure happened before any order was sent.
13. **`max_trades: 0` is silently ignored** (`execution.py:58-60`: `0 or default`). Fix: validate
    it as at least 1.
14. **Days are UTC days** for the daily limit and summary, while forex days roll at 17:00 New York.
    Not a bug, but it matters for the daily schedule design.

## What the program cannot do yet (your feature requests)

- **One account only.** `.env` holds one `OANDA_ACCOUNT_ID`, and there is one state file per mode
  (`state/forex_bot_state.live.json`), not per account. Switching accounts by editing `.env` would
  carry one account's kill switch, peak equity and DCA cycle into another.
- **No schedule.** The bot runs around the clock, through the daily rollover, and keeps polling
  closed markets all weekend.
- **Nothing watches it.** No lock, no heartbeat, no restart outside Docker or systemd.
- **No assistant.** Errors go to the log and, after three in a row, one Telegram message.

## Reproduction output

Run from the repo root with `.venv/bin/python docs/review/repro_bugs.py`:

```
=== Finding 1: one buy signal, how many real orders? ===
bot asked for 1 order; OANDA received 2 and filled 2
=== Finding 3: kill switch fires, the close fails once, is it ever retried? ===
tick at 1.075: kill switch True, bot trades still open: 1, equity 7,490
tick at 1.07: kill switch True, bot trades still open: 1, equity 6,990
tick at 1.065: kill switch True, bot trades still open: 1, equity 6,490
=== Finding 7: 'forex-bot reset-risk' while the bot is running ===
after reset-risk, file says kill switch = False
after the bot's next cycle, file says kill switch = True
=== Finding 6: one bot hits an unexpected error, what happens to the others? ===
whole cycle aborted by KeyError: 'closeoutBid'
gbp bot ran this cycle: False; state file written: False
=== Finding 8: Telegram token written to the log when the internet is down ===
log lines containing the token: 1
  could not send Telegram message: HTTPSConnectionPool(host='api.telegram.org', port=443):
  Max retries exceeded with url: /bot123456:FAKE-SECRET-TOKEN/sendMessage (Caused by ...)
```

Findings 2 and 4 need a real OANDA account to show; they follow from OANDA's own definition of
`positionFill: DEFAULT` and from DCA orders being sent without a stop. Finding 5 needs no
demonstration: nothing in the code takes a lock, so a second copy starts without complaint.
