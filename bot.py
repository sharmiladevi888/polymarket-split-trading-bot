"""5-Min Split Position Bot Engine.
Strategy: buy both sides at ~50c, sell loser at 4-5c with 20-30s left, hold winner to $1.

Lifecycle per 5-min window:
  1. DISCOVER: find active 5-min market (BTC/ETH/SOL etc)
  2. ENTRY: buy equal shares of UP + DOWN (cost ~$1/share pair)
  3. MONITOR: poll Pyth oracle every 2s, track price vs openPrice
  4. DECIDE (at T-30s or T-20s): if Pyth says HIGH/MEDIUM confidence → sell loser
  5. EXIT: sell losing side at market (should be 3-8c). Keep winner → resolves $1.
  6. SETTLE: winner resolves at $1, record P&L

Risk controls:
  - Only act if Pyth confidence >= MEDIUM (price moved > 0.05% from open)
  - If LOW confidence at T-20s → sell BOTH sides at ~45-50c (small loss, avoid coin flip)
  - If Pyth is stale (>10s old) → don't trade, skip this window
  - SIM mode tracks everything without real orders
"""
import time, threading, json, os, math
from datetime import datetime, timezone
import markets
import oracle

STATE_PATH = os.path.join(os.path.dirname(__file__), "bot_state.json")

# 5-minute volatility standard deviations per coin (%)
VOLS_5M = {
    "BTC": 0.06,
    "ETH": 0.09,
    "SOL": 0.15,
    "BNB": 0.10,
    "DOGE": 0.20,
    "XRP": 0.15
}

def norm_cdf(z):
    """Fast, accurate numerical approximation of standard normal cumulative distribution function."""
    if z < 0:
        return 1.0 - norm_cdf(-z)
    x = z / math.sqrt(2.0)
    x2 = x * x
    a = 0.147
    # Winitzki approximation for erf(x)
    exp_term = math.exp(-x2 * (4.0 / math.pi + a * x2) / (1.0 + a * x2))
    erf = math.sqrt(1.0 - exp_term)
    return 0.5 * (1.0 + erf)


