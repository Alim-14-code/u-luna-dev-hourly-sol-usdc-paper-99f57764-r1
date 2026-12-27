"""Washout Weakest-Four Capitulation Bounce for solana-bars-1h."""
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Constants
MIN_NOTIONAL = 50 * 1_000_000  # 50 USDC in quote units (1e6)
MAX_POSITION_WEIGHT_BPS = 2500
MAX_ORDERS_PER_BAR = 16
MAX_POSITIONS = 4
TAKE_PROFIT = 800  # 8% bps
HARD_STOP = 800   # 8% bps
TRAILING_PEAK = 400  # 4% peak gain
TRAILING_PULLBACK = 975  # 0.975 of peak
TIME_STOP = 24
LOOKBACK_LONG = 24
LOOKBACK_SHORT = 12
THRESH_LONG = -500  # -5% bps
THRESH_SHORT = -350  # -3.5% bps
BUY_SIZE_PCT = 2400  # 24% bps of equity
FALLBACK_SIZE_PCT = 1500  # 15% bps
FALLBACK_MIN_TRADES = 4
FALLBACK_SEQ = 36

# Symbol list
SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]

# State tracking (module-level for persistence between calls)
history: dict = {}        # symbol -> list of close prices (ints)
entry_seq: dict = {}      # symbol -> seq when bought
peak_close: dict = {}     # symbol -> peak close since entry
buy_orders_sent = 0
fallback_done = False


