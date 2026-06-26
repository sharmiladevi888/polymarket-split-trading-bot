"""Polymarket 5-Min Split Position Bot — Dashboard.
Run:  python app.py           (SIM mode)
      python app.py --live     (LIVE — needs wallet in ../polymarket-lp/.env)
Open: http://127.0.0.1:8022"""
import sys, os, json
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from bot import FiveMinBot

LIVE = "--live" in sys.argv

app = FastAPI(title="Polymarket 5-Min Bot")
bot = FiveMinBot(mode="live" if LIVE else "sim",
                 coins=["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"],
                 stake_per_side=10.0, act_at_secs=30)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "bot_config.json")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                cfg = json.load(f)
                if "stake" in cfg: bot.stake = float(cfg["stake"])
                if "time_filter" in cfg: bot.time_filter = bool(cfg["time_filter"])
                if "strategy" in cfg: bot.strategy = str(cfg["strategy"])
                if "single_min_move" in cfg: bot.single_min_move = float(cfg["single_min_move"])
                if "single_entry_at" in cfg: bot.single_entry_at = int(cfg["single_entry_at"])
                if "deposit_balance" in cfg: bot.deposit_balance = float(cfg["deposit_balance"])
                if "risk_pct" in cfg: bot.risk_pct = float(cfg["risk_pct"])
                if "compounding" in cfg: bot.compounding = bool(cfg["compounding"])
                if "pyth_pro_key" in cfg and cfg["pyth_pro_key"]:
                    bot.set_pyth_pro(cfg["pyth_pro_key"])
        except Exception:
            pass

def save_config():
    try:
        import oracle
        cfg = {
            "stake": bot.stake,
            "time_filter": bot.time_filter,
            "strategy": bot.strategy,
            "single_min_move": bot.single_min_move,
            "single_entry_at": bot.single_entry_at,
            "deposit_balance": bot.deposit_balance,
            "risk_pct": bot.risk_pct,
            "compounding": bot.compounding,
            "pyth_pro_key": oracle._PYTH_PRO.get("key")
        }
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f)
    except Exception:
        pass

load_config()


@app.get("/api/state")
def state():
    return JSONResponse(bot.snapshot())

@app.get("/api/debug")
def debug():
    import oracle
    with oracle._lazer_lock:
        cache_copy = {k: list(v) for k, v in oracle.LAZER_CACHE.items()}
    return {"lazer_cache": cache_copy, "pyth_pro_key": oracle._PYTH_PRO.get("key")}

@app.post("/api/start")
def start():
    bot.start(); return {"ok": True}

@app.post("/api/stop")
def stop():
    bot.stop(); return {"ok": True}

@app.post("/api/reset")
def reset():
    return JSONResponse(bot.reset_simulation())

@app.post("/api/settings")
def update_settings(data: dict):
    if "stake" in data:
        bot.stake = float(data["stake"])
    if "time_filter" in data:
        bot.time_filter = bool(data["time_filter"])
        bot.log("time filter " + ("ON (Mon-Fri 12-20 UTC)" if bot.time_filter else "OFF (24/7)"))
    if "strategy" in data and data["strategy"] in ("single", "split", "split_forced"):
        prev = bot.strategy
        bot.strategy = data["strategy"]
        if prev != bot.strategy:
            # Flush any in-flight positions/tracking from the OTHER strategy so
            # they don't zombie-occupy a coin and block the new strategy.
            bot.current.clear()
            bot.tracking.clear()
            
            strat_desc = "liquidation-proof single-sided"
            if bot.strategy == "split":
                strat_desc = "legacy split, whiplash-exposed"
            elif bot.strategy == "split_forced":
                strat_desc = "forced split exit, whiplash-exposed"
                
            bot.log(f"strategy → {bot.strategy.upper()} ({strat_desc}) · cleared stale positions")
    if "single_min_move" in data:
        bot.single_min_move = max(0.02, float(data["single_min_move"]))
    if "single_entry_at" in data:
        bot.single_entry_at = max(5, int(data["single_entry_at"]))
    if "deposit_balance" in data:
        bot.deposit_balance = max(10.0, float(data["deposit_balance"]))
    if "risk_pct" in data:
        bot.risk_pct = max(0.05, float(data["risk_pct"]))
    if "compounding" in data:
        bot.compounding = bool(data["compounding"])
    save_config()
    return {"ok": True, "time_filter": bot.time_filter, "strategy": bot.strategy,
            "single_min_move": bot.single_min_move, "single_entry_at": bot.single_entry_at,
            "deposit_balance": bot.deposit_balance, "risk_pct": bot.risk_pct, "compounding": bot.compounding}

