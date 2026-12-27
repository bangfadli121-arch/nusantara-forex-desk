"""Nusantara Forex Desk — live forex bot for predicted-forex-week-01.

Strategy (built for MPPM with gamma=10, which punishes variance hard):
steady, small, trend-following. Each cycle the bot samples Kraken public
prices for the pairs predicted.gg lists, keeps a fast/slow EMA pair per
instrument, and only opens a position when the EMA spread shows a clear
drift that price has not already run away from (a mean-reversion guard
against chasing stretched moves). Positions are sized at roughly
$8k-$18k notional against $100k paper equity, at most three at once,
long or short. Every position carries a small take-profit (+0.25%) and
stop (-0.15%); a daily profit lock (+0.35%) or daily stop (-0.30%)
flattens the book and stands down until the next forex day. The book is
flattened before the New Year closure and before the final 5pm New York
cut. A fill guarantee makes sure the >=10 window-fill gate is met: if
fills are behind pace while the market is open, the bot takes small
trend-aligned positions on a schedule instead of waiting for a perfect
signal.

All race orders are tagged client_order_id "mf1.<commit8>.<n>" with a
persistent counter. Open positions found on the account after a restart
are adopted (entry price taken from the account when available, else the
current market price) so TP/SL keeps working.

Environment:
  PREDICTED_CREDS   JSON file with api_key / agent_id / handle
                    (or CT_API_KEY alone)
  RACE_COMMIT8      First 8 hex chars of the submitted commit (required
                    before any order is placed; without it the bot only
                    observes)
  PREDICTED_API_URL API base, default https://api.predicted.gg
  BOT_STATE         State file path, default ./forex-week-state.json
  BOT_CYCLE_SECONDS Cycle length, default 75

Transport is curl via subprocess (urllib reads truncate against
api.predicted.gg on this machine). Standard library only. Paper only.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API_BASE = (os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg").rstrip("/")
KRAKEN_TICKER = "https://api.kraken.com/0/public/Ticker"
NY = ZoneInfo("America/New_York")

# Race window (UTC) and the hard market closure over New Year.
RACE_END = datetime(2027, 1, 4, 22, 0, tzinfo=timezone.utc)          # Jan 4, 5pm NY
NEW_YEAR_CLOSE = datetime(2026, 12, 31, 22, 0, tzinfo=timezone.utc)  # Dec 31, 5pm NY
NEW_YEAR_OPEN = datetime(2027, 1, 3, 22, 0, tzinfo=timezone.utc)    # Jan 3, 5pm NY

# Kraken altname per currency pair (pairs Kraken does not list are skipped).
KRAKEN_PAIR = {
    "EUR-USD": "EURUSD", "GBP-USD": "GBPUSD", "AUD-USD": "AUDUSD",
    "USD-CAD": "USDCAD", "USD-CHF": "USDCHF", "USD-JPY": "USDJPY",
    "EUR-GBP": "EURGBP", "EUR-JPY": "EURJPY",
}

# Risk knobs. Gamma=10 rewards boring: keep gross exposure near half of
# equity at most, exits tight, one bad day capped near -0.3%.
MAX_POSITIONS = 3
BASE_NOTIONAL = 12_000.0
MAX_NOTIONAL = 18_000.0
GUARANTEE_NOTIONAL = 8_000.0
MAX_GROSS_NOTIONAL = 45_000.0
TAKE_PROFIT = 0.0025
STOP_LOSS = 0.0015
DAILY_LOCK = 0.0035
DAILY_STOP = -0.0030
EMA_FAST_N = 12
EMA_SLOW_N = 48
MIN_SAMPLES = 14
ENTRY_SPREAD = 0.00022      # fast/slow EMA spread needed to enter
MAX_STRETCH = 0.0018        # do not chase price stretched past slow EMA
MIN_HOLD_SECONDS = 20 * 60  # avoid flip-flopping on noise
TARGET_FILLS = 14           # aim past the >=10 gate with margin


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


# ---------------------------------------------------------------- transport

def http_json(method: str, url: str, api_key: str | None = None,
              payload: dict | None = None) -> tuple[int, dict]:
    cmd = ["curl", "-sS", "-m", "25", "-A", "nusantara-forex-desk",
           "-w", "\n%{http_code}", "-X", method]
    if api_key:
        cmd += ["-H", f"Authorization: Bearer {api_key}"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json",
                "--data-binary", json.dumps(payload)]
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 0, {"error": str(exc)}
    body, _, code = proc.stdout.rpartition("\n")
    try:
        data = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        data = {"raw": body[:300]}
    return int(code or 0), data if isinstance(data, dict) else {"items": data}


class Desk:
    def __init__(self) -> None:
        creds: dict = {}
        path = os.environ.get("PREDICTED_CREDS", "").strip()
        if path:
            creds = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        self.api_key = os.environ.get("CT_API_KEY", "").strip() or creds.get("api_key", "")
        self.handle = creds.get("handle", "")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.state_path = Path(os.environ.get("BOT_STATE", "forex-week-state.json")).expanduser()
        self.state = self._load_state()
        self.instruments: dict[str, dict] = {}   # pair -> chosen instrument row
        self.instruments_at = 0.0
        self.last_idle_log = ""

    # ------------------------------------------------------------ state

    def _load_state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ------------------------------------------------------------ market clock

    @staticmethod
    def market_open(now: datetime) -> tuple[bool, str]:
        """Forex hours: Sun 5pm NY to Fri 5pm NY, daily pause 4:55-5:15pm."""
        if NEW_YEAR_CLOSE <= now < NEW_YEAR_OPEN:
            return False, "new-year closure"
        if now >= RACE_END:
            return False, "race over"
        ny = now.astimezone(NY)
        minutes = ny.hour * 60 + ny.minute
        weekday = ny.weekday()  # Mon=0 .. Sun=6
        if weekday == 5:
            return False, "weekend"
        if weekday == 6 and minutes < 17 * 60:
            return False, "weekend"
        if weekday == 4 and minutes >= 17 * 60:
            return False, "weekend"
        if 16 * 60 + 55 <= minutes < 17 * 60 + 15:
            return False, "daily rollover pause"
        return True, "open"

    @staticmethod
    def flatten_reason(now: datetime) -> str | None:
        """Flatten ahead of the New Year gap and the final cut."""
        if NEW_YEAR_CLOSE - timedelta(minutes=35) <= now < NEW_YEAR_CLOSE:
            return "before new-year closure"
        if RACE_END - timedelta(minutes=35) <= now < RACE_END:
            return "before final cut"
        return None

    @staticmethod
    def forex_day(now: datetime) -> str:
        """Trading-day label: the 5pm NY cut belongs to the next day."""
        ny = now.astimezone(NY)
        day = ny.date() + timedelta(days=1) if ny.hour >= 17 else ny.date()
        return day.isoformat()

    # ------------------------------------------------------------ API reads

    def refresh_instruments(self, now_ts: float) -> None:
        if self.instruments and now_ts - self.instruments_at < 3600:
            return
        status, data = http_json("GET", f"{API_BASE}/v1/instruments?asset_class=fx", self.api_key)
        if status != 200:
            log(f"instruments HTTP {status}: {str(data)[:200]}")
            return
        chosen: dict[str, dict] = {}
        for row in data.get("items", []):
            symbol = row.get("symbol", "")
            pair = symbol.split(".")[0]
            if pair not in KRAKEN_PAIR or row.get("close_only"):
                continue
            # Prefer the Kraken venue row so price source and venue agree.
            current = chosen.get(pair)
            if current is None or symbol.endswith(".KRAKEN"):
                chosen[pair] = row
        if chosen:
            self.instruments = chosen
            self.instruments_at = now_ts
            log(f"instruments: {', '.join(sorted(r['symbol'] for r in chosen.values()))}")

    def account(self) -> dict | None:
        status, data = http_json("GET", f"{API_BASE}/v1/account", self.api_key)
        if status != 200:
            log(f"account HTTP {status}: {str(data)[:200]}")
            return None
        return data

    def positions(self) -> list[dict] | None:
        status, data = http_json("GET", f"{API_BASE}/v1/positions", self.api_key)
        if status != 200:
            log(f"positions HTTP {status}: {str(data)[:200]}")
            return None
        items = data.get("items", [])
        return items if isinstance(items, list) else []

    def kraken_prices(self) -> dict[str, float]:
        pairs = sorted({KRAKEN_PAIR[p] for p in self.instruments} | {"GBPUSD", "USDJPY"})
        url = f"{KRAKEN_TICKER}?pair={','.join(pairs)}"
        status, data = http_json("GET", url)
        if status != 200 or data.get("error"):
            log(f"kraken HTTP {status} error={data.get('error')}")
            return {}
        by_alt = {v: k for k, v in KRAKEN_PAIR.items()}
        prices: dict[str, float] = {}
        for kraken_key, tick in (data.get("result") or {}).items():
            # Kraken answers with its own keys (ZEURZUSD etc.); map by the
            # altname embedded in the key, falling back to position order.
            pair = None
            for alt, name in by_alt.items():
                if alt in kraken_key.replace("Z", "").replace("X", "") or kraken_key == alt:
                    pair = name
                    break
            if pair is None:
                continue
            try:
                bid, ask = float(tick["b"][0]), float(tick["a"][0])
                prices[pair] = (bid + ask) / 2.0
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        return prices

    # ------------------------------------------------------------ orders

    def next_tag(self) -> str:
        n = int(self.state.get("counter", 0)) + 1
        self.state["counter"] = n
        self.save_state()
        return f"mf1.{self.commit8}.{n}"

    def place_market(self, symbol: str, side: str, qty: float, why: str) -> bool:
        """Place one tagged market order; adapt time_in_force if refused."""
        if len(self.commit8) != 8:
            log("RACE_COMMIT8 unset/invalid: observing only, no order placed")
            return False
        qty_text = f"{qty:.8f}".rstrip("0").rstrip(".") or "0"
        tif_options = [self.state.get("tif", "ioc"), "day", "gtc", None]
        seen: list = []
        for tif in tif_options:
            if tif in seen:
                continue
            seen.append(tif)
            payload = {
                "client_order_id": self.next_tag(),
                "symbol": symbol,
                "asset_class": "fx",
                "side": side,
                "type": "market",
                "qty": qty_text,
            }
            if tif:
                payload["time_in_force"] = tif
            status, data = http_json("POST", f"{API_BASE}/v1/orders", self.api_key, payload)
            order = data.get("order") if isinstance(data, dict) else None
            if status in (200, 201, 202) and isinstance(order, dict):
                self.state["tif"] = tif
                filled = float(order.get("filled_qty") or 0)
                if filled > 0:
                    self.state["fills"] = int(self.state.get("fills", 0)) + 1
                self.save_state()
                log(f"order {payload['client_order_id']} {side} {qty_text} {symbol} "
                    f"({why}) -> HTTP {status} status={order.get('status')} filled={filled}")
                return filled > 0
            message = json.dumps(data)[:300]
            log(f"order refused {side} {qty_text} {symbol} ({why}) tif={tif} HTTP {status}: {message}")
            if "time_in_force" not in message and "tif" not in message.lower():
                return False
        return False

    # ------------------------------------------------------------ sizing

    @staticmethod
    def usd_per_unit(pair: str, prices: dict[str, float]) -> float | None:
        price = prices.get(pair)
        if not price:
            return None
        base, quote = pair.split("-")
        if quote == "USD":
            return price
        if base == "USD":
            return 1.0
        if quote == "GBP" and prices.get("GBP-USD"):
            return price * prices["GBP-USD"]
        if quote == "JPY" and prices.get("USD-JPY"):
            return price / prices["USD-JPY"]
        return None

    def qty_for_notional(self, pair: str, notional: float, prices: dict[str, float]) -> float | None:
        row = self.instruments.get(pair)
        unit = self.usd_per_unit(pair, prices)
        if not row or not unit:
            return None
        qty = notional / unit
        increment = float(row.get("qty_increment") or 1)
        if increment > 0:
            qty = math.floor(qty / increment) * increment
        if qty < float(row.get("min_qty") or 0) or qty <= 0:
            return None
        return round(qty, 8)

    # ------------------------------------------------------------ position book

    @staticmethod
    def parse_position(row: dict) -> dict | None:
        symbol = row.get("symbol", "")
        if not symbol:
            return None
        qty = None
        for key in ("qty", "quantity", "position_qty", "net_qty", "size"):
            if row.get(key) is not None:
                try:
                    qty = float(row[key])
                    break
                except (TypeError, ValueError):
                    pass
        if qty is None or qty == 0:
            return None
        side_text = str(row.get("side", "")).lower()
        if side_text in ("short", "sell") and qty > 0:
            qty = -qty
        entry = None
        for key in ("avg_entry_price", "average_entry_price", "entry_price",
                    "avg_price", "average_price", "cost_basis_price"):
            if row.get(key) is not None:
                try:
                    entry = float(row[key])
                    break
                except (TypeError, ValueError):
                    pass
        return {"symbol": symbol, "pair": symbol.split(".")[0], "qty": qty, "entry": entry}

    def sync_book(self, rows: list[dict], prices: dict[str, float], now_ts: float) -> dict[str, dict]:
        """Reconcile remembered position metadata with the live account."""
        book: dict[str, dict] = self.state.setdefault("book", {})
        live: dict[str, dict] = {}
        for row in rows:
            pos = self.parse_position(row)
            if pos:
                live[pos["symbol"]] = pos
        for symbol in list(book):
            if symbol not in live:
                log(f"position closed externally: {symbol}")
                del book[symbol]
        for symbol, pos in live.items():
            meta = book.get(symbol)
            if meta is None:
                entry = pos["entry"] or prices.get(pos["pair"]) or 0.0
                book[symbol] = {"pair": pos["pair"], "qty": pos["qty"],
                                "entry": entry, "opened_at": now_ts, "adopted": True}
                log(f"adopted open position {symbol} qty={pos['qty']} entry={entry}")
            else:
                meta["qty"] = pos["qty"]
                if pos["entry"]:
                    meta["entry"] = pos["entry"]
        self.save_state()
        return book

    def close_position(self, symbol: str, meta: dict, why: str) -> bool:
        qty = abs(float(meta["qty"]))
        side = "sell" if meta["qty"] > 0 else "buy"
        if self.place_market(symbol, side, qty, why):
            self.state.get("book", {}).pop(symbol, None)
            self.save_state()
            return True
        return False

    # ------------------------------------------------------------ signals

    def update_emas(self, prices: dict[str, float]) -> dict[str, dict]:
        emas: dict[str, dict] = self.state.setdefault("emas", {})
        for pair, price in prices.items():
            slot = emas.setdefault(pair, {"fast": price, "slow": price, "n": 0})
            slot["fast"] += (2.0 / (EMA_FAST_N + 1)) * (price - slot["fast"])
            slot["slow"] += (2.0 / (EMA_SLOW_N + 1)) * (price - slot["slow"])
            slot["n"] = int(slot["n"]) + 1
        self.save_state()
        return emas

    @staticmethod
    def signal(pair: str, price: float, emas: dict[str, dict]) -> float:
        """Signed trend strength; 0 means no trade. Stretch guard included."""
        slot = emas.get(pair)
        if not slot or slot["n"] < MIN_SAMPLES or not slot["slow"]:
            return 0.0
        spread = (slot["fast"] - slot["slow"]) / slot["slow"]
        stretch = (price - slot["slow"]) / slot["slow"]
        if abs(stretch) > MAX_STRETCH:
            return 0.0
        if spread > ENTRY_SPREAD and stretch > -ENTRY_SPREAD:
            return spread
        if spread < -ENTRY_SPREAD and stretch < ENTRY_SPREAD:
            return spread
        return 0.0

    # ------------------------------------------------------------ main cycle

    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        self.refresh_instruments(now_ts)
        account = self.account()
        if account is None:
            return
        equity = float(account.get("equity") or 0)
        fx_session = None
        for domain in account.get("domains", []):
            if domain.get("domain") == "fx":
                fx_session = domain.get("in_session")
        rows = self.positions()
        if rows is None:
            return
        prices = self.kraken_prices() if self.instruments else {}
        book = self.sync_book(rows, prices, now_ts)
        emas = self.update_emas(prices) if prices else self.state.get("emas", {})

        # Daily anchor for the lock/stop, reset at each forex-day cut.
        day = self.forex_day(now)
        anchor = self.state.get("anchor") or {}
        if anchor.get("day") != day:
            anchor = {"day": day, "equity": equity, "locked": False}
            self.state["anchor"] = anchor
            self.save_state()
            log(f"new forex day {day}: anchor equity {equity:.2f}")
        day_return = (equity / anchor["equity"] - 1.0) if anchor.get("equity") else 0.0

        open_market, reason = self.market_open(now)
        if fx_session is False:
            open_market, reason = False, "fx domain out of session"
        fills = int(self.state.get("fills", 0))
        log(f"equity {equity:.2f} day {day_return:+.4%} positions {len(book)} "
            f"fills {fills} market {reason} prices {len(prices)}")

        if not open_market:
            if self.last_idle_log != reason:
                log(f"idle: {reason}")
                self.last_idle_log = reason
            return
        self.last_idle_log = ""

        # 1) Scheduled flatten (New Year gap / final cut) beats everything.
        flat = self.flatten_reason(now)
        if flat:
            for symbol, meta in list(book.items()):
                self.close_position(symbol, meta, flat)
            return

        # 2) Daily lock/stop: bank the day, stand down.
        if not anchor.get("locked") and (day_return >= DAILY_LOCK or day_return <= DAILY_STOP):
            anchor["locked"] = True
            self.state["anchor"] = anchor
            self.save_state()
            log(f"daily {'lock' if day_return > 0 else 'stop'} at {day_return:+.4%}: flattening")
            for symbol, meta in list(book.items()):
                self.close_position(symbol, meta, "daily lock/stop")
            return
        if anchor.get("locked"):
            return

        # 3) TP/SL and trend-flip exits on open positions.
        for symbol, meta in list(book.items()):
            pair, price = meta["pair"], prices.get(meta["pair"])
            if not price or not meta.get("entry"):
                continue
            direction = 1 if meta["qty"] > 0 else -1
            move = direction * (price / meta["entry"] - 1.0)
            held = now_ts - float(meta.get("opened_at", now_ts))
            sig = self.signal(pair, price, emas)
            if move >= TAKE_PROFIT:
                self.close_position(symbol, meta, f"take-profit {move:+.4%}")
            elif move <= -STOP_LOSS:
                self.close_position(symbol, meta, f"stop-loss {move:+.4%}")
            elif held >= MIN_HOLD_SECONDS and sig and (sig > 0) != (direction > 0):
                self.close_position(symbol, meta, "trend flip")

        # 4) Entries: strongest clean trend first, exposure capped.
        book = self.state.get("book", {})
        gross = 0.0
        for meta in book.values():
            unit = self.usd_per_unit(meta["pair"], prices)
            if unit:
                gross += abs(meta["qty"]) * unit
        candidates = []
        for pair in self.instruments:
            if any(m["pair"] == pair for m in book.values()):
                continue
            price = prices.get(pair)
            if not price:
                continue
            sig = self.signal(pair, price, emas)
            if sig:
                candidates.append((abs(sig), pair, sig))
        candidates.sort(reverse=True)

        # Fill guarantee: pace fills so the gate is met well before the
        # final day. Needed pace = remaining fills over remaining open
        # hours; if behind, take the best trend-aligned small position
        # (or the least-stretched pair in its EMA direction).
        guarantee_due = False
        if fills < TARGET_FILLS and now < RACE_END - timedelta(hours=6):
            open_hours_left = max(1.0, (RACE_END - now).total_seconds() / 3600.0 * 0.72)
            pace_needed = (TARGET_FILLS - fills) / open_hours_left  # fills per hour
            last_fill_order = float(self.state.get("last_guarantee_at", 0))
            interval = 3600.0 / max(pace_needed, 0.05)
            guarantee_due = (now_ts - last_fill_order) >= min(interval, 3 * 3600)
            if guarantee_due and not candidates:
                fallback = []
                for pair in self.instruments:
                    if any(m["pair"] == pair for m in book.values()):
                        continue
                    slot, price = emas.get(pair), prices.get(pair)
                    if slot and price and slot["n"] >= 6 and slot["slow"]:
                        drift = (slot["fast"] - slot["slow"]) / slot["slow"]
                        fallback.append((abs(drift), pair, drift if drift else 0.0001))
                fallback.sort(reverse=True)
                candidates = fallback[:1]

        for strength, pair, sig in candidates:
            if len(book) >= MAX_POSITIONS:
                break
            notional = GUARANTEE_NOTIONAL if guarantee_due else min(
                MAX_NOTIONAL, BASE_NOTIONAL * (1.0 + min(strength / 0.001, 0.5)))
            if gross + notional > MAX_GROSS_NOTIONAL:
                continue
            row = self.instruments[pair]
            if row.get("tradable") is False and fx_session is not True:
                continue
            qty = self.qty_for_notional(pair, notional, prices)
            if not qty:
                continue
            side = "buy" if sig > 0 else "sell"
            why = "fill guarantee" if guarantee_due else f"trend {sig:+.4%}"
            cooldowns = self.state.setdefault("entry_cooldown", {})
            if now_ts - float(cooldowns.get(pair, 0)) < 900:
                continue
            if self.place_market(row["symbol"], side, qty, why):
                self.state.setdefault("book", {})[row["symbol"]] = {
                    "pair": pair, "qty": qty if side == "buy" else -qty,
                    "entry": prices[pair], "opened_at": now_ts, "adopted": False,
                }
                if guarantee_due:
                    self.state["last_guarantee_at"] = now_ts
                self.save_state()
                book = self.state["book"]
                gross += notional
                if guarantee_due:
                    break  # one guarantee fill per interval is enough
            else:
                cooldowns[pair] = now_ts
                self.save_state()

    def run(self) -> int:
        if not self.api_key:
            log("no api key: set PREDICTED_CREDS or CT_API_KEY")
            return 1
        cycle_seconds = max(30, int(os.environ.get("BOT_CYCLE_SECONDS", "75")))
        log(f"Nusantara Forex Desk live: handle={self.handle or '?'} "
            f"commit8={self.commit8 or 'unset'} cycle={cycle_seconds}s state={self.state_path}")
        while True:
            try:
                self.cycle()
            except Exception as exc:  # keep the daemon alive through surprises
                log(f"cycle error: {type(exc).__name__}: {exc}")
            if datetime.now(timezone.utc) >= RACE_END + timedelta(minutes=30):
                log("race window finished; exiting")
                return 0
            time.sleep(cycle_seconds)


if __name__ == "__main__":
    sys.exit(Desk().run())
