# SPDX-License-Identifier: Apache-2.0
"""Bitcoin read/broadcast proxy for the deposit page: the visitor's browser talks only
to this API, which asks public Esplora indexers (BTC_INDEXERS, in order of preference).

An indexer that cannot be reached (network error, timeout, HTTP 5xx or 429) is skipped
and the next one is asked. Any other answer, including a rejected transaction, is final.
Only mainnet native SegWit addresses (P2WPKH bc1q…, P2TR bc1p…) are accepted."""

import json
import logging
import re
import urllib.error
import urllib.request

from satoshifi.common import settings
from satoshifi.common.http import ApiError, ok

log = logging.getLogger()

TIMEOUT_S = 5
MAX_TX_HEX = 200_000          # 100 kB transaction, far above a deposit
MAX_UTXOS = 500
TXID_RE = re.compile(r"^[0-9a-f]{64}$")
HEX_RE = re.compile(r"^(?:[0-9a-f]{2})+$")
BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BECH32_CONST = 1
BECH32M_CONST = 0x2BC830A3


class Unreachable(Exception):
    pass


def indexers() -> list:
    raw = settings.env("BTC_INDEXERS")
    urls = [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]
    if not urls or any(not u.startswith("https://") for u in urls):
        raise settings.ConfigError("BTC_INDEXERS must be a comma-separated list of https:// URLs")
    return urls


def _polymod(values) -> int:
    gen = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if (top >> i) & 1 else 0
    return chk


def _convertbits(data, frombits, tobits):
    acc = bits = 0
    out = []
    maxv = (1 << tobits) - 1
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            out.append((acc >> bits) & maxv)
    if bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return out


def address_script(address: str) -> str:
    """scriptPubKey hex of a mainnet P2WPKH or P2TR address; ApiError otherwise."""
    if not isinstance(address, str) or len(address) > 90 or address.lower() != address or not address.startswith("bc1"):
        raise ApiError("BAD_REQUEST", "address must be a lowercase mainnet bc1q or bc1p address")
    data = [BECH32_CHARSET.find(c) for c in address[3:]]
    if len(data) < 7 or -1 in data:
        raise ApiError("BAD_REQUEST", "address is not bech32")
    hrp = [ord(c) >> 5 for c in "bc"] + [0] + [ord(c) & 31 for c in "bc"]
    const = _polymod(hrp + data)
    version = data[0]
    program = _convertbits(data[1:-6], 5, 8)
    if program is None:
        raise ApiError("BAD_REQUEST", "address padding is invalid")
    if version == 0 and const == BECH32_CONST and len(program) == 20:
        return "0014" + bytes(program).hex()
    if version == 1 and const == BECH32M_CONST and len(program) == 32:
        return "5120" + bytes(program).hex()
    raise ApiError("BAD_REQUEST", "only P2WPKH (bc1q) and P2TR (bc1p) addresses are accepted")


def _request(base: str, path: str, data: bytes = None) -> tuple:
    req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET",
                                 headers={"Content-Type": "text/plain"} if data is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return resp.status, resp.read(1_000_000)
    except urllib.error.HTTPError as exc:
        body = exc.read(4096)
        if exc.code >= 500 or exc.code == 429:
            raise Unreachable("%s %s: HTTP %s" % (base, path, exc.code)) from None
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Unreachable("%s %s: %s" % (base, path, exc)) from None


def fetch(path: str, data: bytes = None) -> tuple:
    """(status, body) from the first indexer that answers."""
    failures = []
    for base in indexers():
        try:
            return _request(base, path, data)
        except Unreachable as exc:
            failures.append(str(exc))
            log.info("indexer unreachable: %s", exc)
    raise ApiError("UPSTREAM_UNAVAILABLE", "; ".join(failures))


def _json(path: str):
    status, body = fetch(path)
    if not 200 <= status < 300:
        raise ApiError("BAD_REQUEST", "indexer answered HTTP %s for %s" % (status, path))
    try:
        return json.loads(body)
    except ValueError:
        raise ApiError("UPSTREAM_UNAVAILABLE", "indexer returned invalid JSON for %s" % path) from None


def _tip() -> int:
    status, body = fetch("/blocks/tip/height")
    text = body.decode("ascii", "replace").strip()
    if not 200 <= status < 300 or not text.isdigit():
        raise ApiError("UPSTREAM_UNAVAILABLE", "tip height unavailable")
    return int(text)


