"""Harbor Theta Options: defined-risk options bot for predicted.gg.

Strategy (paper, options only, no naked shorts):
  * Deribit BTC/ETH iron condors: sell an out-of-the-money put and call,
    each hedged by a further out-of-the-money long wing bought FIRST, so
    the book is never naked even between legs. Two expiries diversify the
    theta harvest; the nearer expiry settles inside the race window.
  * US listed (SPY/QQQ) put credit spreads during the NYSE session, which
    also puts the window on the NYSE trading-day grid.
  * Sizing is set by maximum loss, not premium: the whole book risks well
    under 1% of the $100k paper equity, because the score (MPPM gamma=10)
    punishes variance far more than it rewards a lucky swing.
  * Exits: take profit when a spread can be closed for <=30% of the credit
    collected, stop out at >=220% of credit, otherwise let Deribit legs
    cash-settle at expiry (no exit spread/fees).

Every race order carries client_order_id "mf1.<commit8>.<n>" with a
persisted monotonic counter. Secrets live outside the repo: the API key is
read from PREDICTED_KEY_FILE (JSON with "api_key") or PREDICTED_API_KEY.
State (counter, opened spreads, fills) is persisted to BOT_STATE_FILE so a
restart never double-opens a tranche.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
DERIBIT = "https://www.deribit.com/api/v2/public"
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
NYSE_DAYS = {"2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"}

# (underlying for instruments, Deribit base, expiry, qty,
#  short-put %, wing-put %, short-call %, wing-call %)
DERIBIT_PLANS = [
    ("BTC-USD", "BTC_USDC", "2027-01-01", "0.25", 4.5, 6.5, 5.5, 7.5),
    ("BTC-USD", "BTC_USDC", "2027-01-08", "0.25", 8.5, 10.5, 7.5, 9.5),
    ("ETH-USD", "ETH_USDC", "2027-01-08", "5", 6.5, 9.5, 8.5, 11.5),
    ("ETH-USD", "ETH_USDC", "2027-01-01", "1", 5.0, 7.0, 5.5, 12.0),
]
# (ticker, expiry, short-put % below spot, width in dollars)
US_PLANS = [
    ("SPY", "2027-01-08", 3.0, 3.0),
    ("QQQ", "2027-01-08", 3.5, 3.0),
]
MAX_SPREAD_PCT = 8.5        # predicted.gg refuses option orders over 10%
MIN_CREDIT_SHARE = 0.09     # net credit at least 9% of spread width
EQUITY_FLOOR = 99_000.0     # stop opening new risk below this equity
POLL_SECONDS = 600


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def http_json(url, key=None, method="GET", body=None, timeout=30):
    """JSON over curl: urllib truncates predicted.gg's chunked responses."""
    cmd = ["curl", "-sS", "--max-time", str(timeout), "-X", method,
           "-H", "User-Agent: harbor-theta-options/1.0",
           "-H", "Accept: application/json", "-w", "\n%{http_code}"]
    if key:
        cmd += ["-H", f"Authorization: Bearer {key}"]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    cmd.append(url)
    last = None
    for attempt in range(3):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=timeout + 10)
            payload, _, code = out.stdout.rpartition("\n")
            if code.strip().isdigit():
                try:
                    return int(code), json.loads(payload)
                except json.JSONDecodeError:
                    return int(code), {}
            last = out.stderr.strip() or "empty response"
        except Exception as exc:
            last = exc
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{method} {url} failed: {last}")