@app.post("/api/pyth_pro")
def pyth_pro(data: dict):
    """Enable/disable Pyth Pro. Empty key -> back to free endpoint."""
    active = bot.set_pyth_pro(data.get("key", ""))
    save_config()
    return {"ok": True, "pyth_pro": active}

@app.post("/api/connect_wallet")
def connect_wallet(data: dict):
    """Connect wallet (private key), set Pyth Pro if provided, run
    on-chain registration (approvals + L2 key). Switches bot to LIVE."""
    pk = (data.get("private_key") or "").strip()
    if not pk:
        return JSONResponse({"ok": False, "error": "private_key required"}, status_code=400)
    rpc = (data.get("rpc") or "").strip() or None
    pyth_key = (data.get("pyth_pro_key") or "").strip() or None
    try:
        result = bot.attach_trader(pk, rpc=rpc, pyth_pro_key=pyth_key)
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

@app.post("/api/arm")
def arm():
    return JSONResponse(bot.arm())

@app.post("/api/disarm")
def disarm():
    return JSONResponse(bot.disarm())

@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<title>Polymarket 5-Min · Trading Desk</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<link rel=preconnect href=https://fonts.googleapis.com>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel=stylesheet>
<style>
:root{
 --bg:#06080d;--bg2:#0a0e16;--panel:#0e131d;--panel2:#111826;--line:#1b2433;--line2:#243047;
 --txt:#e6edf6;--txt2:#aab7c8;--dim:#64748b;--dimmer:#465468;
 --grn:#26d07c;--grn2:#0e8a4f;--red:#ff5470;--red2:#b32742;--yel:#ffc857;--blu:#4d9fff;--acc:#a974ff;--org:#ff8c42;--cyan:#22d3ee;
 --glow-grn:rgba(38,208,124,.15);--glow-red:rgba(255,84,112,.15);--glow-blu:rgba(77,159,255,.12);
}
*{box-sizing:border-box;margin:0;padding:0}
body{background:radial-gradient(1200px 600px at 80% -10%,#0d1828 0,var(--bg) 55%),var(--bg);
 color:var(--txt);font:14px/1.55 Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased;min-height:100vh}
.mono{font-family:'JetBrains Mono',ui-monospace,monospace;font-variant-numeric:tabular-nums}
::-webkit-scrollbar{width:9px;height:9px}::-webkit-scrollbar-thumb{background:#1f2a3c;border-radius:6px}::-webkit-scrollbar-track{background:transparent}

/* ===== top bar ===== */
.topbar{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:16px;flex-wrap:wrap;
 padding:14px 24px;background:rgba(8,11,18,.82);backdrop-filter:blur(16px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:11px}
.logo{width:34px;height:34px;border-radius:9px;background:linear-gradient(135deg,var(--acc),var(--blu));
 display:grid;place-items:center;font-weight:800;font-size:15px;color:#fff;box-shadow:0 0 22px rgba(169,116,255,.35)}
.brand h1{font-size:14.5px;font-weight:700;letter-spacing:.2px;line-height:1.1}
.brand .sub{font-size:10.5px;color:var(--dim);letter-spacing:1.5px;font-weight:600;text-transform:uppercase}
.statusdot{width:8px;height:8px;border-radius:50%;background:var(--dimmer);box-shadow:0 0 0 0 transparent;transition:.3s}
.statusdot.live{background:var(--grn);box-shadow:0 0 12px var(--grn);animation:pulse 1.8s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}
.modechip{font:600 10.5px 'JetBrains Mono';letter-spacing:1px;padding:5px 11px;border-radius:7px;
 background:#10203a;color:var(--blu);border:1px solid #1d3a63}
.modechip.armed{background:rgba(255,84,112,.12);color:var(--red);border-color:var(--red2)}
.spacer{flex:1}
.ctrls{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.stakebox{display:flex;align-items:center;gap:7px;padding:0 12px;height:38px;background:var(--panel);
 border:1px solid var(--line);border-radius:9px}
.stakebox label{font-size:11px;color:var(--dim);font-weight:600}
.stakebox input{width:62px;height:100%;background:transparent;border:0;color:var(--txt);outline:none;
 font:600 14px 'JetBrains Mono';text-align:right}
.btn{height:38px;padding:0 16px;border-radius:9px;border:1px solid var(--line);background:var(--panel);
 color:var(--txt2);font:600 12.5px Inter;cursor:pointer;display:inline-flex;align-items:center;gap:7px;
 transition:.15s;white-space:nowrap}
.btn:hover{border-color:var(--line2);background:var(--panel2);color:var(--txt);transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn.start{background:linear-gradient(180deg,#16241a,#10261a);color:var(--grn);border-color:#1e5234}
.btn.start:hover{box-shadow:0 4px 16px var(--glow-grn)}
.btn.stop{background:#1a1014;color:var(--red);border-color:#3a1620}
.btn.arm{background:linear-gradient(180deg,#241016,#1a0c10);color:var(--red);border-color:var(--red2);font-weight:700}
.btn.arm.on{background:linear-gradient(180deg,#0e2a1a,#0a2114);color:var(--grn);border-color:var(--grn2);
 box-shadow:0 0 18px var(--glow-grn)}
.btn.tf{font-weight:600}
.btn.ghost{background:transparent}

/* ===== layout ===== */
.wrap{padding:22px 24px;display:grid;gap:18px;grid-template-columns:1fr;max-width:1500px;margin:0 auto}
.stats{display:grid;gap:14px;grid-template-columns:repeat(6,1fr)}
@media(max-width:1100px){.stats{grid-template-columns:repeat(3,1fr)}}
.tile{position:relative;background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);
 border-radius:14px;padding:16px 17px;overflow:hidden}
.tile::before{content:'';position:absolute;inset:0 auto auto 0;width:3px;height:100%;background:var(--blu);opacity:.55}
.tile.g::before{background:var(--grn)}.tile.r::before{background:var(--red)}.tile.o::before{background:var(--org)}.tile.a::before{background:var(--acc)}
.tile .lbl{font-size:10.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.8px;font-weight:600}
.tile .num{font:700 27px 'JetBrains Mono';margin-top:7px;letter-spacing:-.5px}
.tile .num.g{color:var(--grn)}.tile .num.r{color:var(--red)}.tile .num.b{color:var(--blu)}.tile .num.o{color:var(--org)}.tile .num.a{color:var(--acc)}
.tile .sub{font-size:11px;color:var(--dimmer);margin-top:5px;font-weight:500}

/* ===== panels ===== */
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.phead{display:flex;align-items:center;justify-content:space-between;padding:13px 17px;border-bottom:1px solid var(--line);background:var(--bg2)}
.phead h2{font-size:12px;font-weight:700;letter-spacing:.4px;text-transform:uppercase;color:var(--txt2);display:flex;align-items:center;gap:8px}
.phead .hint{font-size:10.5px;color:var(--dimmer)}
.pbody{padding:16px 17px}
.cols2{display:grid;gap:16px;grid-template-columns:1fr 1fr}
@media(max-width:900px){.cols2{grid-template-columns:1fr}}
.cols2b{display:grid;gap:18px;grid-template-columns:1.55fr 1fr}
@media(max-width:1100px){.cols2b{grid-template-columns:1fr}}

/* ===== config rows ===== */
.field{display:flex;flex-direction:column;gap:6px}
.field label{font-size:10.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.6px;font-weight:600}
.row{display:flex;gap:9px;align-items:center;flex-wrap:wrap}
.inp{height:38px;padding:0 13px;background:var(--bg);border:1px solid var(--line);border-radius:9px;
 color:var(--txt);outline:none;font:500 13px 'JetBrains Mono';transition:.15s;flex:1;min-width:0}
.inp:focus{border-color:var(--blu);box-shadow:0 0 0 3px var(--glow-blu)}
.inp::placeholder{color:var(--dimmer);font-family:Inter}
.tag{font:600 10.5px 'JetBrains Mono';letter-spacing:.5px;padding:5px 10px;border-radius:7px}
.tag.med{background:#10203a;color:var(--blu)}.tag.high{background:rgba(38,208,124,.13);color:var(--grn)}
.statusline{font-size:12px;color:var(--dim);padding:10px 12px;background:var(--bg);border:1px solid var(--line);border-radius:9px;line-height:1.6}
.statusline.ok{color:var(--grn);border-color:#163a26}.statusline.err{color:var(--red);border-color:#3a1620}

/* ===== tables ===== */
.tbl{width:100%;border-collapse:collapse;font-size:12.5px}
.tbl thead th{position:sticky;top:0;background:var(--bg2);color:var(--dim);font-weight:600;font-size:10px;
 text-transform:uppercase;letter-spacing:.7px;text-align:left;padding:10px 13px;border-bottom:1px solid var(--line);z-index:1}
.tbl tbody td{padding:11px 13px;border-bottom:1px solid #131b28;font-family:'JetBrains Mono';color:var(--txt2)}
.tbl tbody tr:hover{background:#0d1420}
.tbl .coin{font-weight:700;color:var(--txt);font-family:Inter}
.tbl .empty{color:var(--dimmer);text-align:center;padding:26px;font-family:Inter}
.scroll{max-height:380px;overflow:auto}
.pill{display:inline-flex;align-items:center;gap:4px;font:600 10.5px 'JetBrains Mono';padding:3px 9px;border-radius:6px;letter-spacing:.3px}
.pill.up{background:rgba(38,208,124,.13);color:var(--grn)}.pill.down{background:rgba(255,84,112,.13);color:var(--red)}
.pill.low{background:rgba(255,200,87,.13);color:var(--yel)}.pill.high{background:rgba(38,208,124,.13);color:var(--grn)}
.pill.med{background:#10203a;color:var(--blu)}.pill.dash{background:#161e2c;color:var(--dimmer)}
.pos{color:var(--grn)}.neg{color:var(--red)}

/* ===== log ===== */
.log{height:360px;overflow:auto;font:12px/1.7 'JetBrains Mono';padding:14px 16px;background:var(--bg)}
.log div{color:var(--dim);padding:1px 0;border-left:2px solid transparent;padding-left:10px}
.log div:first-child{color:var(--txt);border-left-color:var(--blu)}
.foot{font-size:11.5px;color:var(--dimmer);text-align:center;padding:8px 0 24px;line-height:1.8}
.foot b{color:var(--dim)}
</style></head><body>

<div class=topbar>
 <div class=brand>
  <div class=logo>P5</div>
  <div><h1>5-Min Split Desk</h1><div class=sub>Polymarket · Pyth × Chainlink</div></div>
 </div>
 <span class=statusdot id=dot></span>
 <span class=modechip id=mode>SIM</span>
 <span class=spacer></span>
 <div class=ctrls>
  <div class=stakebox><label>STAKE $</label><input type=number id=stakeInput value=10 min=1 step=5 class=mono onchange="updateStake(this.value)"></div>
  <button class="btn tf" id=tfBtn onclick="toggleTF()">🕐 TIME FILTER</button>
  <button class="btn start" onclick="fetch('/api/start',{method:'POST'})">▶ Start</button>
  <button class="btn stop" onclick="fetch('/api/stop',{method:'POST'})">■ Stop</button>
  <button class="btn tf" onclick="resetSim()" style="background:#1d273a;border-color:#2a3a54">🔄 Reset</button>
  <button class="btn arm" id=armBtn onclick="toggleArm()">🔴 Arm Live</button>
 </div>
</div>

<div class=wrap>
 <div class=stats>
  <div class=tile><div class=lbl>Status</div><div class="num" id=status>idle</div><div class=sub id=elapsed></div></div>
  <div class="tile g"><div class=lbl>Total P&amp;L</div><div class="num g" id=pnl>$0.00</div><div class=sub id=pnlper></div></div>
  <div class="tile a"><div class=lbl>Account Fund</div><div class="num a" id=balance>$1,000.00</div><div class=sub>compounded balance</div></div>
  <div class="tile b"><div class=lbl>Win Rate</div><div class="num b" id=wr>0%</div><div class=sub id=wrd></div></div>
  <div class=tile><div class=lbl>Rounds</div><div class="num" id=rounds>0</div><div class=sub id=wls></div></div>
  <div class="tile o"><div class=lbl>Stake / Side</div><div class="num o" id=stake>$10</div><div class=sub id=stakeSub>per 5-min round</div></div>
 </div>

 <div class=cols2>
  <div class=panel>
   <div class=phead><h2>◈ Strategy</h2><span class=tag high id=stratTag>SINGLE</span></div>
   <div class=pbody>
    <div class=row style=margin-bottom:12px>
     <button class=btn id=stratSingle onclick="setStrat('single')" style=flex:1>🛡 Single-Sided</button>
     <button class=btn id=stratSplit onclick="setStrat('split')" style=flex:1>⚖ Split</button>
     <button class=btn id=stratSplitForced onclick="setStrat('split_forced')" style=flex:1>⚡ Forced Split</button>
    </div>
    <div class=row style=margin-bottom:12px>
     <div class=field style=flex:1>
      <label>Min move % (both feeds)</label>
      <input id=minMove type=number step=0.01 min=0.02 class=inp value=0.15 onchange="setStratNum()">
     </div>
     <div class=field style=flex:1>
      <label>Enter at T-seconds</label>
      <input id=entryAt type=number step=1 min=5 class=inp value=20 onchange="setStratNum()">
     </div>
    </div>
    <div class=row style="border-top:1px dashed var(--line);padding-top:12px;margin-bottom:8px">
     <div style="display:flex;align-items:center;gap:8px">
      <input type=checkbox id=compMode onchange="setCompounding(this.checked)" style="width:16px;height:16px;cursor:pointer">
      <label for=compMode style="font-size:11px;font-weight:700;color:var(--txt2);cursor:pointer;text-transform:uppercase;letter-spacing:.5px">Enable Compounding Sizing</label>
     </div>
    </div>
    <div class=row>
     <div class=field style=flex:1>
      <label>Fund Deposited ($)</label>
      <input id=depBal type=number step=10 min=10 class=inp value=1000 onchange="setCompoundingParams()">
     </div>
     <div class=field style=flex:1>
      <label>Risk % / Trade</label>
      <input id=riskPct type=number step=0.05 min=0.05 max=10 class=inp value=0.5 onchange="setCompoundingParams()">
     </div>
    </div>
    <div class=statusline id=stratDesc style=margin-top:12px></div>
   </div>
  </div>

  <div class=panel>
   <div class=phead><h2>⚙ Oracle Feed</h2><span class=tag med id=pythStat>FREE</span></div>
   <div class=pbody>
    <div class=field>
     <label>Pyth Pro API key — optional</label>
     <div class=row>
      <input id=pythKey type=password class=inp placeholder="Paste Pyth Pro key (blank = free Hermes)">
      <button class=btn onclick="setPyth()">Apply</button>
     </div>
    </div>
    <div class=statusline style=margin-top:12px>Key set → low-latency Pro endpoint. Empty or on failure → free Hermes fallback automatically. <b style=color:var(--blu)>Chainlink</b> is the on-chain resolution oracle (read-only, double-standard divergence guard).</div>
   </div>
  </div>
 </div>

 <div class=cols2>
  <div class=panel>
   <div class=phead><h2>🦊 Wallet · Live Trading</h2></div>
   <div class=pbody>
    <div class=field>
     <label>Private key &amp; RPC</label>
     <div class=row>
      <input id=pk type=password class=inp placeholder="0x private key" style="flex:2">
      <input id=rpc type=text class=inp placeholder="Polygon RPC (optional)" style="flex:1.4">
     </div>
     <div class=row style=margin-top:4px>
      <button class=btn onclick="connectMM()">🦊 MetaMask</button>
      <button class="btn start" onclick="connectWallet()" style="flex:1">Connect &amp; Register</button>
     </div>
    </div>
    <div class=statusline id=walletStat style=margin-top:12px>Not connected · <b>SIM mode</b></div>
   </div>
  </div>
  <div class=panel>
   <div class=phead><h2>◷ Watchlist</h2><span class=hint id=trackHint>tracked, awaiting signal</span></div>
   <div class=pbody><div class=statusline id=trackList>No markets tracked yet.</div></div>
  </div>
 </div>

 <div class=cols2b>
  <div class=panel>
   <div class=phead><h2>◆ Active Positions</h2><span class=hint>live oracle feed · 2s poll</span></div>
   <div class=scroll>
    <table class=tbl><thead><tr>
     <th>Coin</th><th>Open</th><th>Pyth</th><th>Chainlink</th><th>Move</th>
     <th>Dir</th><th>Conf</th><th>Method</th><th>Left</th><th>Phase</th>
    </tr></thead><tbody id=pos><tr><td colspan=10 class=empty>Press Start to scan windows…</td></tr></tbody></table>
   </div>
  </div>
  <div class=panel>
   <div class=phead><h2>▤ Activity Log</h2></div>
   <div class=log id=log></div>
  </div>
 </div>

 <div class=panel>
  <div class=phead><h2>↻ Round History</h2><span class=hint>realized P&amp;L</span></div>
  <div class=scroll style=max-height:320px>
   <table class=tbl><thead><tr>
    <th>Coin</th><th>Dir</th><th>Move %</th><th>Conf</th><th>Method</th><th>Entry</th><th>Exit</th><th>P&amp;L</th>
   </tr></thead><tbody id=hist><tr><td colspan=8 class=empty>No rounds yet</td></tr></tbody></table>
  </div>
 </div>

 <div class=foot>
  <b>Strategy:</b> buy UP+DOWN ≈50¢ → $1/pair · at T-30s read Pyth, gated by Chainlink agreement ·
  HIGH conf → sell loser ≈4¢, hold winner → $1 · LOW conf → bail both ≈48¢.<br>
  Dual-oracle (Pyth × Chainlink) blocks stale/manipulated UI prices.
 </div>
</div>

<script>
function pill(cls,txt){return `<span class="pill ${cls}">${txt}</span>`}
function money(n){return '$'+Number(n||0).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}
async function post(u,b){return fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:b?JSON.stringify(b):undefined})}
async function updateStake(v){await post('/api/settings',{stake:parseFloat(v)})}
async function toggleTF(){const on=document.getElementById('tfBtn').dataset.on==='1';await post('/api/settings',{time_filter:!on})}
async function setStrat(s){await post('/api/settings',{strategy:s})}
async function setStratNum(){
 await post('/api/settings',{
  single_min_move:parseFloat(document.getElementById('minMove').value),
  single_entry_at:parseInt(document.getElementById('entryAt').value)
 });
}
async function setCompounding(compounding){
  await post('/api/settings',{compounding});
}
async function setCompoundingParams(){
  await post('/api/settings',{
    deposit_balance:parseFloat(document.getElementById('depBal').value),
    risk_pct:parseFloat(document.getElementById('riskPct').value)
  });
}
async function resetSim(){
  if(!confirm('🔄 Reset simulation?\\n\\nThis will clear the account balance back to $1,000, wipe all round history logs, and reset wins/losses. Continue?'))return;
  const j=await(await post('/api/reset')).json();
  if(j.ok) {
    alert('Simulation reset successfully.');
  }
}
async function setPyth(){
 const key=document.getElementById('pythKey').value.trim();
 const j=await(await post('/api/pyth_pro',{key})).json();
 alert(j.pyth_pro?'Pyth PRO enabled — free is now fallback':'Pyth PRO disabled — using FREE endpoint');
}
async function connectMM(){
 if(!window.ethereum){alert('MetaMask not detected in this browser.');return}
 try{
  const a=await window.ethereum.request({method:'eth_requestAccounts'});
  await window.ethereum.request({method:'wallet_switchEthereumChain',params:[{chainId:'0x89'}]}).catch(()=>{});
  document.getElementById('walletStat').innerHTML=
   'MetaMask '+a[0].slice(0,8)+'… on Polygon. <b>Paste this wallet&rsquo;s private key below</b> — '+
   'the server signs CLOB orders (MetaMask can&rsquo;t sign server-side). Account Details → Show private key.';
 }catch(e){alert('MetaMask error: '+e.message)}
}
async function connectWallet(){
 const pk=document.getElementById('pk').value.trim();
 const rpc=document.getElementById('rpc').value.trim();
 const pyth_pro_key=document.getElementById('pythKey').value.trim();
 if(!pk){alert('Enter a private key (0x…) to enable live trading.');return}
 const ws=document.getElementById('walletStat');
 ws.className='statusline';ws.textContent='Connecting + registering on-chain (approvals)… up to 1-2 min…';
 try{
  const j=await(await post('/api/connect_wallet',{private_key:pk,rpc,pyth_pro_key})).json();
  if(j.ok){
   ws.className='statusline ok';
   ws.innerHTML='✓ <b>READY</b> '+j.address.slice(0,10)+'… · USDC '+money(j.usdc)+' · MATIC '+(j.matic||0).toFixed(4)+
    '<br><span style="color:var(--dimmer);font-size:11px">'+(j.steps||[]).join(' · ')+'</span>';
   document.getElementById('pk').value='';
  }else{
   ws.className='statusline err';
   ws.innerHTML='✗ '+(j.error||'failed')+'<br><span style="color:var(--dimmer);font-size:11px">'+((j.steps||[]).join(' · '))+'</span>';
  }
 }catch(e){ws.className='statusline err';ws.textContent='✗ '+e.message}
}
async function toggleArm(){
 const armed=document.getElementById('armBtn').dataset.armed==='1';
 if(!armed){
  if(!confirm('⚠ ARM LIVE TRADING?\\n\\nFires REAL orders with REAL money on every qualifying 5-min window. Wallet must be connected + registered. Continue?'))return;
  const j=await(await post('/api/arm')).json();
  if(!j.ok)alert('Cannot arm: '+(j.error||'connect + register a wallet first'));
 }else{await post('/api/disarm')}
}
function setStake(v){const el=document.getElementById('stakeInput');if(document.activeElement!==el)el.value=v}

async function tick(){
 let s;try{s=await(await fetch('/api/state')).json()}catch(e){return}
 const run=s.running;
 document.getElementById('dot').className='statusdot'+(run?' live':'');
 document.getElementById('status').textContent=run?'RUNNING':'stopped';
 document.getElementById('status').style.color=run?'var(--grn)':'var(--txt2)';
 const md=document.getElementById('mode');
 md.textContent=(s.armed?'LIVE · ARMED':(s.mode||'sim').toUpperCase())+(run?' · ON':'');
 md.className='modechip'+(s.armed?' armed':'');
 document.getElementById('elapsed').textContent=s.elapsed_s?fmtDur(s.elapsed_s):'';
 const pnl=s.total_pnl||0;
 const pe=document.getElementById('pnl');pe.textContent=money(pnl);pe.className='num '+(pnl>=0?'g':'r');
 document.querySelector('#pnl').closest('.tile').className='tile '+(pnl>=0?'g':'r');
 document.getElementById('pnlper').textContent=s.total_rounds?money(pnl/s.total_rounds)+' / round':'';
 
 // update compounded balance
 const bal=document.getElementById('balance');
 if(bal){
   bal.textContent=money(s.deposit_balance);
   bal.closest('.tile').className='tile '+(s.deposit_balance>=1000?'g':'r');
 }

 document.getElementById('wr').textContent=(s.win_rate||0)+'%';
 document.getElementById('wrd').textContent=s.wins+'W · '+s.losses+'L · '+s.skips+'S';
 document.getElementById('rounds').textContent=s.total_rounds;
 document.getElementById('wls').textContent=(s.coins||[]).join(' · ');
 document.getElementById('stake').textContent='$'+s.stake_per_side.toFixed(2);
 
 const ss=document.getElementById('stakeSub');
 if(ss)ss.textContent=s.compounding?'compounded stake':'fixed stake';

 setStake(s.stake_per_side);
 // pyth
 const pp=document.getElementById('pythStat');
 pp.textContent=s.pyth_pro?'PRO':'FREE';pp.className='tag '+(s.pyth_pro?'high':'med');
 // strategy panel
 const strat=s.strategy||'single';
 const st=document.getElementById('stratTag');
 if(st){st.textContent=strat.toUpperCase();st.className='tag '+(strat==='single'?'high':(strat==='split_forced'?'high':'med'));}
 const bS=document.getElementById('stratSingle'),bP=document.getElementById('stratSplit'),bF=document.getElementById('stratSplitForced');
 if(bS&&bP&&bF){
  bS.style.borderColor=strat==='single'?'#1e5234':'var(--line)';
  bS.style.color=strat==='single'?'var(--grn)':'var(--txt2)';
  bP.style.borderColor=strat==='split'?'#3a1620':'var(--line)';
  bP.style.color=strat==='split'?'var(--yel)':'var(--txt2)';
  bF.style.borderColor=strat==='split_forced'?'#3a2c16':'var(--line)';
  bF.style.color=strat==='split_forced'?'var(--org)':'var(--txt2)';
 }
 const mm=document.getElementById('minMove'),ea=document.getElementById('entryAt');
 if(mm&&document.activeElement!==mm&&s.single_min_move!=null)mm.value=s.single_min_move.toFixed(2);
 if(ea&&document.activeElement!==ea&&s.single_entry_at!=null)ea.value=s.single_entry_at;
 
 // sync compounding form inputs
 const cm=document.getElementById('compMode');
 if(cm&&document.activeElement!==cm)cm.checked=!!s.compounding;
 const db=document.getElementById('depBal'),rp=document.getElementById('riskPct');
 if(db&&document.activeElement!==db&&s.deposit_balance!=null)db.value=s.deposit_balance.toFixed(2);
 if(rp&&document.activeElement!==rp&&s.risk_pct!=null)rp.value=s.risk_pct.toFixed(2);

 const sd=document.getElementById('stratDesc');
 if(sd){
  sd.className='statusline'+(strat==='single'?' ok':'');
  if (strat === 'single') {
   sd.innerHTML = '🛡 <b>Liquidation-proof.</b> Waits until T-'+s.single_entry_at+'s, enters ONLY the side both Pyth + Chainlink confirm is winning by ≥'+s.single_min_move+'% with dynamic EV edge estimation. Never holds a side that can flip to $0 — worst case is one capped entry loss, no cascade.';
  } else if (strat === 'split') {
   sd.innerHTML = '⚖ <b>Legacy split.</b> Buys both sides at ~50¢, sells the loser late under HIGH/MEDIUM confidence. If LOW confidence, holds both sides to close for $0.00 P&L.';
  } else if (strat === 'split_forced') {
   sd.innerHTML = '⚡ <b>Forced Split.</b> Buys both sides at ~50¢, and ALWAYS exits the losing side if feeds agree on direction (even if move is tiny like 0.01% / 50-50 odds). No bail-out unless feeds diverge at T-5s.';
  }
 }
 // watchlist
 const tl=document.getElementById('trackList');const trk=s.tracking||[];
 if(tl)tl.innerHTML=trk.length?('Tracking <b style=color:var(--blu)>'+trk.join(', ')+'</b> — waiting for a confirmed ≥'+s.single_min_move+'% move before entering one side.'):'No markets tracked yet.';
 // time filter
 const tf=document.getElementById('tfBtn');const on=s.time_filter;
 tf.dataset.on=on?'1':'0';
 tf.innerHTML=on?'🕐 Filter: ON':'🌐 Filter: 24/7';
 tf.style.color=on?'var(--blu)':'var(--grn)';
 tf.style.borderColor=on?'#1d3a63':'#1e5234';
 // arm
 const ab=document.getElementById('armBtn');
 if(s.armed){ab.dataset.armed='1';ab.innerHTML='● LIVE · Disarm';ab.className='btn arm on'}
 else{ab.dataset.armed='0';ab.innerHTML='🔴 Arm Live';ab.className='btn arm'}
 // wallet
 const w=s.wallet||{};const ws=document.getElementById('walletStat');
 if(w.connected&&w.registered&&!ws.className.includes('err')){
  ws.className='statusline ok';
  ws.innerHTML='✓ <b>'+(s.armed?'LIVE':'READY')+'</b> '+(w.address||'').slice(0,10)+'… · USDC '+
   (w.usdc!=null?money(w.usdc):'?')+' · MATIC '+(w.matic!=null?w.matic.toFixed(4):'?')+(w.error?' · ⚠'+w.error:'');
 }else if(!ws.textContent.includes('registering') && w.connected){
  ws.textContent='connecting…';
 }
 // positions
 const cur=Object.values(s.current||{});
 document.getElementById('pos').innerHTML=cur.length?cur.map(c=>{
  const dir=c.direction||'—'; 
  const conf=c.ev?('EV: '+(c.ev*100).toFixed(1)+'%'):(c.confidence||'—');
  return `<tr><td class=coin>${c.coin}</td>
   <td>${c.open_price?money(c.open_price):'—'}</td>
   <td>${c.current_price?money(c.current_price):'—'}</td>
   <td>${c.chainlink_price?money(c.chainlink_price):'—'}</td>
   <td class="${c.pct_move>0?'pos':(c.pct_move<0?'neg':'')}">${c.pct_move!=null?(c.pct_move>0?'+':'')+c.pct_move.toFixed(3)+'%':'—'}</td>
   <td>${pill(dir==='—'?'dash':dir.toLowerCase(),dir)}</td>
   <td>${pill(c.ev>0.03?'high':'med',conf)}</td>
   <td>${pill(c.entry_method==='SPLIT'?'up':'med',c.entry_method||'—')}</td>
   <td class=mono>${c.secs_left!=null?c.secs_left+'s':'—'}</td>
   <td>${c.phase||'—'}</td></tr>`}).join(''):'<tr><td colspan=10 class=empty>Waiting for next 5-min window…</td></tr>';
 // history
 const h=(s.recent_rounds||[]).slice().reverse();
 document.getElementById('hist').innerHTML=h.length?h.map(r=>{
  const conf=r.ev?('EV: '+(r.ev*100).toFixed(1)+'%'):(r.confidence||'—');
  return `<tr>
  <td class=coin>${r.coin}</td>
  <td>${pill((r.direction||'dash').toLowerCase(),r.direction||'—')}</td>
  <td class="${r.pct_move>0?'pos':(r.pct_move<0?'neg':'')}">${r.pct_move!=null?(r.pct_move>0?'+':'')+r.pct_move.toFixed(3)+'%':'—'}</td>
  <td>${pill((r.confidence||'dash').toLowerCase(),conf)}</td>
  <td>${pill(r.entry_method==='SPLIT'?'up':'med',r.entry_method||'—')}</td>
  <td>${money(r.entry_cost)}</td><td>${money(r.exit_value)}</td>
  <td class="${(r.pnl||0)>=0?'pos':'neg'}" style=font-weight:700>${(r.pnl||0)>=0?'+':''}${money(r.pnl).replace('$','$')}</td></tr>`}).join('')
  :'<tr><td colspan=8 class=empty>No rounds yet</td></tr>';
 document.getElementById('log').innerHTML=(s.events||[]).map(e=>`<div>${e}</div>`).join('');
}
function fmtDur(s){if(s<60)return s+'s';const m=Math.floor(s/60);return m+'m '+(s%60)+'s'}
setInterval(tick,1500);tick();
</script></body></html>"""

if __name__ == "__main__":
    print(f"Polymarket 5-Min Bot [{'LIVE' if LIVE else 'SIM'}] -> http://127.0.0.1:8022")
    uvicorn.run(app, host="127.0.0.1", port=8022, log_level="warning")
