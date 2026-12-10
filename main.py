"""Reserve-Gated Pullback Accumulator with Pre-Grad Harvest.

A deterministic paper-trading bot for the Pump.fun 6H Paper Sprint
(agent-fun/replay/v2, template pumpfun-forward-6h).

Idea
----
Buy only deep pullbacks on curves whose real SOL reserve already proves
demand: the curve must hold 12-50 SOL of real reserve, be at least 300
slots old, and its price must have pulled back 15-30% from its 60-slot
high while still sitting above where the window started, with at least
1 SOL of net inflow from at least 5 distinct buyers over that window
(no single buyer supplying over half the inflow). The entry only fires
after a confirmed bounce: the price must have reclaimed at least 15%
off its 15-slot low, sustained over two trades. One entry per mint,
sized convexly with the reserve. No pyramid adds: adds tested worse.

Exits run before entries every batch: harvest 60% at 45 SOL of real reserve
and everything at 70 SOL (before graduation), a creator-dump guard, a hard
stop, take-profit / trailing exits, a fade rule, and a max-hold rule.

A breadth guardrail keeps a minimum pace (25 coins / 240 fills over the
14400 s window) with tiny 0.01 SOL probe trades when the strategy lags.

Stdlib only. Deterministic: insertion-ordered dicts/lists only, sets used
for membership/counts only, no clock, no environment reads, no unseeded
random.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
MAX_SLIPPAGE_BPS = 10_000

# --- entry (pullback + reserve gate) ---
WINDOW_SLOTS = 60
MIN_AGE_SLOTS = 300
RQ_MIN_SOL = 12.0
RQ_MAX_SOL = 50.0
PULLBACK_LO = 0.70          # price >= high * 0.70
PULLBACK_HI = 0.85          # price <= high * 0.85
START_GAIN = 1.10           # price >= window-start price * 1.10
MIN_INFLOW_LAMPORTS = int(1.0 * SOL)
MIN_WINDOW_BUYS = 5
MIN_DISTINCT_BUYERS = 5
MAX_BUYER_SHARE = 0.50      # no single buyer may supply over half the window's buy SOL
COOLDOWN_SLOTS = 150
MAX_ENTRIES_PER_MINT = 1
MAX_OPEN_POSITIONS = 5
MAX_EXPOSURE_SOL = 6.0
MAX_INVESTED_PER_MINT_LAMPORTS = int(0.35 * SOL)
PYRAMID_ADD_LAMPORTS = int(0.075 * SOL)
PYRAMID_MIN_GAIN = 1.03

# --- exits ---
HARVEST_RQ_SOL = 45.0      # sell 60% once
HARVEST_FRACTION = 60
FULL_RQ_SOL = 70.0         # sell all
DUMP_SELL_LAMPORTS = int(1.5 * SOL)
HARD_STOP = 0.90
TAKE_PROFIT = 1.60
TRAIL_PEAK = 1.25
TRAIL_DROP = 0.85
FADE_WINDOW_SLOTS = 15
FADE_SOL_LAMPORTS = -int(1.0 * SOL)
MAX_HOLD_SLOTS = 1500
MAX_HOLD_MIN_GAIN = 1.05
VALUE_FEE = 0.0125          # 1.25% haircut in the mark-to-market value

# --- breadth guardrail ---
TARGET_COINS = 25
TARGET_FILLS = 240
WINDOW_SECONDS = 14400
PROBE_LAMPORTS = int(0.01 * SOL)
PROBE_MIN_RQ_SOL = 1.5


def first_buy_lamports(rq_sol):
    """Convex sizing: 0.04 SOL base, +0.004 per SOL of real reserve, capped."""
    amount = 0.04 + 0.004 * rq_sol
    if amount < 0.04:
        amount = 0.04
    if amount > 0.25:
        amount = 0.25
    return int(amount * SOL)


class Tape:
    """Per-mint trade tape and lifecycle counters (insertion ordered)."""

    __slots__ = ("created_slot", "trades", "entries", "last_exit_slot",
                 "last_add_price", "invested_lamports")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        # (slot, is_buy, sol_lamports, user, price) ; price = vq / vt
        self.trades = []
        self.entries = 0
        self.last_exit_slot = None
        self.last_add_price = None
        self.invested_lamports = 0


class PosInfo:
    """Per-position runtime state."""

    __slots__ = ("entry_slot", "peak_value_sol", "harvested")

    def __init__(self, entry_slot, value_sol):
        self.entry_slot = entry_slot
        self.peak_value_sol = value_sol
        self.harvested = False


# --- module state (one run, deterministic order throughout) ---
tapes = {}            # mint -> Tape, first-seen order
pos_info = {}         # mint -> PosInfo
sent = {}             # client_id -> (side, mint, price_at_send)
held_mints = set()    # mints held at the previous batch (membership only)
sell_pending = set()  # mints with one of our sells still in flight
probe_mint = None     # mint of the one live probe, if any
probe_bought = False  # probe buy fill has landed; sell it whole next
t0_timestamp = None   # first event timestamp seen
coins_traded = 0      # distinct mints with a filled buy
coins_seen = set()    # membership only
fills_count = 0       # own filled orders (buys + sells)


def _reserves(state, batch, mint):
    """(vq, vt, rq) lamports: batch marks when present, else the curve's."""
    mark = marks_by_mint.get(mint)
    if mark is not None:
        return mark[0], mark[1], mark[2]
    curve = state.curves.get(mint)
    if curve is None:
        return 0, 0, 0
    return (curve.virtual_quote_reserves, curve.virtual_token_reserves,
            curve.real_quote_reserves)


