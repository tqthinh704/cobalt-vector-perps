import io
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

import main as offline
from python import bind
from python import main as bot


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
SYMBOL = "BTC-PERP.HYPERLIQUID"


def instrument(**fields):
    return {
        "symbol": SYMBOL, "asset_class": "crypto", "instrument_type": "perp",
        "status": "active", "tradable": True, "close_only": False,
        "qty_increment": "0.001", "min_qty": "0.01", "price_increment": "0.01",
        **fields,
    }


def order(tag, **fields):
    return {"id": "order-1", "symbol": SYMBOL, "asset_class": "crypto",
            "client_order_id": tag, "status": "filled", "filled_qty": "1", **fields}


def http_error(status, headers=None):
    return HTTPError("https://example.invalid", status, "", headers or {}, io.BytesIO())


def temp_workspace(test):
    # Inherit the temporary root's ACL on Windows, including sandbox access.
    folder = Path(tempfile.gettempdir()) / f"cobalt-test-{uuid4().hex}"
    folder.mkdir()
    test.addCleanup(shutil.rmtree, folder)
    return folder


class StrategyTests(unittest.TestCase):
    def test_purity(self):
        for override in ({"symbol": "BTC-USD"}, {"symbol": "ETH-USD"}, {"symbol": "AAPL"},
                         {"symbol": "BTC-PERP.HYPERLIQUID\n"}, {"instrument_type": "spot"},
                         {"asset_class": "equity"}, {"tradable": 1}, {"status": "inactive"},
                         {"close_only": True}):
            with self.subTest(override=override):
                self.assertFalse(bot.eligible(instrument(**override)))
        self.assertTrue(bot.eligible(instrument()))
        self.assertTrue(bot.eligible(instrument(symbol="HYPE-PERP.HYPERLIQUID")))
        self.assertTrue(bot.eligible(instrument(close_only=True), closing=True))

    def test_signal_components(self):
        up = bot.score_perp([100 * 1.002 ** i for i in range(48)], 0.00005)
        down = bot.score_perp([100 * 0.998 ** i for i in range(48)], -0.00005)
        flat = bot.score_perp([100] * 48, 0)
        self.assertGreater(up.momentum, 0)
        self.assertLess(up.carry, 0)
        self.assertLess(up.pullback, 0)
        self.assertLess(down.momentum, 0)
        self.assertGreater(down.carry, 0)
        self.assertGreater(down.pullback, 0)
        self.assertGreater(up.score, 0)
        self.assertLess(down.score, 0)
        self.assertEqual(flat.score, 0)
        for signal in (up, down, flat):
            self.assertLessEqual(abs(signal.score), 1)
            self.assertGreaterEqual(signal.vol, 0.0001)
            self.assertAlmostEqual(signal.score, 0.55 * signal.momentum + 0.30 * signal.carry
                                   + 0.15 * signal.pullback)

    def test_completed_candles_exclude_open_and_reject_gaps_or_staleness(self):
        hour = bot.HOUR_MS
        rows = [{"t": i * hour, "c": str(100 + i)} for i in range(49)]
        self.assertEqual(bot.completed_closes(rows[::-1], 48 * hour)[-1], 147)
        with self.assertRaises(ValueError):
            bot.completed_closes(rows[:45], 48 * hour)
        with self.assertRaises(ValueError):
            bot.completed_closes(rows[:25] + rows[26:], 48 * hour)

    def test_basket_caps_with_asymmetric_volatility_and_sparse_qualifiers(self):
        def signal(score, vol):
            return bot.Signal(score, vol, 0, 0, 0)

        signals = {"A": signal(0.5, 0.01), "B": signal(0.4, 0.1),
                   "C": signal(-0.4, 0.001), "D": signal(-0.5, 0.1),
                   "E": signal(0.12, 0.01), "F": signal(-0.12, 0.01)}
        for gross in (D("0.42"), D("0.21")):
            targets = bot.basket(signals, gross)
            self.assertEqual(set(targets), {"A", "B", "C", "D"})
            self.assertTrue(all(abs(x) <= D("0.14") for x in targets.values()))
            self.assertLessEqual(sum(map(abs, targets.values())), gross)
            self.assertLessEqual(abs(sum(targets.values())), D("0.12"))
            self.assertGreater(targets["A"], targets["B"])
            self.assertLess(targets["C"], targets["D"])
        self.assertEqual(bot.basket({k: signals[k] for k in "AB"}), {"A": D("0.12")})
        self.assertEqual(bot.basket({k: signals[k] for k in "ABC"})["C"], D("-0.14"))
        self.assertEqual(bot.entry_capacity({"A": D("0.10")}, "B", 1, bot.GROSS_CAP), D("0.02"))
        self.assertEqual(bot.ORDER_CAP, D("0.22"))

    def test_risk_thresholds_and_persistence(self):
        state = {}
        self.assertEqual(bot.daily_risk(state, D("10000"), NOW), (D("0.42"), False))
        self.assertEqual(bot.daily_risk(state, D("9880"), NOW), (D("0.21"), False))
        self.assertEqual(bot.daily_risk(state, D("9800"), NOW), (D("0"), True))
        restored = json.loads(json.dumps(state))
        self.assertEqual(bot.daily_risk(restored, D("10000"), NOW), (D("0"), True))
        self.assertEqual(bot.daily_risk(restored, D("10000"), NOW + timedelta(days=1)),
                         (D("0.42"), False))
        self.assertEqual(bot.daily_risk({}, D("10000"), bot.DEADLINE), (D("0"), True))
        self.assertTrue(bot.stop_loss(D("1"), D("100"), D("97.5")))
        self.assertTrue(bot.stop_loss(D("-1"), D("100"), D("102.5")))
        self.assertFalse(bot.stop_loss(D("-1"), D("100"), D("102.49")))

    def test_quantize_qty_and_collar(self):
        step, minimum = D("0.005"), D("0.01")
        self.assertEqual(bot.quantize_qty(D("0.018"), step, minimum), D("0.015"))
        self.assertEqual(bot.quantize_qty(D("0.009"), step, minimum), D("0"))
        self.assertEqual(bot.quantize_qty(D("0.0081"), step, minimum, held=D("0.0081")), D("0.0081"))
        self.assertEqual(bot.limit_price(D("100"), D("100.01"), "buy", D("0.01")), D("100.16"))
        self.assertEqual(bot.limit_price(D("100"), D("100.01"), "sell", D("0.01")), D("99.85"))

    def test_hyperliquid_dynamic_limit_ticks(self):
        cases = [
            ("799.23934", False, "0.0001", "0.01", "799.24"),
            ("49313.86", True, "0.1", "0.00001", "49313"),
            ("1580.867", True, "0.01", "0.0001", "1580.8"),
            ("59.87067", True, "0.0001", "0.01", "59.870"),
            ("0.802562", True, "0.000001", "1", "0.80256"),
            ("999.999", False, "0.0001", "0.001", "1000"),
            ("999.999", True, "0.0001", "0.001", "999.99"),
        ]
        for raw, buying, meta_inc, qty_inc, expected in cases:
            with self.subTest(raw=raw, buying=buying):
                self.assertEqual(
                    bot.quantize_limit_price(D(raw), buying, D(meta_inc), D(qty_inc)),
                    D(expected),
                )
        self.assertEqual(bot.quantize_limit_price(D("0.00802562"), True), D("0.008025"))

    def test_narrow_collar_rounds_touch_in_marketable_direction(self):
        self.assertEqual(bot.limit_price(D("100"), D("100.01"), "buy", D("1")), D("101"))
        self.assertEqual(bot.limit_price(D("100.99"), D("101"), "sell", D("1")), D("100"))

    def test_market_data_retries_rate_limit_once(self):
        with patch.object(bot, "api_json", side_effect=[http_error(429, {"Retry-After": "999"}), []]) as read:
            with patch.object(bot.time, "sleep") as sleep:
                self.assertEqual(bot.public_info({"type": "metaAndAssetCtxs"}), [])
        sleep.assert_called_once_with(120)
        self.assertEqual(read.call_count, 2)

    def test_book_retries_only_current_symbol_after_rate_limit(self):
        market = bot.MarketData()
        response = {"coin": "BTC", "time": int(bot.time.time() * 1000),
                    "levels": [[{"px": "100"}], [{"px": "101"}]]}
        with patch.object(bot, "api_json", side_effect=[http_error(429), response, []]) as read:
            with patch.object(bot.time, "sleep"):
                self.assertEqual(market.book("BTC"), (D("100"), D("101")))
            with self.assertRaisesRegex(ValueError, "rate limit"):
                market.book("ETH")
            self.assertEqual(read.call_count, 2)
            with patch.object(bot.time, "monotonic", return_value=market.book_retry_at):
                market.begin_cycle()
                with self.assertRaisesRegex(ValueError, "Invalid order book"):
                    market.book("ETH")
            self.assertEqual(read.call_count, 3)