class Bot:
    def __init__(self):
        key_file = os.environ.get("PREDICTED_KEY_FILE")
        if key_file:
            self.key = json.loads(Path(key_file).read_text())["api_key"]
        else:
            self.key = os.environ["PREDICTED_API_KEY"]
        self.commit8 = os.environ["COMMIT8"]
        assert len(self.commit8) == 8
        self.state_path = Path(os.environ.get("BOT_STATE_FILE", "bot-state.json"))
        self.state = {"counter": 0, "spreads": {}, "orders": []}
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def account(self):
        _, body = http_json(f"{API}/v1/account", self.key)
        return body

    def positions(self):
        _, body = http_json(f"{API}/v1/positions", self.key)
        items = body.get("positions") or body.get("items") or []
        return {p["symbol"]: p for p in items}

    def instruments(self, underlying):
        items, cursor = [], None
        for _ in range(80):
            url = f"{API}/v1/instruments?underlying={underlying}&asset_class=option"
            if cursor:
                url += f"&cursor={cursor}"
            _, body = http_json(url, self.key)
            items += body.get("items", [])
            if not body.get("has_more"):
                break
            cursor = body.get("next_cursor")
        return items

    def order(self, symbol, side, qty, effect="open"):
        """One tagged market option order; counter persisted before sending."""
        self.state["counter"] += 1
        n = self.state["counter"]
        self.save()
        body = {
            "client_order_id": f"mf1.{self.commit8}.{n}",
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": str(qty),
            "time_in_force": "day",
            "position_effect": effect,
        }
        status, resp = http_json(f"{API}/v1/orders", self.key, "POST", body)
        order = resp.get("order", resp)
        # Fills are asynchronous: an accepted market order fills about a
        # second later, so poll it to a terminal state before deciding.
        deadline = time.time() + 90
        while order.get("status") in ("accepted", "partially_filled") \
                and order.get("id") and time.time() < deadline:
            time.sleep(2)
            _, polled = http_json(f"{API}/v1/orders/{order['id']}", self.key)
            order = polled.get("order", polled)
        rec = {"n": n, "symbol": symbol, "side": side, "qty": str(qty),
               "http": status, "status": order.get("status"),
               "filled_qty": order.get("filled_qty"),
               "avg_fill_price": order.get("avg_fill_price"),
               "fees": order.get("fees"), "reason": order.get("reason") or resp.get("error")}
        self.state["orders"].append(rec)
        self.save()
        log(f"order {rec}")
        return rec

    # ---- Deribit condors -------------------------------------------------
    def deribit_book(self):
        _, body = http_json(f"{DERIBIT}/get_book_summary_by_currency?currency=USDC&kind=option")
        book = {}
        for row in body.get("result", []):
            if row.get("bid_price") and row.get("ask_price"):
                book[row["instrument_name"]] = row
        return book

    @staticmethod
    def effective(row, side):
        """Fill price after predicted.gg's >5%-spread surcharge rule."""
        bid, ask = float(row["bid_price"]), float(row["ask_price"])
        mid = (bid + ask) / 2
        extra = 0.1 * (ask - bid) if mid and (ask - bid) / mid > 0.05 else 0.0
        return ask + extra if side == "buy" else bid - extra

    def liquid_legs(self, book, listed, base, expiry_tag, kind):
        legs = []
        for symbol in listed:
            parts = symbol.split("-")
            if parts[0] != base or parts[1] != expiry_tag or parts[3] != kind:
                continue
            row = book.get(symbol)
            if not row:
                continue
            bid, ask = float(row["bid_price"]), float(row["ask_price"])
            if (ask - bid) / ((ask + bid) / 2) * 100 > MAX_SPREAD_PCT:
                continue
            legs.append((symbol, float(parts[2].replace("d", ".")), row))
        return sorted(legs, key=lambda leg: leg[1])

    def pick_spread(self, book, listed, base, expiry_tag, kind, spot,
                    short_pct, wing_pct):
        """Short leg near short_pct OTM, wing beyond it near wing_pct OTM.

        Falls back to a closer short strike when the far wing is too wide
        to trade (predicted.gg refuses spreads over 10% of mid), but never
        closer than 2 points inside the planned short distance.
        """
        sign = -1 if kind == "P" else 1
        legs = self.liquid_legs(book, listed, base, expiry_tag, kind)
        shorts = sorted(legs, key=lambda leg: abs(leg[1] - spot * (1 + sign * short_pct / 100)))
        for short in shorts:
            dist_pct = sign * (short[1] / spot - 1) * 100
            if dist_pct < short_pct - 2.0 or dist_pct < 2.0:
                continue
            wings = [leg for leg in legs
                     if (leg[1] < short[1] if kind == "P" else leg[1] > short[1])]
            wings.sort(key=lambda leg: abs(leg[1] - spot * (1 + sign * wing_pct / 100)))
            for wing in wings:
                width = abs(short[1] - wing[1])
                credit = (self.effective(short[2], "sell")
                          - self.effective(wing[2], "buy"))
                if width > 0 and credit >= MIN_CREDIT_SHARE * width:
                    return short, wing, width, credit
        return None

    def open_deribit_condor(self, plan, book):
        underlying, base, expiry, qty, sp, wp, sc, wc = plan
        name = f"{base}-{expiry}"
        if self.state["spreads"].get(name, {}).get("status") in ("open", "closed"):
            return
        listed = {i["symbol"] for i in self.instruments(underlying)
                  if i["expiration"] == expiry and i["tradable"]}
        if not listed:
            log(f"{name}: no listed contracts yet")
            return
        spot = next((float(r["underlying_price"]) for s, r in book.items()
                     if s in listed and r.get("underlying_price")), None)
        if not spot:
            log(f"{name}: no spot from Deribit book")
            return
        tag = datetime.strptime(expiry, "%Y-%m-%d").strftime("%-d%b%y").upper()
        put = self.pick_spread(book, listed, base, tag, "P", spot, sp, wp)
        call = self.pick_spread(book, listed, base, tag, "C", spot, sc, wc)
        if not put or not call:
            log(f"{name}: no liquid defined-risk spread at planned strikes; skip")
            return
        legs = {"short_put": put[0], "wing_put": put[1],
                "short_call": call[0], "wing_call": call[1]}
        put_width, put_credit = put[2], put[3]
        call_width, call_credit = call[2], call[3]
        log(f"{name}: spot {spot:.0f} put {legs['wing_put'][0]}..{legs['short_put'][0]} "
            f"credit~{put_credit:.1f} call {legs['short_call'][0]}..{legs['wing_call'][0]} "
            f"credit~{call_credit:.1f} qty {qty}")
        # Wings first: the book is never naked, even between legs. On a
        # restart, legs already held at full size are not bought again.
        held = self.positions()
        opened = {}
        for label, side in [("wing_put", "buy"), ("wing_call", "buy"),
                            ("short_put", "sell"), ("short_call", "sell")]:
            symbol = legs[label][0]
            pos_qty = float(held.get(symbol, {}).get("qty", 0))
            if (side == "buy" and pos_qty >= float(qty)) or \
                    (side == "sell" and pos_qty <= -float(qty)):
                log(f"{name}: {label} {symbol} already held {pos_qty}; skip")
                opened[label] = {"symbol": symbol, "status": "filled"}
                continue
            rec = self.order(symbol, side, qty)
            opened[label] = rec
            if rec["status"] not in ("filled", "partially_filled"):
                log(f"{name}: {label} not filled ({rec['status']}); halting tranche")
                self.state["spreads"][name] = {"status": "partial", "legs": opened,
                                                "qty": qty, "expiry": expiry}
                self.save()
                return
        credit = (put_credit + call_credit) * float(qty)
        self.state["spreads"][name] = {
            "status": "open", "qty": qty, "expiry": expiry,
            "credit_est": credit,
            "max_loss_est": max(put_width, call_width) * float(qty) - credit,
            "legs": {k: v[0] for k, v in legs.items()},
        }
        self.save()
        log(f"{name}: condor open, est credit ${credit:.0f}")

    # ---- US listed put credit spreads ------------------------------------
    @staticmethod
    def us_spot(ticker):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1d"
        _, body = http_json(url)
        return float(body["chart"]["result"][0]["meta"]["regularMarketPrice"])

    @staticmethod
    def occ(ticker, expiry, kind, strike):
        d = datetime.strptime(expiry, "%Y-%m-%d")
        return f"{ticker}{d:%y%m%d}{kind}{int(round(strike * 1000)):08d}"

    def open_us_spread(self, plan):
        ticker, expiry, pct, width = plan
        name = f"{ticker}-{expiry}-putspread"
        if self.state["spreads"].get(name, {}).get("status") in ("open", "closed"):
            return
        spot = self.us_spot(ticker)
        short_strike = round(spot * (1 - pct / 100))
        wing_strike = short_strike - width
        listed = {i["symbol"] for i in self.instruments(ticker)
                  if i["expiration"] == expiry}
        wing = self.occ(ticker, expiry, "P", wing_strike)
        short = self.occ(ticker, expiry, "P", short_strike)
        if wing not in listed or short not in listed:
            log(f"{name}: strikes {wing_strike}/{short_strike} not listed; skip")
            return
        log(f"{name}: spot {spot:.2f} sell {short} buy {wing}")
        held = self.positions()
        if float(held.get(wing, {}).get("qty", 0)) >= 1:
            rec_wing = {"status": "filled", "avg_fill_price": held[wing]["avg_cost"]}
        else:
            rec_wing = self.order(wing, "buy", "1")
        if rec_wing["status"] not in ("filled", "partially_filled"):
            log(f"{name}: wing not filled; halting")
            self.state["spreads"][name] = {"status": "partial"}
            self.save()
            return
        rec_short = self.order(short, "sell", "1")
        credit = None
        if rec_short.get("avg_fill_price") and rec_wing.get("avg_fill_price"):
            credit = (float(rec_short["avg_fill_price"])
                      - float(rec_wing["avg_fill_price"])) * 100
        self.state["spreads"][name] = {
            "status": "open" if rec_short["status"] in ("filled", "partially_filled") else "partial",
            "qty": "1", "expiry": expiry, "credit_est": credit,
            "legs": {"wing_put": wing, "short_put": short},
        }
        self.save()
        log(f"{name}: open, credit ${credit}")

    # ---- exits ------------------------------------------------------------
    def manage_exits(self):
        positions = self.positions()
        for name, spread in list(self.state["spreads"].items()):
            if spread.get("status") != "open" or not spread.get("legs"):
                continue
            if spread["expiry"] <= datetime.now(timezone.utc).strftime("%Y-%m-%d"):
                continue  # let it settle / expire; no exit spread
            if name.split("-")[0] in ("SPY", "QQQ") and not self.nyse_open(
                    datetime.now(timezone.utc)):
                continue  # US listed legs only trade in the regular session
            legs = spread["legs"]
            if not all(s in positions for s in legs.values()):
                continue
            # Closing value from position marks: long marks at bid, short at ask.
            value = 0.0
            for label, symbol in legs.items():
                pos = positions[symbol]
                if pos.get("mark_price") is None:
                    value = None
                    break
                mult = 100 if symbol[:3] in ("SPY", "QQQ") else 1
                value += float(pos["qty"]) * float(pos["mark_price"]) * mult
            credit = spread.get("credit_est")
            if value is None or not credit:
                continue
            # value is negative while the spread is a liability; closing
            # costs -value. Take profit / stop on that cost vs credit.
            cost = -value
            if cost <= 0.30 * credit or cost >= 2.20 * credit:
                log(f"{name}: closing, cost {cost:.0f} vs credit {credit:.0f}")
                for label, symbol in legs.items():
                    qty = abs(float(positions[symbol]["qty"]))
                    side = "buy" if label.startswith("short") else "sell"
                    self.order(symbol, side, f"{qty:g}", effect="close")
                spread["status"] = "closed"
                self.save()

    def nyse_open(self, now):
        # 9:30-16:00 America/New_York (EST, UTC-5 in this window) = 14:30-21:00 UTC.
        return (now.strftime("%Y-%m-%d") in NYSE_DAYS
                and (14, 30) <= (now.hour, now.minute) < (21, 0))

    def run(self):
        log(f"bot start commit8={self.commit8} counter={self.state['counter']}")
        while datetime.now(timezone.utc) < DEADLINE:
            try:
                equity = float(self.account()["equity"])
                log(f"equity {equity:.2f} spreads {list(self.state['spreads'])}")
                if equity >= EQUITY_FLOOR:
                    book = self.deribit_book()
                    for plan in DERIBIT_PLANS:
                        self.open_deribit_condor(plan, book)
                    if self.nyse_open(datetime.now(timezone.utc)):
                        for plan in US_PLANS:
                            self.open_us_spread(plan)
                self.manage_exits()
            except Exception as exc:
                log(f"cycle error: {exc!r}")
            time.sleep(POLL_SECONDS)
        log("deadline reached; bot stopping")


if __name__ == "__main__":
    if "--once" in sys.argv:
        bot = Bot()
        equity = float(bot.account()["equity"])
        log(f"once: equity {equity:.2f}")
        book = bot.deribit_book()
        for plan in DERIBIT_PLANS:
            bot.open_deribit_condor(plan, book)
        if bot.nyse_open(datetime.now(timezone.utc)):
            for plan in US_PLANS:
                bot.open_us_spread(plan)
        bot.manage_exits()
    else:
        Bot().run()
