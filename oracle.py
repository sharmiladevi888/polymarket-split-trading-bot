"""Pyth + Chainlink price oracle verification.
Fetches prices from Pyth Network HTTP API and Chainlink mainnet feeds on Polygon.
Used as a double standard to prevent oracle manipulation/lag."""
import time, urllib.request, json, threading

# Pyth feed IDs (Hermes HTTP API)
PYTH_IDS = {
    "BTC": "e62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
    "ETH": "ff61491a931112ddf1bd8147cd1b641375f79f5825126d665480874634fd0ace",
    "SOL": "ef0d8b6fda2ceba41da15d4095d1da392a0d2f8ed0c6c7bc0f4cfac8c280b56d",
    "XRP": "ec5d399846a9209f3fe5881d70aae9268c94339ff9817e8d18ff19fa05eea1c8",
    "DOGE": "dcef50dd0a4cd2dcc17e45df1676dcb336a11a61c69df7a0299b0150c672d25c",
    "BNB": "2f95862b045670cd22bee3114c39763a4a08beeb663b145d283c31d7d1101c4f",
}

# Verified Chainlink mainnet feeds on Polygon (8 decimals)
CHAINLINK_POLYGON_ADDRESSES = {
    "BTC": ("0xc907e116054ad103354f2d350fd2514433d57f6f", 8),
    "ETH": ("0xF9680D99D6C9589e2a93a78A04A279e509205945", 8),
    "SOL": ("0x10C8264C0935b3B9870013e057f330Ff3e9C56dC", 8),
    "XRP": ("0x785ba89291f676b5386652eB12b30cF361020694", 8),
    "DOGE": ("0xbaf9327b6564454F4a3364C33eFeEf032b4b4444", 8),
    "BNB": ("0x82a6c4AF830caa6c97bb504425f6A66165C2c26e", 8)
}

# Resilient fallback chain of public Polygon RPCs
POLYGON_RPCS = [
    "https://polygon-bor-rpc.publicnode.com",
    "https://rpc.ankr.com/polygon",
    "https://polygon.llamarpcs.com",
    "https://1rpc.io/matic"
]

# Load private RPC from .env if available to achieve sub-30ms latency
def _load_private_rpc():
    import os
    candidates = [".env", "../polymarket-lp/.env"]
    for path in candidates:
        if os.path.exists(path):
            for line in open(path):
                if line.startswith("POLYGON_PRIVATE_RPC="):
                    return line.split("=", 1)[1].strip()
    return None

private_rpc = _load_private_rpc()
if private_rpc:
    POLYGON_RPCS.insert(0, private_rpc)

PYTH_HERMES_FREE = "https://hermes.pyth.network"

_PYTH_PRO = {"key": None, "base": "https://hermes.pyth.network"}
LAZER_CACHE = {}
_lazer_ws = None
_lazer_lock = threading.Lock()
_lazer_disabled = False  # Set to True if API key has insufficient Lazer access

# Standard Pyth Lazer Feed ID mappings
LAZER_FEED_MAP = {
    1: "BTC",
    2: "ETH",
    6: "SOL",
    15: "BNB",
    10: "DOGE"
}

def set_pyth_pro(api_key, base=None):
    """Enable/disable Pyth Pro/Lazer at runtime.
    api_key falsy  -> disable, use free endpoint.
    api_key set    -> use Pro base + start Pyth Lazer WS thread."""
    global _lazer_ws, _lazer_disabled
    old_key = _PYTH_PRO["key"]
    _PYTH_PRO["key"] = (api_key or "").strip() or None
    if base:
        _PYTH_PRO["base"] = base.strip()
    
    if _PYTH_PRO["key"] != old_key:
        _lazer_disabled = False  # Reset disabled flag on new key
        if _lazer_ws:
            try:
                _lazer_ws.close()
            except Exception:
                pass
        if _PYTH_PRO["key"]:
            threading.Thread(target=_run_lazer_ws, daemon=True).start()
            
    return bool(_PYTH_PRO["key"])


def pyth_pro_active():
    return bool(_PYTH_PRO["key"])


def _pyth_base_and_headers():
    """Return (base_url, headers). Pro if keyed, else free."""
    h = {"User-Agent": "Mozilla/5.0"}
    if _PYTH_PRO["key"]:
        h["Authorization"] = f"Bearer {_PYTH_PRO['key']}"
        return _PYTH_PRO["base"], h
    return PYTH_HERMES_FREE, h


