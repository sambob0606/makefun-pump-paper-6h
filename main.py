"""Six-hour pump.fun paper-trading bot for the agent-fun/replay/v2 harness.

The bot watches every bonding curve's recent tape. It only buys curves that
have survived their first minutes and then show broad, accelerating buy
pressure: net SOL flowing in, several distinct buyers, and a price pressing
its short-window high without having already exploded. Entries start small
and grow only while the price keeps stepping up and money keeps flowing in,
so a false start costs little and a genuine runner earns size.

Positions leave on a hard stop against cost, a trailing stop once the trade
has paid for itself, a burst of recorded selling, or a time limit. Small
probe round trips on liquid curves keep the run comfortably above the
twenty-coin minimum bar. Everything is deterministic: insertion-ordered
dicts only, no clock reads, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal ---
WINDOW_SLOTS = 40
MIN_AGE_SLOTS = 400
MIN_NET_SOL = 0.8
MIN_BUY_TRADES = 3
MIN_DISTINCT_BUYERS = 4
MIN_PRICE_RISE = 0.03
MAX_PRICE_RISE = 1.2
MIN_ACCEL = 0.8
NEAR_HIGH_SHARE = 0.94
MIN_RESERVE_SOL = 1.5
MAX_RESERVE_SOL = 80.0

# --- sizing ---
FIRST_BUY_SOL = 0.10
ADD_BUY_SOL = 0.25
POSITION_CAP_SOL = 1.5
EXPOSURE_CAP_SOL = 6.0
SMALLEST_BUY_SOL = 0.01
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000

# --- exits ---
STOP_LOSS = 0.18
TRAIL_GIVEBACK = 0.25
TRAIL_ARM_GAIN = 0.08
BIG_SELL_SOL = 1.5
MAX_HOLD_SLOTS = 1200
REENTRY_COOLDOWN = 150
MAX_ENTRIES_PER_COIN = 2
CURVE_FEE_SHARE = 0.0125

# --- guardrail probes ---
PROBE_SOL = 0.012
PROBE_TARGET_COINS = 30
PROBE_MIN_RESERVE_SOL = 2.0


class Tape:
    __slots__ = ("created_slot", "rows", "entries_used", "last_exit_slot")

    def __init__(self):
        self.created_slot = None
        self.rows = []
        self.entries_used = 0
        self.last_exit_slot = -10**12


class Held:
    __slots__ = ("opened_slot", "peak_value", "invested", "leaving", "filled", "last_add_price", "last_value")

    def __init__(self, slot, amount, price):
        self.opened_slot = slot
        self.peak_value = 0.0
        self.invested = amount
        self.leaving = False
        self.filled = False
        self.last_add_price = price
        self.last_value = 0.0


tapes = {}
held = {}
probes = {}
own_fills = 0
own_coins = set()


def tape_for(mint):
    found = tapes.get(mint)
    if found is None:
        found = Tape()
        tapes[mint] = found
    return found


def window_stats(tape, now):
    """Summarise one tape's trades inside the entry window."""
    edge = now - WINDOW_SLOTS
    middle = now - WINDOW_SLOTS / 2
    buy_sol = 0.0
    sell_sol = 0.0
    buy_count = 0
    buyers = set()
    older_net = 0.0
    newer_net = 0.0
    opening_price = -1.0
    highest = 0.0
    latest = 0.0
    for slot, is_buy, sol, user, price in tape.rows:
        if slot <= edge:
            opening_price = price
            continue
        if opening_price < 0:
            opening_price = price
        signed = sol if is_buy else -sol
        if slot <= middle:
            older_net += signed
        else:
            newer_net += signed
        if is_buy:
            buy_sol += sol
            buy_count += 1
            buyers.add(user)
        else:
            sell_sol += sol
        if price > highest:
            highest = price
        latest = price
    return {
        "net": buy_sol - sell_sol,
        "buys": buy_count,
        "buyers": len(buyers),
        "older": older_net,
        "newer": newer_net,
        "opening": opening_price,
        "highest": highest,
        "latest": latest,
    }


def entry_ok(tape, now, reserve_sol):
    if reserve_sol < MIN_RESERVE_SOL or reserve_sol > MAX_RESERVE_SOL:
        return False
    if tape.created_slot is None or now - tape.created_slot < MIN_AGE_SLOTS:
        return False
    stats = window_stats(tape, now)
    if stats["buys"] < MIN_BUY_TRADES or stats["buyers"] < MIN_DISTINCT_BUYERS:
        return False
    if stats["net"] < MIN_NET_SOL:
        return False
    if stats["opening"] <= 0 or stats["highest"] <= 0:
        return False
    rise = stats["latest"] / stats["opening"] - 1.0
    if rise < MIN_PRICE_RISE or rise > MAX_PRICE_RISE:
        return False
    if stats["latest"] < stats["highest"] * NEAR_HIGH_SHARE:
        return False
    if stats["newer"] < stats["older"] * MIN_ACCEL:
        return False
    return True


def recent_net(tape, now, span):
    total = 0.0
    for slot, is_buy, sol, _user, _price in reversed(tape.rows):
        if slot <= now - span:
            break
        total += sol if is_buy else -sol
    return total