def get_fees(event):
    raw = _json("/fee-estimates")
    if not isinstance(raw, dict):
        raise ApiError("UPSTREAM_UNAVAILABLE", "fee estimates are not an object")
    rates = {}
    for target, rate in raw.items():
        if str(target).isdigit() and isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
            rates[int(target)] = float(rate)
    needed = {"fast": 1, "normal": 6, "cheap": 144}
    missing = [t for t in needed.values() if not any(k <= t for k in rates)]
    if missing:
        raise ApiError("UPSTREAM_UNAVAILABLE", "fee estimates lack targets %s" % missing)
    # Rate for a target is the estimate of the largest available target not above it.
    pick = lambda t: rates[max(k for k in rates if k <= t)]
    return ok(fees={name: pick(t) for name, t in needed.items()}, unit="sat/vB")


def get_utxos(event):
    address = (event.get("pathParameters") or {}).get("address", "")
    script = address_script(address)
    rows = _json("/address/%s/utxo" % address)
    if not isinstance(rows, list) or len(rows) > MAX_UTXOS:
        raise ApiError("BAD_REQUEST", "unexpected UTXO list (more than %s entries?)" % MAX_UTXOS)
    tip = _tip()
    out = []
    for r in rows:
        st = r.get("status") or {}
        if not (isinstance(r.get("txid"), str) and TXID_RE.match(r["txid"]) and isinstance(r.get("vout"), int)
                and isinstance(r.get("value"), int) and r["value"] > 0):
            raise ApiError("UPSTREAM_UNAVAILABLE", "malformed UTXO from indexer")
        height = st.get("block_height") if st.get("confirmed") else None
        out.append({"txid": r["txid"], "vout": r["vout"], "value": r["value"],
                    "confirmations": tip - height + 1 if isinstance(height, int) else 0})
    return ok(address=address, script=script, tip=tip, utxos=out)


def get_tx(event):
    txid = (event.get("pathParameters") or {}).get("txid", "")
    if not TXID_RE.match(txid):
        raise ApiError("BAD_REQUEST", "txid must be 64 lowercase hex characters")
    # /tx/{txid}/status answers {"confirmed": false} even for unknown transactions; /tx/{txid} answers 404.
    status, body = fetch("/tx/%s" % txid)
    if status == 404:
        return ok(txid=txid, known=False, confirmations=0)
    if not 200 <= status < 300:
        raise ApiError("BAD_REQUEST", "indexer answered HTTP %s" % status)
    try:
        st = json.loads(body).get("status") or {}
    except (ValueError, AttributeError):
        raise ApiError("UPSTREAM_UNAVAILABLE", "indexer returned invalid JSON") from None
    height = st.get("block_height") if st.get("confirmed") else None
    confirmations = _tip() - height + 1 if isinstance(height, int) else 0
    return ok(txid=txid, known=True, confirmations=confirmations, block_hash=st.get("block_hash") if height is not None else None)


def get_tx_hex(event):
    """Raw previous transaction for PSBT inputs (non_witness_utxo): wallets built on BDK refuse to sign
    a SegWit v0 input that carries only witness_utxo."""
    txid = (event.get("pathParameters") or {}).get("txid", "")
    if not TXID_RE.match(txid):
        raise ApiError("BAD_REQUEST", "txid must be 64 lowercase hex characters")
    status, body = fetch("/tx/%s/hex" % txid)
    if status == 404:
        raise ApiError("TX_NOT_FOUND", "transaction not found")
    text = body.decode("ascii", "replace").strip().lower()
    if not 200 <= status < 300 or not HEX_RE.match(text):
        raise ApiError("UPSTREAM_UNAVAILABLE", "indexer returned no transaction hex")
    return ok(txid=txid, hex=text)


def post_tx(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raise ApiError("BAD_REQUEST", "send the transaction as JSON")
    if len(body) > MAX_TX_HEX + 100:
        raise ApiError("PAYLOAD_TOO_LARGE")
    try:
        doc = json.loads(body)
    except ValueError:
        raise ApiError("BAD_REQUEST", "body must be JSON {\"hex\": ...}") from None
    raw = doc.get("hex") if isinstance(doc, dict) and set(doc) == {"hex"} else None
    if not isinstance(raw, str) or not HEX_RE.match(raw) or len(raw) > MAX_TX_HEX:
        raise ApiError("BAD_REQUEST", "hex must be a lowercase hex transaction")
    status, answer = fetch("/tx", raw.encode("ascii"))
    text = answer.decode("utf-8", "replace").strip()
    if not 200 <= status < 300 or not TXID_RE.match(text):
        raise ApiError("TX_REJECTED", text[:300])
    return ok(txid=text)


ROUTES = {
    "GET /v1/btc/fees": get_fees,
    "GET /v1/btc/address/{address}/utxo": get_utxos,
    "GET /v1/btc/tx/{txid}": get_tx,
    "GET /v1/btc/tx/{txid}/hex": get_tx_hex,
    "POST /v1/btc/tx": post_tx,
}