class TraderTests(unittest.TestCase):
    def setUp(self):
        self.path = temp_workspace(self) / "bot-state.json"
        self.request = Mock()
        self.market = Mock()
        self.market.contexts.return_value = {
            "BTC": {"markPx": "100", "funding": "0", "openInterest": "1000", "dayNtlVlm": "50000"},
        }
        self.market.signal.return_value = bot.Signal(0.5, 0.01, 0, 0, 0)
        self.market.book.return_value = D("99.99"), D("100.01")
        self.now = NOW
        self.trader = bot.Trader(self.request, self.path, "a1b2c3d4", self.market, lambda: self.now)

    def submit(self, **fields):
        self.trader.submit(instrument(**fields), "buy", D("1"), D("100"), False, True)

    def test_hard_guard_blocks_post_and_state_mutation(self):
        with self.assertRaises(AssertionError):
            self.submit(symbol="BTC-USD")
        with self.assertRaises(AssertionError):
            self.submit(close_only=True)
        self.request.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_pre_post_persistence_and_definitive_rejection_uses_fresh_counter(self):
        def reject(path, payload, method):
            self.assertEqual((path, method), ("/v1/orders", "POST"))
            saved = json.loads(self.path.read_text())
            tag = payload["client_order_id"]
            self.assertEqual(tag, f"mf1.a1b2c3d4.{saved['seq']}")
            self.assertEqual(saved["pending"][SYMBOL]["id"], tag)
            self.assertEqual(payload, {
                "symbol": SYMBOL, "asset_class": "crypto", "side": "buy", "qty": "1",
                "type": "limit", "limit_price": "100", "time_in_force": "gtc",
                "client_order_id": tag, "position_effect": "open",
            })
            raise http_error(422)

        self.request.side_effect = reject
        self.submit()
        self.assertEqual(json.loads(self.path.read_text())["pending"], {})
        self.submit()
        self.assertEqual(json.loads(self.path.read_text())["seq"], 2)

    def test_save_failure_rolls_back_in_memory_before_post(self):
        self.trader.state["seq"] = 41
        with patch.object(self.trader, "save", side_effect=OSError("disk write failed")):
            with self.assertRaises(OSError):
                self.submit()
        self.request.assert_not_called()
        self.assertEqual(self.trader.state["seq"], 41)
        self.assertEqual(self.trader.state["pending"], {})

    def test_phantom_timeout_releases_only_after_complete_listing(self):
        self.request.side_effect = TimeoutError
        self.submit()
        tag = self.trader.state["pending"][SYMBOL]["id"]
        self.assertEqual(self.trader.reconcile([], NOW + timedelta(seconds=119)), {SYMBOL})
        self.assertEqual(self.trader.reconcile([order(tag, status="accepted")],
                                               NOW + timedelta(seconds=120)), {SYMBOL})
        self.assertEqual(self.trader.reconcile([], NOW + timedelta(seconds=120)), set())
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["pending"], {})
        self.assertEqual(saved["seq"], 1)

    def test_timeout_requires_exact_matching_terminal_order_after_restart(self):
        self.request.side_effect = TimeoutError
        self.submit()
        tag = "mf1.a1b2c3d4.1"
        restarted = bot.Trader(self.request, self.path, "a1b2c3d4")
        self.assertEqual(restarted.state["pending"][SYMBOL]["id"], tag)
        self.assertEqual(restarted.reconcile([order(tag + "0")], NOW), {SYMBOL})
        self.assertEqual(restarted.reconcile([order(tag, symbol="ETH-PERP.HYPERLIQUID")], NOW), {SYMBOL})
        self.assertEqual(restarted.reconcile([order(tag, status="accepted")], NOW), {SYMBOL})
        self.assertEqual(restarted.reconcile([order(tag)], NOW), set())
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["pending"], {})
        self.assertIn(SYMBOL, saved["cooldown"])

    def test_orders_stops_at_final_page_with_truthy_cursor(self):
        row = order("mf1.a1b2c3d4.1")
        self.request.return_value = {"has_more": False, "next_cursor": 1, "items": [row]}
        self.assertEqual(list(self.trader.orders()), [row])
        self.request.assert_called_once_with("/v1/orders")

    def test_server_error_reconciles_across_order_pages(self):
        self.request.side_effect = http_error(503)
        self.submit()
        tag = self.trader.state["pending"][SYMBOL]["id"]
        self.request.side_effect = [
            {"items": [order(tag + "0")], "next_cursor": "next page"},
            {"items": [order(tag, status="expired", filled_qty="0")]},
        ]
        self.assertFalse(self.trader.reconcile(list(self.trader.orders()), NOW))
        self.request.assert_called_with("/v1/orders?cursor=next+page")
        self.assertEqual(self.trader.state["cooldown"], {})

    def test_stale_working_perp_is_canceled_and_stays_blocked_until_terminal(self):
        stale = order("older", status="open", accepted_at=(NOW - timedelta(seconds=120)).isoformat())
        spot = order("spot", id="spot", status="open", symbol="BTC-USD", accepted_at=stale["accepted_at"])
        self.assertEqual(self.trader.reconcile([stale, spot], NOW), {SYMBOL})
        self.request.assert_called_once_with("/v1/orders/order-1", method="DELETE")

    def fixture_api(self, positions=(), rows=None, close_only=False, equity="10000"):
        posted = []

        def respond(path, payload=None, method=None):
            if path == bot.INSTRUMENTS:
                return {"items": [instrument(close_only=close_only), instrument(symbol="BTC-USD")]}
            if path == "/v1/account":
                return {"equity": equity, "positions": list(positions)}
            if path == "/v1/orders/order-1" and method == "DELETE":
                return None
            if path == "/v1/orders" and method == "POST":
                posted.append(payload)
                return {"order": order(payload["client_order_id"]), "receipt": {}}
            if path == "/v1/orders":
                return {"items": [] if rows is None else rows}
            self.fail(f"Unexpected route {path}")

        self.request.side_effect = respond
        return posted

    def test_first_cycle_can_enter_and_wide_book_blocks_open(self):
        posted = self.fixture_api()
        self.market.book.return_value = D("99"), D("101")
        self.trader.cycle()
        self.assertEqual(posted, [])
        self.market.book.return_value = D("99.99"), D("100.01")
        self.trader.cycle()
        self.assertEqual(len(posted), 1)
        payload = posted[0]
        self.assertEqual(payload["client_order_id"], "mf1.a1b2c3d4.1")
        self.assertEqual(payload["symbol"], SYMBOL)
        self.assertLessEqual(D(payload["qty"]) * D(payload["limit_price"]), D("1200"))
        self.trader.cycle()
        self.assertEqual(len(posted), 1)

    def test_reconciled_open_enforces_entry_cooldown(self):
        orders = []
        posted = self.fixture_api(rows=orders)
        self.trader.cycle()
        orders.append(order(posted[0]["client_order_id"]))
        self.trader.cycle()
        self.assertEqual(len(posted), 1)
        self.now += timedelta(seconds=bot.COOLDOWN)
        self.trader.cycle()
        self.assertEqual(len(posted), 2)

    def test_deadline_reduces_close_only_with_exact_held_qty(self):
        self.now = bot.DEADLINE
        self.market.contexts.side_effect = TimeoutError
        self.market.book.side_effect = TimeoutError
        posted = self.fixture_api(
            positions=[{"symbol": SYMBOL, "qty": "1.2345", "entry_price": "100"}], close_only=True,
        )
        self.trader.cycle()
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0], {
            "symbol": SYMBOL, "asset_class": "crypto", "side": "sell", "qty": "1.2345",
            "type": "market", "time_in_force": "gtc", "client_order_id": "mf1.a1b2c3d4.1",
            "position_effect": "close",
        })
        self.market.contexts.assert_not_called()
        self.market.book.assert_not_called()
        self.market.signal.assert_not_called()

    def test_daily_flatten_cancels_fresh_open_and_closes_otherwise_without_book(self):
        self.trader.state.update(day=NOW.date().isoformat(), day_equity="10000", brake=0)
        orders = [order("old", status="open", accepted_at=NOW.isoformat(), position_effect="open")]
        posted = self.fixture_api(
            positions=[{"symbol": SYMBOL, "qty": "-1.2345", "mark_price": "100"}],
            rows=orders, equity="9800",
        )
        self.trader.cycle()
        self.request.assert_any_call("/v1/orders/order-1", method="DELETE")
        self.assertEqual(posted, [])
        orders[0]["status"] = "canceled"
        self.trader.cycle()
        self.assertEqual(posted[0]["position_effect"], "close")
        self.assertEqual(posted[0]["type"], "market")
        self.assertEqual(posted[0]["side"], "buy")
        self.market.book.assert_not_called()

    def test_risk_exit_slices_large_position_at_order_cap(self):
        posted = self.fixture_api(
            positions=[{"symbol": SYMBOL, "qty": "-100", "entry_price": "97"}],
        )
        self.trader.cycle()
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["side"], "buy")
        self.assertLessEqual(D(posted[0]["qty"]) * D("100"), D("2200"))
        self.assertEqual(posted[0]["position_effect"], "close")
        self.assertNotIn("limit_price", posted[0])
        self.market.book.assert_not_called()

    def test_lock_is_exclusive_and_released(self):
        lock = self.path.with_suffix(".lock")
        with bot.state_lock(lock):
            with self.assertRaises(RuntimeError), bot.state_lock(lock):
                self.fail("A second trader acquired the lock")
        with bot.state_lock(lock):
            self.assertTrue(lock.exists())


