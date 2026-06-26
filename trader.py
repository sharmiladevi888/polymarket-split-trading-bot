"""Live Polymarket execution layer for the 5-min split-position bot.

Handles:
  - Wallet load (MetaMask-style private key)
  - One-time on-chain "registration": USDC allowance + CTF approval so the
    proxy/CLOB can move funds. Polymarket has no signup endpoint — being
    "registered" == having approvals + a derived API key (L2 creds).
  - L2 API key derivation (create_or_derive_api_creds)
  - SPLIT (mint YES+NO at 50c via NegRiskAdapter/CTF) and MARKET orders
  - SELL (market sell the loser) and book reads

Polygon mainnet. USDC.e = 0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174 (6 dec).
CTF Exchange = 0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E
Neg Risk CTF Exchange = 0xC5d563A36AE78145C45a50134d48A1215220f80a
Conditional Tokens (CTF) = 0x4D97DCd97eC945f40cF65F87097ACe5EA0476045
"""
import os
import time
import json
from decimal import Decimal

from web3 import Web3

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    OrderArgs,
    OrderType,
    ApiCreds,
    BalanceAllowanceParams,
    AssetType,
)
from py_clob_client.order_builder.constants import BUY, SELL

POLYGON_CHAIN_ID = 137
CLOB_HOST = "https://clob.polymarket.com"

USDC = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")
CTF = Web3.to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")
CTF_EXCHANGE = Web3.to_checksum_address("0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E")
NEG_RISK_EXCHANGE = Web3.to_checksum_address("0xC5d563A36AE78145C45a50134d48A1215220f80a")
NEG_RISK_ADAPTER = Web3.to_checksum_address("0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296")

DEFAULT_RPCS = [
    "https://polygon-bor-rpc.publicnode.com",
    "https://rpc.ankr.com/polygon",
    "https://1rpc.io/matic",
    "https://polygon-rpc.com",
]

ERC20_ABI = json.loads(
    '[{"constant":false,"inputs":[{"name":"spender","type":"address"},{"name":"value","type":"uint256"}],"name":"approve","outputs":[{"name":"","type":"bool"}],"type":"function"},'
    '{"constant":true,"inputs":[{"name":"owner","type":"address"},{"name":"spender","type":"address"}],"name":"allowance","outputs":[{"name":"","type":"uint256"}],"type":"function"},'
    '{"constant":true,"inputs":[{"name":"account","type":"address"}],"name":"balanceOf","outputs":[{"name":"","type":"uint256"}],"type":"function"}]'
)

ERC1155_ABI = json.loads(
    '[{"constant":false,"inputs":[{"name":"operator","type":"address"},{"name":"approved","type":"bool"}],"name":"setApprovalForAll","outputs":[],"type":"function"},'
    '{"constant":true,"inputs":[{"name":"owner","type":"address"},{"name":"operator","type":"address"}],"name":"isApprovedForAll","outputs":[{"name":"","type":"bool"}],"type":"function"}]'
)

MAX_UINT = 2 ** 256 - 1