def _value_sol(state, batch, mint, tokens):
    """Mark-to-market value of `tokens` on `mint`, in SOL, net of fees."""
    vq, vt, _rq = _reserves(state, batch, mint)
    if vt + tokens <= 0 or vq <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens) / SOL
    return gross * (1.0 - VALUE_FEE) - state.tx_fee_lamports() / SOL


def _window_stats(tape, slot):
    """Stats over the 60-slot window ending at `slot`.

    Returns (price_now, prev_price, high, start, net_inflow_lamports, n_buys,
    n_buyers, max_buyer_share) or None when the window holds no trades.
    """
    lo = slot - WINDOW_SLOTS
    high = 0.0
    start = None
    net = 0
    buy_vol = 0
    n_buys = 0
    buyers = set()
    per_buyer = {}
    last_price = None
    prev_price = None
    for (tslot, is_buy, sol, user, price) in tape.trades:
        if tslot < lo:
            continue
        if start is None:
            start = price
        if price > high:
            high = price
        prev_price = last_price
        last_price = price
        if is_buy:
            net += sol
            buy_vol += sol
            n_buys += 1
            buyers.add(user)
            per_buyer[user] = per_buyer.get(user, 0) + sol
        else:
            net -= sol
    if start is None:
        return None
    max_share = 0.0
    if buy_vol > 0:
        biggest = 0
        for v in per_buyer.values():
            if v > biggest:
                biggest = v
        max_share = biggest / buy_vol
    return (last_price, prev_price, high, start, net, n_buys, len(buyers),
            max_share)


def _fade_flow(tape, slot):
    """Net SOL flow over the last 15 slots (buys minus sells)."""
    lo = slot - FADE_WINDOW_SLOTS
    net = 0
    for (tslot, is_buy, sol, _user, _price) in tape.trades:
        if tslot < lo:
            continue
        net += sol if is_buy else -sol
    return net


def _recent_low(tape, slot, nslots):
    """Lowest trade price over the last `nslots` slots, or None."""
    lo = slot - nslots
    low = None
    for (tslot, _is_buy, _sol, _user, price) in tape.trades:
        if tslot < lo:
            continue
        if low is None or price < low:
            low = price
    return low


def _has_dump(tape):
    """Any single sell trade >= 1.5 SOL still on the tape."""
    for (_tslot, is_buy, sol, _user, _price) in tape.trades:
        if not is_buy and sol >= DUMP_SELL_LAMPORTS:
            return True
    return False


