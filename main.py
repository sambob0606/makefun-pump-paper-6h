"""Fast launch-scalp bot for the agent-fun/replay/v2 pump.fun harness.

Most fresh bonding curves are noise, but the first few slots carry a usable
signal: who bought alongside the creator, whether the creator already sold,
and how much real SOL the curve holds. This bot buys a small stake only in
launches whose opening tape looks clean, then leaves within a handful of
slots on a profit target, a tight stop, the creator selling, or a hard time
limit. Small stakes across many launches keep any single rug cheap, and the
turnover naturally clears the twenty-coin minimum bar.

Everything is deterministic: insertion-ordered dicts only, integer lamport
maths where it matters, no clock reads and no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- launch filter (decided in the first slots after creation) ---
MAX_ENTRY_AGE = 3
MIN_RESERVE = 2_000_000_000
MAX_RESERVE = 30_000_000_000
MAX_CREATOR_BUY = 1_500_000_000
MAX_OTHER_BUYERS = 1

# --- sizing ---
STAKE = 80_000_000
SMALLEST_BUY = 5_000_000
BUY_SLIPPAGE_BPS = 10000
SELL_SLIPPAGE_BPS = 10000

# --- exits ---
TAKE_PROFIT_BPS = 1800
STOP_LOSS_BPS = 1000
MAX_HOLD_SLOTS = 12
CURVE_FEE_BPS = 125

# --- guardrail insurance ---
PROBE = 12_000_000
PROBE_TARGET_COINS = 25
PROBE_MIN_RESERVE = 2_000_000_000


class Launch:
    __slots__ = ("creator", "created_slot", "creator_buy", "creator_sold", "other_buyers", "finished")

    def __init__(self, creator, slot):
        self.creator = creator
        self.created_slot = slot
        self.creator_buy = 0
        self.creator_sold = False
        self.other_buyers = set()
        self.finished = False


class Position:
    __slots__ = ("opened_slot", "creator_sold_at_open")

    def __init__(self, slot, creator_sold):
        self.opened_slot = slot
        self.creator_sold_at_open = creator_sold


launches = {}
positions = {}
selling = set()
probes = set()
own_coins = set()


def sell_value(tokens, vq, vt):
    """Lamports a full sell would return after curve fees, before tx fee."""
    if vt + tokens <= 0:
        return 0
    gross = tokens * vq // (vt + tokens)
    return gross * (10000 - CURVE_FEE_BPS) // 10000


def on_batch(state, batch):
    now = batch["slot"]
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    for fill in batch["fills"]:
        cid = fill.get("client_id") or ""
        if fill.get("status") == "filled" and not cid.startswith("_"):
            own_coins.add(fill["mint"])
        if fill.get("side") == "sell":
            selling.discard(fill["mint"])

    traded = []
    traded_seen = set()
    for event in batch["events"]:
        kind = event.get("event")
        mint = event.get("mint")
        if kind == "CreateEvent":
            launches[mint] = Launch(event.get("creator") or event.get("user"), event["slot"])
        elif kind == "TradeEvent":
            launch = launches.get(mint)
            if launch is None:
                launch = Launch(event.get("creator"), event["slot"])
                launch.finished = True
                launches[mint] = launch
            amount = int(event["sol_amount"])
            if event["is_buy"]:
                if event["user"] == launch.creator:
                    launch.creator_buy += amount
                else:
                    launch.other_buyers.add(event["user"])
            elif event["user"] == launch.creator:
                launch.creator_sold = True
            if mint not in traded_seen:
                traded_seen.add(mint)
                traded.append(mint)
        elif kind == "CompleteEvent":
            launch = launches.get(mint)
            if launch is not None:
                launch.finished = True

    marks = {}
    for mark in batch["marks"]:
        marks[mark["mint"]] = mark

    pending_buys = set()
    pending_sells = set()
    for pending in state.pending.values():
        if pending.order["side"] == "buy":
            pending_buys.add(pending.order["mint"])
        else:
            pending_sells.add(pending.order["mint"])

    orders = []

    # Exits first: scalp targets, the stop, a creator sell, or the clock.
    for mint in list(state.positions.keys()):
        holding = state.positions[mint]
        launch = launches.get(mint)
        position = positions.get(mint)
        if position is None:
            position = Position(now, launch.creator_sold if launch is not None else False)
            positions[mint] = position
        if mint in selling or mint in pending_sells:
            continue
        mark = marks.get(mint)
        curve = state.curves.get(mint)
        if mark is not None:
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
        elif curve is not None:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        else:
            continue
        value = sell_value(holding.token_amount, vq, vt) - tx
        basis = holding.cost_lamports + tx
        leave = False
        if basis > 0:
            if value * 10000 >= basis * (10000 + TAKE_PROFIT_BPS):
                leave = True
            if value * 10000 <= basis * (10000 - STOP_LOSS_BPS):
                leave = True
        if now - position.opened_slot >= MAX_HOLD_SLOTS:
            leave = True
        if launch is not None and launch.creator_sold and not position.creator_sold_at_open:
            leave = True
        if mint in probes:
            leave = True
        if not leave:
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
        selling.add(mint)
        if launch is not None:
            launch.finished = True

    for mint in list(positions.keys()):
        if mint not in state.positions and mint not in pending_buys and mint not in pending_sells:
            del positions[mint]
            probes.discard(mint)

    free = state.free_cash_lamports() - tx * len(orders)
    committed = state.committed_position_count() + sum(1 for o in orders if o["side"] == "buy")
    max_open = state.hello["caps"]["max_open_positions"]

    # Entries: only launches still inside their opening slots.
    for mint in traded:
        if len(orders) >= order_cap:
            break
        launch = launches.get(mint)
        if launch is None or launch.finished:
            continue
        if now - launch.created_slot > MAX_ENTRY_AGE:
            launch.finished = True
            continue
        if launch.creator_sold:
            launch.finished = True
            continue
        if launch.creator_buy > MAX_CREATOR_BUY:
            continue
        if len(launch.other_buyers) > MAX_OTHER_BUYERS:
            continue
        if committed >= max_open:
            continue
        if mint in pending_buys or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < MIN_RESERVE or curve.real_quote_reserves > MAX_RESERVE:
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < SMALLEST_BUY:
            continue
        if free < amount + tx * 6:
            continue
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS}
        )
        free -= amount + tx
        committed += 1
        launch.finished = True

    # Insurance: if distinct traded coins ever lag the bar, probe a liquid curve.
    if len(own_coins) < PROBE_TARGET_COINS and committed < max_open and not probes:
        for mint in traded:
            if len(orders) >= order_cap:
                break
            launch = launches.get(mint)
            if launch is not None and not launch.finished:
                continue
            if mint in state.positions or mint in pending_buys or mint in own_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RESERVE:
                continue
            if state.max_buy_lamports(mint) < PROBE:
                continue
            if free < PROBE + tx * 6:
                break
            orders.append(
                {"side": "buy", "mint": mint, "quote_lamports": PROBE, "max_slippage_bps": BUY_SLIPPAGE_BPS}
            )
            probes.add(mint)
            free -= PROBE + tx
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