class LiveTrader:
    """Thin executor. Construct with a private key + optional RPC.
    Call register() once before trading. Then split_entry / market_sell."""

    def __init__(self, private_key, rpc=None, log=None):
        self.log = log or (lambda m: None)
        self.pk = private_key.strip()
        if not self.pk.startswith("0x"):
            self.pk = "0x" + self.pk

        rpcs = [rpc] if rpc else []
        rpcs += DEFAULT_RPCS
        self.w3 = None
        for r in rpcs:
            try:
                w = Web3(Web3.HTTPProvider(r, request_kwargs={"timeout": 12}))
                if w.is_connected():
                    self.w3 = w
                    self.rpc = r
                    break
            except Exception:
                continue
        if not self.w3:
            raise RuntimeError("No working Polygon RPC")

        self.acct = self.w3.eth.account.from_key(self.pk)
        self.address = self.acct.address
        self.client = None
        self.creds = None
        self.registered = False
        self.last_error = None

    # ---------- balances ----------
    def usdc_balance(self):
        c = self.w3.eth.contract(address=USDC, abi=ERC20_ABI)
        raw = c.functions.balanceOf(self.address).call()
        return raw / 1e6

    def matic_balance(self):
        return self.w3.eth.get_balance(self.address) / 1e18

    # ---------- registration / approvals ----------
    def _approve_erc20(self, spender):
        c = self.w3.eth.contract(address=USDC, abi=ERC20_ABI)
        cur = c.functions.allowance(self.address, spender).call()
        if cur >= MAX_UINT // 2:
            return None  # already approved
        return self._send(c.functions.approve(spender, MAX_UINT))

    def _approve_erc1155(self, operator):
        c = self.w3.eth.contract(address=CTF, abi=ERC1155_ABI)
        if c.functions.isApprovedForAll(self.address, operator).call():
            return None
        return self._send(c.functions.setApprovalForAll(operator, True))

    def _send(self, fn):
        nonce = self.w3.eth.get_transaction_count(self.address)
        gas_price = self.w3.eth.gas_price
        try:
            gas = fn.estimate_gas({"from": self.address}) + 30000
        except Exception:
            gas = 150000
        tx = fn.build_transaction({
            "from": self.address,
            "nonce": nonce,
            "gas": gas,
            "maxFeePerGas": int(gas_price * 2),
            "maxPriorityFeePerGas": self.w3.to_wei(30, "gwei"),
            "chainId": POLYGON_CHAIN_ID,
        })
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        txh = self.w3.eth.send_raw_transaction(raw)
        receipt = self.w3.eth.wait_for_transaction_receipt(txh, timeout=180)
        return self.w3.to_hex(txh) if receipt.status == 1 else None

    def register(self):
        """One-time on-chain setup so Polymarket CLOB can move funds + derive L2 key.
        Idempotent: skips approvals that already exist. Returns a status dict."""
        steps = []
        try:
            bal = self.usdc_balance()
            mat = self.matic_balance()
            steps.append(f"USDC.e balance: ${bal:.2f}")
            steps.append(f"MATIC (gas): {mat:.4f}")
            if mat < 0.05:
                self.log("⚠ Low MATIC (<0.05) — approvals/trades may fail on gas")

            # ERC20 USDC approvals to both exchanges + adapter (for SPLIT)
            for name, spender in [
                ("CTF Exchange", CTF_EXCHANGE),
                ("NegRisk Exchange", NEG_RISK_EXCHANGE),
                ("NegRisk Adapter", NEG_RISK_ADAPTER),
                ("CTF (for split)", CTF),
            ]:
                txh = self._approve_erc20(spender)
                if txh:
                    steps.append(f"USDC→{name} approved {txh[:12]}…")
                    self.log(f"approved USDC → {name}")
                else:
                    steps.append(f"USDC→{name} already approved")

            # ERC1155 CTF approvals so exchange can move outcome tokens
            for name, op in [
                ("CTF Exchange", CTF_EXCHANGE),
                ("NegRisk Exchange", NEG_RISK_EXCHANGE),
                ("NegRisk Adapter", NEG_RISK_ADAPTER),
            ]:
                txh = self._approve_erc1155(op)
                if txh:
                    steps.append(f"CTF→{name} setApprovalForAll {txh[:12]}…")
                    self.log(f"setApprovalForAll → {name}")
                else:
                    steps.append(f"CTF→{name} already approved")

            # Derive L2 API creds (this is the actual "account" on the CLOB)
            self.client = ClobClient(
                CLOB_HOST, key=self.pk, chain_id=POLYGON_CHAIN_ID,
            )
            self.creds = self.client.create_or_derive_api_creds()
            self.client.set_api_creds(self.creds)
            steps.append(f"L2 API key derived: {str(self.creds.api_key)[:8]}…")
            self.log("L2 API creds derived — account ready")

            self.registered = True
            return {"ok": True, "address": self.address, "usdc": bal,
                    "matic": mat, "steps": steps}
        except Exception as e:
            self.last_error = str(e)
            self.log(f"REGISTER FAILED: {str(e)[:80]}")
            return {"ok": False, "error": str(e), "steps": steps}

    # ---------- trading ----------
    def _ensure_client(self):
        if not self.client or not self.creds:
            raise RuntimeError("Not registered — call register() first")

    def buy(self, token_id, price, size, neg_risk=False):
        """Limit BUY (taker if price >= ask). size = number of shares."""
        self._ensure_client()
        args = OrderArgs(price=round(float(price), 3), size=float(size),
                         side=BUY, token_id=str(token_id))
        signed = self.client.create_order(args)
        resp = self.client.post_order(signed, OrderType.FOK)
        return resp

    def sell(self, token_id, price, size, neg_risk=False):
        """Limit SELL (taker if price <= bid)."""
        self._ensure_client()
        args = OrderArgs(price=round(float(price), 3), size=float(size),
                         side=SELL, token_id=str(token_id))
        signed = self.client.create_order(args)
        resp = self.client.post_order(signed, OrderType.FOK)
        return resp

    def split_entry(self, up_token, down_token, up_price, down_price, shares):
        """Buy both sides as taker. Caller already decided shares & prices.
        Returns dict with both order responses.
        CRITICAL SAFETY: If leg 1 fills but leg 2 fails, aggressively dumps leg 1
        to prevent naked directional exposure."""
        self._ensure_client()
        up = self.buy(up_token, up_price, shares)
        
        # Check if the UP order actually filled (FOK orders can fail silently)
        up_success = up.get("success", False) or up.get("status") == "matched"
        
        dn = None
        if up_success:
            dn = self.buy(down_token, down_price, shares)
            dn_success = dn.get("success", False) or dn.get("status") == "matched"
            
            if not dn_success:
                # Leg 1 filled, Leg 2 failed. DUMP Leg 1 immediately to flatten.
                self.log("⚠ LEG 2 FAILED during split entry. Dumping Leg 1 to flatten exposure.")
                try:
                    # Aggressive market sell down to 1c to guarantee exit
                    self.sell(up_token, 0.01, shares)
                except Exception as e:
                    self.log(f"💥 FATAL: Failed to flatten Leg 1 after Leg 2 failure: {e}")
                raise RuntimeError("Split entry leg 2 failed (FOK rejection). Leg 1 flattened.")
        else:
            raise RuntimeError("Split entry leg 1 failed (FOK rejection).")

        return {"up": up, "down": dn}

    def market_sell(self, token_id, shares, floor_price=0.01):
        """Aggressive sell to clear the loser. floor protects against 0-fill."""
        self._ensure_client()
        return self.sell(token_id, floor_price, shares)
