#!/usr/bin/env python3
"""Mock-venue tests for bot.py. No network, no orders, no key needed.

Run: python3 -m unittest test_bot -v
"""

import http.client
import json
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import bot as botmod
from bot import Bot, Venue, VenueError, floor_to_step, slice_plan

PRICES = {"ZEC": 900.0, "NEAR": 2.0, "BTC": 90000.0, "ETH": 3000.0,
          "HYPE": 30.0, "XRP": 2.0}
STEPS = {"ZEC": 0.01, "NEAR": 0.1, "BTC": 0.00001, "ETH": 0.0001,
         "HYPE": 0.01, "XRP": 1.0}


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


class FakeTrend:
    def __init__(self, directions=None, fail=False):
        self.directions = directions or {}
        self.fail = fail

    def trend(self, base):
        if self.fail:
            raise VenueError("feed down")
        return {"base": base, "price": PRICES[base], "change_12h": 0.01,
                "direction": self.directions.get(base, "long")}


class FakeVenue:
    """In-memory venue: market orders fill fully unless scripted
    otherwise; positions and equity are plain attributes tests move."""

    def __init__(self, equity=100000.0, missing=()):
        self.equity = equity
        self.missing = set(missing)
        self.pos = {}            # symbol -> signed qty
        self.orders = []         # every accepted/refused attempt
        self.by_label = {}
        self.refuse_next = 0     # refuse this many opening orders
        self.partial_close_qty = None  # cap each closing fill at this qty
        self.http_status = 200
        self.instrument_calls = []     # per-symbol lookups, in order
        self.fake_leverage = None      # force account leverage reading
        self.fail_positions = False

    def account(self):
        gross = sum(abs(qty) * PRICES[s.split("-")[0]]
                    for s, qty in self.pos.items() if qty)
        leverage = self.fake_leverage
        if leverage is None:
            leverage = gross / self.equity if self.equity else 0.0
        return {"equity": self.equity, "gross_market_value": gross,
                "net_market_value": gross, "leverage": leverage,
                "raw": {}}

    def positions(self):
        if self.fail_positions:
            raise VenueError("transport: positions fetch failed")
        out = []
        for symbol, qty in self.pos.items():
            if qty == 0:
                continue
            base = symbol.split("-")[0]
            price = PRICES[base]
            # Parsed shape after Venue.positions(): qty signed by
            # direction, notional always a magnitude. The raw venue
            # market_value is signed; the parser test below pins the
            # conversion from that raw shape.
            out.append({"symbol": symbol, "qty": qty, "mark": price,
                        "notional": abs(qty) * price, "pnl": None})
        return out

    def instrument(self, symbol):
        self.instrument_calls.append(symbol)
        base = symbol.split("-")[0]
        if base in self.missing or base not in PRICES:
            raise VenueError("not found", status=404)
        return {"symbol": symbol, "step": STEPS[base],
                "min_qty": STEPS[base], "price": PRICES[base]}

    def instruments(self):
        raise AssertionError(
            "list endpoint must not be used (proxy truncates it)")

    def place_order(self, label, symbol, side, qty, effect):
        qty = float(qty)
        self.orders.append({"label": label, "symbol": symbol, "side": side,
                            "qty": qty, "effect": effect})
        if effect == "open" and self.refuse_next > 0:
            self.refuse_next -= 1
            raise VenueError("volume cap", status=422, code="volume_cap")
        signed = qty if side == "buy" else -qty
        filled = qty
        if effect == "close" and self.partial_close_qty is not None:
            filled = min(qty, self.partial_close_qty)
            signed = filled if side == "buy" else -filled
        self.pos[symbol] = self.pos.get(symbol, 0.0) + signed
        order = {"client_order_id": label, "status": "filled",
                 "filled_qty": str(filled)}
        self.by_label[label] = order
        return {"http_status": self.http_status, "order": order, "raw": {}}

    def order_by_label(self, label):
        return self.by_label.get(label)

    def gross(self):
        return sum(abs(p["notional"]) for p in self.positions())


class BotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_bot(self, venue, trend=None):
        return Bot(venue, trend or FakeTrend(), self.state_dir, "abcd1234",
                   order_pause_s=0, fill_poll_s=0, fill_wait_s=0)

    # -- sizing primitives ---------------------------------------------
    def test_qty_rounding_down_to_step(self):
        self.assertEqual(floor_to_step(1.239, 0.01), Decimal("1.23"))
        self.assertEqual(floor_to_step(0.000019, 0.00001),
                         Decimal("0.00001"))
        self.assertEqual(floor_to_step(5.9, 1.0), Decimal("5"))

    def test_slice_plan_under_cap(self):
        plan = slice_plan(240000, 900.0, 100000.0, 0.01, 0.01)
        self.assertGreaterEqual(len(plan), 10)
        for qty in plan:
            self.assertLessEqual(float(qty) * 900.0, 24000.0 + 1e-6)
        self.assertAlmostEqual(sum(float(q) for q in plan) * 900.0,
                               240000, delta=900.0)

    # -- entry -----------------------------------------------------------
    def test_entry_full_deployment_labelled(self):
        venue = FakeVenue()
        bot = self.make_bot(venue)
        result = bot.step(at(31, 17, 30))
        self.assertEqual(result["action"], "entry")
        self.assertAlmostEqual(venue.gross(), 400000, delta=4000)
        labels = [o["label"] for o in venue.orders]
        self.assertTrue(all(l.startswith("mf1.abcd1234.") for l in labels))
        numbers = [int(l.rsplit(".", 1)[1]) for l in labels]
        self.assertEqual(numbers, sorted(numbers))
        self.assertEqual(len(set(numbers)), len(numbers))
        for order in venue.orders:
            base = order["symbol"].split("-")[0]
            self.assertLessEqual(order["qty"] * PRICES[base], 24000 + 1e-6)

    def test_entry_short_direction(self):
        venue = FakeVenue()
        bot = self.make_bot(venue, FakeTrend({"ZEC": "short"}))
        bot.step(at(31, 17, 30))
        self.assertLess(venue.pos["ZEC-PERP.HYPERLIQUID"], 0)
        self.assertGreater(venue.pos["BTC-PERP.HYPERLIQUID"], 0)

    def test_feed_failure_defers_entry(self):
        venue = FakeVenue()
        bot = self.make_bot(venue, FakeTrend(fail=True))
        result = bot.step(at(31, 17, 30))
        self.assertEqual(result["action"], "entry_deferred")
        self.assertEqual(venue.orders, [])
        self.assertFalse(bot.state["entered_today"])

    def test_missing_perp_substituted(self):
        venue = FakeVenue(missing={"NEAR"})
        bot = self.make_bot(venue)
        bot.step(at(31, 17, 30))
        self.assertIn("HYPE-PERP.HYPERLIQUID", venue.pos)
        self.assertEqual(bot.state["substituted"].get("NEAR"), "HYPE")

    def test_instrument_lookup_per_symbol_only(self):
        venue = FakeVenue()
        bot = self.make_bot(venue)
        bot.step(at(31, 17, 30))
        self.assertEqual(
            venue.instrument_calls,
            ["ZEC-PERP.HYPERLIQUID", "NEAR-PERP.HYPERLIQUID",
             "BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"])

    def test_instrument_lookup_retries_transport(self):
        venue = Venue("https://venue.invalid", "test-key",
                      retry_attempts=4, retry_pause_s=0)
        payload = json.dumps(
            {"symbol": "ZEC-PERP.HYPERLIQUID", "qty_increment": "0.01",
             "min_qty": "0.01"}).encode()
        attempts = []

        class FakeResp:
            status = 200

            def read(self):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def flaky(req, timeout=None):
            attempts.append(req.full_url)
            if len(attempts) == 1:
                raise http.client.IncompleteRead(b"partial")
            if len(attempts) == 2:
                raise http.client.RemoteDisconnected("closed")
            return FakeResp()

        with unittest.mock.patch.object(
                botmod.urllib.request, "urlopen", flaky):
            info = venue.instrument("ZEC-PERP.HYPERLIQUID")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(
            url.endswith("/v1/instruments/ZEC-PERP.HYPERLIQUID")
            for url in attempts))
        self.assertEqual(info["step"], 0.01)
        self.assertEqual(info["min_qty"], 0.01)

    def test_refused_slice_recorded_not_crash(self):
        venue = FakeVenue()
        venue.refuse_next = 3
        bot = self.make_bot(venue)
        result = bot.step(at(31, 17, 30))
        self.assertEqual(result["action"], "entry")
        refused = [r for r in bot.state["orders"].values()
                   if r["status"] == "refused"]
        self.assertEqual(len(refused), 3)

    def test_202_accepted_then_filled(self):
        venue = FakeVenue()
        venue.http_status = 202
        bot = self.make_bot(venue)
        bot.step(at(31, 17, 30))
        statuses = {r["status"] for r in bot.state["orders"].values()}
        self.assertEqual(statuses, {"filled"})
        self.assertTrue(all(r["http_status"] == 202
                            for r in bot.state["orders"].values()))

    # -- bank / stop latch -------------------------------------------------
    def entered_bot(self):
        venue = FakeVenue()
        bot = self.make_bot(venue)
        bot.step(at(31, 17, 30))
        venue.orders.clear()
        return venue, bot

    def test_bank_latch_no_reentry(self):
        venue, bot = self.entered_bot()
        venue.equity = 108500.0
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "bank")
        self.assertEqual(venue.gross(), 0)
        self.assertEqual(bot.state["latched"], "bank")
        venue.orders.clear()
        venue.equity = 100000.0     # crosses back: latch must hold
        result = bot.step(at(31, 19, 0))
        self.assertEqual(result["action"], "latched")
        self.assertEqual(venue.orders, [])

    def test_stop_latch_threshold_oscillation_no_churn(self):
        venue, bot = self.entered_bot()
        venue.equity = 94900.0
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "stop")
        self.assertEqual(venue.gross(), 0)
        venue.orders.clear()
        for equity in (95100.0, 94900.0, 105000.0, 94000.0):
            venue.equity = equity
            bot.step(at(31, 19, 0))
        self.assertEqual(venue.orders, [])   # zero churn while oscillating
        self.assertEqual(bot.state["latched"], "stop")

    def test_latch_survives_restart(self):
        venue, bot = self.entered_bot()
        venue.equity = 94000.0
        bot.step(at(31, 18, 0))
        bot2 = self.make_bot(venue)          # fresh process, same state dir
        venue.orders.clear()
        result = bot2.step(at(31, 20, 0))
        self.assertEqual(result["action"], "latched")
        self.assertEqual(venue.orders, [])

    # -- exit mechanics ------------------------------------------------------
    def test_partial_close_no_topup_on_recovery(self):
        venue, bot = self.entered_bot()
        venue.partial_close_qty = 5.0        # ZEC position is ~266 units
        venue.equity = 94000.0
        bot.step(at(31, 18, 0))              # stop triggers, partial exit
        self.assertTrue(bot.state["exiting"])
        self.assertGreater(venue.gross(), 0)
        venue.equity = 120000.0              # price recovers mid-exit
        venue.orders.clear()
        for _ in range(3):
            bot.step(at(31, 18, 5))
        opens = [o for o in venue.orders if o["effect"] == "open"]
        self.assertEqual(opens, [])          # never restores exposure
        venue.partial_close_qty = None
        for _ in range(5):
            bot.step(at(31, 18, 10))
            if venue.gross() == 0:
                break
        self.assertEqual(venue.gross(), 0)
        self.assertFalse(bot.state["exiting"])
        self.assertEqual(bot.state["latched"], "stop")

    def test_dust_swept_on_exit(self):
        venue = FakeVenue()
        venue.pos["ZEC-PERP.HYPERLIQUID"] = 0.02     # ~$18 dust
        bot = self.make_bot(venue)
        (self.state_dir / "LOCK").write_text("lock")
        bot.step(at(31, 18, 0))
        self.assertEqual(venue.pos["ZEC-PERP.HYPERLIQUID"], 0.0)

    def test_restart_adopts_open_position(self):
        venue = FakeVenue(equity=97000.0)
        venue.pos["ZEC-PERP.HYPERLIQUID"] = 100.0    # $90k adopted long
        bot = self.make_bot(venue)
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "hold")
        self.assertIsNotNone(bot.state["anchor_equity"])
        venue.equity = 92000.0               # -5%+ vs adopted anchor
        result = bot.step(at(31, 18, 5))
        self.assertEqual(result["action"], "stop")
        self.assertEqual(venue.gross(), 0)

    def test_lock_file_closes_and_stays_flat(self):
        venue, bot = self.entered_bot()
        (self.state_dir / "LOCK").write_text("lock")
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "exit")
        self.assertEqual(venue.gross(), 0)
        venue.orders.clear()
        bot.step(at(31, 19, 0))
        self.assertEqual(venue.orders, [])

    # -- schedule --------------------------------------------------------------
    def test_daily_flat_and_next_day_entry(self):
        venue, bot = self.entered_bot()
        result = bot.step(at(31, 23, 50))
        self.assertEqual(result["action"], "exit")
        self.assertEqual(venue.gross(), 0)
        venue.orders.clear()
        result = bot.step(datetime(2027, 1, 1, 0, 6, tzinfo=timezone.utc))
        self.assertEqual(result["action"], "entry")
        self.assertGreater(venue.gross(), 390000)

    def test_no_entry_after_2300(self):
        venue = FakeVenue()
        bot = self.make_bot(venue)
        bot.state["entered_ever"] = True
        result = bot.step(at(31, 23, 30))
        self.assertEqual(result["action"], "waiting")
        self.assertEqual(venue.orders, [])

    def test_short_topup_signed_notional_no_overshoot(self):
        # Regression: venue notional for shorts is negative; a full
        # $40k BTC short must not read as an $80k deficit.
        venue = FakeVenue()
        trend = FakeTrend({"BTC": "short", "ETH": "short"})
        bot = self.make_bot(venue, trend)
        bot.step(at(31, 17, 30))
        self.assertAlmostEqual(venue.gross(), 400000.0, delta=2000)
        venue.orders.clear()
        bot.step(at(31, 17, 35))
        self.assertEqual(venue.orders, [])
        # Overshoot trims back to target with closing slices.
        venue.pos["BTC-PERP.HYPERLIQUID"] *= 3
        bot.step(at(31, 17, 40))
        btc = [p for p in venue.positions()
               if p["symbol"].startswith("BTC")][0]
        self.assertAlmostEqual(abs(btc["notional"]), 40000.0, delta=2000)

    # -- short-position regression (1 Jan 2027 false flat) ----------------
    def test_parser_real_venue_short_shape(self):
        # Real venue rows: negative qty, negative market_value, no
        # side field. Parser must yield signed qty + magnitude
        # notional, and open_positions must count the shorts.
        payload = json.dumps({"as_of": "2027-01-01T01:17:09Z", "items": [
            {"symbol": "ZEC-PERP.HYPERLIQUID", "qty": "-266.67",
             "mark_price": "900.0", "market_value": "-240003.0",
             "unrealized_pnl": "12000.0", "leverage": "1.85"},
            {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "-0.44444",
             "mark_price": "90000.0", "market_value": "-39999.6",
             "unrealized_pnl": "2000.0", "leverage": "0.31"},
        ]}).encode()

        class FakeResp:
            status = 200

            def read(self):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        venue = Venue("https://venue.invalid", "test-key",
                      retry_attempts=1, retry_pause_s=0)
        with unittest.mock.patch.object(
                botmod.urllib.request, "urlopen",
                lambda req, timeout=None: FakeResp()):
            positions = venue.positions()
        self.assertEqual(len(positions), 2)
        self.assertTrue(all(p["qty"] < 0 for p in positions))
        self.assertTrue(all(p["notional"] > 0 for p in positions))
        self.assertEqual(len(Bot.open_positions(positions)), 2)

    def test_account_parser_signed_market_values(self):
        payload = json.dumps({
            "equity": "130586.92", "long_market_value": "0",
            "short_market_value": "-488000.0",
            "domains": [{"domain": "crypto_perp",
                         "net_market_value": "-488000.0"}]}).encode()

        class FakeResp:
            status = 200

            def read(self):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        venue = Venue("https://venue.invalid", "test-key",
                      retry_attempts=1, retry_pause_s=0)
        with unittest.mock.patch.object(
                botmod.urllib.request, "urlopen",
                lambda req, timeout=None: FakeResp()):
            account = venue.account()
        self.assertAlmostEqual(account["gross_market_value"], 488000.0)
        self.assertAlmostEqual(account["net_market_value"], -488000.0)
        self.assertGreater(account["leverage"], 3.0)

    def entered_shorts_bot(self, directions=None):
        venue = FakeVenue()
        trend = FakeTrend(directions or
                          {b: "short" for b in PRICES})
        bot = self.make_bot(venue, trend)
        bot.step(at(31, 17, 30))
        venue.orders.clear()
        return venue, bot

    def test_all_short_bank_exit_buys_to_flat(self):
        venue, bot = self.entered_shorts_bot()
        self.assertTrue(all(q < 0 for q in venue.pos.values()))
        venue.equity = 109580.0       # +9.58% day, the 1 Jan trigger
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "bank")
        closes = [o for o in venue.orders if o["effect"] == "close"]
        self.assertGreater(len(closes), 0)
        self.assertTrue(all(o["side"] == "buy" for o in closes))
        self.assertEqual(venue.gross(), 0)
        self.assertFalse(bot.state["exiting"])
        self.assertEqual(bot.state["latched"], "bank")

    def test_all_short_stop_exit_buys_to_flat(self):
        venue, bot = self.entered_shorts_bot()
        venue.equity = 94900.0
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "stop")
        closes = [o for o in venue.orders if o["effect"] == "close"]
        self.assertGreater(len(closes), 0)
        self.assertTrue(all(o["side"] == "buy" for o in closes))
        self.assertEqual(venue.gross(), 0)
        self.assertEqual(bot.state["latched"], "stop")

    def test_mixed_long_short_bank_exit(self):
        venue, bot = self.entered_shorts_bot(
            {"ZEC": "short", "NEAR": "short"})
        self.assertLess(venue.pos["ZEC-PERP.HYPERLIQUID"], 0)
        self.assertGreater(venue.pos["BTC-PERP.HYPERLIQUID"], 0)
        venue.equity = 108500.0
        bot.step(at(31, 18, 0))
        self.assertEqual(venue.gross(), 0)
        by_symbol = {}
        for o in venue.orders:
            if o["effect"] == "close":
                by_symbol.setdefault(o["symbol"], set()).add(o["side"])
        self.assertEqual(by_symbol["ZEC-PERP.HYPERLIQUID"], {"buy"})
        self.assertEqual(by_symbol["BTC-PERP.HYPERLIQUID"], {"sell"})

    def test_heartbeat_counts_short_positions(self):
        venue, bot = self.entered_shorts_bot()
        bot.step(at(31, 17, 35))
        heartbeat = json.loads(
            (self.state_dir / "heartbeat.json").read_text())
        self.assertEqual(heartbeat["positions"], 4)

    def test_latched_with_open_shorts_exits(self):
        # Exact 1 Jan aftermath state: latched bank, exiting False,
        # shorts still open. Next cycle must close them, not sit.
        venue, bot = self.entered_shorts_bot()
        bot.state["latched"] = "bank"
        bot.state["exiting"] = False
        bot.save_state()
        result = bot.step(at(31, 18, 0))
        self.assertEqual(result["action"], "exit")
        self.assertEqual(venue.gross(), 0)
        self.assertEqual(bot.state["latched"], "bank")

    def test_empty_positions_but_leverage_never_confirms_flat(self):
        venue = FakeVenue()
        venue.fake_leverage = 3.74    # account says ~$488k gross open
        bot = self.make_bot(venue)
        bot.begin_exit("bank")
        self.assertFalse(bot.exit_step(130586.92, []))
        self.assertTrue(bot.state["exiting"])   # mismatch: keep retrying

    def test_positions_fetch_failure_never_confirms_flat(self):
        venue = FakeVenue()
        bot = self.make_bot(venue)
        bot.begin_exit("bank")
        venue.fail_positions = True
        self.assertFalse(bot.exit_step(130586.92, []))
        self.assertTrue(bot.state["exiting"])

    def test_final_flat_cutoff(self):
        venue, bot = self.entered_bot()
        final = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
        result = bot.step(final)
        self.assertEqual(result["action"], "exit")
        self.assertEqual(venue.gross(), 0)
        venue.orders.clear()
        result = bot.step(datetime(2027, 1, 4, 22, 0,
                                   tzinfo=timezone.utc))
        self.assertNotEqual(result["action"], "entry")
        self.assertEqual(venue.orders, [])


if __name__ == "__main__":
    unittest.main()