# Back-compat alias used elsewhere
PYTH_HERMES = PYTH_HERMES_FREE


def _run_lazer_ws():
    """Pyth Lazer WebSocket background thread for sub-10ms updates."""
    global _lazer_ws, _lazer_disabled
    import websocket
    
    # Pool nodes to try
    ws_urls = [
        "wss://pyth-lazer-0.dourolabs.app/v1/stream",
        "wss://pyth-lazer-1.dourolabs.app/v1/stream",
        "wss://pyth-lazer-2.dourolabs.app/v1/stream",
        "wss://pyth-lazer.dourolabs.app/v1/stream"
    ]
    
    url_idx = 0
    while _PYTH_PRO["key"] and not _lazer_disabled:
        token = _PYTH_PRO["key"]
        ws_url = ws_urls[url_idx % len(ws_urls)]
        url_idx += 1
        
        def on_open(ws):
            # Subscribe to the standard price feeds
            sub_msg = {
                "type": "subscribe",
                "subscriptionId": 1,
                "priceFeedIds": list(LAZER_FEED_MAP.keys()),
                "properties": ["price", "confidence", "exponent", "feedUpdateTimestamp"],
                "formats": ["solana"],
                "channel": "real_time",
                "deliveryFormat": "json",
                "parsed": True
            }
            ws.send(json.dumps(sub_msg))

        def on_message(ws, message):
            global _lazer_disabled
            try:
                data = json.loads(message)
                if data.get("type") == "subscriptionError":
                    # Entitlement check failed: API key has insufficient access.
                    # Mark Lazer disabled to stop reconnecting loops for this key.
                    _lazer_disabled = True
                    ws.close()
                    return

                if data.get("type") == "streamUpdated" and "parsed" in data:
                    feeds = data["parsed"].get("priceFeeds", [])
                    now = time.time()
                    with _lazer_lock:
                        for feed in feeds:
                            feed_id = feed.get("priceFeedId")
                            coin = LAZER_FEED_MAP.get(feed_id)
                            if coin:
                                # Convert strings to floats
                                # Lazer price and confidence are integers scaled by 10^exponent
                                expo = int(feed.get("exponent", -8))
                                raw_price = int(feed["price"])
                                raw_conf = int(feed["confidence"])
                                
                                price = raw_price * (10 ** expo)
                                conf = raw_conf * (10 ** expo)
                                ts = int(feed.get("feedUpdateTimestamp", 0)) // 1000000 # US to Secs
                                if ts == 0:
                                    ts = int(now)
                                    
                                LAZER_CACHE[coin] = (price, conf, ts, now)
            except Exception:
                pass

        try:
            # Clean Bearer header formatting (no f-string string addition bugs)
            headers = ["Authorization: Bearer " + token]
            _lazer_ws = websocket.WebSocketApp(
                ws_url,
                header=headers,
                on_open=on_open,
                on_message=on_message
            )
            _lazer_ws.run_forever()
        except Exception:
            pass
            
        if _lazer_disabled:
            break
            
        time.sleep(3) # Retry delay


def _get_pyth(url, params=None, tries=3, headers=None):
    hdrs = headers or {"User-Agent": "Mozilla/5.0"}
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url + "?" + urllib.parse.urlencode(params) if params else url,
                headers=hdrs
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except Exception:
            if i == tries - 1: raise
            time.sleep(0.3 * (i + 1))


def get_pyth_price(coin):
    coin_upper = coin.upper()
    
    # Check Pyth Lazer WebSocket Cache first
    if _PYTH_PRO["key"]:
        with _lazer_lock:
            cached = LAZER_CACHE.get(coin_upper)
        if cached:
            price, conf, ts, updated_at = cached
            # If the cached data is fresh (less than 1.5 seconds old)
            if time.time() - updated_at <= 1.5:
                return price, conf, ts

    feed_id = PYTH_IDS.get(coin_upper)
    if not feed_id:
        raise ValueError(f"No Pyth feed for {coin}")

    base, headers = _pyth_base_and_headers()
    url = f"{base}/v2/updates/price/latest"
    try:
        data = _get_pyth(url, {"ids[]": feed_id}, headers=headers)
    except Exception:
        # Pro failed (bad key / rate / outage) -> fall back to free endpoint
        if _PYTH_PRO["key"]:
            data = _get_pyth(f"{PYTH_HERMES_FREE}/v2/updates/price/latest",
                             {"ids[]": feed_id},
                             headers={"User-Agent": "Mozilla/5.0"})
        else:
            raise
    parsed = data.get("parsed", [])
    if not parsed:
        raise ValueError(f"No price data for {coin}")

    entry = parsed[0]
    price_data = entry.get("price", {})
    price = int(price_data["price"]) * (10 ** int(price_data["expo"]))
    conf = int(price_data["conf"]) * (10 ** int(price_data["expo"]))
    ts = int(price_data.get("publish_time", 0))
    return price, conf, ts


