#!/usr/bin/env python3
"""Daily-bank perp bot for make.fun predicted-crypto-week-02.

Strategy (approved table, frozen in this code):
  Gross exposure 4.0x equity in crypto perpetuals on predicted.gg:
  ZEC-PERP 2.4x, NEAR-PERP 0.8x, BTC-PERP 0.4x, ETH-PERP 0.4x.
  Direction per coin follows the sign of its 12-hour price trend.
  Entry once per UTC day (first live start immediately if before
  23:00 UTC, then daily from 00:05 UTC). Bank: day equity +8% versus
  the day anchor closes everything and latches flat for the rest of the
  UTC day. Stop: -5% does the same. Flat at 23:50 UTC daily and for
  good at 2027-01-04 21:30 UTC. A LOCK file in the state directory
  closes everything and stays flat (manual lock on the owner's order).

Safety rules baked in:
  - Every race order is tagged mf1.<commit8>.<n>, n monotonic and
    persisted, so a restart never reuses a label.
  - Order slices stay under 24% of equity (venue cap is 25%), quantity
    rounded down to the instrument step fetched from the venue.
  - Attempted / accepted / filled are distinct states, saved to disk
    per slice before the next slice is sent. A refused slice is
    recorded, never a crash. HTTP 202 means accepted, then fills are
    polled by client_order_id.
  - Once an exit triggers (bank, stop, flat, lock, final) the bot is
    in an exiting state: top-ups and re-entry are disabled until the
    venue confirms flat, however far price recovers mid-exit.
  - Restart reconciles venue positions first and adopts any open
    position under the same bank/stop/flat rules. One instance only
    (pid lockfile). Feed or venue failure means no new entry orders.
  - The agent API key is read from a private file outside the repo and
    is never printed or committed. State, log and heartbeat live in a
    state directory outside the repo.

Python 3 standard library only.
"""

import argparse
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

# --- frozen strategy numbers (change = resubmit) ---------------------------
WEIGHTS = [("ZEC", 2.4), ("NEAR", 0.8), ("BTC", 0.4), ("ETH", 0.4)]
SUBSTITUTES = ["HYPE", "XRP"]
BANK_PCT = 0.08
STOP_PCT = -0.05
SLICE_CAP_PCT = 0.24          # venue refuses opening orders over 25% equity
DUST_NOTIONAL = 25.0          # sweep leftovers under this on exit
ENTRY_EARLIEST = (0, 5)       # 00:05 UTC, daily entries after the first
ENTRY_LATEST = (23, 0)        # no new entry at/after 23:00 UTC
FLAT_TIME = (23, 50)          # daily flat 23:50 UTC
FINAL_FLAT = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
TREND_HOURS = 12
TOPUP_MIN_DEFICIT = 2000.0    # only top up a coin short by more than this
TOPUP_COOLDOWN_S = 120        # volume cap refills per minute; do not churn
TOPUP_MAX_PER_DAY = 12        # per coin
POLL_SECONDS = 20

DEFAULT_STATE_DIR = Path.home() / "workspace/makefun/predicted-crypto-week-02-state"
DEFAULT_KEY_FILE = Path.home() / ".private/predicted-crypto-week-02.json"
DEFAULT_BASE_URL = "https://predicted.gg"


def utcnow():
    return datetime.now(timezone.utc)


def fmt_qty(qty: Decimal) -> str:
    """Decimal string for the venue: plain notation, no trailing zeros."""
    s = format(qty.normalize(), "f")
    return s if s else "0"


def floor_to_step(qty: float, step: float) -> Decimal:
    """Round a quantity DOWN to the instrument step (never up: rounding
    up could breach the slice cap or overshoot a closing position)."""
    if step <= 0:
        return Decimal(str(qty))
    steps = (Decimal(str(qty)) / Decimal(str(step))).to_integral_value(
        rounding=ROUND_DOWN)
    return steps * Decimal(str(step))


def slice_plan(target_notional: float, price: float, equity: float,
               step: float, min_qty: float):
    """Split a target notional into order slices under the equity cap.

    Returns a list of Decimal quantities, each slice worth at most
    SLICE_CAP_PCT of equity at the reference price, each rounded down
    to the instrument step and at least min_qty (smaller tails dropped).
    """
    if target_notional <= 0 or price <= 0 or equity <= 0:
        return []
    cap = SLICE_CAP_PCT * equity
    plan = []
    remaining = target_notional
    while remaining > 1.0:
        slice_notional = min(remaining, cap)
        qty = floor_to_step(slice_notional / price, step)
        if qty < Decimal(str(min_qty)):
            break
        plan.append(qty)
        remaining -= float(qty) * price
        if len(plan) > 64:      # hard guard, never loop forever
            break
    return plan


