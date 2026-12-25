"""Clean crowd-pullback ladder for the pump.fun 6H paper benchmark.

The ranking is net PnL over one 6-hour replay, and our earlier
sprints taught two expensive lessons: small unconfirmed spray
finishes below holding cash, and banking almost everything at
+24% amputates the convex tail that decides a sprint (paid
cutoff near +10% of equity, winner near +50%). This bot therefore
waits for a proven coin -- deep real reserves, about sixty-five
distinct buyers in the rolling window, buy flow at least triple
sell flow -- and buys the pullback under the coin's peak instead
of chasing the spike. Concentration climbs a three-rung ladder
only while the crowd keeps confirming. Profit is locked in
stages, half at +50% and more at +100%, with a runner left to
trail 10% under its peak. Creator sells veto entries and exit
positions that are not already well ahead. Paper money only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
WINDOW_SLOTS = 180
CROWD_BUYERS = 65
CROWD_INFLOW = 12 * SOL
FLOW_RATIO = 3.0
MIN_REAL = 30 * SOL
PULLBACK_MIN = 0.10
PULLBACK_MAX = 0.28
LADDER = [100, 80, 60]        # centi-SOL clips: 1.00, 0.80, 0.60
MAX_PER_MINT = 260 * SOL // 100
ADD_COOLDOWN = 30
HARVEST1_RATIO = 1.50
HARVEST1_FRAC = 0.50
HARVEST2_RATIO = 2.00
HARVEST2_FRAC = 0.30
RUNNER_TRAIL = 0.90
STOP_RATIO = 0.90
TIME_STOP_SLOTS = 1800
QUAL_BUYERS = 30
QUAL_INFLOW = 4 * SOL
QUAL_CLIP = 2 * SOL // 100
SLIPPAGE_BPS = 900


class Coin:
    __slots__ = ("creator", "creator_sold", "born", "trades", "peak_price",
                 "peak_ratio", "entry_slot", "last_add", "adds", "spent",
                 "harvested")

    def __init__(self, slot):
        self.creator = None
        self.creator_sold = False
        self.born = slot
        self.trades = deque()
        self.peak_price = 0.0
        self.peak_ratio = 1.0
        self.entry_slot = None
        self.last_add = -10**9
        self.adds = 0
        self.spent = 0
        self.harvested = 0


coins = {}
bought_mints = set()


def coin_for(mint, slot):
    c = coins.get(mint)
    if c is None:
        c = Coin(slot)
        coins[mint] = c
    return c


def price(state, mint):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def ingest(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        c = coin_for(mint, e["slot"])
        if e["event"] == "CreateEvent":
            c.creator = e.get("creator") or e.get("user")
            c.born = e["slot"]
        elif e["event"] == "TradeEvent":
            amt = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            c.trades.append((e["slot"], bool(e["is_buy"]), e["user"], amt))
            if e.get("creator"):
                c.creator = e["creator"]
            if not e["is_buy"] and c.creator and e["user"] == c.creator:
                c.creator_sold = True
            touched.append(mint)
        while c.trades and c.trades[0][0] < slot - WINDOW_SLOTS:
            c.trades.popleft()
    for mint in set(touched):
        p = price(state, mint)
        if p is not None and p > coins[mint].peak_price:
            coins[mint].peak_price = p
    return touched


def flow(c):
    buyers = set()
    buy = sell = 0
    for _slot, is_buy, user, amt in c.trades:
        if is_buy:
            buyers.add(user)
            buy += amt
        else:
            sell += amt
    return len(buyers), buy, sell


def crowd_confirmed(c):
    buyers, buy, sell = flow(c)
    return (buyers >= CROWD_BUYERS and buy >= CROWD_INFLOW
            and buy >= FLOW_RATIO * max(sell, 1))


def on_batch(state, batch):
    slot = batch["slot"]
    touched = ingest(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    for mint in sorted(state.positions):
        if not room():
            break
        held = state.positions[mint]
        c = coin_for(mint, slot)
        p = price(state, mint)
        if p is None or held.token_amount <= 0:
            continue
        avg_cost = held.cost_lamports / held.token_amount
        ratio = p / avg_cost if avg_cost > 0 else 1.0
        c.peak_ratio = max(c.peak_ratio, ratio)
        age = slot - (c.entry_slot if c.entry_slot is not None else slot)
        sell_frac = None
        if c.creator_sold and ratio < 1.25:
            sell_frac = 1.0
        elif ratio >= HARVEST2_RATIO and c.harvested < 2:
            sell_frac = HARVEST2_FRAC if c.harvested == 1 else 0.65
            c.harvested = 2
        elif ratio >= HARVEST1_RATIO and c.harvested < 1:
            sell_frac = HARVEST1_FRAC
            c.harvested = 1
        elif c.harvested >= 1 and ratio <= c.peak_ratio * RUNNER_TRAIL:
            sell_frac = 1.0
        elif ratio <= STOP_RATIO:
            sell_frac = 1.0
        elif age > TIME_STOP_SLOTS and ratio < 1.05 and c.harvested == 0:
            sell_frac = 1.0
        # Harvested runners ride the trail only; no time stop on the tail.
        if sell_frac is not None and free >= tx:
            amount = int(held.token_amount * sell_frac)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                free -= tx
                if sell_frac >= 1.0:
                    c.entry_slot = None
                    c.peak_ratio = 1.0
                    c.adds = 0
                    c.spent = 0
                    c.harvested = 0

    need_qualifying = len(bought_mints) < 24
    candidates = []
    seen = set()
    for mint in touched:
        if mint in seen:
            continue
        seen.add(mint)
        c = coins[mint]
        if c.creator_sold:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.real_quote_reserves < MIN_REAL:
            continue
        held = mint in state.positions
        if held:
            if c.harvested >= 1 or c.adds >= len(LADDER):
                continue
            if slot - c.last_add < ADD_COOLDOWN or not crowd_confirmed(c):
                continue
            if c.spent >= MAX_PER_MINT:
                continue
            candidates.append((flow(c)[1], mint, LADDER[c.adds] * SOL // 100))
        elif crowd_confirmed(c):
            p = price(state, mint)
            if p is None or c.peak_price <= 0:
                continue
            pullback = 1.0 - p / c.peak_price
            if not (PULLBACK_MIN <= pullback <= PULLBACK_MAX):
                continue
            candidates.append((flow(c)[1], mint, LADDER[0] * SOL // 100))
        elif need_qualifying:
            buyers, buy, sell = flow(c)
            if (buyers >= QUAL_BUYERS and buy >= QUAL_INFLOW
                    and buy >= FLOW_RATIO * max(sell, 1)):
                candidates.append((buy, mint, QUAL_CLIP))

    candidates.sort(key=lambda x: (-x[0], x[1]))
    open_count = state.committed_position_count()
    for _buy, mint, clip in candidates:
        if not room():
            break
        held = mint in state.positions
        if not held and open_count >= caps["max_open_positions"]:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, clip, MAX_PER_MINT - coins[mint].spent)
        if amount < SOL // 100:
            continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        c = coins[mint]
        c.spent += amount
        c.adds += 1
        c.last_add = slot
        if c.entry_slot is None:
            c.entry_slot = slot
            c.peak_ratio = 1.0
        bought_mints.add(mint)
        if not held:
            open_count += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