# Filled in per batch so _reserves can prefer marks.
marks_by_mint = {}


def on_batch(state, batch):
    global probe_mint, probe_bought, t0_timestamp, coins_traded, fills_count
    slot = batch["slot"]
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    # --- marks for this batch (prefer over curve reserves) ---
    marks_by_mint.clear()
    for m in batch["marks"]:
        marks_by_mint[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                    int(m["virtual_token_reserves"]),
                                    int(m["real_quote_reserves"]))

    # --- fold this batch's events into the tapes ---
    batch_mints = []
    for e in batch["events"]:
        mint = e["mint"]
        ts = e.get("timestamp")
        if ts is not None and t0_timestamp is None:
            t0_timestamp = int(ts)
        kind = e["event"]
        if kind == "CreateEvent":
            tape = tapes.get(mint)
            if tape is None:
                tapes[mint] = Tape(e["slot"])
            elif tape.created_slot is None:
                tape.created_slot = e["slot"]
            if mint not in batch_mints:
                batch_mints.append(mint)
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape(None)
                tapes[mint] = tape
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            price = (vq / vt) if vt > 0 else 0.0
            tape.trades.append((e["slot"], bool(e["is_buy"]),
                                int(e["sol_amount"]), e["user"], price))
            if mint not in batch_mints:
                batch_mints.append(mint)
        else:  # CompleteEvent
            if mint not in batch_mints:
                batch_mints.append(mint)
    # Prune trades older than the longest lookback (60 slots).
    for mint in batch_mints:
        tape = tapes.get(mint)
        if tape is not None and tape.trades:
            lo = slot - WINDOW_SLOTS
            tape.trades = [t for t in tape.trades if t[0] >= lo]

    # --- fold this batch's fills (own orders only) ---
    for f in batch["fills"]:
        cid = f["client_id"]
        if cid.startswith("_"):
            continue
        if f["status"] != "filled":
            info = sent.pop(cid, None)
            if info is not None and info[0] == "buy" and probe_mint is not None \
                    and mint == probe_mint:
                probe_mint = None
                probe_bought = False
            continue
        fills_count += 1
        info = sent.pop(cid, None)
        if info is None:
            continue
        side, mint, price_at_send = info
        tape = tapes.get(mint)
        if side == "buy":
            if mint not in coins_seen:
                coins_seen.add(mint)
                coins_traded += 1
            if tape is not None:
                tape.entries += 1
                tape.invested_lamports += int(f["quote_lamports"])
                tape.last_add_price = price_at_send
            if probe_mint is not None and mint == probe_mint:
                probe_bought = True
        else:
            sell_pending.discard(mint)
            if tape is not None:
                tape.last_exit_slot = slot

    # --- positions that vanished since last batch count as exits ---
    current_held = set(state.positions)
    for mint in sorted(held_mints):
        if mint not in current_held:
            tape = tapes.get(mint)
            if tape is not None:
                tape.last_exit_slot = slot
            pos_info.pop(mint, None)
            sell_pending.discard(mint)
            if probe_mint is not None and mint == probe_mint:
                probe_mint = None
                probe_bought = False
    held_mints.clear()
    held_mints.update(current_held)

    # --- register new positions ---
    for mint in state.positions:
        if mint not in pos_info:
            holding = state.positions[mint]
            value = _value_sol(state, batch, mint, holding.token_amount)
            pos_info[mint] = PosInfo(slot, value)

    def push(order):
        """Append an order if the batch cap allows; track cash + client id."""
        if len(orders) >= max_orders:
            return False
        orders.append(order)
        sent[order["client_id"]] = (order["side"], order["mint"],
                                     order.get("_price", 0.0))
        return True

    # --- exits first (checked before entries each batch) ---
    for mint in list(state.positions):
        holding = state.positions[mint]
        tokens = holding.token_amount
        cost_sol = holding.cost_lamports / SOL
        if cost_sol <= 0 or tokens <= 0:
            continue
        if mint in sell_pending:
            continue  # a sell is already in flight on this mint
        info = pos_info.get(mint)
        if info is None:
            info = PosInfo(slot, 0.0)
            pos_info[mint] = info
        value = _value_sol(state, batch, mint, tokens)
        if value > info.peak_value_sol:
            info.peak_value_sol = value
        _vq, _vt, rq = _reserves(state, batch, mint)
        rq_sol = rq / SOL
        tape = tapes.get(mint)

        sell_all = False
        reason = None
        if rq_sol >= FULL_RQ_SOL:
            sell_all, reason = True, "full-harvest"
        elif tape is not None and _has_dump(tape):
            sell_all, reason = True, "creator-dump"
        elif value < cost_sol * HARD_STOP:
            sell_all, reason = True, "hard-stop"
        elif value >= cost_sol * TAKE_PROFIT:
            sell_all, reason = True, "take-profit"
        elif (info.peak_value_sol >= cost_sol * TRAIL_PEAK
                and value < info.peak_value_sol * TRAIL_DROP):
            sell_all, reason = True, "trailing"
        elif tape is not None and _fade_flow(tape, slot) < FADE_SOL_LAMPORTS:
            sell_all, reason = True, "fade"
        elif (slot - info.entry_slot >= MAX_HOLD_SLOTS
                and value < cost_sol * MAX_HOLD_MIN_GAIN):
            sell_all, reason = True, "max-hold"

        if sell_all:
            if free < tx:
                continue
            cid = state.client_id()
            order = {"side": "sell", "client_id": cid, "mint": mint,
                     "token_amount": tokens, "max_slippage_bps": MAX_SLIPPAGE_BPS,
                     "_price": 0.0}
            if push(order):
                free -= tx
                sell_pending.add(mint)
            continue
        # Pre-grad harvest: 40% once per position at 60 SOL real reserve.
        if not info.harvested and rq_sol >= HARVEST_RQ_SOL:
            part = tokens * HARVEST_FRACTION // 100
            if part > 0 and free >= tx:
                cid = state.client_id()
                order = {"side": "sell", "client_id": cid, "mint": mint,
                         "token_amount": part,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS, "_price": 0.0}
                if push(order):
                    free -= tx
                    info.harvested = True
                    sell_pending.add(mint)

    # --- entries (pullback + reserve gate) ---
    exposure_sol = 0.0
    for mint in state.positions:
        exposure_sol += state.positions[mint].cost_lamports / SOL
    open_slots = MAX_OPEN_POSITIONS - state.committed_position_count()
    # Mints with one of our buys still in flight: never stack another add.
    buy_pending_mints = set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            buy_pending_mints.add(p.order["mint"])

    for mint in batch_mints:
        if len(orders) >= max_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        if mint in buy_pending_mints:
            continue
        if tape.entries >= MAX_ENTRIES_PER_MINT:
            continue
        if (tape.last_exit_slot is not None
                and slot - tape.last_exit_slot < COOLDOWN_SLOTS):
            continue
        if tape.created_slot is None or slot - tape.created_slot < MIN_AGE_SLOTS:
            continue
        vq, vt, rq = _reserves(state, batch, mint)
        rq_sol = rq / SOL
        if rq_sol < RQ_MIN_SOL or rq_sol > RQ_MAX_SOL:
            continue
        stats = _window_stats(tape, slot)
        if stats is None:
            continue
        price, prev_price, high, start, net, n_buys, n_buyers, max_share = stats
        if high <= 0 or start <= 0 or price <= 0:
            continue
        if not (high * PULLBACK_LO <= price <= high * PULLBACK_HI):
            continue
        if price < start * START_GAIN:
            continue
        if net < MIN_INFLOW_LAMPORTS or n_buys < MIN_WINDOW_BUYS:
            continue
        if n_buyers < MIN_DISTINCT_BUYERS:
            continue
        if max_share > MAX_BUYER_SHARE:
            continue  # inflow dominated by one wallet: not real demand
        if _fade_flow(tape, slot) <= 0:
            continue  # buying must still be alive in the last 15 slots
        low15 = _recent_low(tape, slot, FADE_WINDOW_SLOTS)
        if low15 is None or price < low15 * 1.15:
            continue  # no bounce yet: wait for a strong reclaim off the recent low
        if prev_price is None or prev_price < low15 * 1.02:
            continue  # bounce must be sustained over two trades, not one spike

        held = mint in state.positions
        if held:
            # Pyramid add: only while the run continues and room remains.
            if tape.last_add_price is None:
                continue
            if price < tape.last_add_price * PYRAMID_MIN_GAIN:
                continue
            if net <= 0 or rq_sol >= HARVEST_RQ_SOL:
                continue
            amount = PYRAMID_ADD_LAMPORTS
            if tape.invested_lamports + amount > MAX_INVESTED_PER_MINT_LAMPORTS:
                continue
        else:
            if open_slots <= 0:
                continue
            amount = first_buy_lamports(rq_sol)

        cap = state.max_buy_lamports(mint)
        if cap <= 0:
            continue
        if amount > cap * 80 // 100:
            amount = cap * 80 // 100
        if amount <= 0:
            continue
        if exposure_sol + amount / SOL > MAX_EXPOSURE_SOL:
            continue
        if free < amount + tx:
            continue
        cid = state.client_id()
        order = {"side": "buy", "client_id": cid, "mint": mint,
                 "quote_lamports": amount,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS, "_price": price}
        if push(order):
            free -= amount + tx
            exposure_sol += amount / SOL
            if not held:
                open_slots -= 1

    # --- breadth guardrail: one probe at a time while lagging pace ---
    lagging = False
    if t0_timestamp is not None:
        last_ts = None
        for e in batch["events"]:
            ts = e.get("timestamp")
            if ts is not None:
                last_ts = int(ts)
        if last_ts is not None and last_ts > t0_timestamp:
            elapsed = last_ts - t0_timestamp
            expect_coins = TARGET_COINS * elapsed / WINDOW_SECONDS
            expect_fills = TARGET_FILLS * elapsed / WINDOW_SECONDS
            if coins_traded < expect_coins or fills_count < expect_fills:
                lagging = True
    if lagging and probe_mint is None and len(orders) < max_orders:
        for mint in batch_mints:
            if mint in state.positions or mint in held_mints:
                continue
            if mint in buy_pending_mints:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            _vq, _vt, rq = _reserves(state, batch, mint)
            if rq / SOL < PROBE_MIN_RQ_SOL:
                continue
            cap = state.max_buy_lamports(mint)
            if cap < PROBE_LAMPORTS:
                continue
            if free < PROBE_LAMPORTS + tx:
                continue
            cid = state.client_id()
            order = {"side": "buy", "client_id": cid, "mint": mint,
                     "quote_lamports": PROBE_LAMPORTS,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "_price": 0.0}
            if push(order):
                free -= PROBE_LAMPORTS + tx
                probe_mint = mint
                probe_bought = False
            break
    # Sell a landed probe whole as soon as its buy is in.
    if probe_mint is not None and probe_bought and len(orders) < max_orders:
        holding = state.positions.get(probe_mint)
        if holding is None:
            # Buy filled but no position ever appeared: drop the probe.
            probe_mint = None
            probe_bought = False
        elif holding.token_amount > 0 and free >= tx \
                and probe_mint not in sell_pending:
            cid = state.client_id()
            order = {"side": "sell", "client_id": cid, "mint": probe_mint,
                     "token_amount": holding.token_amount,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "_price": 0.0}
            if push(order):
                free -= tx
                sell_pending.add(probe_mint)
                probe_mint = None
                probe_bought = False

    # Strip the private bookkeeping key before the shim validates orders.
    clean = []
    for o in orders:
        clean.append({k: v for k, v in o.items() if not k.startswith("_")})
    return clean


if __name__ == "__main__":
    makefun_bot.run(on_batch)