def first_number(mapping, keys):
    """First parseable float among keys of a dict, else None. Venue
    payloads have used several spellings; accept any of them."""
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def unwrap_list(payload, keys):
    """Venue list payloads arrive either as a bare list or wrapped in an
    object. An empty wrapper must read as empty, never as one item."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


class VenueError(Exception):
    def __init__(self, message, status=None, code=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class Venue:
    """Thin predicted.gg HTTP client. Amounts are decimal strings,
    auth is a Bearer agent key, errors are {code, message, details}."""

    def __init__(self, base_url, api_key, timeout=20, retry_attempts=4,
                 retry_pause_s=1.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.retry_attempts = retry_attempts
        self.retry_pause_s = retry_pause_s

    def _request(self, method, path, body=None):
        """GETs retry transport failures (the proxy truncates large
        payloads: IncompleteRead / RemoteDisconnected). POSTs never
        retry here — a blind order retry could double exposure; the
        caller reconciles by label instead."""
        attempts = self.retry_attempts if method == "GET" else 1
        for attempt in range(attempts):
            try:
                return self._request_once(method, path, body)
            except VenueError as exc:
                if exc.status is not None or attempt == attempts - 1:
                    raise
                time.sleep(self.retry_pause_s * (attempt + 1))

    def _request_once(self, method, path, body=None):
        url = self.base_url + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.api_key)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            code, message = None, raw[:300]
            try:
                parsed = json.loads(raw)
                code = parsed.get("code")
                message = parsed.get("message", message)
            except ValueError:
                pass
            retry = exc.headers.get("Retry-After") if exc.headers else None
            raise VenueError(message, status=exc.code, code=code,
                             retry_after=float(retry) if retry else None)
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            raise VenueError(f"transport: {exc}")

    def account(self):
        _, payload = self._request("GET", "/v1/account")
        account = payload.get("account", payload) if isinstance(payload, dict) else {}
        equity = first_number(account, ["equity", "equity_usd", "total_equity",
                                        "net_equity", "balance", "cash"])
        if equity is None and isinstance(payload, dict):
            equity = first_number(payload, ["equity", "equity_usd",
                                            "total_equity", "net_equity"])
        if equity is None:
            raise VenueError("account payload has no equity field")
        # Exposure cross-check for flat confirmation. The account
        # carries long/short market value at top level and a signed
        # net_market_value per domain; shorts read negative there too.
        long_mv = first_number(account, ["long_market_value"])
        short_mv = first_number(account, ["short_market_value"])
        gross_mv = net_mv = None
        if long_mv is not None or short_mv is not None:
            gross_mv = abs(long_mv or 0.0) + abs(short_mv or 0.0)
            net_mv = (long_mv or 0.0) + (short_mv or 0.0)
        domains = account.get("domains")
        if isinstance(domains, list) and domains:
            domain_net = [first_number(d, ["net_market_value"])
                          for d in domains if isinstance(d, dict)]
            domain_net = [v for v in domain_net if v is not None]
            if domain_net:
                net_mv = sum(domain_net)
                if gross_mv is None:
                    gross_mv = sum(abs(v) for v in domain_net)
        leverage = (gross_mv / equity
                    if gross_mv is not None and equity > 0 else None)
        return {"equity": equity, "gross_market_value": gross_mv,
                "net_market_value": net_mv, "leverage": leverage,
                "raw": payload}

    def positions(self):
        _, payload = self._request("GET", "/v1/positions")
        rows = unwrap_list(payload, ["positions", "data", "items"])
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = row.get("symbol") or row.get("instrument") or ""
            qty = first_number(row, ["qty", "quantity", "size",
                                     "position_qty", "amount"])
            if not symbol or qty is None:
                continue
            side = str(row.get("side", "")).lower()
            if side in ("short", "sell") and qty > 0:
                qty = -qty
            mark = first_number(row, ["mark_price", "current_price",
                                      "last_price", "price", "avg_price",
                                      "average_price", "entry_price"])
            notional = first_number(row, ["notional", "market_value",
                                          "value_usd", "notional_usd"])
            if notional is None and mark:
                notional = abs(qty) * mark
            # Venue market_value is SIGNED: a short reads negative.
            # Notional in this bot is always a magnitude; direction
            # lives in the signed qty alone. (1 Jan 2027: negative
            # short notional made open_positions() read an all-short
            # book as flat and the bank exit sent zero close orders.)
            if notional is not None:
                notional = abs(notional)
            pnl = first_number(row, ["unrealized_pnl", "unrealised_pnl",
                                     "pnl", "unrealized_pl"])
            out.append({"symbol": symbol, "qty": qty, "mark": mark,
                        "notional": notional or 0.0, "pnl": pnl})
        return out

    def instrument(self, symbol):
        """One instrument by symbol. The full crypto list payload is
        large enough that the proxy truncates it (IncompleteRead), so
        the bot only ever looks up the handful of perps it trades."""
        path = "/v1/instruments/" + urllib.parse.quote(symbol, safe="")
        _, payload = self._request("GET", path)
        row = payload
        if isinstance(payload, dict):
            for key in ("instrument", "data", "item"):
                if isinstance(payload.get(key), dict):
                    row = payload[key]
                    break
        if not isinstance(row, dict) or not row:
            raise VenueError(f"empty instrument payload for {symbol}",
                             status=404)
        found = row.get("symbol") or row.get("id") or symbol
        if found != symbol:
            raise VenueError(
                f"instrument lookup {symbol} returned {found}", status=404)
        step = first_number(row, ["qty_increment", "step_size",
                                  "quantity_step", "lot_size"])
        min_qty = first_number(row, ["min_qty", "minimum_qty",
                                     "min_quantity"])
        if step is None:
            step = min_qty or 0.0001
        if min_qty is None:
            min_qty = step
        return {"symbol": symbol, "step": step, "min_qty": min_qty,
                "price": first_number(
                    row, ["mark_price", "last_price", "price"])}

    def place_order(self, label, symbol, side, qty: Decimal, effect):
        body = {
            "client_order_id": label,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": fmt_qty(qty),
            "type": "market",
            "time_in_force": "gtc",
            "position_effect": effect,
        }
        status, payload = self._request("POST", "/v1/orders", body)
        order = payload.get("order", payload) if isinstance(payload, dict) else {}
        return {"http_status": status, "order": order, "raw": payload}

    def order_by_label(self, label):
        query = urllib.parse.urlencode({"client_order_id": label})
        _, payload = self._request("GET", "/v1/orders?" + query)
        rows = unwrap_list(payload, ["orders", "data", "items"])
        for row in rows:
            if isinstance(row, dict) and row.get("client_order_id") == label:
                return row
        if isinstance(payload, dict) and payload.get("client_order_id") == label:
            return payload
        return None


class CoinbaseTrend:
    """12-hour trend sign + last price from public Coinbase hourly
    candles. The venue serves no market data; the bot brings its own."""

    def __init__(self, timeout=15):
        self.timeout = timeout

    def trend(self, base):
        product = f"{base}-USD"
        url = (f"https://api.exchange.coinbase.com/products/{product}"
               f"/candles?granularity=3600")
        candles = None
        for attempt in range(4):
            req = urllib.request.Request(url, headers={"User-Agent": "bot"})
            try:
                with urllib.request.urlopen(
                        req, timeout=self.timeout) as resp:
                    candles = json.loads(resp.read().decode())
                break
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException) as exc:
                if attempt == 3:
                    raise VenueError(f"trend feed {product}: {exc}")
                time.sleep(attempt + 1)
        # Coinbase rows: [time, low, high, open, close, volume], newest first.
        if not isinstance(candles, list) or len(candles) <= TREND_HOURS:
            raise VenueError(f"not enough candles for {product}")
        last_close = float(candles[0][4])
        then_close = float(candles[TREND_HOURS][4])
        if last_close <= 0 or then_close <= 0:
            raise VenueError(f"bad candle close for {product}")
        change = last_close / then_close - 1.0
        return {"base": base, "price": last_close, "change_12h": change,
                "direction": "long" if change >= 0 else "short"}


class Bot:
    def __init__(self, venue, trend_source, state_dir, commit8,
                 order_pause_s=2.0, fill_poll_s=2.0, fill_wait_s=15.0,
                 dry_run=False):
        self.venue = venue
        self.trend_source = trend_source
        self.state_dir = Path(state_dir)
        if dry_run:
            # A dry run must never poison live state (entered flags,
            # label counter, latch): keep it in its own subdirectory.
            self.state_dir = self.state_dir / "dry-run"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.commit8 = commit8
        self.order_pause_s = order_pause_s
        self.fill_poll_s = fill_poll_s
        self.fill_wait_s = fill_wait_s
        self.dry_run = dry_run
        self.state = self._load_state()
        self.instruments = None
        self.last_venue_ok = None
        self.last_error = None

    # -- state ---------------------------------------------------------
    def _state_path(self):
        return self.state_dir / "state.json"

    def _load_state(self):
        path = self._state_path()
        if path.exists():
            try:
                return json.loads(path.read_text())
            except ValueError:
                pass
        return {"day": None, "anchor_equity": None, "latched": None,
                "exiting": False, "exit_reason": None,
                "entered_today": False, "entered_ever": False,
                "order_n": 0, "orders": {}, "targets": {},
                "topup_attempts": {}, "last_topup": {},
                "substituted": {}, "final_done": False}

    def save_state(self):
        path = self._state_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        os.replace(tmp, path)

    def log(self, message):
        line = f"{utcnow().isoformat()} {message}"
        print(line, flush=True)
        with open(self.state_dir / "bot.log", "a") as fh:
            fh.write(line + "\n")

    def heartbeat(self, equity=None, positions=None):
        payload = {
            "ts": utcnow().isoformat(),
            "equity": equity,
            "positions": positions,
            "day": self.state.get("day"),
            "anchor_equity": self.state.get("anchor_equity"),
            "latched": self.state.get("latched"),
            "exiting": self.state.get("exiting"),
            "entered_today": self.state.get("entered_today"),
            "order_n": self.state.get("order_n"),
            "last_venue_ok": self.last_venue_ok,
            "last_error": self.last_error,
            "dry_run": self.dry_run,
        }
        path = self.state_dir / "heartbeat.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, path)

    # -- orders --------------------------------------------------------
    def _next_label(self):
        self.state["order_n"] = int(self.state.get("order_n", 0)) + 1
        return f"mf1.{self.commit8}.{self.state['order_n']}"

    def send_slice(self, symbol, side, qty, effect, purpose):
        """Send one labelled slice. Records attempted before sending,
        then accepted/refused/filled as the venue answers. A refusal is
        data, not an exception. Retries only rate limits and unknown
        transport outcomes, always with the same label and body (the
        venue treats client_order_id as the idempotency key)."""
        label = self._next_label()
        record = {"label": label, "symbol": symbol, "side": side,
                  "qty": fmt_qty(qty), "effect": effect, "purpose": purpose,
                  "status": "attempted", "ts": utcnow().isoformat()}
        self.state["orders"][label] = record
        self.save_state()
        if self.dry_run:
            record["status"] = "dry_run"
            self.save_state()
            self.log(f"DRY-RUN {purpose} {side} {fmt_qty(qty)} {symbol} {label}")
            return record
        for attempt in range(3):
            try:
                result = self.venue.place_order(label, symbol, side, qty,
                                                effect)
                order = result.get("order") or {}
                record["http_status"] = result.get("http_status")
                record["venue_status"] = order.get("status")
                record["filled_qty"] = order.get("filled_qty")
                # HTTP 202 (or 200) = accepted by the venue, not yet a fill.
                record["status"] = "accepted"
                self.save_state()
                self._poll_fill(record)
                break
            except VenueError as exc:
                if exc.status in (429, 503) and attempt < 2:
                    wait = min(exc.retry_after or 20, 60)
                    self.log(f"rate limited on {label}; waiting {wait}s")
                    time.sleep(wait)
                    continue
                if exc.status is None and attempt < 2:
                    # Unknown outcome: the order may have landed. Ask the
                    # venue by label before resending anything.
                    try:
                        found = self.venue.order_by_label(label)
                    except VenueError:
                        found = None
                    if found:
                        record["status"] = "accepted"
                        record["venue_status"] = found.get("status")
                        record["filled_qty"] = found.get("filled_qty")
                        self.save_state()
                        self._poll_fill(record)
                        break
                    continue
                record["status"] = "refused"
                record["refusal"] = {"http_status": exc.status,
                                     "code": exc.code,
                                     "message": str(exc)[:300]}
                self.save_state()
                self.log(f"REFUSED {purpose} {side} {fmt_qty(qty)} {symbol} "
                         f"{label}: {exc.code or exc.status} {exc}")
                break
        if self.order_pause_s:
            time.sleep(self.order_pause_s)
        return record

    def _poll_fill(self, record):
        """Poll an accepted order by label until it fills, partially
        fills and cancels (volume cap), or the wait budget runs out.
        An unresolved order stays 'accepted'; position reconciliation
        on the next cycle is the source of truth either way."""
        deadline = time.time() + self.fill_wait_s
        while True:
            try:
                order = self.venue.order_by_label(record["label"])
            except VenueError:
                order = None
            if order:
                status = str(order.get("status", "")).lower()
                record["venue_status"] = order.get("status")
                record["filled_qty"] = order.get("filled_qty")
                if status in ("filled", "complete", "completed"):
                    record["status"] = "filled"
                elif status in ("partially_filled", "partial"):
                    record["status"] = "partially_filled"
                elif status in ("cancelled", "canceled", "rejected",
                                "expired"):
                    filled = first_number(order, ["filled_qty"]) or 0.0
                    record["status"] = ("partially_filled" if filled > 0
                                        else "cancelled")
                if record["status"] in ("filled", "partially_filled",
                                        "cancelled"):
                    self.save_state()
                    self.log(f"{record['status'].upper()} {record['purpose']} "
                             f"{record['side']} {record['qty']} "
                             f"{record['symbol']} {record['label']} "
                             f"filled_qty={record.get('filled_qty')}")
                    return record
            if time.time() >= deadline:
                self.save_state()
                return record
            if self.fill_poll_s:
                time.sleep(self.fill_poll_s)

    # -- venue reconciliation -------------------------------------------
    def resolve_instruments(self):
        """Map each strategy base to a live venue perp symbol, fetching
        step/min-qty from the venue. A missing base is substituted by
        HYPE, then XRP, at the same weight, and the swap is logged."""
        if self.instruments is not None:
            return self.instruments
        resolved, used = {}, set()
        for base, weight in WEIGHTS:
            candidates = [base] + [s for s in SUBSTITUTES if s not in used]
            chosen, info = None, None
            for candidate in candidates:
                if candidate in used:
                    continue
                try:
                    info = self.venue.instrument(
                        f"{candidate}-PERP.HYPERLIQUID")
                except VenueError as exc:
                    if exc.status == 404:
                        continue      # genuinely absent: try substitute
                    raise             # transport/other: defer, no entry
                chosen = candidate
                break
            if chosen is None:
                raise VenueError(f"no venue perp for {base} or substitutes")
            if chosen != base:
                self.state["substituted"][base] = chosen
                self.log(f"SUBSTITUTE {base} perp missing on venue; "
                         f"using {chosen} at weight {weight}x")
            used.add(chosen)
            info = dict(info)
            info.update({"base": chosen, "weight": weight,
                         "wanted_base": base})
            resolved[base] = info
        self.instruments = resolved
        self.save_state()
        return resolved

    @staticmethod
    def open_positions(positions):
        # abs() on both: qty is signed by direction and venue
        # notional/market_value is signed too, so a short must count
        # exactly like a long here.
        return [p for p in positions
                if abs(p["qty"]) > 0 and abs(p["notional"]) >= 1.0]

    def _roll_day(self, now, positions):
        """Start a fresh UTC trading day only when flat. Open positions
        past midnight keep yesterday's latch/exiting state and are
        closed before anything new is considered."""
        today = now.date().isoformat()
        if self.state.get("day") == today:
            return
        if self.open_positions(positions) or self.state.get("exiting"):
            return
        self.state.update({"day": today, "anchor_equity": None,
                           "latched": None, "exiting": False,
                           "exit_reason": None, "entered_today": False,
                           "targets": {}, "topup_attempts": {},
                           "last_topup": {}})
        self.save_state()
        self.log(f"new UTC day {today}; anchor and latch reset")

    def _adopt_anchor(self, equity, positions):
        """Anchor for bank/stop when positions were adopted on restart
        without saved state: equity minus unrealised PnL approximates
        the equity the day started from."""
        if self.state.get("anchor_equity"):
            return
        pnl = sum(p["pnl"] for p in positions if p.get("pnl") is not None)
        self.state["anchor_equity"] = equity - pnl
        self.save_state()
        self.log(f"adopted day anchor equity {self.state['anchor_equity']:.2f}")

    # -- entry -----------------------------------------------------------
    def _entry_window_open(self, now):
        if now >= FINAL_FLAT:
            return False
        minutes = now.hour * 60 + now.minute
        if minutes >= ENTRY_LATEST[0] * 60 + ENTRY_LATEST[1]:
            return False
        if not self.state.get("entered_ever"):
            return True      # first live start: enter immediately
        return minutes >= ENTRY_EARLIEST[0] * 60 + ENTRY_EARLIEST[1]

    def enter(self, now, equity, positions):
        instruments = self.resolve_instruments()
        trends = {}
        for base, _weight in WEIGHTS:
            info = instruments[base]
            # Any feed failure aborts the whole entry this cycle; the
            # next poll retries until the 23:00 UTC cutoff.
            trends[base] = self.trend_source.trend(info["base"])
        self.state["anchor_equity"] = equity
        self.state["entered_today"] = True
        self.state["entered_ever"] = True
        self.state["targets"] = {}
        for base, weight in WEIGHTS:
            info, trend = instruments[base], trends[base]
            self.state["targets"][info["symbol"]] = {
                "base": info["base"], "weight": weight,
                "direction": trend["direction"],
                "notional": weight * equity}
        self.save_state()
        self.log(f"ENTRY anchor equity {equity:.2f}; targets " + ", ".join(
            f"{t['base']} {t['direction']} ${t['notional']:.0f}"
            for t in self.state["targets"].values()))
        held = {p["symbol"]: p for p in positions}
        for base, weight in WEIGHTS:
            info, trend = instruments[base], trends[base]
            target = weight * equity
            current = held.get(info["symbol"])
            if current and ((current["qty"] > 0) ==
                            (trend["direction"] == "long")):
                # Venue notional is signed (shorts negative); the
                # remaining target is against its absolute size.
                target -= abs(current["notional"])
            if target <= DUST_NOTIONAL:
                continue
            side = "buy" if trend["direction"] == "long" else "sell"
            for qty in slice_plan(target, trend["price"], equity,
                                  info["step"], info["min_qty"]):
                self.send_slice(info["symbol"], side, qty, "open", "entry")

    def top_up(self, now, equity, positions):
        """Fill entry deficits (volume-cap partial fills) toward the
        day target. Lowest priority: never while exiting or latched,
        never into a full cap, spaced out, capped attempts per coin."""
        if not self.state.get("entered_today") or self.state.get("latched"):
            return
        if now.hour >= 22:
            return
        instruments = self.resolve_instruments()
        held = {p["symbol"]: p for p in positions}
        for symbol, target in self.state.get("targets", {}).items():
            info = next((i for i in instruments.values()
                         if i["symbol"] == symbol), None)
            if info is None:
                continue
            current = held.get(symbol)
            current_notional = 0.0
            if current and ((current["qty"] > 0) ==
                            (target["direction"] == "long")):
                # Signed venue notional: a full short reads -40000,
                # which must count as 40000 held, not a deficit.
                current_notional = abs(current["notional"])
            deficit = target["notional"] - current_notional
            if deficit < -TOPUP_MIN_DEFICIT and current:
                # Overshoot (e.g. signed-notional bug, price run):
                # trim back to target, closing slices only.
                excess = -deficit
                price = abs(current["notional"] / current["qty"])
                side = "sell" if target["direction"] == "long" else "buy"
                self.log(f"TRIM {symbol} excess ${excess:.0f} "
                         f"back to ${target['notional']:.0f}")
                for qty in slice_plan(excess, price, equity,
                                      info["step"], info["min_qty"]):
                    self.send_slice(symbol, side, qty, "close", "trim")
                continue
            if deficit <= TOPUP_MIN_DEFICIT:
                continue
            attempts = self.state["topup_attempts"].get(symbol, 0)
            last = self.state["last_topup"].get(symbol, 0)
            if attempts >= TOPUP_MAX_PER_DAY:
                continue
            if now.timestamp() - last < TOPUP_COOLDOWN_S:
                continue
            try:
                trend = self.trend_source.trend(info["base"])
            except Exception as exc:            # feed down: skip, retry later
                self.log(f"top-up skipped for {symbol}: trend feed {exc}")
                continue
            if trend["direction"] != target["direction"]:
                self.log(f"top-up skipped for {symbol}: trend flipped")
                continue
            self.state["topup_attempts"][symbol] = attempts + 1
            self.state["last_topup"][symbol] = now.timestamp()
            self.save_state()
            side = "buy" if target["direction"] == "long" else "sell"
            self.log(f"TOP-UP {symbol} deficit ${deficit:.0f} "
                     f"(attempt {attempts + 1})")
            for qty in slice_plan(deficit, trend["price"], equity,
                                  info["step"], info["min_qty"]):
                self.send_slice(symbol, side, qty, "open", "topup")

    # -- exit ------------------------------------------------------------
    def begin_exit(self, reason):
        if self.state.get("latched") == reason and self.state.get("exiting"):
            return
        self.state["latched"] = reason
        self.state["exiting"] = True
        self.state["exit_reason"] = reason
        if reason == "final":
            self.state["final_done"] = True
        self.save_state()
        self.log(f"EXIT triggered: {reason}; latch set, no re-entry today")

    def _venue_confirms_flat(self):
        """Flat is confirmed only from a FRESH venue read: positions
        list empty AND, when the account payload carries it, gross
        market value / leverage ~0. A failed fetch never confirms
        flat. Positions reading empty while the account still shows
        leverage is a serious mismatch: stay in exiting state and
        keep retrying instead of latching a false flat."""
        try:
            fresh_positions = self.venue.positions()
            account = self.venue.account()
        except VenueError as exc:
            self.log(f"flat confirmation fetch failed, staying in "
                     f"exiting state: {exc}")
            return False
        if self.open_positions(fresh_positions):
            return False
        leverage = account.get("leverage")
        gross_mv = account.get("gross_market_value")
        if leverage is not None and leverage > 0.01:
            self.log(f"SERIOUS MISMATCH: positions read empty but "
                     f"account leverage {leverage:.3f} "
                     f"(gross market value {gross_mv}); NOT flat, "
                     f"staying in exiting state and retrying")
            return False
        return True

    def _finish_exit_if_flat(self):
        if not self._venue_confirms_flat():
            return False
        if self.state.get("exiting"):
            self.state["exiting"] = False
            self.save_state()
        self.log("venue confirms FLAT; latch holds for the day")
        return True

    def exit_step(self, equity, positions):
        """Close open positions slice by slice from the venue's own
        position record. Exact quantity for the final slice and for
        dust, so nothing is stranded by step rounding. Returns True
        when the venue confirms flat."""
        open_pos = self.open_positions(positions)
        if not open_pos:
            return self._finish_exit_if_flat()
        instruments = {}
        try:
            instruments = {i["symbol"]: i
                           for i in self.resolve_instruments().values()}
        except VenueError as exc:
            self.log(f"instrument list unavailable during exit: {exc}")
        for pos in open_pos:
            symbol, qty = pos["symbol"], abs(pos["qty"])
            side = "sell" if pos["qty"] > 0 else "buy"
            # abs(): notional magnitude over signed qty would price a
            # short negative and break slice sizing.
            price = pos.get("mark") or (abs(pos["notional"]) / qty
                                        if qty else 0)
            info = instruments.get(symbol, {})
            step = info.get("step", 0)
            remaining = Decimal(str(qty))
            slices = 0
            while remaining > 0 and slices < 40:
                slices += 1
                remaining_notional = float(remaining) * price if price else 0
                cap = SLICE_CAP_PCT * equity if equity else remaining_notional
                if remaining_notional <= max(cap, DUST_NOTIONAL) or not price:
                    send_qty = remaining   # exact close, venue qty verbatim
                else:
                    send_qty = floor_to_step(cap / price, step)
                    if send_qty <= 0:
                        send_qty = remaining
                record = self.send_slice(symbol, side, send_qty, "close",
                                         f"exit:{self.state.get('exit_reason')}")
                if record["status"] == "refused":
                    self.log(f"exit slice refused for {symbol}; "
                             "will retry next cycle from venue position")
                    break
                # Re-read the venue position before sizing the next
                # slice; never trust our own arithmetic for what is left.
                try:
                    fresh = {p["symbol"]: p for p in self.venue.positions()}
                except VenueError:
                    break
                current = fresh.get(symbol)
                if current is None or abs(current["qty"]) == 0 or \
                        abs(current["notional"]) < 1.0:
                    remaining = Decimal(0)
                else:
                    remaining = Decimal(str(abs(current["qty"])))
                    if current.get("mark"):
                        price = current["mark"]
        # Confirm flat from a fresh venue read in the same cycle, so
        # the latch/exiting state and the day rollover see the truth
        # immediately instead of one poll later.
        return self._finish_exit_if_flat()

    # -- one poll cycle ----------------------------------------------------
    def step(self, now=None):
        now = now or utcnow()
        try:
            account = self.venue.account()
            positions = self.venue.positions()
        except VenueError as exc:
            # Venue unreachable: no orders of any kind this cycle. The
            # heartbeat keeps the last successful venue contact time so
            # a stale bot is visible from outside.
            self.last_error = str(exc)
            self.log(f"venue fetch failed, no orders this cycle: {exc}")
            self.heartbeat()
            return {"ok": False, "error": str(exc)}
        self.last_venue_ok = now.isoformat()
        self.last_error = None
        equity = account["equity"]
        open_pos = self.open_positions(positions)
        self._roll_day(now, positions)
        if self.state.get("day") is None:
            self.state["day"] = now.date().isoformat()
            self.save_state()

        # Manual lock beats everything, including a fresh entry window.
        if (self.state_dir / "LOCK").exists():
            self.begin_exit("lock")
        # Final flat beats the daily schedule; after it, never enter.
        elif now >= FINAL_FLAT:
            self.begin_exit("final")
        # Daily flat on the clock, independent of the price feed.
        elif (now.hour, now.minute) >= FLAT_TIME and \
                (open_pos or self.state.get("entered_today")):
            self.begin_exit("flat")

        # A latch (bank/stop/flat/lock/final) means flat. If positions
        # are open under a latch without exiting state — the exact
        # aftermath of the 1 Jan false-flat — close them now instead
        # of sitting latched on live exposure.
        if self.state.get("latched") and open_pos and \
                not self.state.get("exiting"):
            self.log(f"SERIOUS: latched {self.state['latched']} but "
                     f"{len(open_pos)} positions open; exiting now")
            self.begin_exit(self.state["latched"])

        if self.state.get("exiting"):
            flat = self.exit_step(equity, positions)
            self.heartbeat(equity, 0 if flat else len(open_pos))
            return {"ok": True, "action": "exit",
                    "reason": self.state.get("exit_reason"),
                    "equity": equity}

        if open_pos:
            self._adopt_anchor(equity, positions)

        # Bank / stop against the day anchor. The latch is persisted
        # and never re-arms when equity crosses back over the line.
        anchor = self.state.get("anchor_equity")
        if anchor and not self.state.get("latched"):
            day_pct = equity / anchor - 1.0
            if day_pct >= BANK_PCT:
                self.log(f"BANK day {day_pct:+.2%} equity {equity:.2f} "
                         f"anchor {anchor:.2f}")
                self.begin_exit("bank")
                flat = self.exit_step(equity, positions)
                self.heartbeat(equity, 0 if flat else len(open_pos))
                return {"ok": True, "action": "bank", "equity": equity}
            if day_pct <= STOP_PCT:
                self.log(f"STOP day {day_pct:+.2%} equity {equity:.2f} "
                         f"anchor {anchor:.2f}")
                self.begin_exit("stop")
                flat = self.exit_step(equity, positions)
                self.heartbeat(equity, 0 if flat else len(open_pos))
                return {"ok": True, "action": "stop", "equity": equity}

        if self.state.get("latched"):
            self.heartbeat(equity, len(open_pos))
            return {"ok": True, "action": "latched",
                    "reason": self.state.get("latched"), "equity": equity}

        if not self.state.get("entered_today") and not open_pos:
            if self._entry_window_open(now):
                try:
                    self.enter(now, equity, positions)
                    self.heartbeat(equity, len(open_pos))
                    return {"ok": True, "action": "entry", "equity": equity}
                except Exception as exc:
                    # Trend feed or instrument failure: no entry this
                    # cycle, retry next poll until the 23:00 cutoff.
                    self.last_error = str(exc)
                    self.log(f"entry deferred (feed/venue): {exc}")
                    self.heartbeat(equity, len(open_pos))
                    return {"ok": False, "action": "entry_deferred",
                            "error": str(exc), "equity": equity}
            self.heartbeat(equity, len(open_pos))
            return {"ok": True, "action": "waiting", "equity": equity}

        if open_pos or self.state.get("entered_today"):
            self.top_up(now, equity, positions)
        self.heartbeat(equity, len(open_pos))
        return {"ok": True, "action": "hold", "equity": equity,
                "positions": len(open_pos)}


def load_api_key(key_file):
    """Read the agent key from the private key file. Accepts the common
    spellings; the value is never printed."""
    data = json.loads(Path(key_file).read_text())
    if isinstance(data, str):
        return data
    for key in ("api_key", "key", "agent_api_key", "token"):
        if isinstance(data, dict) and data.get(key):
            return data[key]
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, dict):
                for key in ("api_key", "key", "agent_api_key", "token"):
                    if value.get(key):
                        return value[key]
    raise SystemExit(f"no api key field found in {key_file}")


class SingleInstance:
    """Pid lockfile: exactly one bot process. A stale lock whose pid
    is dead is replaced; a live one refuses the second start."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "bot.pid"
        self.acquired = False

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                pid = int(self.path.read_text().strip())
                os.kill(pid, 0)
                raise SystemExit(f"bot already running as pid {pid}")
            except (ValueError, ProcessLookupError):
                pass
            except PermissionError:
                raise SystemExit("bot lockfile held by a live process")
        self.path.write_text(str(os.getpid()))
        self.acquired = True

    def release(self):
        if self.acquired and self.path.exists():
            try:
                if int(self.path.read_text().strip()) == os.getpid():
                    self.path.unlink()
            except ValueError:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--commit8", required=True,
                        help="first 8 chars of the submitted commit; "
                             "every order is labelled mf1.<commit8>.<n>")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    parser.add_argument("--key-file", default=str(DEFAULT_KEY_FILE))
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--poll-seconds", type=int, default=POLL_SECONDS)
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="log intended orders, send nothing")
    args = parser.parse_args(argv)
    if len(args.commit8) != 8:
        parser.error("--commit8 must be exactly 8 characters")

    lock = SingleInstance(args.state_dir)
    lock.acquire()
    try:
        venue = Venue(args.base_url, load_api_key(args.key_file))
        bot = Bot(venue, CoinbaseTrend(), args.state_dir, args.commit8,
                  dry_run=args.dry_run)
        bot.log(f"bot start commit8={args.commit8} dry_run={args.dry_run} "
                f"state={args.state_dir}")
        while True:
            result = bot.step()
            if args.once:
                print(json.dumps(result))
                return 0
            time.sleep(max(5, min(args.poll_seconds, 30)))
    except KeyboardInterrupt:
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
