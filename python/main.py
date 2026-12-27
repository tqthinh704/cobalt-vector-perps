"""Run the Cobalt Vector Hyperliquid perps paper trader."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from email.utils import parsedate_to_datetime
import http.client
import json
import logging
import math
import os
from pathlib import Path
import re
import statistics
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode

if __package__:
    from .bind import API_URL, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic
else:
    from bind import API_URL, api_json, describe_http_error, required_env, unwrap_order_accepted, write_json_atomic


D = Decimal
ZERO = D("0")
LEG_CAP = D("0.14")
GROSS_CAP = D("0.42")
NET_CAP = D("0.12")
ORDER_CAP = D("0.22")
MIN_DELTA = D("0.025")
COLLAR = D("0.0015")
COOLDOWN = 90 * 60
STALE_ORDER = 120
DEADLINE = datetime(2027, 1, 2, 21, 48, tzinfo=timezone.utc)
PERP = re.compile(r"[A-Z0-9]+-PERP\.HYPERLIQUID")
COMMIT = re.compile(r"[0-9a-f]{8}")
HOUR_MS = 3_600_000
INFO_URL = "https://api.hyperliquid.xyz"
INSTRUMENTS = "/v1/instruments?asset_class=crypto&instrument_type=perp&limit=100"
TERMINAL = {"filled", "canceled", "cancelled", "expired", "rejected"}
NETWORK_ERRORS = (URLError, OSError, http.client.HTTPException)
LOG = logging.getLogger("cobalt-vector-perps")


def decimal(value):
    try:
        number = D(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal field") from exc
    if not number.is_finite():
        raise ValueError("Non-finite decimal field")
    return number


def positive(value):
    number = decimal(value)
    if number <= ZERO:
        raise ValueError("Expected a positive decimal field")
    return number


def is_perp(row):
    symbol = row.get("symbol")
    return (isinstance(symbol, str) and PERP.fullmatch(symbol) is not None
            and row.get("asset_class") == "crypto")


def eligible(row, closing=False):
    return (is_perp(row) and row.get("instrument_type") == "perp"
            and row.get("status") == "active" and row.get("tradable") is True
            and (row.get("close_only") is False
                 or (closing and row.get("close_only") is True)))


def order_guard(instrument, closing):
    # An explicit exception keeps the assertion active under python -O.
    if not eligible(instrument, closing=closing):
        raise AssertionError("Refusing order outside the active crypto perpetuals universe")


def quantize_qty(wanted, increment, minimum, held=None):
    if held is not None and wanted >= held:
        return held
    qty = (wanted / increment).to_integral_value(rounding=ROUND_FLOOR) * increment
    return qty if held is not None or qty >= minimum else ZERO


def completed_closes(rows, now_ms):
    closes = {}
    for row in rows:
        start = int(row["t"])
        if start % HOUR_MS == 0 and start + HOUR_MS <= now_ms:
            closes[start] = float(positive(row["c"]))
    if not closes:
        raise ValueError("Missing completed candles")
    latest = max(closes)
    if now_ms - (latest + HOUR_MS) > 2 * HOUR_MS:
        raise ValueError("Stale completed candles")
    values = []
    while latest in closes:
        values.append(closes[latest])
        latest -= HOUR_MS
    if len(values) < 26:
        raise ValueError("Fewer than 26 consecutive completed candles")
    return values[::-1]


@dataclass(frozen=True)
class Signal:
    score: float
    vol: float
    momentum: float
    carry: float
    pullback: float


def score_perp(closes, funding):
    if len(closes) < 26 or not math.isfinite(funding):
        raise ValueError("Insufficient or invalid signal inputs")
    logs = [math.log(price) for price in closes]
    returns = [end - start for start, end in zip(logs, logs[1:])]
    vol = max(statistics.stdev(returns), 0.0001)
    z4, z12, z24 = (
        math.tanh((logs[-1] - logs[-1 - hours]) / vol) for hours in (4, 12, 24)
    )
    momentum = 0.25 * z4 + 0.40 * z12 + 0.35 * z24
    carry = -math.tanh(funding / 0.00003)
    pullback = -math.tanh(returns[-1] / vol * 0.6)
    score = 0.55 * momentum + 0.30 * carry + 0.15 * pullback
    return Signal(score, vol, momentum, carry, pullback)


def basket(signals, gross_cap=GROSS_CAP):
    ranked = sorted(signals, key=lambda symbol: (-signals[symbol].score, symbol))
    longs = [symbol for symbol in ranked if signals[symbol].score > 0.12][:2]
    shorts = [symbol for symbol in reversed(ranked) if signals[symbol].score < -0.12][:2]
    if not longs or not shorts:
        return {symbol: sign * min(NET_CAP, gross_cap) for group, sign in
                ((longs[:1], 1), (shorts[:1], -1)) for symbol in group}
    budget = min(gross_cap / 2, len(longs) * LEG_CAP, len(shorts) * LEG_CAP)
    targets = {}
    for group, sign in ((longs, 1), (shorts, -1)):
        weights = {symbol: 1 / D(str(signals[symbol].vol)) for symbol in group}
        if len(group) == 1:
            targets[group[0]] = sign * budget
        else:
            first, second = group
            allocation = budget * weights[first] / sum(weights.values())
            allocation = max(budget - LEG_CAP, min(LEG_CAP, allocation))
            targets[first] = sign * allocation
            targets[second] = sign * (budget - allocation)
    return targets


def daily_risk(state, equity, now):
    day = now.date().isoformat()
    if state.get("day") != day:
        state.update(day=day, day_equity=str(equity), brake=0)
    baseline = positive(state["day_equity"])
    drawdown = equity / baseline - 1
    brake = 2 if drawdown <= D("-0.020") else 1 if drawdown <= D("-0.012") else 0
    state["brake"] = max(brake, state["brake"])
    if now >= DEADLINE or state["brake"] == 2:
        return ZERO, True
    return GROSS_CAP / (2 if state["brake"] else 1), False


def stop_loss(qty, entry, mark):
    direction = 1 if qty > ZERO else -1
    return direction * (mark - entry) / entry <= D("-0.025")


def entry_capacity(exposures, symbol, direction, gross_cap):
    current = abs(exposures.get(symbol, ZERO))
    gross = sum(map(abs, exposures.values()), ZERO)
    net = sum(exposures.values(), ZERO)
    return max(ZERO, min(LEG_CAP - current, gross_cap - gross,
                         NET_CAP - direction * net, ORDER_CAP))


@contextmanager
def state_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("State file is locked by another process") from exc
        yield


def retry_delay(headers):
    value = headers.get("Retry-After", "") if headers else ""
    try:
        seconds = int(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            seconds = 1
    return max(0, min(120, seconds))


def public_info(payload, on_rate_limit=None):
    for attempt in range(2):
        try:
            return api_json(INFO_URL, None, "/info", payload, timeout=10)
        except HTTPError as exc:
            delay = retry_delay(exc.headers) if exc.code == 429 else 1
            if exc.code == 429 and on_rate_limit is not None:
                on_rate_limit(delay)
            if attempt or (exc.code != 429 and exc.code < 500):
                raise
            exc.close()
        except (*NETWORK_ERRORS, ValueError):
            if attempt:
                raise
            delay = 1
        time.sleep(delay)


class MarketData:
    def __init__(self):
        self.candles = {}
        self.book_retry_at = None
        self.book_throttled = False

    def begin_cycle(self):
        self.book_throttled = False

    def contexts(self):
        meta, contexts = public_info({"type": "metaAndAssetCtxs"})
        return {asset["name"]: context for asset, context in
                zip(meta["universe"], contexts, strict=True) if not asset.get("isDelisted")}

    def signal(self, base, context, now_ms):
        hour = now_ms // HOUR_MS
        cached = self.candles.get(base)
        if cached is None or cached[0] != hour:
            rows = public_info({"type": "candleSnapshot", "req": {
                "coin": base, "interval": "1h", "startTime": now_ms - 48 * HOUR_MS,
                "endTime": now_ms,
            }})
            closes = completed_closes(rows, now_ms)
            if any(int(row["t"]) == (hour - 1) * HOUR_MS for row in rows):
                self.candles[base] = (hour, closes)
        else:
            closes = cached[1]
        decimal(context["openInterest"])
        decimal(context["dayNtlVlm"])
        return score_perp(closes, float(decimal(context["funding"])))

    def book(self, base):
        if self.book_throttled or (self.book_retry_at is not None and time.monotonic() < self.book_retry_at):
            raise ValueError("Order book rate limit backoff")

        def backoff(delay):
            self.book_throttled = True
            self.book_retry_at = time.monotonic() + delay

        doc = public_info({"type": "l2Book", "coin": base}, on_rate_limit=backoff)
        if not isinstance(doc, dict) or not isinstance(doc.get("levels"), list):
            raise ValueError("Invalid order book response")
        if doc.get("coin") != base or abs(time.time() * 1000 - int(doc["time"])) > 60_000:
            raise ValueError("Stale or mismatched order book")
        buys, sells = doc["levels"]
        bid, ask = positive(buys[0]["px"]), positive(sells[0]["px"])
        if bid > ask:
            raise ValueError("Crossed order book")
        return bid, ask


def items(doc, key="items"):
    rows = doc.get(key) if isinstance(doc, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"Invalid {key} list in API response")
    return rows


def first_field(row, *names):
    for name in names:
        if row.get(name) is not None:
            return row[name]
    return None


@dataclass(frozen=True)
class Position:
    qty: Decimal
    entry: Decimal | None
    mark: Decimal | None


def read_positions(rows, instruments, marks, flatten=False):
    positions = {}
    for row in rows:
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not PERP.fullmatch(symbol):
            continue
        instrument = instruments.get(symbol, {})
        if row.get("asset_class", instrument.get("asset_class")) != "crypto":
            raise ValueError("Missing or conflicting class for a perpetual position")
        qty = decimal(first_field(row, "signed_qty", "net_qty", "qty", "quantity", "size"))
        if not qty:
            continue
        side = row.get("side")
        if side in {"short", "sell"}:
            qty = -abs(qty)
        elif side in {"long", "buy"} and qty < ZERO:
            raise ValueError("Conflicting position side and quantity")
        if symbol in positions:
            raise ValueError("Duplicate perpetual position")
        mark = marks.get(symbol)
        reported_mark = first_field(row, "mark_price", "current_price", "mark_px")
        reported_entry = first_field(row, "entry_price", "avg_entry_price", "average_entry_price", "avg_price")
        entry = positive(reported_entry) if reported_entry is not None else None
        if mark is None and reported_mark is not None:
            mark = positive(reported_mark)
        if mark is None and flatten:
            notional = first_field(row, "market_value", "notional")
            mark = abs(decimal(notional) / qty) if notional is not None else None
            mark = mark or entry
        if mark is None and not flatten:
            raise ValueError("Missing mark for a perpetual position")
        positions[symbol] = Position(qty, entry, mark)
    return positions


def order_timestamp(order):
    value = first_field(order, "accepted_at", "created_at")
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timestamp.tzinfo is not None:
                return timestamp.timestamp()
        except ValueError:
            pass
    return None


def quantize_limit_price(raw_price, buying, meta_inc=ZERO, qty_inc=None):
    sz_decimals = max(0, -qty_inc.normalize().as_tuple().exponent) if qty_inc is not None else 0
    dec_step = D(10) ** -max(0, 6 - sz_decimals)
    rounding = ROUND_FLOOR if buying else ROUND_CEILING
    magnitude = raw_price.adjusted()
    step = max(meta_inc, D(10) ** (magnitude - 4), dec_step)
    price = (raw_price / step).to_integral_value(rounding=rounding) * step
    if price and price.adjusted() != magnitude:
        step = max(meta_inc, D(10) ** (price.adjusted() - 4), dec_step)
        price = (raw_price / step).to_integral_value(rounding=rounding) * step
    return price.normalize()


def limit_price(bid, ask, side, tick=ZERO, qty_increment=None):
    buying = side == "buy"
    touch = ask if buying else bid
    raw_price = touch * (1 + COLLAR if buying else 1 - COLLAR)
    price = quantize_limit_price(raw_price, buying, tick, qty_increment)
    if (buying and price < ask) or (not buying and price > bid):
        price = quantize_limit_price(touch, not buying, tick, qty_increment)
    if price <= ZERO or (buying and price < ask) or (not buying and price > bid):
        raise ValueError("Price increment prevents a positive marketable limit")
    return price


class Trader:
    def __init__(self, request, path, commit, market=None, clock=None):
        if not COMMIT.fullmatch(commit):
            raise ValueError("RACE_COMMIT8 must contain 8 lowercase hex characters")
        self.request = request
        self.path = path
        self.commit = commit
        self.market = market if market is not None else MarketData()
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        try:
            self.state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {"seq": 0, "pending": {}, "cooldown": {}}
        if (type(self.state["seq"]) is not int or self.state["seq"] < 0
                or not isinstance(self.state["pending"], dict)
                or not isinstance(self.state["cooldown"], dict)):
            raise ValueError("Invalid trader state")

    def save(self):
        write_json_atomic(self.path, self.state)

    def orders(self):
        path = "/v1/orders"
        visited = {path}
        while True:
            doc = self.request(path)
            yield from items(doc)
            if doc.get("has_more") is False:
                return
            cursor = doc.get("next_cursor")
            if not cursor:
                if doc.get("has_more"):
                    raise ValueError("Orders page is missing its continuation cursor")
                return
            path = "/v1/orders?" + urlencode({"cursor": cursor})
            if path in visited:
                raise ValueError("Repeated orders cursor")
            visited.add(path)

    def cancel(self, order_id):
        path = "/v1/orders/" + quote(order_id, safe="")
        self.request(path, method="DELETE")

    def reconcile(self, orders, now, urgent_symbols=()):
        stamp = now.timestamp()
        by_id = {}
        working = set()
        pending = self.state["pending"]
        changed = False
        for order in orders:
            tag = order.get("client_order_id")
            if isinstance(tag, str):
                by_id[tag] = order
                match = re.fullmatch(r"mf1\.[0-9a-f]{8}\.([0-9]+)", tag)
                if match and int(match[1]) > self.state["seq"]:
                    self.state["seq"] = int(match[1])
                    changed = True
            if not is_perp(order) or order.get("status") in TERMINAL:
                continue
            symbol = order["symbol"]
            working.add(symbol)
            tracked = pending.get(symbol, {})
            created = order_timestamp(order)
            if created is None and tag == tracked.get("id"):
                created = tracked.get("submitted")
            order_id = order.get("id")
            stale = created is not None and stamp - created >= STALE_ORDER
            market_close = order.get("type") == "market" and order.get("position_effect") == "close"
            cancel_for_exit = symbol in urgent_symbols and not market_close
            if isinstance(order_id, str) and (stale or cancel_for_exit):
                try:
                    self.cancel(order_id)
                    LOG.info("Cancellation requested for %s order", symbol)
                except (*NETWORK_ERRORS, ValueError) as exc:
                    LOG.warning("Cancellation failed for %s (%s)", symbol, describe_http_error(exc))
        for symbol, entry in list(pending.items()):
            order = by_id.get(entry["id"])
            if order is None and stamp - entry["submitted"] >= STALE_ORDER:
                LOG.warning("Clearing %s pending tag %s after 120s without an order match", symbol, entry["id"])
                del pending[symbol]
                changed = True
                continue
            if (order is None or order.get("symbol") != symbol or not is_perp(order)
                    or order.get("status") not in TERMINAL):
                working.add(symbol)
                LOG.warning("Awaiting terminal reconciliation for %s %s", symbol, entry["id"])
                continue
            filled = order["status"] == "filled" or decimal(order.get("filled_qty", "0")) > ZERO
            if entry["cooldown"] and filled:
                self.state["cooldown"][symbol] = stamp
            del pending[symbol]
            changed = True
        if changed:
            self.save()
        return working

    def submit(self, instrument, side, qty, price, closing, cooldown):
        order_guard(instrument, closing)
        symbol = instrument["symbol"]
        pending = self.state["pending"]
        if symbol in pending:
            raise RuntimeError("An unresolved order already exists for this symbol")
        now = self.clock()
        if not closing and now >= DEADLINE:
            return
        prior_seq = self.state["seq"]
        self.state["seq"] = prior_seq + 1
        tag = f"mf1.{self.commit}.{self.state['seq']}"
        pending[symbol] = {"id": tag, "submitted": now.timestamp(), "cooldown": cooldown}
        try:
            self.save()
        except BaseException:
            del pending[symbol]
            self.state["seq"] = prior_seq
            raise
        payload = {
            "symbol": symbol, "asset_class": instrument["asset_class"], "side": side,
            "qty": format(qty, "f"), "type": "market" if price is None else "limit",
            "time_in_force": "gtc", "client_order_id": tag,
            "position_effect": "close" if closing else "open",
        }
        if price is not None:
            payload["limit_price"] = format(price, "f")
        try:
            order_guard(instrument, closing)
            response = unwrap_order_accepted(self.request("/v1/orders", payload, method="POST"))
            if response["order"].get("client_order_id") != tag:
                raise ValueError("Accepted order did not echo its client tag")
            LOG.info("Accepted %s %s %s (%s)", side, qty, symbol, tag)
        except HTTPError as exc:
            error = describe_http_error(exc)
            if 400 <= exc.code < 500 and exc.code not in {408, 409, 425, 499}:
                del pending[symbol]
                self.save()
                LOG.warning("Order rejected for %s %s (%s)", symbol, tag, error)
                if exc.code == 429:
                    raise
            else:
                LOG.warning("Unconfirmed order for %s %s (%s)", symbol, tag, error)
        except (*NETWORK_ERRORS, ValueError) as exc:
            LOG.warning("Unconfirmed order for %s %s (%s)", symbol, tag, describe_http_error(exc))

    def cycle(self):
        self.market.begin_cycle()
        catalog = {row["symbol"]: row for row in items(self.request(INSTRUMENTS)) if is_perp(row)}
        tradeable = {symbol: row for symbol, row in catalog.items() if eligible(row, closing=True)}
        orders = list(self.orders())
        account = self.request("/v1/account")
        account = account.get("account", account)
        equity = positive(first_field(account, "equity", "total_equity", "net_liquidation_value"))
        now = self.clock()
        prior_risk = (self.state.get("day"), self.state.get("brake"))
        gross_cap, flatten = daily_risk(self.state, equity, now)
        if prior_risk != (self.state["day"], self.state["brake"]):
            self.save()
        rows = account.get("positions")
        if rows is None:
            doc = self.request("/v1/positions")
            rows = items(doc, "positions" if isinstance(doc, dict) and "positions" in doc else "items")
        else:
            rows = items(account, "positions")
        contexts = {}
        if not flatten:
            try:
                contexts = self.market.contexts()
            except (*NETWORK_ERRORS, ValueError, KeyError, TypeError) as exc:
                LOG.warning("Hyperliquid contexts unavailable (%s)", describe_http_error(exc))
        marks = {}
        signals = {}
        for symbol in catalog:
            base = symbol.split("-", 1)[0]
            if base not in contexts:
                continue
            try:
                context = contexts[base]
                marks[symbol] = positive(context["markPx"])
            except (*NETWORK_ERRORS, ValueError, KeyError, TypeError, OverflowError) as exc:
                LOG.warning("Mark skipped for %s (%s)", symbol, describe_http_error(exc))
        flatten = flatten or self.clock() >= DEADLINE
        positions = read_positions(rows, catalog, marks, flatten=flatten)
        prior_stops = set(self.state.get("stops", []))
        stopped = (prior_stops & positions.keys()) | {
            symbol for symbol, position in positions.items()
            if not flatten and position.entry is not None and stop_loss(position.qty, position.entry, position.mark)
        }
        if stopped != prior_stops:
            self.state["stops"] = sorted(stopped)
            self.save()
        urgent_symbols = positions.keys() if flatten else stopped
        cancel_symbols = {order["symbol"] for order in orders if is_perp(order)} if flatten else stopped
        working = self.reconcile(orders, self.clock(), cancel_symbols)
        if flatten or stopped:
            for symbol in sorted(urgent_symbols - working):
                if symbol in tradeable:
                    self.trade(tradeable[symbol], equity, positions[symbol], ZERO, True, True, market_exit=True)
                else:
                    LOG.warning("Cannot flatten %s with unavailable instrument metadata", symbol)
            return
        for symbol, instrument in tradeable.items():
            if symbol not in marks or not eligible(instrument):
                continue
            moment = self.clock()
            if moment >= DEADLINE:
                return
            try:
                base = symbol.split("-", 1)[0]
                signals[symbol] = self.market.signal(base, contexts[base], int(moment.timestamp() * 1000))
            except HTTPError as exc:
                if exc.code == 429:
                    raise
                LOG.warning("Signal skipped for %s (%s)", symbol, describe_http_error(exc))
            except (*NETWORK_ERRORS, ValueError, KeyError, TypeError, OverflowError) as exc:
                LOG.warning("Signal skipped for %s (%s)", symbol, describe_http_error(exc))
        exposures = {symbol: position.qty * position.mark / equity for symbol, position in positions.items()}
        targets = basket(signals, gross_cap)
        # Keep existing legs with missing signals unless risk or instrument rules require an exit.
        for symbol in positions.keys() - signals.keys():
            if symbol in tradeable and eligible(tradeable[symbol]):
                targets[symbol] = exposures[symbol]
        gross = sum(map(abs, exposures.values()), ZERO)
        net = sum(exposures.values(), ZERO)
        long_exposure = (gross + net) / 2
        short_exposure = (gross - net) / 2
        reductions = {}
        for symbol, position in positions.items():
            current = exposures[symbol]
            target = targets.get(symbol, ZERO)
            if symbol not in tradeable or not eligible(tradeable[symbol]):
                reductions[symbol] = (ZERO, True)
                continue
            if current * target <= ZERO:
                target = ZERO
            target_size = min(abs(target), LEG_CAP)
            risk_excess = abs(current) > LEG_CAP or gross > gross_cap
            if gross > gross_cap:
                target_size = min(target_size, abs(current) * gross_cap / gross)
            side_total = long_exposure if current > ZERO else short_exposure
            opposite = short_exposure if current > ZERO else long_exposure
            if side_total > opposite + NET_CAP:
                target_size = min(target_size, abs(current) * (opposite + NET_CAP) / side_total)
                risk_excess = True
            delta = abs(current) - target_size
            if delta > ZERO and (risk_excess or delta >= MIN_DELTA):
                reductions[symbol] = (target_size, risk_excess)
        if reductions:
            for symbol, (target, urgent) in reductions.items():
                if symbol not in tradeable:
                    LOG.warning("Cannot reduce %s with unavailable instrument metadata", symbol)
                elif symbol not in working:
                    self.trade(tradeable[symbol], equity, positions[symbol], target, True, urgent)
            return
        if working:
            return
        for symbol, target in sorted(targets.items(), key=lambda item: -abs(item[1] - exposures.get(item[0], ZERO))):
            current = exposures.get(symbol, ZERO)
            if (symbol not in signals or current * target < ZERO or abs(target) <= abs(current)
                    or now.timestamp() - self.state["cooldown"].get(symbol, -COOLDOWN) < COOLDOWN):
                continue
            direction = 1 if target > ZERO else -1
            delta = min(abs(target - current), entry_capacity(exposures, symbol, direction, gross_cap))
            if delta >= MIN_DELTA and self.trade(
                tradeable[symbol], equity, positions.get(symbol), direction * delta,
                False, False, mark=marks[symbol],
            ):
                break

    def trade(self, instrument, equity, position, target, closing, urgent, mark=None, market_exit=False):
        symbol = instrument["symbol"]
        side = ("sell" if position.qty > ZERO else "buy") if closing else ("buy" if target > ZERO else "sell")
        try:
            mark = position.mark if position else mark
            if mark is None:
                raise ValueError("No position price available to size the exit")
            price = None
            sizing_price = mark
            increment = positive(instrument["qty_increment"])
            if not market_exit:
                bid, ask = self.market.book(symbol.split("-", 1)[0])
                if not closing and (ask - bid) / ((ask + bid) / 2) > COLLAR:
                    return False
                tick = first_field(instrument, "price_increment", "tick_size", "price_tick", "price_tick_size")
                price = limit_price(bid, ask, side, positive(tick) if tick is not None else ZERO, increment)
                sizing_price = max(mark, ask, price)
            minimum = ZERO if closing else positive(instrument["min_qty"])
            qty_cap = ORDER_CAP * equity / sizing_price
            held = abs(position.qty) if closing else None
            wanted = max(ZERO, held - target * equity / mark) if closing else abs(target) * equity / sizing_price
            qty = quantize_qty(min(wanted, qty_cap), increment, minimum, held=held)
        except (*NETWORK_ERRORS, ValueError, KeyError, TypeError, IndexError) as exc:
            LOG.warning("Order preparation failed for %s (%s)", symbol, describe_http_error(exc))
            return False
        if qty == ZERO or (not urgent and qty * mark < MIN_DELTA * equity):
            return False
        self.submit(instrument, side, qty, price, closing, cooldown=position is None or qty == held)
        return True


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        commit = required_env("RACE_COMMIT8")
        if not COMMIT.fullmatch(commit):
            raise ValueError("RACE_COMMIT8 must contain 8 lowercase hex characters")
        try:
            interval = int(os.environ.get("POLL_INTERVAL_SEC", "60"))
        except ValueError:
            interval = 0
        if not 10 <= interval <= 300:
            raise ValueError("POLL_INTERVAL_SEC must be an integer in 10..300")
        path = Path(os.environ.get("STATE_FILE") or "bot-state.json").resolve()
        once = os.environ.get("ONCE") == "1"
        credential = required_env("PREDICTED_API_KEY", "CT_API_KEY")

        def request(route, payload=None, method=None):
            return api_json(API_URL, credential, route, payload, method)

        with state_lock(path.with_name(path.name + ".lock")):
            trader = Trader(request, path, commit)
            while True:
                started = time.monotonic()
                before_deadline = trader.clock() < DEADLINE
                delay = 0
                try:
                    trader.cycle()
                except (*NETWORK_ERRORS, ValueError, KeyError, TypeError) as exc:
                    LOG.warning("Cycle failed (%s)", describe_http_error(exc))
                    if isinstance(exc, HTTPError):
                        if exc.code == 429:
                            delay = retry_delay(exc.headers)
                    if once:
                        return 1
                if once:
                    return 0
                wait = max(delay, 1, interval - (time.monotonic() - started))
                until_deadline = (DEADLINE - trader.clock()).total_seconds()
                if until_deadline > 0 and delay == 0:
                    wait = min(wait, until_deadline)
                elif before_deadline and until_deadline <= 0 and delay == 0:
                    wait = 0
                time.sleep(wait)
    except KeyboardInterrupt:
        return 0
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