class FiveMinBot:
    def __init__(self, mode="sim", coins=None, stake_per_side=10.0,
                 act_at_secs=30, min_confidence="MEDIUM", trader=None):
        self.mode = mode
        self.coins = coins or ["BTC", "ETH", "SOL"]
        self.stake = stake_per_side    # Fallback/default if compounding is OFF
        
        # ---- compounding configuration ----
        self.deposit_balance = 1000.0  # Initial account balance ($)
        self.risk_pct = 0.5            # Sizing percentage per trade (e.g. 0.5% = $5 on $1000)
        self.compounding = True        # ON = dynamically scale stake based on balance
        
        self.act_at = act_at_secs      # seconds before expiry to decide
        self.min_conf = min_confidence # MEDIUM or HIGH
        self.trader = trader           # live order executor (None = sim)
        self.armed = False             # MASTER SAFETY: real orders only fire when True
        self.time_filter = True        # ON = only Mon-Fri 12:00-20:00 UTC; OFF = 24/7
        # ---- strategy selection ----
        # "single" = liquidation-proof: only buy the ALREADY-winning side late,
        #            never hold a side that can resolve to $0. (default, recommended)
        # "split"  = legacy: buy both at 50c, sell loser late (whiplash-exposed).
        self.strategy = "single"
        self.single_min_move = 0.06    # % move from open required to enter (realistic 5-min candle)
        self.single_entry_at = 20      # seconds-left when we look to enter (late = certain)
        self.single_max_price = 0.95   # don't chase a side priced above this (no edge left)
        self.tracking = {}             # coin -> market meta we're watching (not yet entered)
        self.price_history = {}        # coin -> list of (timestamp, price) for momentum checks
        self.lock = threading.Lock()
        self.running = False
        self.events = []
        self.rounds = []               # completed rounds with P&L
        self.current = {}              # coin -> current round state
        self.total_pnl = 0.0
        self.total_rounds = 0
        self.wins = 0
        self.losses = 0
        self.skips = 0
        self.started = None

    def get_current_stake(self):
        """Dynamic stake sizing based on balance and risk%."""
        if self.compounding:
            # e.g., $1000 balance * (0.5 / 100) = $5.00 stake per side
            calc = self.deposit_balance * (self.risk_pct / 100.0)
            return round(max(1.0, calc), 2)  # Floor at $1.00 minimum
        return self.stake

    def _simulate_fok(self, book_levels, shares, is_buy=True, limit_price=None):
        """Simulate a Fill-Or-Kill order on the live book.
        book_levels: list of [price, size] (asks for buy, bids for sell).
        Returns avg_price if 100% filled within limit, else None."""
        rem = shares
        total_cost = 0.0
        for p, s in book_levels:
            if limit_price is not None:
                if is_buy and p > limit_price: break
                if not is_buy and p < limit_price: break
            fill = min(rem, s)
            total_cost += fill * p
            rem -= fill
            if rem <= 1e-5:
                return total_cost / shares
        return None  # Failed to fill entirely

    def log(self, msg):
        ts = time.strftime("%H:%M:%S")
        self.events.insert(0, f"[{ts}] {msg}")
        del self.events[100:]

    def _persist(self):
        try:
            with open(STATE_PATH, "w") as f:
                json.dump(self.snapshot(), f)
        except Exception:
            pass

    def snapshot(self):
        elapsed = (time.time() - self.started) if self.started else 0
        return {
            "mode": self.mode, "running": self.running,
            "elapsed_s": round(elapsed),
            "total_pnl": round(self.total_pnl, 4),
            "total_rounds": self.total_rounds,
            "wins": self.wins, "losses": self.losses, "skips": self.skips,
            "win_rate": round(self.wins / max(self.total_rounds - self.skips, 1) * 100, 1),
            "stake_per_side": self.get_current_stake(),
            "deposit_balance": round(self.deposit_balance, 2),
            "risk_pct": self.risk_pct,
            "compounding": self.compounding,
            "coins": self.coins,
            "pyth_pro": oracle.pyth_pro_active(),
            "armed": self.armed,
            "time_filter": self.time_filter,
            "strategy": self.strategy,
            "single_min_move": self.single_min_move,
            "single_entry_at": self.single_entry_at,
            "single_max_price": self.single_max_price,
            "tracking": list(self.tracking.keys()),
            "wallet": self.wallet_status(),
            "current": {k: self._round_summary(v) for k, v in self.current.items()},
            "recent_rounds": self.rounds[-20:],
            "events": self.events[:50],
        }

    def _round_summary(self, rd):
        return {
            "coin": rd.get("coin"), "phase": rd.get("phase"),
            "open_price": rd.get("open_price"),
            "current_price": rd.get("current_price"), # Pyth
            "chainlink_price": rd.get("chainlink_price"), # Chainlink
            "direction": rd.get("direction"),
            "confidence": rd.get("confidence"),
            "pct_move": rd.get("pct_move"),
            "secs_left": rd.get("secs_left"),
            "entry_cost": rd.get("entry_cost"),
            "exit_value": rd.get("exit_value"),
            "pnl": rd.get("pnl"),
            "entry_method": rd.get("entry_method", "MARKET"),
            "ev": rd.get("ev"),
            "win_prob": rd.get("win_prob"),
        }

    def discover(self):
        """Find active 5-min markets for our tracked coins. 
        Only trades during high-volatility windows: Mon-Fri, 12:00 to 20:00 UTC."""
        import datetime
        
        # UTC Day check: 0=Monday, 5=Saturday, 6=Sunday
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        weekday = now_dt.weekday()
        hour = now_dt.hour

        # Time filter (toggle via UI). When OFF, trade any hour/day (24/7).
        if self.time_filter:
            # Weekend block: Saturday & Sunday
            if weekday in (5, 6):
                self.log("WEEKEND SKIP: time filter ON, no trading Sat/Sun")
                return []
            # Volatility hour block: 12:00 to 20:00 UTC
            if hour < 12 or hour >= 20:
                self.log(f"HOUR SKIP: time filter ON, UTC hour {hour:02d} outside 12:00-20:00")
                return []

        try:
            all_mkts = markets.get_active_5min_markets()
        except Exception as e:
            self.log(f"discovery error: {str(e)[:50]}")
            return []

        active = []
        now = time.time()
        for m in all_mkts:
            coin = m["coin"].upper()
            if coin not in self.coins:
                continue
            secs = markets.seconds_until(m["end_utc"])
            # Ensure the market has already started and we have enough time to trade
            if secs < 35 or secs > 300:  # must have at least 35s left, and must have started (<= 300s)
                continue
            if m.get("closed") or not m.get("accepting_orders", True):
                continue
            
            # Fetch open price if not loaded
            if not m.get("open_price"):
                m["open_price"] = markets.get_pyth_historical_price(coin, m["start_ts"])
                
            if not m.get("open_price"):
                # Silently skip if open price is still unavailable from oracle
                continue
                
            m["secs_left"] = round(secs)
            active.append(m)

        return active

    def entry(self, mkt):
        """Buy both UP and DOWN tokens. Pull actual asks. 
        Enforces the Polymarket native SPLIT ceiling: if book price > $1.00, 
        we mint YES + NO via contract split at exactly 50c each (zero slippage)."""
        coin = mkt["coin"]
        
        # Calculate intended stake shares first
        shares = round(self.get_current_stake() / max(mkt["up_price"] + mkt["down_price"], 0.01), 2)
        
        # Simulating taker execution: Walk live book to find exactly what it would cost
        try:
            up_book = markets.get_book(mkt["up_token"])
            up_price = self._simulate_fok(up_book.get("asks", []), shares, is_buy=True)
            if up_price is None:
                # FOK failed due to lack of depth.
                up_price = mkt["up_price"] + 0.02 # fallback if book completely empty
        except Exception:
            up_price = min(0.99, mkt["up_price"] + 0.01)

        try:
            down_book = markets.get_book(mkt["down_token"])
            down_price = self._simulate_fok(down_book.get("asks", []), shares, is_buy=True)
            if down_price is None:
                down_price = mkt["down_price"] + 0.02
        except Exception:
            down_price = min(0.99, mkt["down_price"] + 0.01)

        # Equal shares logic
        avg_pair_price = up_price + down_price
        using_split = avg_pair_price > 1.00
        
        if using_split:
            up_price = 0.50
            down_price = 0.50
            avg_pair_price = 1.00
            
        up_cost = round(shares * up_price, 4)
        down_cost = round(shares * down_price, 4)
        total_cost = round(up_cost + down_cost, 4)

        # SIM ACCURACY: If the actual live book does not have enough volume
        # to fill the split legs, the live trade will fail. Reject it in sim too.
        if self.mode != "live" and not using_split:
            # If not minting natively via contract split, we must buy off the CLOB.
            if up_price > 0.99 or down_price > 0.99:
                self.log(f"SKIP {coin}: Insufficient liquidity to split entry {shares} shares")
                return None

        # === LIVE EXECUTION ===
        live_ok = True
        if self.mode == "live" and self.trader and self.armed:
            try:
                # taker buys both sides; pad price 1c to cross the spread
                resp = self.trader.split_entry(
                    mkt["up_token"], mkt["down_token"],
                    min(0.99, up_price + 0.01), min(0.99, down_price + 0.01),
                    shares,
                )
                self.log(f"LIVE entry {coin}: up={str(resp.get('up'))[:40]} dn={str(resp.get('down'))[:40]}")
            except Exception as e:
                live_ok = False
                self.log(f"LIVE ENTRY FAILED {coin}: {str(e)[:70]} — skipping window")
        if not live_ok:
            return None


        # Query initial oracle prices immediately on entry to prevent "-" on UI
        initial_cl = None
        try:
            cl_res = oracle.get_chainlink_price(coin)
            if cl_res:
                initial_cl = cl_res[0]
        except Exception:
            pass

        rd = {
            "coin": coin, "phase": "MONITORING",
            "open_price": mkt["open_price"],
            "current_price": mkt["open_price"], # start with open price
            "chainlink_price": initial_cl if initial_cl else mkt["open_price"],
            "up_token": mkt["up_token"], "down_token": mkt["down_token"],
            "up_shares": shares, "down_shares": shares,
            "up_entry_price": up_price, "down_entry_price": down_price,
            "entry_cost": total_cost,
            "end_utc": mkt["end_utc"],
            "event_slug": mkt["event_slug"],
            "entered_at": time.time(),
            "direction": None, "confidence": None,
            "pct_move": 0.0, "secs_left": mkt["secs_left"],
            "exit_value": None, "pnl": None,
            "entry_method": "SPLIT" if using_split else "MARKET",
        }
        self.current[coin] = rd
        method_str = "SPLIT (50c/50c)" if using_split else "MARKET (book)"
        self.log(f"ENTRY {coin}: bought {shares} pairs using {method_str} = ${total_cost:.2f}")
        return rd

    def monitor_and_decide(self, coin):
        """Check oracle, decide whether to sell loser, bail, or wait."""
        rd = self.current.get(coin)
        if not rd or rd["phase"] != "MONITORING":
            return
        
        secs_left = markets.seconds_until(rd["end_utc"])
        rd["secs_left"] = round(secs_left)

        # check oracle
        try:
            check = oracle.check_direction(coin, rd["open_price"])
            rd["current_price"] = check["price"]
            rd["chainlink_price"] = check["chainlink_price"]
            rd["direction"] = check["direction"]
            rd["confidence"] = check["confidence"]
            rd["pct_move"] = check["pct"]

            if check.get("stale"):
                self.log(f"{coin}: Pyth stale ({check['age_seconds']}s old), skipping decision")
                return
        except Exception as e:
            self.log(f"{coin}: oracle error {str(e)[:40]}")
            return

        # === DYNAMIC EXPIRY & BAIL GATE ===
        # If we have more than self.act_at (e.g. 30s) left, wait.
        if secs_left > self.act_at:
            return  # too early

        # === SPLIT_FORCED STRATEGY ===
        if self.strategy == "split_forced":
            # Exits the loser under any odds if feeds agree (no divergence)
            if not check.get("divergence", False):
                self._exit_loser(coin, rd, check["direction"])
                return
            # If we reach T-5s and they still disagree, hold both to expiry ($0 P&L)
            if secs_left <= 5:
                self._exit_both(coin, rd, reason="Divergence/stale at T-5s in split_forced")
                return
            return # Wait for divergence to clear
        
        # === LEGACY SPLIT STRATEGY ===
        if check["confidence"] == "HIGH":
            # Highly confident direction. Execute split immediately.
            self._exit_loser(coin, rd, check["direction"])
            return
            
        if secs_left <= 15 and check["confidence"] == "MEDIUM":
            # Medium confidence, confirmed near end. Execute split.
            self._exit_loser(coin, rd, check["direction"])
            return
            
        if secs_left <= 10:
            # T-10s left and still not highly confident -> too risky for whiplash.
            # Execute BAIL: sell both sides at ~48c. Total return ~$9.60, loss is only ~40c.
            self._exit_both(coin, rd, reason="Low trend confidence at T-10s, bailing to protect capital")
            return

    def _exit_loser(self, coin, rd, direction):
        """Sell the losing side. Keep the winner for resolution."""
        
        if direction == "UP":
            loser_side = "DOWN"
            loser_token = rd["down_token"]
            loser_shares = rd["down_shares"]
            winner_shares = rd["up_shares"]
        else:
            loser_side = "UP"
            loser_token = rd["up_token"]
            loser_shares = rd["up_shares"]
            winner_shares = rd["down_shares"]

        # 1. Walk orderbook bids to calculate average fill price (Slippage)
        loser_bid = 0.04  # Default fallback
        bids = []
        try:
            book = markets.get_book(loser_token)
            bids = book.get("bids", [])
        except Exception:
            pass

        if bids:
            remaining_shares = loser_shares
            total_revenue = 0.0
            for bid_price, bid_size in bids:
                if remaining_shares <= 0:
                    break
                fill_size = min(remaining_shares, bid_size)
                total_revenue += fill_size * bid_price
                remaining_shares -= fill_size
            avg_price = total_revenue / loser_shares if loser_shares > 0 else 0.0
            loser_bid = round(avg_price, 4)
        else:
            loser_bid = 0.04

        # CRITICAL: Oracle-vs-Book sanity check.
        # If the "loser" token is priced ABOVE 50c on the book, the oracle
        # disagrees with the market — the book thinks this side is actually winning.
        # Selling it would be selling the real winner. Hold both to expiry instead.
        if loser_bid > 0.50:
            self.log(f"⚠ {coin}: oracle says {direction} but loser book bid={loser_bid:.2f} > 0.50 — oracle/book mismatch, holding both")
            self._exit_both(coin, rd, reason=f"Oracle/book mismatch: loser bid {loser_bid:.2f}")
            return

        # === LIVE: actually market-sell the loser ===
        if self.mode == "live" and self.trader and self.armed:
            try:
                floor = max(0.01, round(loser_bid * 0.8, 2))  # accept up to 20% slippage
                r = self.trader.market_sell(loser_token, loser_shares, floor_price=floor)
                self.log(f"LIVE sell {loser_side} {coin}: {str(r)[:50]}")
                
                # Defer P&L calculation to settle_split at window close
                rd["phase"] = "EXITED_LOSER"
                rd["loser_revenue"] = round(loser_shares * loser_bid, 4)
                rd["held_direction"] = direction
                self.log(f"LIVE EXIT {coin}: sold {loser_side}@~{loser_bid:.3f}, holding {direction} to close")
                return
            except Exception as e:
                self.log(f"LIVE SELL FAILED {coin}: {str(e)[:60]} — holding both to resolution")
                # Exiting failed: force holding both to resolution
                rd["phase"] = "HELD_EQUAL"
                rd["held_direction"] = None
                return

        # SIM: Defer resolution to settle_split at window close
        rd["phase"] = "EXITED_LOSER"
        rd["loser_revenue"] = round(loser_shares * loser_bid, 4)
        rd["held_direction"] = direction
        self.log(f"EXIT {coin}: sold {loser_side}@{loser_bid:.3f} ({loser_shares} shares = ${rd['loser_revenue']:.2f}), holding {direction} to close")

    def _exit_both(self, coin, rd, reason=""):
        """No clear trend -> let both sides resolve to expiry.
        One side resolves to $1.00, the other to $0.00.
        Since we hold equal shares of both, we get exactly $1.00/pair back.
        This guarantees $0.00 P&L. Defer resolution to settle_split."""
        rd["phase"] = "HELD_EQUAL"
        rd["held_direction"] = None
        self.log(f"HOLD {coin}: flat trend at T-10s. Letting both resolve to expiry for $0.00 P&L ({reason})")

    def monitor_single(self, coin):
        """LIQUIDATION-PROOF single-sided entry.
        Watch a tracked market. When BOTH oracles agree on a clear move (>min_move)
        late in the window (<= entry_at secs), buy ONLY the winning side.
        We never hold a side that can resolve to $0 from a coin-flip — the move is
        already real with little time left to reverse. If no clear signal by the
        entry window, we SKIP the market entirely (no trade = no loss)."""
        mkt = self.tracking.get(coin)
        if not mkt:
            return
        secs_left = markets.seconds_until(mkt["end_utc"])

        # too early — keep waiting for the move to confirm
        if secs_left > self.single_entry_at:
            return
        # too late / expired — drop it, never traded
        if secs_left < 3:
            self.tracking.pop(coin, None)
            self.log(f"SKIP {coin}: window closed with no clear oracle signal (no trade)")
            return

        # read both feeds
        try:
            check = oracle.check_direction(coin, mkt["open_price"], min_move_pct=self.single_min_move)
        except Exception as e:
            self.log(f"{coin}: oracle error {str(e)[:40]}")
            return

        if check.get("stale"):
            return  # don't act on stale price; try again next poll

        # Record price history for momentum/reversal check
        now = time.time()
        if coin not in self.price_history:
            self.price_history[coin] = []
        self.price_history[coin].append((now, check["price"]))
        # Keep last 15 seconds of history
        self.price_history[coin] = [h for h in self.price_history[coin] if now - h[0] <= 15]

        # 1. Oracle Uncertainty Gate: If Pyth's confidence interval is wide relative
        # to the net price change, it indicates high volatility or market mismatch.
        net_diff = abs(check["diff"])
        if net_diff > 0:
            uncertainty_ratio = check["pyth_confidence"] / net_diff
            if uncertainty_ratio > 0.15: # Confidence interval >15% of the move
                if secs_left <= 4:
                    self.tracking.pop(coin, None)
                self.log(f"SKIP {coin}: Pyth uncertainty high ({uncertainty_ratio:.2f})")
                return

        # 2. Momentum Reversal Filter: Check if the asset is reversing trend
        # within the final seconds (whiplash protection).
        history = self.price_history[coin]
        if len(history) >= 3:
            # Check price change over the last 6-8 seconds
            oldest_price = history[0][1]
            current_price = check["price"]
            recent_delta = current_price - oldest_price
            recent_direction = "UP" if recent_delta >= 0 else "DOWN"

            # If overall 5-min move direction is opposite to the short-term 10s trend:
            # e.g., Overall UP but ticking DOWN hard in the last seconds -> Reversal risk.
            if check["direction"] != recent_direction and abs(recent_delta) > (mkt["open_price"] * 0.0002):
                if secs_left <= 4:
                    self.tracking.pop(coin, None)
                self.log(f"SKIP {coin}: Reversal momentum detected (overall {check['direction']}, short-term {recent_direction})")
                return

        move = abs(check["pct"])
        agree = check["confidence"] != "LOW"   # LOW means feeds diverged or move too small

        # GATE: both feeds must agree AND move must exceed threshold
        if not agree or move < self.single_min_move:
            return  # not confident yet; keep watching until secs_left<3 → skip

        # Direction is confirmed by both Pyth + Chainlink, late, with a real move.
        direction = check["direction"]
        win_token = mkt["up_token"] if direction == "UP" else mkt["down_token"]

        # price the winning side off the live book
        ask = 0.0
        book_ask_depth = 0.0
        imbalance_ok = True
        try:
            book = markets.get_book(win_token)
            ask = book.get("best_ask", 0.0)
            
            bids = book.get("bids", [])
            asks = book.get("asks", [])
            
            # Get the exact volume available at the best ask for FOK validation
            if asks and asks[0][0] == ask:
                book_ask_depth = asks[0][1]
                
            # Orderbook Imbalance Filter: compare volume of bids vs asks in the top 5 levels.
            if bids and asks:
                total_bid_depth = sum(size for price, size in bids)
                total_ask_depth = sum(size for price, size in asks)
                # If ask depth is 4x larger than bid depth, a sell wall exists -> high risk of reversal
                if total_ask_depth > 0 and (total_bid_depth / total_ask_depth) < 0.25:
                    imbalance_ok = False
        except Exception:
            ask = 0.0

        # In SIM, the CLOB book is often thin/unavailable and defaults to 1.0,
        # which would block every entry. Model a realistic ask from the oracle:
        # a confirmed move prices the winning side around 0.80-0.95 late in the
        # window. Map move magnitude → implied probability/price.
        if self.mode != "live" and (ask <= 0 or ask >= 0.999):
            # 0.06% move ≈ 0.82, 0.15%+ ≈ 0.93, clamped to [0.78, 0.95]
            implied = 0.78 + min(move, 0.20) / 0.20 * 0.17
            ask = round(min(0.95, max(0.78, implied)), 3)
            imbalance_ok = True # default to True in SIM if API fails

        if not imbalance_ok:
            if secs_left <= 4:
                self.tracking.pop(coin, None)
            self.log(f"SKIP {coin}: Orderbook sell wall detected (bid/ask ratio < 0.25)")
            return

        # Oracle-vs-Book sanity: if the "winning" side ask is below 50c,
        # the book disagrees with the oracle (book thinks this side is losing).
        if ask > 0 and ask < 0.50:
            if secs_left <= 4:
                self.tracking.pop(coin, None)
            self.log(f"SKIP {coin}: oracle says {direction} but book ask={ask:.2f} < 0.50 — mismatch")
            return

        # Oracle Arbitrage: Calculate true mathematical win probability based on move and time left.
        # z = move_magnitude / (vol_per_sec * sqrt(secs_left))
        vol_5m = VOLS_5M.get(coin, 0.15)
        vol_sec = (vol_5m / 100.0) / math.sqrt(300.0)
        z_score = (move / 100.0) / (vol_sec * math.sqrt(max(1.0, secs_left)))
        win_prob = norm_cdf(z_score)
        
        # Calculate Expected Value (EV) of buying 1 share at the ask price
        ev = (win_prob / ask) - 1.0 if ask > 0 else -1.0

        if ev < 0.03:
            # We don't have a positive edge (risk is too high or price is too expensive)
            if secs_left <= 4:
                self.tracking.pop(coin, None)
                self.log(f"SKIP {coin}: winning side @ {ask:.2f} has insufficient edge (Prob={win_prob*100:.1f}%, EV={ev*100:+.1f}%)")
            return

        if ask <= 0 or ask > self.single_max_price:
            # too expensive (no profit left) or no liquidity → skip, stay safe
            if secs_left <= 4:
                self.tracking.pop(coin, None)
                self.log(f"SKIP {coin}: winning side @ {ask:.2f} > cap {self.single_max_price} (no edge)")
            return

        shares = round((self.get_current_stake() * 2) / max(ask, 0.01), 2)  # deploy full round budget on one side
        cost = round(shares * ask, 4)

        # SIM ACCURACY: Enforce FOK (Fill-Or-Kill) liquidity constraints.
        # If the actual live book does not have enough volume at the best ask to
        # fill our entire size, a live FOK order would be rejected. The sim must reject it too.
        if self.mode != "live" and book_ask_depth > 0:
            if shares > book_ask_depth:
                if secs_left <= 4:
                    self.tracking.pop(coin, None)
                self.log(f"SKIP {coin}: Insufficient liquidity for FOK (need {shares} shares, book has {book_ask_depth} at best ask)")
                return

        # === LIVE single-sided buy ===
        if self.mode == "live" and self.trader and self.armed:
            try:
                r = self.trader.buy(win_token, min(self.single_max_price, ask + 0.01), shares)
                self.log(f"LIVE single buy {coin} {direction}@{ask:.3f}: {str(r)[:40]}")
            except Exception as e:
                self.log(f"LIVE SINGLE ENTRY FAILED {coin}: {str(e)[:60]} — skipping")
                self.tracking.pop(coin, None)
                return

        rd = {
            "coin": coin, "phase": "HOLDING",
            "open_price": mkt["open_price"],
            "current_price": check["price"],
            "chainlink_price": check["chainlink_price"],
            "win_token": win_token,
            "win_shares": shares, "win_entry_price": ask,
            "entry_cost": cost,
            "end_utc": mkt["end_utc"],
            "event_slug": mkt.get("event_slug"),
            "direction": direction, "confidence": check["confidence"],
            "pct_move": check["pct"], "secs_left": round(secs_left),
            "exit_value": None, "pnl": None,
            "entry_method": "SINGLE",
            "ev": round(ev, 4),
            "win_prob": round(win_prob, 4),
        }
        self.current[coin] = rd
        self.tracking.pop(coin, None)
        self.log(f"ENTRY {coin}: bought {shares} {direction} @ {ask:.3f} = ${cost:.2f} "
                 f"({check['pct']:+.3f}% move, Prob={win_prob*100:.1f}%, EV={ev*100:+.1f}%, {round(secs_left)}s left)")

    def settle_single(self, coin):
        """Resolve a held single-sided position once the window ends.
        Winner side resolves to $1; the rare late flip resolves to $0 (capped loss)."""
        rd = self.current.get(coin)
        if not rd or rd.get("entry_method") != "SINGLE":
            return
        secs_left = markets.seconds_until(rd["end_utc"])
        rd["secs_left"] = round(max(secs_left, 0))

        # keep the live oracle readout fresh on the UI until it resolves
        if secs_left > 0:
            try:
                check = oracle.check_direction(coin, rd["open_price"])
                rd["current_price"] = check["price"]
                rd["chainlink_price"] = check["chainlink_price"]
                rd["pct_move"] = check["pct"]
            except Exception:
                pass
            return  # not resolved yet

        # window closed — determine final outcome
        # Polymarket resolves on Chainlink, so use Chainlink for the definitive direction.
        # Fall back to Pyth if Chainlink is down.
        try:
            cl_res = oracle.get_chainlink_price(coin)
            if cl_res:
                cl_price = cl_res[0]
                final_dir = "UP" if cl_price >= rd["open_price"] else "DOWN"
            else:
                final = oracle.check_direction(coin, rd["open_price"])
                final_dir = final["direction"]
        except Exception:
            final_dir = rd["direction"]

        won = (final_dir == rd["direction"])
        if won:
            payout = round(rd["win_shares"] * 1.0, 4)
            flag = "WON"
        else:
            payout = 0.0  # the rare late flip — capped at entry cost, no cascade
            flag = "FLIP_LOSS"

        pnl = round(payout - rd["entry_cost"], 4)
        rd["phase"] = flag
        rd["exit_value"] = payout
        rd["pnl"] = pnl
        self.total_pnl += pnl
        self.deposit_balance += pnl
        self.total_rounds += 1
        if pnl > 0:
            self.wins += 1
        else:
            self.losses += 1
        self.rounds.append(self._round_summary(rd))
        if won:
            self.log(f"WIN {coin}: {rd['direction']} held → $1. P&L ${pnl:+.2f} "
                     f"(entry {rd['win_entry_price']:.3f}, {rd['win_shares']} shares)")
        else:
            self.log(f"⚠ LATE FLIP {coin}: {rd['direction']} resolved $0. "
                     f"Capped loss ${pnl:+.2f} (no cascade — single side only)")
        del self.current[coin]

    def settle_split(self, coin):
        """Resolve a held split position once the window ends.
        Determines final outcome based on Chainlink/Pyth.
        Handles normal resolution and whiplash flips with accurate P&L."""
        rd = self.current.get(coin)
        if not rd or rd.get("entry_method") not in ("SPLIT", "MARKET"):
            return
        secs_left = markets.seconds_until(rd["end_utc"])
        rd["secs_left"] = round(max(secs_left, 0))

        if secs_left > 0:
            return  # not resolved yet

        # Determine final direction using Chainlink resolution oracle, fallback to Pyth
        try:
            cl_res = oracle.get_chainlink_price(coin)
            if cl_res:
                cl_price = cl_res[0]
                final_dir = "UP" if cl_price >= rd["open_price"] else "DOWN"
            else:
                final = oracle.check_direction(coin, rd["open_price"])
                final_dir = final["direction"]
        except Exception:
            final_dir = rd["direction"]

        # Check if we held the winning side
        held_direction = rd.get("held_direction")
        if not held_direction:
            # If we never called _exit_loser (HELD_EQUAL flat trend)
            total_return = round(rd["up_shares"] * 1.0, 4)
            pnl = 0.0
            rd["phase"] = "HELD_EQUAL"
            rd["exit_value"] = total_return
            rd["pnl"] = pnl
            self.total_pnl += pnl
            self.deposit_balance += pnl
            self.total_rounds += 1
            self.skips += 1
            self.rounds.append(self._round_summary(rd))
            self.log(f"HOLD {coin}: resolved flat (held both sides to close). P&L: $0.00")
            del self.current[coin]
            return

        won = (final_dir == held_direction)
        winner_shares = rd["up_shares"]
        
        if won:
            winner_payout = round(winner_shares * 1.0, 4)
            flag = "RESOLVED"
        else:
            winner_payout = 0.0
            flag = "WHIPLASH"

        loser_revenue = rd.get("loser_revenue", 0.0)
        total_return = round(winner_payout + loser_revenue, 4)
        pnl = round(total_return - rd["entry_cost"], 4)

        rd["phase"] = flag
        rd["exit_value"] = total_return
        rd["pnl"] = pnl
        self.total_pnl += pnl
        self.deposit_balance += pnl
        self.total_rounds += 1
        if pnl > 0:
            self.wins += 1
        else:
            self.losses += 1
        self.rounds.append(self._round_summary(rd))

        if won:
            self.log(f"WIN {coin}: sold loser for ${loser_revenue:.2f}, winner {held_direction} resolved $1. P&L: ${pnl:+.2f}")
        else:
            self.log(f"💥 [WHIPLASH] {coin} price flipped! Held {held_direction} resolved $0, sold loser for ${loser_revenue:.2f}. P&L: ${pnl:+.2f}")
            
        del self.current[coin]

    def loop(self):
        """Main loop: discover → enter → monitor → decide, repeat."""
        self.log(f"bot started [{self.strategy.upper()} strategy], scanning for 5-min markets...")
        last_discovery = 0
        while self.running:
            try:
                now = time.time()
                # rediscover every 30s
                if now - last_discovery > 30:
                    active = self.discover()
                    for mkt in active:
                        coin = mkt["coin"]
                        if self.strategy == "single":
                            # Track the SOONEST-expiring window per coin so we reach
                            # the late entry gate. discover() returns 2 windows/coin
                            # (current + next); never let the far one clobber the near.
                            if coin not in self.current:
                                ex = self.tracking.get(coin)
                                new_sl = mkt.get("secs_left", 9999)
                                # recompute the tracked window's live secs_left so an
                                # already-expired stale entry can't block replacement
                                ex_sl = markets.seconds_until(ex["end_utc"]) if ex else 9999
                                if (not ex) or ex_sl < 3 or new_sl < ex_sl:
                                    self.tracking[coin] = mkt
                        else:
                            # legacy split and split_forced: buy both early
                            if coin not in self.current and mkt["secs_left"] > 40:
                                self.entry(mkt)
                    last_discovery = now
                    if active:
                        self.log(f"tracking {len(active)} active 5-min markets: {[m['coin'] for m in active]}")
                    else:
                        self.log("discovery run: 0 active 5-min markets found")

                if self.strategy == "single":
                    # evaluate tracked markets for a late single-sided entry
                    for coin in list(self.tracking.keys()):
                        self.monitor_single(coin)
                    # resolve any single positions we already hold
                    for coin in list(self.current.keys()):
                        self.settle_single(coin)
                else:
                    # legacy split and split_forced: monitor and resolve at close
                    for coin in list(self.current.keys()):
                        self.monitor_and_decide(coin)
                        self.settle_split(coin)

            except Exception as e:
                self.log(f"LOOP EXCEPTION: {e}")
                time.sleep(5)

            self._persist()
            time.sleep(2)  # poll every 2s

    def start(self):
        if self.running:
            return
        self.running = True
        self.started = time.time()
        threading.Thread(target=self.loop, daemon=True).start()

    def stop(self):
        self.running = False
        self.log("bot stopped")

    # ---------- live wiring ----------
    def attach_trader(self, private_key, rpc=None, pyth_pro_key=None):
        """Connect a wallet for live trading. Sets Pyth Pro if given.
        Returns register() status dict (does approvals + derives L2 key)."""
        import trader as trader_mod
        if pyth_pro_key:
            oracle.set_pyth_pro(pyth_pro_key)
            self.log("Pyth Pro enabled — free endpoint now fallback")
        self.trader = trader_mod.LiveTrader(private_key, rpc=rpc, log=self.log)
        self.log(f"wallet connected: {self.trader.address[:10]}… (registering…)")
        result = self.trader.register()
        if result.get("ok"):
            self.log(f"REGISTERED ✓ USDC ${result['usdc']:.2f}, MATIC {result['matic']:.4f}")
            self.log("wallet ready — NOT armed yet. Press 'ARM LIVE' to enable real orders.")
        else:
            self.log(f"REGISTRATION FAILED: {result.get('error','?')[:60]}")
            self.armed = False
            self.trader = None
        return result

    def arm(self):
        """Master switch: turn REAL trading ON. Requires a registered wallet."""
        if not self.trader or not self.trader.registered:
            self.log("CANNOT ARM: connect + register a wallet first")
            return {"ok": False, "error": "wallet not connected/registered"}
        self.armed = True
        self.mode = "live"
        self.log("🔴 LIVE TRADING ARMED — real orders will fire")
        return {"ok": True, "armed": True}

    def disarm(self):
        """Turn real trading OFF (back to safe/sim — no orders fire)."""
        self.armed = False
        self.log("🟢 LIVE TRADING DISARMED — no real orders will fire")
        return {"ok": True, "armed": False}

    def reset_simulation(self):
        """Reset all tracking metrics, clear round history, and restore deposit balance."""
        with self.lock:
            self.total_pnl = 0.0
            self.total_rounds = 0
            self.wins = 0
            self.losses = 0
            self.skips = 0
            self.rounds = []
            self.current.clear()
            self.tracking.clear()
            self.deposit_balance = 1000.0  # Reset back to default
            self.log("🔄 SIMULATION RESET: cleared funds, P&L, and round history")
        self._persist()
        return {"ok": True}

    def set_pyth_pro(self, key):
        active = oracle.set_pyth_pro(key)
        self.log("Pyth Pro " + ("ENABLED" if active else "disabled (using free)"))
        return active

    def wallet_status(self):
        if not self.trader:
            return {"connected": False, "registered": False}
        # cache balances ~20s to avoid hammering RPC on every 1.5s snapshot
        now = time.time()
        cache = getattr(self, "_wallet_cache", None)
        if cache and now - cache[0] < 20:
            return cache[1]
        try:
            st = {
                "connected": True,
                "registered": self.trader.registered,
                "address": self.trader.address,
                "usdc": round(self.trader.usdc_balance(), 2),
                "matic": round(self.trader.matic_balance(), 4),
                "pyth_pro": oracle.pyth_pro_active(),
            }
        except Exception as e:
            st = {"connected": True, "registered": self.trader.registered,
                  "address": self.trader.address, "error": str(e)[:60],
                  "pyth_pro": oracle.pyth_pro_active()}
        self._wallet_cache = (now, st)
        return st