class BindTests(unittest.TestCase):
    def test_http_error_reads_only_structured_identifiers_and_closes_response(self):
        body = io.BytesIO(
            b'{"code":"order_refused","details":{"reason":"price_increment",'
            b'"message":"private response text"}}'
        )
        exc = HTTPError("https://example.invalid", 422, "", {}, body)
        self.assertEqual(bind.describe_http_error(exc), "HTTP 422 (order_refused: price_increment)")
        self.assertTrue(body.closed)

        unsafe = io.BytesIO(br'{"code":"Bearer private","details":{"reason":"extra\nline"}}')
        exc = HTTPError("https://example.invalid", 422, "", {}, unsafe)
        self.assertEqual(bind.describe_http_error(exc), "HTTP 422 (order or parameters rejected)")
        self.assertTrue(unsafe.closed)

    def test_nonce_and_wrapper(self):
        nonce = bind.compute_bind_nonce("predicted-perps-week-01", "account", "agent")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertNotEqual(nonce, bind.compute_bind_nonce("predicted-perps-week-01", "account", "other"))
        doc = {"order": {}, "receipt": {}}
        self.assertEqual(bind.unwrap_order_accepted({"order_accepted": doc}), doc)

    def test_redirect_refused(self):
        self.assertIsNone(bind.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid"))


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.root = temp_workspace(self)
        self.source = self.root / "PREDICTED.json"
        self.receipt = {"handle": "sample", "order": {"client_order_id": "mf1:" + "a" * 40},
                        "receipt": {"signature": "sample-signature"}}

    def run_offline(self, output, override=False, fallback=False):
        env = {
            "MAKEFUN_BOT_DIR": str(self.root / "missing" if fallback else self.root),
            "MAKEFUN_OUTPUT_DIR": str(output.parent),
        }
        if os.name == "nt":
            env["SystemRoot"] = os.environ["SystemRoot"]
        cmd = [sys.executable, str(ROOT / "main.py")]
        if override:
            cmd += ["--output", str(output)]
        return subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, check=False)

    def test_byte_identical_and_output_override(self):
        original = json.dumps(self.receipt, indent=3).replace("\n", "\r\n").encode() + b"\r\n"
        self.source.write_bytes(original)
        first = self.root / "one" / "PREDICTED.json"
        second = self.root / "two" / "renamed.json"
        self.assertEqual(self.run_offline(first).returncode, 0)
        self.assertEqual(self.run_offline(second, override=True, fallback=True).returncode, 0)
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(second.read_bytes(), original)

    def test_sets_readable_permissions_before_publishing(self):
        self.source.write_text(json.dumps(self.receipt), encoding="utf-8")
        output = self.root / "out" / "PREDICTED.json"
        with patch.dict(os.environ, {"MAKEFUN_BOT_DIR": str(self.root)}):
            with patch.object(sys, "argv", ["main.py", "--output", str(output)]):
                with patch.object(offline.os, "chmod", wraps=os.chmod) as chmod:
                    offline.main()
        chmod.assert_called_once()
        temp_path, mode = chmod.call_args.args
        self.assertEqual(mode, 0o644)
        self.assertEqual(temp_path.parent, output.parent)
        self.assertNotEqual(temp_path, output)

    def test_rejects_invalid_receipts(self):
        output = self.root / "out" / "PREDICTED.json"
        invalid = [
            b" " * 16385, b"{", b"\xff", b"[]",
            json.dumps(dict(self.receipt, receipt={})).encode(),
            json.dumps(dict(self.receipt, order={"client_order_id": "mf1." + "a" * 40})).encode(),
        ]
        for data in invalid:
            with self.subTest(data=data[:50]):
                self.source.write_bytes(data)
                self.assertNotEqual(self.run_offline(output).returncode, 0)
                self.assertFalse(output.exists())

    def test_accepts_agent_id_without_handle(self):
        del self.receipt["handle"]
        self.receipt["receipt"]["agent_id"] = "agent"
        self.source.write_text(json.dumps(self.receipt), encoding="utf-8")
        self.assertEqual(self.run_offline(self.root / "out" / "PREDICTED.json").returncode, 0)


if __name__ == "__main__":
    unittest.main()