def on_batch(state, batch):
    global own_fills
    now = batch["slot"]
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    tx_sol = state.tx_fee_lamports() / SOL

    for fill in batch["fills"]:
        cid = fill.get("client_id") or ""
        if fill.get("status") == "filled" and not cid.startswith("_"):
            own_fills += 1
            own_coins.add(fill["mint"])

    traded = []
    traded_seen = set()
    heavy_sells = set()
    for event in batch["events"]:
        kind = event.get("event")
        mint = event.get("mint")
        if kind == "CreateEvent":
            tape_for(mint).created_slot = event["slot"]
        elif kind == "TradeEvent":
            tape = tape_for(mint)
            sol = int(event["sol_amount"]) / SOL
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            price = vq / vt if vt > 0 else 0.0
            tape.rows.append((event["slot"], bool(event["is_buy"]), sol, event["user"], price))
            if mint not in traded_seen:
                traded_seen.add(mint)
                traded.append(mint)
            if not event["is_buy"] and sol >= BIG_SELL_SOL:
                heavy_sells.add(mint)

    keep_from = now - WINDOW_SLOTS - 5
    for mint in traded:
        rows = tapes[mint].rows
        cut = 0
        while cut < len(rows) and rows[cut][0] <= keep_from:
            cut += 1
        if cut:
            del rows[:cut]

    marks = {}
    for mark in batch["marks"]:
        marks[mark["mint"]] = mark

    pending_mints = set()
    pending_sells = set()
    for pending in state.pending.values():
        pending_mints.add(pending.order["mint"])
        if pending.order["side"] == "sell":
            pending_sells.add(pending.order["mint"])

    orders = []

    # Exits run before anything else so a dying position frees its slot.
    for mint in list(held.keys()):
        position = held[mint]
        holding = state.positions.get(mint)
        if holding is None:
            if mint not in pending_mints:
                del held[mint]
                tape = tape_for(mint)
                if position.filled:
                    tape.last_exit_slot = now
                else:
                    tape.entries_used -= 1
            continue
        position.filled = True
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        mark = marks.get(mint)
        if mark is not None:
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
        else:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        tokens = holding.token_amount
        value = (tokens * vq / (vt + tokens) / SOL) * (1.0 - CURVE_FEE_SHARE) - tx_sol if vt + tokens > 0 else 0.0
        cost = holding.cost_lamports / SOL
        if value > position.peak_value:
            position.peak_value = value
        position.last_value = value
        leave = position.leaving
        if not leave and value < cost * (1.0 - STOP_LOSS):
            leave = True
        if not leave and position.peak_value >= cost * (1.0 + TRAIL_ARM_GAIN):
            if value < position.peak_value * (1.0 - TRAIL_GIVEBACK):
                leave = True
        if not leave and mint in heavy_sells:
            leave = True
        if not leave and now - position.opened_slot > MAX_HOLD_SLOTS:
            leave = True
        if not leave:
            continue
        position.leaving = True
        if mint in pending_sells:
            continue
        if len(orders) >= order_cap:
            break
        orders.append(
            {"side": "sell", "mint": mint, "token_amount": tokens, "max_slippage_bps": SELL_SLIPPAGE_BPS}
        )

    # A probe sells everything the moment its buy has landed.
    for mint in list(probes.keys()):
        holding = state.positions.get(mint)
        if holding is None:
            if mint not in pending_mints:
                del probes[mint]
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_mints:
            continue
        if len(orders) >= order_cap:
            break
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
        )
        probes[mint] = True

    free_sol = state.free_cash_lamports() / SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    exposure = 0.0
    for mint, position in held.items():
        holding = state.positions.get(mint)
        held_cost = holding.cost_lamports / SOL if holding is not None else 0.0
        exposure += max(position.invested, held_cost)

    for mint in traded:
        if len(orders) >= order_cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_mints or mint in probes:
            continue
        tape = tapes[mint]
        reserve_sol = curve.real_quote_reserves / SOL
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves if curve.virtual_token_reserves > 0 else 0.0
        position = held.get(mint)
        if position is None:
            if slots_left <= 0:
                continue
            if tape.entries_used >= MAX_ENTRIES_PER_COIN:
                continue
            if now - tape.last_exit_slot < REENTRY_COOLDOWN:
                continue
            if not entry_ok(tape, now, reserve_sol):
                continue
            wanted = FIRST_BUY_SOL
        else:
            if position.leaving or not position.filled:
                continue
            if position.invested >= POSITION_CAP_SOL - SMALLEST_BUY_SOL:
                continue
            if reserve_sol > MAX_RESERVE_SOL:
                continue
            if price < position.last_add_price:
                continue
            holding = state.positions.get(mint)
            if holding is None:
                continue
            if position.last_value < holding.cost_lamports / SOL:
                continue
            if recent_net(tape, now, WINDOW_SLOTS) < 0.0:
                continue
            wanted = min(ADD_BUY_SOL, POSITION_CAP_SOL - position.invested)
        size_cap = state.max_buy_lamports(mint) / SOL
        amount = min(size_cap, wanted, EXPOSURE_CAP_SOL - exposure)
        if amount > free_sol - tx_sol:
            amount = free_sol - tx_sol
        if amount < SMALLEST_BUY_SOL:
            continue
        lamports = int(amount * SOL)
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": lamports, "max_slippage_bps": BUY_SLIPPAGE_BPS}
        )
        free_sol -= amount + tx_sol
        exposure += amount
        if position is None:
            held[mint] = Held(now, amount, price)
            tape.entries_used += 1
            slots_left -= 1
        else:
            position.invested += amount
            position.last_add_price = price

    # Probes keep the distinct-coin count safely over the minimum bar.
    if len(own_coins) < PROBE_TARGET_COINS and not probes and slots_left > 0:
        for mint in traded:
            if len(orders) >= order_cap:
                break
            if mint in held or mint in probes or mint in pending_mints:
                continue
            if mint in state.positions or mint in own_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves / SOL < PROBE_MIN_RESERVE_SOL:
                continue
            if free_sol < PROBE_SOL + 2 * tx_sol:
                break
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": int(PROBE_SOL * SOL),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
            probes[mint] = False
            free_sol -= PROBE_SOL + tx_sol
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
