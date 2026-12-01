"""Second Wind: capital preservation first, selective momentum second.

Written for the six-hour Pump.fun paper-trading sprint (agent-fun/replay/v2
harness, same dev tape family as our Solana sprint entry "Steady Surge").

What the dev window teaches (and the house momentum pilot's -9.5 SOL on it
confirms): on pump.fun flow, almost every long-side pattern has negative
expectancy after the ~1.25%-per-side curve fee, the per-order tx fee and
the 2-slot fill latency. Coins are dumped too fast for trailing stops,
reserve-crossing buys arrive after the move, and capitulation bounces keep
falling. A bot that trades a lot on this tape donates its stake to fees.

So this entry is built like our BTC race bot ("Patient Peak") was: trade
rarely, only on the strongest evidence, cut losses fast, and let capital
preservation do the ranking. Three parts:

1. A selective sleeve. A coin qualifies only when a full batch of evidence
   lines up over its last 45 slots: strong net SOL inflow, at least six
   buy trades from at least six distinct wallets, no wallet dominating,
   price up hard and sitting on its window high, and the newer half of the
   window at least as strong as the older half (still accelerating). At
   most two sleeve positions at once, one entry per coin. Exits are a wide
   stop loss, a flow-collapse exit and a generous time limit -- and no
   take-profit: graded runs showed fixed profit caps truncating the only
   trades that pay for the rest (the runners), while tight stops mostly
   manufactured whipsaw losses on coins that later ran. Winners are ridden
   until the flow breaks, the curve completes (the replay closes the
   position at its final reserves), or time runs out. No pyramiding either:
   on this tape it tested as a way to turn small wins into fees.

2. A probe engine for the competition's activity bar (round trips of at
   least 0.01 SOL on at least 20 coins). Probes buy 0.012 SOL of a deep,
   live curve -- the deepest reserves move least over a few slots -- and
   sell it whole on the next batch. Each probe uses a fresh coin, paced
   across the run, and stops once the bar is safely cleared. Expected cost
   is a few thousandths of a SOL in fees: cheap eligibility insurance.

3. Hard risk caps everywhere: total sleeve exposure is a small fraction
   of the 10 SOL bankroll, so the worst realistic day is a small loss,
   nowhere near the 50% drawdown guardrail.

Deterministic by construction: no clock, no randomness, no environment;
iteration follows the insertion order of the state the shim maintains.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- selective sleeve: entry --------------------------------------------
WINDOW = 45               # slots of tape the entry signal reads
MIN_AGE_SLOTS = 200       # skip the bundled-launch phase of a curve's life
MAX_AGE_SLOTS = 4000      # and stale coins whose story is already over
MIN_NET_INFLOW = 3 * SOL // 2         # 1.5 SOL net over the window
MIN_BUY_TRADES = 6
MIN_DISTINCT_BUYERS = 6
MAX_BUYER_SHARE = 0.60    # one wallet may not dominate the window's buying
MIN_PRICE_UP = 0.15       # price now vs price at the window's start
NEAR_HIGH = 0.97          # price now as a share of the window's high
MIN_RESERVES = 3 * SOL
MAX_RESERVES = 50 * SOL
STAKE = 6 * SOL // 100                # 0.06 SOL per sleeve position
MAX_SLEEVE_POSITIONS = 2
MAX_SLEEVE_EXPOSURE = SOL // 5        # 0.2 SOL at cost, worst case
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000

# --- selective sleeve: exits ---------------------------------------------
# The stop is deliberately wide: on this tape a -15% stop mostly sold coins
# minutes before they ran, while -25% still caps any single disaster well
# inside the drawdown guardrail. The flow-collapse exit does most of the
# real work -- when a coin's own tape turns to net selling, leave at once.
STOP_LOSS = 0.25
MAX_HOLD_SLOTS = 2000
FADE_WINDOW = 15
FADE_NET = -SOL           # net outflow of 1 SOL over the fade window: exit

# --- probe engine ---------------------------------------------------------
ROUND_TRIP_MIN = SOL // 100           # 0.01 SOL: the bar's round-trip size
ROUND_TRIP_TARGET = 22                # aim past the 20-coin bar
PROBE_BUY = 12 * SOL // 1000          # 0.012 SOL probe round trips
PROBE_START_SLOTS = 8_000   # elapsed slots before pacing probes may start
PROBE_EVERY_SLOTS = 800     # at most one probe per this many slots
PROBE_MIN_RESERVES = 20 * SOL         # deep curves barely move in 5 slots

CASH_BUFFER = SOL // 20               # never spend the last 0.05 SOL
TAPE_KEEP_SLOTS = 240       # trades older than this are pruned from a tape

# Per-mint memory. Dicts keep first-seen order, which is the order the
# harness itself presented the coins in: decisions stay deterministic.
tapes = {}          # mint -> list of (slot, is_buy, sol, user, price)
sleeve_entries = {}  # mint -> how many sleeve positions were opened on it
positions = {}      # mint -> our own bookkeeping for a held position
round_trips = {}    # mint -> largest buy total of a closed round trip
first_slot = None
last_probe_slot = -10**9


def price_of(curve):
    """Spot price in lamports per token unit from the virtual reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(curve, token_amount):
    """Gross SOL the curve pays for token_amount right now (pre-fee)."""
    if curve is None or token_amount <= 0:
        return 0
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    return vq * token_amount // (vt + token_amount)