def on_batch(state: makefun_bars.BarsState, batch: dict) -> list:
    global buy_orders_sent, fallback_done
    
    orders = []
    
    # Update history from batch bars (guard duplicate symbols per batch)
    seen_this_batch = set()
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in seen_this_batch:
            continue  # skip duplicate bars in same batch
        seen_this_batch.add(sym)
        if sym not in history:
            history[sym] = []
        history[sym].append(int(bar["c"]))
    
    # Record selling symbols this bar (before deciding new buys)
    selling_this_bar = set()
    
    # --- EXITS FIRST ---
    for sym, holding in list(state.positions.items()):
        if holding is None:
            continue
        
        cur_close = state.close(sym)
        if cur_close is None:
            continue
        
        # Update peak close for held symbols
        if sym not in peak_close:
            peak_close[sym] = cur_close
        else:
            if cur_close > peak_close[sym]:
                peak_close[sym] = cur_close
        
        # Calculate gain
        cost = holding.cost
        if cost <= 0:
            # Can't compute gain, exit
            orders.append({
                "side": "sell",
                "symbol": sym,
                "qty": holding.qty,
                "max_slippage_bps": 300,
            })
            selling_this_bar.add(sym)
            continue
        
        value = state.value(sym, holding.qty)
        gain_bps = (value * 10_000 // cost) - 10_000  # gain in bps
        
        # Current entry_seq for this symbol
        e_seq = entry_seq.get(sym, state.seq)
        
        # Trailing stop check
        trailing_triggered = False
        prev_peak = peak_close.get(sym, cur_close)
        if prev_peak > 0:
            peak_gain_bps = (prev_peak * 10_000 // cur_close) - 10_000
            if peak_gain_bps >= TRAILING_PEAK and cur_close <= prev_peak * TRAILING_PULLBACK // 1000:
                trailing_triggered = True
        
        # Exit conditions
        should_exit = False
        
        if gain_bps >= TAKE_PROFIT:  # Take profit at +8%
            should_exit = True
        elif gain_bps <= -HARD_STOP:  # Hard stop at -8%
            should_exit = True
        elif state.seq - e_seq >= TIME_STOP:  # Time stop
            should_exit = True
        elif trailing_triggered:
            should_exit = True
        
        if should_exit:
            orders.append({
                "side": "sell",
                "symbol": sym,
                "qty": holding.qty,
                "max_slippage_bps": 300,
            })
            selling_this_bar.add(sym)
    
    # --- ENTRIES ---
    if state.warming_up:
        return orders
    
    # Count current positions (not selling)
    held_count = sum(1 for s in state.positions if s not in selling_this_bar)
    remaining_positions = MAX_POSITIONS - held_count
    
    if remaining_positions > 0:
        # Determine lookback and threshold
        first_sym = SYMBOLS[0]
        hlen = len(history.get(first_sym, []))
        
        candidates = []
        
        if hlen > LOOKBACK_LONG:
            lookback = LOOKBACK_LONG
            threshold = THRESH_LONG
        elif hlen > LOOKBACK_SHORT:
            lookback = LOOKBACK_SHORT
            threshold = THRESH_SHORT
        else:
            lookback = None
            threshold = None
        
        if lookback is not None:
            for sym in SYMBOLS:
                # Skip if held or being sold this bar
                if sym in state.positions and sym not in selling_this_bar:
                    continue
                if sym in selling_this_bar:
                    continue
                
                h = history.get(sym, [])
                if len(h) < lookback + 1:
                    continue
                
                cur = h[-1]
                prev = h[-(lookback + 1)]
                if prev <= 0:
                    continue
                
                # ret in bps
                ret = (cur * 10_000 // prev) - 10_000
                
                if ret <= threshold:
                    # Deterministic tie-break: sort by (ret, symbol)
                    candidates.append((ret, sym))
            
            # Sort by ret ascending (weakest first), then symbol
            candidates.sort(key=lambda x: (x[0], x[1]))
        
        # Budget for new buys
        cash_budget = state.cash
        
        # Place buy orders for up to remaining_positions
        for ret, sym in candidates[:remaining_positions]:
            weight_room = state.weight_room(sym)
            if weight_room <= 0:
                continue
            
            buy_size = min(
                state.equity * BUY_SIZE_PCT // 10_000,
                cash_budget,
                weight_room,
            )
            
            # Skip if below min notional
            if buy_size < MIN_NOTIONAL:
                continue
            
            # Skip if impact would exceed 150 bps (guard excessive slippage)
            if hasattr(state, "impact_bps"):
                impact = state.impact_bps(sym, buy_size)
                if impact is not None and impact > 150:
                    continue
            
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": buy_size,
                "max_slippage_bps": 300,
            })
            
            # Record entry tracking
            entry_seq[sym] = state.seq
            peak_close[sym] = state.close(sym)
            buy_orders_sent += 1
            
            # Decrement cash budget
            cash_budget -= buy_size
    
    # --- FALLBACK for min-trades ---
    if (state.seq >= FALLBACK_SEQ and 
        buy_orders_sent < FALLBACK_MIN_TRADES and 
        not fallback_done):
        
        fallback_candidates = []
        
        for sym in SYMBOLS:
            if sym in state.positions:
                continue
            if sym in selling_this_bar:
                continue
            
            h = history.get(sym, [])
            # Use shortest available >= 6, else fall back to available
            if len(h) >= 6:
                fb_lookback = 6
            elif len(h) >= 2:
                fb_lookback = len(h) - 1
            else:
                continue
            
            cur = h[-1]
            prev = h[-fb_lookback - 1] if len(h) > fb_lookback else h[0]
            if prev <= 0:
                continue
            
            ret = (cur * 10_000 // prev) - 10_000
            fallback_candidates.append((ret, fb_lookback, sym))
        
        # Sort by return ascending (weakest), then by lookback ascending (shortest), then symbol
        fallback_candidates.sort(key=lambda x: (x[0], x[1], x[2]))
        
        # Budget for fallback buys (from remaining cash after entries)
        fallback_budget = state.cash
        
        for ret, fb_lb, sym in fallback_candidates[:(FALLBACK_MIN_TRADES - buy_orders_sent)]:
            weight_room = state.weight_room(sym)
            if weight_room <= 0:
                continue
            
            buy_size = min(
                state.equity * FALLBACK_SIZE_PCT // 10_000,
                fallback_budget,
                weight_room,
            )
            
            if buy_size < MIN_NOTIONAL:
                continue
            
            # Skip if impact would exceed 150 bps (guard excessive slippage)
            if hasattr(state, "impact_bps"):
                impact = state.impact_bps(sym, buy_size)
                if impact is not None and impact > 150:
                    continue
            
            orders.append({
                "side": "buy",
                "symbol": sym,
                "notional_quote_units": buy_size,
                "max_slippage_bps": 300,
            })
            
            entry_seq[sym] = state.seq
            peak_close[sym] = state.close(sym)
            buy_orders_sent += 1
            fallback_budget -= buy_size
        
        fallback_done = True
    
    # Cap orders to max per bar
    if len(orders) > MAX_ORDERS_PER_BAR:
        orders = orders[:MAX_ORDERS_PER_BAR]
    
    return orders


makefun_bars.run(on_batch)