def get_chainlink_price(coin):
    coin = coin.upper()
    if coin not in CHAINLINK_POLYGON_ADDRESSES:
        return None

    addr, decimals = CHAINLINK_POLYGON_ADDRESSES[coin]
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [
            {"to": addr, "data": "0xfeaf968c"}, # latestRoundData() selector
            "latest",
        ],
    }
    
    for rpc in POLYGON_RPCS:
        try:
            req = urllib.request.Request(
                rpc,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=8) as r:
                body = r.read()
            j = json.loads(body)
            if "error" in j:
                continue
            res = j.get("result")
            if not res or res == "0x":
                continue
            raw = bytes.fromhex(res[2:])
            if len(raw) < 160:
                continue
            words = [int.from_bytes(raw[i:i + 32], "big") for i in range(0, 160, 32)]
            round_id, answer, started_at, updated_at, answered_in_round = words
            price = answer / (10 ** decimals)
            return price, int(updated_at)
        except Exception:
            continue
    return None


def check_direction(coin, open_price, min_move_pct=0.05):
    """Check direction vs open_price using Pyth Oracle and Chainlink.
    Double standard forces LOW confidence if there is a divergence between feeds."""
    pyth_price, conf, ts = get_pyth_price(coin)
    pyth_diff = pyth_price - open_price
    pyth_pct = (pyth_diff / open_price) * 100 if open_price else 0

    cl_res = get_chainlink_price(coin)

    # Determine oracle direction
    pyth_dir = "UP" if pyth_price >= open_price else "DOWN"
    cl_dir = pyth_dir # fallback
    
    divergence = False

    if cl_res:
        cl_price, cl_ts = cl_res
        # We have a per-window OPEN only from Pyth (Benchmarks). Chainlink has no
        # cheap per-window open, so it can't cast an independent "since-open"
        # direction vote. Its real job here is a SANITY / anti-manipulation check:
        # confirm the live Pyth print isn't being spoofed by comparing the two
        # feeds' CURRENT levels. They should agree to within a small basis.
        #   basis% = |cl_now - pyth_now| / pyth_now * 100
        # If that basis blows out (> tol), one feed is stale/manipulated → LOW.
        basis_pct = abs(cl_price - pyth_price) / pyth_price * 100 if pyth_price else 999
        cl_pct = (cl_price - open_price) / open_price * 100 if open_price else 0
        cl_dir = pyth_dir  # not an independent vote; mirrors Pyth direction
        cl_basis_tol = 0.10  # feeds within 0.10% of each other = healthy
        if basis_pct > cl_basis_tol:
            divergence = True  # feeds disagree on LEVEL → something's wrong → skip
    else:
        cl_price, cl_ts, cl_pct, cl_dir = None, None, None, None
        divergence = True  # Chainlink down → no second confirmation → stay safe

    # Compute final confidence
    if divergence:
        confidence = "LOW"
    else:
        # Oracles agree.
        # We take the more conservative percentage move to evaluate confidence.
        chosen_pct = pyth_pct
        if cl_pct is not None and abs(cl_pct) < abs(chosen_pct):
            chosen_pct = cl_pct
            
        if abs(chosen_pct) > 0.1 and abs(pyth_diff) > conf:
            confidence = "HIGH"
        elif abs(chosen_pct) > min_move_pct:
            confidence = "MEDIUM"
        else:
            confidence = "LOW"

    return {
        "coin": coin,
        "direction": pyth_dir,
        "price": round(pyth_price, 2),
        "chainlink_price": round(cl_price, 2) if cl_price is not None else None,
        "open_price": open_price,
        "diff": round(pyth_diff, 2),
        "pct": round(pyth_pct, 4),
        "chainlink_pct": round(cl_pct, 4) if cl_pct is not None else None,
        "confidence": confidence,
        "divergence": divergence,
        "pyth_confidence": round(conf, 2),
        "timestamp": ts,
        "chainlink_timestamp": cl_ts,
        "age_seconds": int(time.time()) - ts,
        "stale": (int(time.time()) - ts) > 10,
    }
