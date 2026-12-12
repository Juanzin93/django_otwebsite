# pages/crypto.py
"""Crypto for the Char Bazaar: characters sold for USDC/USDT on Polygon, the buyer's payment paying the seller.

The buyer sends an exact amount (the price plus a tiny unique offset, so every order has its own
amount) to the server's wallet. manage.py crypto_bazaar (every minute, as root) reads the finalized
token transfers into the wallet, matches them to orders, moves the character to the buyer and
pays the seller the price minus the fee from that same money. The wallet never pays out more than
came in for the sale, so it never needs topping up -- except a little POL for network fees.

Only that job reads the wallet's private key (CRYPTO_KEY_FILE, root only); the website just knows
the public address. Transfers that match no order (wrong amount, paid after the character was
sold) wait for staff on /admin/crypto/, because sending crypto back to an exchange address can be lost.
"""
import json
import random
import time
from decimal import ROUND_HALF_UP, Decimal

import requests
from django.conf import settings

TOKENS = {  # Polygon PoS, both 6 decimals
    "usdc": {"name": "USDC", "address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"},
    "usdt": {"name": "USDT", "address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F"},
}
DECIMALS = 6
UNIT = 10 ** DECIMALS
CHAIN_ID = 137
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ADDRESS_RE = __import__("re").compile(r"^0x[0-9a-fA-F]{40}$")


def enabled():
    return bool(settings.CRYPTO_WALLET_ADDRESS)


def units(usd):
    return int((Decimal(str(usd)) * UNIT).to_integral_value(ROUND_HALF_UP))


def usd(units_):
    return (Decimal(int(units_)) / UNIT).quantize(Decimal("0.0001"))


def fee_units(price_units):
    fee = units(Decimal(price_units) / UNIT * Decimal(str(settings.CRYPTO_FEE_PERCENT)) / 100)
    return min(price_units, max(fee, units(settings.CRYPTO_MIN_FEE_USD)))


def token_by_address(addr):
    for key, t in TOKENS.items():
        if t["address"].lower() == (addr or "").lower():
            return key
    return None


# ---- JSON-RPC with fallback ----------------------------------------------------------------------
class RPCError(Exception):
    pass


def rpc(method, params):
    last = None
    for url in settings.CRYPTO_RPC_URLS:
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20)
            d = r.json()
            if "result" in d:
                return d["result"]
            last = d.get("error")
        except (requests.RequestException, ValueError) as e:
            last = str(e)
    raise RPCError(f"{method}: {last}")


def finalized_block():
    return int(rpc("eth_getBlockByNumber", ["finalized", False])["number"], 16)


def transfers_to(wallet, from_block, to_block):
    """Finalized USDC/USDT transfers into the wallet: [{tx, index, token, from, units, block}]."""
    to_topic = "0x" + "0" * 24 + wallet.lower()[2:]
    logs = rpc("eth_getLogs", [{"fromBlock": hex(from_block), "toBlock": hex(to_block),
                                "address": [t["address"] for t in TOKENS.values()],
                                "topics": [TRANSFER_TOPIC, None, to_topic]}])
    out = []
    for lg in logs:
        out.append({"tx": lg["transactionHash"].lower(), "index": int(lg["logIndex"], 16),
                    "token": token_by_address(lg["address"]), "from": "0x" + lg["topics"][1][-40:],
                    "units": int(lg["data"], 16), "block": int(lg["blockNumber"], 16)})
    return out


def token_balance(token, wallet):
    data = "0x70a08231" + "0" * 24 + wallet.lower()[2:]
    return int(rpc("eth_call", [{"to": TOKENS[token]["address"], "data": data}, "latest"]), 16)


def gas_balance(wallet):
    return int(rpc("eth_getBalance", [wallet, "latest"]), 16)  # wei of POL


# ---- sending (only the job, as root, can read the key) -------------------------------------------
def _key():
    with open(settings.CRYPTO_KEY_FILE) as f:
        return f.read().strip()


def send_token(token, to, amount_units, nonce=None, bump=1):
    """Sign and send an ERC-20 transfer. Returns (tx_hash, nonce)."""
    from eth_account import Account
    acct = Account.from_key(_key())
    if acct.address.lower() != settings.CRYPTO_WALLET_ADDRESS.lower():
        raise RPCError("the key file does not belong to CRYPTO_WALLET_ADDRESS")
    if nonce is None:
        nonce = int(rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
    base = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    tip = max(int(rpc("eth_maxPriorityFeePerGas", []), 16), 30 * 10 ** 9) * bump
    data = "0xa9059cbb" + "0" * 24 + to.lower()[2:] + format(int(amount_units), "064x")
    tx = {"chainId": CHAIN_ID, "nonce": nonce, "to": TOKENS[token]["address"], "value": 0, "data": data,
          "gas": 120000, "maxPriorityFeePerGas": tip, "maxFeePerGas": base * 2 * bump + tip, "type": 2}
    signed = acct.sign_transaction(tx)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    tx_hash = rpc("eth_sendRawTransaction", ["0x" + raw.hex().removeprefix("0x")])
    return tx_hash.lower(), nonce


def receipt(tx_hash):
    r = rpc("eth_getTransactionReceipt", [tx_hash])
    if not r:
        return None
    return {"ok": int(r["status"], 16) == 1, "block": int(r["blockNumber"], 16)}


# ---- orders -------------------------------------------------------------------------------------
def unique_amount(db, token, price_units):
    """Price + a small offset no other order of the last 2 days uses, so a payment names its order."""
    recent = {int(r["amount_units"]) for r in db.run(
        "select", "SELECT amount_units FROM crypto_orders WHERE token=%s AND created_at > %s",
        [token, int(time.time()) - 2 * 86400])}
    for _ in range(500):
        amount = price_units + random.randint(1, 999) * 100  # +0.0001 .. +0.0999
        if amount not in recent:
            return amount
    raise RPCError("no free amount, try again in a minute")


def explorer_tx(tx_hash):
    return f"https://polygonscan.com/tx/{tx_hash}"


def payment_uri(token, wallet, amount_units):
    """EIP-681 link most wallets open from a QR code."""
    return f"ethereum:{TOKENS[token]['address']}@{CHAIN_ID}/transfer?address={wallet}&uint256={amount_units}"


def as_json(o):
    return json.dumps(o, default=str)
