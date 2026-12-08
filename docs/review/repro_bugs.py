"""Reproduce the suspected forex-bot bugs against the unmodified code.

Run from the repo root:  .venv/bin/python docs/review/repro_bugs.py
Nothing here touches the network with real credentials.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from forex_bot.brokers.base import OrderRejected
from forex_bot.brokers.oanda import OandaBroker, OandaClient
from forex_bot.brokers.paper import PaperBroker
from forex_bot.config import parse_config
from forex_bot.engine import TradingEngine
from forex_bot.feeds.base import DataFeed
from forex_bot.models import Quote
from forex_bot.notifier import TelegramNotifier
from forex_bot.state import StateStore

T0 = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)  # a Monday


def header(title: str) -> None:
    print(f"\n=== {title} ===")


# --- Finding 1: a timed-out market order is sent again --------------------------------------


class Resp:
    def __init__(self, status, payload):
        self.status_code, self._payload, self.reason = status, payload, "x"
        self.content, self.text = b"{}", str(payload)

    def json(self):
        return self._payload


SUMMARY = {"account": {"id": "101-1", "currency": "USD", "balance": "10000", "NAV": "10000",
                       "marginUsed": "0", "marginAvailable": "10000", "hedgingEnabled": False}}
GOLD = {"instruments": [{"name": "XAU_USD", "pipLocation": -2, "displayPrecision": 3,
                         "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "marginRate": "0.05"}]}


class FlakyOanda:
    """OANDA fills every order it receives, but the reply to the first one is lost."""

    def __init__(self):
        self.headers, self.posts, self.filled = {}, 0, 0

    def request(self, method, url, params=None, json=None, timeout=None):
        if url.endswith("/summary"):
            return Resp(200, SUMMARY)
        if "/instruments" in url:
            return Resp(200, GOLD)
        if method == "POST" and url.endswith("/orders"):
            self.posts += 1
            self.filled += 1  # the order reaches OANDA and is filled...
            if self.posts == 1:
                raise requests.ReadTimeout("read timed out")  # ...but the answer never arrives
            return Resp(201, {"orderFillTransaction": {
                "time": "2026-12-07T10:00:00Z", "price": "4000.0",
                "tradeOpened": {"tradeID": str(100 + self.posts), "units": "1", "price": "4000"}}})
        return Resp(404, {"errorMessage": "no route"})


def bug1_duplicate_order() -> None:
    header("Finding 1: one buy signal, how many real orders?")
    time.sleep = lambda _s: None  # skip the retry back-off
    session = FlakyOanda()
    broker = OandaBroker(OandaClient("token", "101-1", "practice", session=session))
    broker.open_trade("gold-trend", "XAU_USD", 1, None, None)
    print(f"bot asked for 1 order; OANDA received {session.posts} and filled {session.filled}")


# --- Shared fakes for engine tests ---------------------------------------------------------


class FakeFeed(DataFeed):
    name, live, has_bid_ask = "fake", True, True

    def __init__(self, prices, broken=()):
        self.prices, self.broken = prices, set(broken)

    def history(self, instrument, granularity, start, end):
        return []

    def recent(self, instrument, granularity, count):
        if instrument in self.broken:
            raise KeyError("closeoutBid")  # e.g. a price payload missing a field
        return []

    def quotes(self, instruments):
        return {i: Quote(i, self.prices[i] - 0.00005, self.prices[i] + 0.00005, T0)
                for i in instruments}


def config(state_dir: Path, bots):
    raw = {"account_currency": "USD", "bots": bots,
           "engine": {"state_file": str(state_dir / "state.json"), "log_file": None},
           "risk": {"max_drawdown_pct": 20, "daily_loss_limit_pct": 0}}
    return parse_config(raw, env={})


BOT = {"id": "eur", "instrument": "EUR_USD", "granularity": "H1", "strategy": "ema_rsi",
       "sizing": {"mode": "units", "value": 1000}}


class FailingClose(PaperBroker):
    """A broker whose first close request fails, as a network blip would."""

    fail_next = 1

    def close_trade(self, trade_id, reason=""):
        if self.fail_next:
            self.fail_next -= 1
            raise OrderRejected("connection reset")
        return super().close_trade(trade_id, reason)


def bug2_kill_switch_not_retried(tmp: Path) -> None:
    header("Finding 3: kill switch fires, the close fails once, is it ever retried?")
    feed = FakeFeed({"EUR_USD": 1.1000})
    broker = FailingClose(balance=10_000)
    engine = TradingEngine(config(tmp, [BOT]), config(tmp, [BOT]).bots, broker, feed,
                           StateStore(tmp / "k.paper.json"))
    broker.update_quote(Quote("EUR_USD", 1.09995, 1.10005, T0))
    broker.open_trade("eur", "EUR_USD", 100_000, None, None)
    engine.known_trades = {t.id for t in broker.open_trades()}
    engine.tick(T0)  # sets the equity peak
    for minutes, price in ((1, 1.0750), (2, 1.0700), (3, 1.0650)):
        feed.prices["EUR_USD"] = price
        engine.tick(T0 + timedelta(minutes=minutes))
        print(f"tick at {price}: kill switch {engine.risk.kill_switch}, "
              f"bot trades still open: {len(broker.open_trades())}, "
              f"equity {broker.account().equity:,.0f}")


def bug3_reset_risk_lost(tmp: Path) -> None:
    header("Finding 7: 'forex-bot reset-risk' while the bot is running")
    feed = FakeFeed({"EUR_USD": 1.1000})
    store = StateStore(tmp / "r.paper.json")
    engine = TradingEngine(config(tmp, [BOT]), config(tmp, [BOT]).bots, PaperBroker(), feed, store)
    engine.risk.state.update(kill_switch=True, kill_reason="test")
    engine.save()
    # What cmd_reset_risk does to the file:
    state = store.load()
    state["risk"].update({"kill_switch": False, "kill_reason": "", "daily_halt": False})
    store.save(state)
    print(f"after reset-risk, file says kill switch = {store.load()['risk']['kill_switch']}")
    engine.tick(T0)  # the running bot's next cycle
    print(f"after the bot's next cycle, file says kill switch = "
          f"{store.load()['risk']['kill_switch']}")


def bug4_token_in_log() -> None:
    header("Finding 8: Telegram token written to the log when the internet is down")
    for name in ("HTTPS_PROXY", "https_proxy"):
        os.environ[name] = "http://127.0.0.1:9"  # nothing listens here: simulates no network
    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logging.getLogger("forex_bot.notifier").addHandler(Grab())
    logging.getLogger("forex_bot.notifier").setLevel(logging.INFO)
    TelegramNotifier("123456:FAKE-SECRET-TOKEN", "42").send("trade opened")
    leaked = [r for r in records if "FAKE-SECRET-TOKEN" in r]
    print(f"log lines containing the token: {len(leaked)}")
    if leaked:
        print("  " + leaked[0][:170] + "...")


def bug5_one_bot_blocks_all(tmp: Path) -> None:
    header("Finding 6: one bot hits an unexpected error, what happens to the others?")
    bots = [BOT, {**BOT, "id": "gbp", "instrument": "GBP_USD"}]
    feed = FakeFeed({"EUR_USD": 1.1, "GBP_USD": 1.3}, broken={"EUR_USD"})
    store = StateStore(tmp / "b.paper.json")
    engine = TradingEngine(config(tmp, bots), config(tmp, bots).bots, PaperBroker(), feed, store)
    gbp_runs = []
    original = feed.recent
    feed.recent = lambda i, g, c: (gbp_runs.append(i) if i == "GBP_USD" else None) or original(
        i, g, c)
    try:
        engine.tick(T0)
        print("tick finished normally")
    except Exception as exc:  # noqa: BLE001
        print(f"whole cycle aborted by {type(exc).__name__}: {exc}")
    print(f"gbp bot ran this cycle: {bool(gbp_runs)}; state file written: {store.path.exists()}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        bug1_duplicate_order()
        bug2_kill_switch_not_retried(tmp)
        bug3_reset_risk_lost(tmp)
        bug5_one_bot_blocks_all(tmp)
        bug4_token_in_log()
    sys.exit(0)