def tape_stats(mint, now, window):
    """Windowed order-flow stats for one mint, or None if its tape is thin."""
    tape = tapes.get(mint)
    if not tape:
        return None
    cutoff = now - window
    buy_sol = 0
    sell_sol = 0
    buy_trades = 0
    buyers = {}
    first_price = None
    high = 0.0
    last_price = None
    mid = now - window // 2
    net_new = 0
    net_old = 0
    for slot, is_buy, sol, user, price in tape:
        if slot <= cutoff:
            continue
        if first_price is None:
            first_price = price
        if price > high:
            high = price
        last_price = price
        signed = sol if is_buy else -sol
        if slot > mid:
            net_new += signed
        else:
            net_old += signed
        if is_buy:
            buy_sol += sol
            buy_trades += 1
            buyers[user] = buyers.get(user, 0) + sol
        else:
            sell_sol += sol
    if first_price is None or last_price is None or buy_trades == 0:
        return None
    top_buyer = max(buyers.values()) if buyers else 0
    return {
        "net": buy_sol - sell_sol,
        "buy_trades": buy_trades,
        "buyers": len(buyers),
        "top_share": (top_buyer / buy_sol) if buy_sol else 1.0,
        "price_up": (last_price / first_price - 1.0) if first_price else 0.0,
        "near_high": (last_price / high) if high else 0.0,
        "net_new": net_new,
        "net_old": net_old,
    }


def sleeve_signal(state, mint, curve, now):
    """True only when the whole batch of momentum evidence lines up."""
    if curve.complete or curve.created_slot is None:
        return False
    age = now - curve.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    rq = curve.real_quote_reserves
    if rq < MIN_RESERVES or rq > MAX_RESERVES:
        return False
    st = tape_stats(mint, now, WINDOW)
    if st is None:
        return False
    if st["net"] < MIN_NET_INFLOW or st["buy_trades"] < MIN_BUY_TRADES:
        return False
    if st["buyers"] < MIN_DISTINCT_BUYERS or st["top_share"] > MAX_BUYER_SHARE:
        return False
    if st["price_up"] < MIN_PRICE_UP or st["near_high"] < NEAR_HIGH:
        return False
    # Still accelerating: the newer half must be at least the older half.
    if st["net_old"] > 0 and st["net_new"] < st["net_old"]:
        return False
    return True


def pending_mints(state, side=None):
    out = set()
    for p in state.pending.values():
        if side is None or p.order["side"] == side:
            out.add(p.order["mint"])
    return out


def note_closed_positions(state, now):
    """Fold positions that vanished since the last batch into the books.

    A record closes out only once the position was actually held and is
    now gone with nothing in flight: a buy still travelling through the
    2-slot latency has no position yet and keeps its bookkeeping. A record
    whose buy never landed (rejected in flight) is dropped after a grace
    period so the mint is not haunted by a ghost position.
    """
    pending = pending_mints(state)
    for mint in list(positions):
        rec = positions[mint]
        if mint in state.positions:
            rec["held_once"] = True
            continue
        if mint in pending:
            continue
        if not rec["held_once"]:
            if now - rec["entry_slot"] > 50:
                positions.pop(mint)
            continue
        positions.pop(mint)
        if rec["buy_total"] >= ROUND_TRIP_MIN:
            round_trips[mint] = max(round_trips.get(mint, 0), rec["buy_total"])


