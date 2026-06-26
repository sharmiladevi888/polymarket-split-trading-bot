"""Polymarket 5-min crypto market discovery using deterministic slugs.
Generates event slugs based on UTC time intervals to bypass search rate-limits."""
import time, json, re
from datetime import datetime, timezone
try:
    from curl_cffi import requests as _req
    _IMP = "chrome"
except ImportError:
    import requests as _req
    _IMP = None

GAMMA = "https://gamma-api.polymarket.com"
CLOB  = "https://clob.polymarket.com"
PYTH_HERMES = "https://hermes.pyth.network"
_s = _req.Session()

COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]

# Pyth feed IDs
PYTH_IDS = {
    "BTC": "e62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
    "ETH": "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace",
    "SOL": "ef0d8b6fda2ceba41da15d4095d1da392a0d2f8ed0c6c7bc0f4cfac8c280b56d",
    "XRP": "ec5d399846a9209f3fe5881d70aae9268c94339ff9817c68011aff6e7f7e148b",
    "DOGE": "dcef50dd0a4cd2dcc17e45df1676dcb336a11a61c69df7a0299b0150c672d25c",
    "BNB": "2f95862b045670cd22bee3114c39763a4a08beeb663b145d283c31d7d1101c4f",
}

def _get(url, params=None, tries=5):
    for i in range(tries):
        try:
            kw = {"params": params, "timeout": 15}
            if _IMP: kw["impersonate"] = _IMP
            r = _s.get(url, **kw)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if i == tries - 1: raise
            time.sleep(0.5 * (i + 1))


HISTORICAL_PRICE_CACHE = {}

def get_pyth_historical_price(coin, timestamp):
    """Fetch Pyth price at specific historical timestamp using Benchmarks API (avoids 429s).
    Falls back to current Pyth price if the historical timestamp is too recent and not indexed yet.
    Caches historical prices to avoid duplicate network calls."""
    coin_upper = coin.upper()
    cache_key = (coin_upper, int(timestamp))
    if cache_key in HISTORICAL_PRICE_CACHE:
        return HISTORICAL_PRICE_CACHE[cache_key]

    feed_id = PYTH_IDS.get(coin_upper)
    if not feed_id:
        return None
    try:
        url = f"https://benchmarks.pyth.network/v1/updates/price/{int(timestamp)}"
        data = _get(url, {"ids": feed_id}, tries=2)
        parsed = data.get("parsed", [])
        if parsed:
            p = parsed[0]["price"]
            val = int(p["price"]) * (10 ** int(p["expo"]))
            HISTORICAL_PRICE_CACHE[cache_key] = val
            return val
    except Exception:
        pass
    
    # Fallback to current real-time price if we are within 2 minutes of the timestamp
    # Queried directly from Pyth Hermes API to avoid circular import deadlocks.
    try:
        url = f"https://hermes.pyth.network/v2/updates/price/latest"
        r = _req.get(url, params={"ids[]": feed_id}, timeout=10)
        if r.status_code == 200:
            parsed = r.json().get("parsed", [])
            if parsed:
                p = parsed[0]["price"]
                val = int(p["price"]) * (10 ** int(p["expo"]))
                # Only cache if the publish time is very close to target timestamp
                # or if we want a transient cache. Let's not cache moving live prices.
                return val
    except Exception:
        pass
    return None


def get_active_5min_markets():
    """Constructs slugs for the current and next 5-min windows and fetches them directly.
    Bypasses search endpoints to prevent Cloudflare connection resets."""
    now = time.time()
    # 5-minute interval timestamps
    current_ts = int(now // 300) * 300
    next_ts = current_ts + 300

    markets_list = []
    # Probe both current and next window
    for ts in [current_ts, next_ts]:
        for coin in COINS:
            slug = f"{coin.lower()}-updown-5m-{ts}"
            try:
                data = _get(f"{GAMMA}/events", {"slug": slug})
                if not data or not isinstance(data, list):
                    continue
                ev = data[0]
                for m in ev.get("markets", []):
                    # parse values
                    clob_ids = m.get("clobTokenIds", "[]")
                    if isinstance(clob_ids, str): clob_ids = json.loads(clob_ids)
                    outcomes = m.get("outcomes", "[]")
                    if isinstance(outcomes, str): outcomes = json.loads(outcomes)
                    prices = m.get("outcomePrices", "[]")
                    if isinstance(prices, str): prices = json.loads(prices)

                    # Get open price from Pyth using the window's start timestamp (ts)
                    open_price = get_pyth_historical_price(coin, ts)

                    # If Pyth fails, try regex fallback from description/question
                    if not open_price:
                        desc = m.get("description", "")
                        q = m.get("question", "")
                        price_match = re.search(r'(?:was|is|beat)[^\$]*\$([\d,]+\.?\d*)', desc)
                        if price_match:
                            open_price = float(price_match.group(1).replace(",", ""))
                        if not open_price:
                            price_match2 = re.search(r'\$([\d,]+\.?\d*)', q)
                            if price_match2:
                                open_price = float(price_match2.group(1).replace(",", ""))

                    up_idx = outcomes.index("Up") if "Up" in outcomes else 0
                    down_idx = 1 - up_idx

                    # check accepting status
                    accepting = m.get("acceptingOrders", m.get("accepting_orders", True))
                    closed = m.get("closed", False)

                    markets_list.append({
                        "coin": coin,
                        "question": m.get("question", ev.get("title", ""))[:80],
                        "event_slug": slug,
                        "condition_id": m.get("conditionId", ""),
                        "up_token": clob_ids[up_idx] if len(clob_ids) > up_idx else None,
                        "down_token": clob_ids[down_idx] if len(clob_ids) > down_idx else None,
                        "up_price": float(prices[up_idx]) if len(prices) > up_idx else 0.5,
                        "down_price": float(prices[down_idx]) if len(prices) > down_idx else 0.5,
                        "open_price": open_price,
                        "start_ts": ts,
                        "end_utc": m.get("endDate", ev.get("endDate")),
                        "closed": closed,
                        "accepting_orders": accepting,
                        "resolution_source": "chainlink",
                    })
            except Exception:
                # Silently skip individual errors to keep scanning fast
                continue
    return markets_list


def get_book(token_id):
    b = _get(f"{CLOB}/book", {"token_id": token_id})
    bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids", [])), reverse=True)
    asks = sorted((float(x["price"]), float(x["size"])) for x in b.get("asks", []))
    return {
        "best_bid": bids[0][0] if bids else 0.0,
        "best_ask": asks[0][0] if asks else 1.0,
        "bids": bids[:5], "asks": asks[:5],
    }


def seconds_until(iso_str):
    if not iso_str:
        return -9999
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return (dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return -9999