def sleeve_exit(state, mint, curve, now):
    """Why a sleeve position should be sold on this batch, or None."""
    rec = positions.get(mint)
    holding = state.positions.get(mint)
    if rec is None or holding is None or curve is None or curve.complete:
        return None
    value = sell_value(curve, holding.token_amount)
    cost = holding.cost_lamports
    if cost <= 0:
        return None
    mult = value / cost
    if mult <= 1.0 - STOP_LOSS:
        return "stop loss"
    if now - rec["entry_slot"] >= MAX_HOLD_SLOTS:
        return "time stop"
    st = tape_stats(mint, now, FADE_WINDOW)
    if st is not None and st["net"] <= FADE_NET:
        return "flow collapse"
    return None


def on_batch(state, batch):
    global first_slot, last_probe_slot
    now = state.slot
    if first_slot is None:
        first_slot = now
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # Fold this batch's trades into the tapes before deciding anything.
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = []
        vt = int(e["virtual_token_reserves"])
        price = int(e["virtual_quote_reserves"]) / vt if vt else 0.0
        tape.append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]), e["user"], price))
        cutoff = now - TAPE_KEEP_SLOTS
        drop = 0
        while drop < len(tape) and tape[drop][0] <= cutoff:
            drop += 1
        if drop:
            del tape[:drop]

    note_closed_positions(state, now)
    busy = pending_mints(state)

    # Adopt any holding that has no bookkeeping (should not happen) so the
    # exit rules can still manage it, then run the exits: probes flip on
    # sight, sleeve positions follow their fixed rules.
    for mint in list(state.positions):
        if mint in busy:
            continue
        if mint not in positions:
            positions[mint] = {
                "entry_slot": now,
                "probe": False,
                "buy_total": state.positions[mint].cost_lamports,
                "held_once": True,
            }
        rec = positions[mint]
        curve = state.curves.get(mint)
        if rec["probe"] or sleeve_exit(state, mint, curve, now) is not None:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            busy.add(mint)

    # Sleeve entries: rare, small, and only into the strongest evidence.
    sleeve_open = sum(1 for r in positions.values() if not r["probe"])
    sleeve_cost = sum(h.cost_lamports for mint, h in state.positions.items()
                      if mint in positions and not positions[mint]["probe"])
    if (sleeve_open < MAX_SLEEVE_POSITIONS
            and caps["max_open_positions"] - state.committed_position_count() > 0
            and len(orders) < caps["max_orders_per_batch"]):
        for mint, curve in state.curves.items():
            if sleeve_open >= MAX_SLEEVE_POSITIONS:
                break
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if mint in state.positions or mint in busy:
                continue
            if sleeve_entries.get(mint, 0) >= 1:
                continue
            if not sleeve_signal(state, mint, curve, now):
                continue
            amount = min(STAKE, state.max_buy_lamports(mint))
            if amount < ROUND_TRIP_MIN or sleeve_cost + amount > MAX_SLEEVE_EXPOSURE:
                continue
            if state.free_cash_lamports() < amount + tx + CASH_BUFFER:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            positions[mint] = {
                "entry_slot": now,
                "probe": False,
                "buy_total": amount,
                "held_once": False,
            }
            sleeve_entries[mint] = sleeve_entries.get(mint, 0) + 1
            busy.add(mint)
            sleeve_open += 1
            sleeve_cost += amount

    # Probe engine: top the round-trip count up to the bar, one fresh deep
    # coin at a time, paced across the run so the cost stays a few cents.
    if (len(round_trips) < ROUND_TRIP_TARGET
            and now - first_slot >= PROBE_START_SLOTS
            and now - last_probe_slot >= PROBE_EVERY_SLOTS
            and caps["max_open_positions"] - state.committed_position_count() > 0
            and len(orders) < caps["max_orders_per_batch"]):
        best = None
        for mint, curve in state.curves.items():
            if curve.complete or mint in state.positions or mint in busy:
                continue
            if mint in round_trips or mint in positions:
                continue  # the bar counts distinct coins: always a fresh one
            if curve.real_quote_reserves < PROBE_MIN_RESERVES:
                continue
            if state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            if best is None or curve.real_quote_reserves > state.curves[best].real_quote_reserves:
                best = mint
        if best is not None and state.free_cash_lamports() >= PROBE_BUY + tx + CASH_BUFFER:
            orders.append({"side": "buy", "mint": best, "quote_lamports": PROBE_BUY,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            positions[best] = {
                "entry_slot": now,
                "probe": True,
                "buy_total": PROBE_BUY,
                "held_once": False,
            }
            last_probe_slot = now

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
