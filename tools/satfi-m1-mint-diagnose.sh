#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, mint operator machine: everything that can stop a BTC -> BTCY issuance, in one READ-ONLY run.
# Changes nothing, sends nothing, prints no key, cookie, password or provider URL.
#   bash satfi-m1-mint-diagnose.sh [deposit txid]          (default: the first satfi-m1 deposit)
set -uo pipefail
# The custodian may run under another macOS/Linux user than the one at the keyboard: run as that user.
if [ ! -d "$HOME/.satoshifi" ]; then
  OWNER=$(ps -A -o user= -o command= | grep -E "satoshifi_(minter|autosign).py" | grep -v grep | awk '{print $1}' | head -1)
  if [ -n "$OWNER" ] && [ "$OWNER" != "$(id -un)" ]; then
    echo "The custodian runs as user '$OWNER', not '$(id -un)'. Re-running as '$OWNER' (sudo may ask for YOUR password)."
    exec sudo -u "$OWNER" -H bash "$0" "$@"
  fi
  echo "STOP: no ~/.satoshifi for $(id -un) and no running custodian found"; exit 1
fi
H="$HOME/.satoshifi"; SDK="$HOME/satfi-sdk"; RUN="$H/run"
PY="$SDK/signer-agent/.venv/bin/python"; FS="$SDK/signer-agent/.venv/bin/frost-signer"
BOARD=0xf2579DF58287563DD7D41e3032dd4BEC52383719
ADMISSION=0xb94b139d7C954D803C0E845842F664019609ed0d
ADAPTER=0x851E364287f1CD6aB08A593DA1D5086721Ce4791
TXID="${1:-5cf4e5f36e66749279d708ccfcc2b2001fb31b339461ee7b299008714daa8981}"
P="$H/participants/$(echo $BOARD | tr 'A-F' 'a-f')"
hide() { sed -E 's#[a-z][a-z0-9+.-]*://[^ "'"'"',}]+#<url>#g'; }
sec() { printf '\n== %s\n' "$*"; }
cd "$SDK" || { echo "STOP: $SDK not found"; exit 1; }
PORT=$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1]))["bitcoin_shim_port"])' "$SDK/tools/satoshifi-start.json")

sec "1. machine and code"
echo "host $(hostname)  $(date '+%F %T %z')  code $(git -C "$SDK" rev-parse --short HEAD 2>/dev/null)  local changes: $(git -C "$SDK" status --porcelain 2>/dev/null | grep -vc '^??')"
for f in identity.json minter.json withdrawals.json btc-payments.json btc-registry.pinned archive-daily-credits evm-rpc.url btc-rpc.cookie; do
  [ -e "$H/$f" ] && printf 'has %s  ' "$f" || printf 'MISSING %s  ' "$f"; done; echo
for f in btc_ceremony.enc evm_ceremony.enc conf_ceremony.enc password; do
  [ -e "$P/$f" ] && printf 'has %s  ' "$f" || printf 'MISSING %s  ' "$f"; done; echo
"$PY" -c 'import json,sys;d=json.load(open(sys.argv[1]));print("minter.json:",json.dumps(d,sort_keys=True))' "$H/minter.json" 2>&1 | hide

sec "2. services (supervisors, restarts in 24 h)"
bash "$SDK/tools/satoshifi-check.sh" 2>&1 | grep -E "✔|✖|!|надзор|работает|не работает|остановлен" | grep -v "Лог церемонии" | head -14 | hide

sec "3. processes of the sign role"
ps -A -o pid= -o etime= -o command= | grep -E "satoshifi_(minter|autosign).py|frost-signer dkg" | grep -v grep \
  | awk '{c=""; for(i=3;i<=NF && i<9;i++) c=c" "$i; print $1, "up "$2, c}' | hide

sec "4. Ethereum through the local router, relay, operator"
"$PY" - "$RUN/router.url" "$H/identity.json" "$ADMISSION" "$ADAPTER" <<'PY' 2>&1 | hide
import json, sys, time
from web3 import Web3
from eth_account import Account
from signer_agent.onboarding import read_private
url, identity, admission, adapter = sys.argv[1:]
w3 = Web3(Web3.HTTPProvider(open(url).read().strip(), request_kwargs=dict(timeout=30)))
def call(to, sig, out):
    from eth_abi import decode
    data = w3.eth.call({"to": Web3.to_checksum_address(to), "data": Web3.keccak(text=sig)[:4]})
    return decode(out, data)
try:
    head = w3.eth.get_block("latest")
    print("router ok: chain", w3.eth.chain_id, "head", head.number, "base fee %.3f gwei" % (head.baseFeePerGas / 1e9))
except Exception as e:
    print("ROUTER FAIL:", type(e).__name__, str(e)[:160]); sys.exit(0)
me = Account.from_key(json.loads(read_private(identity))["private_key"]).address
op = call(admission, "operator()", ["address"])[0]
print("working address", me, "| mint operator", op, "| MATCH" if op.lower() == me.lower() else "| NOT THE OPERATOR")
print("ETH %.5f" % (w3.eth.get_balance(me) / 1e18), "nonce latest", w3.eth.get_transaction_count(me, "latest"),
      "pending", w3.eth.get_transaction_count(me, "pending"))
f = call(adapter, "isFresh()", ["bool"])[0]
s = call("0x5c7446264557b7E7eb279A772d75b3BE1C75a7a9", "freshness()",
         ["bool", "uint256", "uint256", "uint32", "uint64", "uint64", "bool", "bool"])
t = lambda x: time.strftime("%H:%M", time.localtime(x))
print("relay fresh", f, "| last update", t(s[2]), "(%d min ago)" % ((s[1] - s[2]) // 60),
      "| tip header", t(s[3]), "(%d min old)" % ((s[1] - s[3]) // 60), "| limits 60/120 min")
PY
grep ARCHIVE_USAGE "$H/evm_rpc_router.log" 2>/dev/null | tail -1 | "$PY" -c '
import json,sys
for l in sys.stdin:
    d=json.loads(l); print("archive credits today", d.get("credits"), "/", d.get("budget"), "refused", d.get("refused"))
    print("router errors today", d.get("errors") or "none", "| last", (d.get("last_error") or {}).get("key"), (d.get("last_error") or {}).get("at"))' | hide

sec "5. Bitcoin through the local proxy"
"$PY" - "$H" "$TXID" "$PORT" <<'PY' 2>&1 | hide
import sys
from signer_agent.bitcoin_rpc import BitcoinRPC
home, txid, port = sys.argv[1:]
b = BitcoinRPC("http://127.0.0.1:%s" % port, home + "/btc-rpc.cookie", "mainnet")
try:
    print("proxy ok: height", b.call("getblockcount"))
    o = b.call("gettxout", txid, 0, False)
    print("deposit output 0:", "UNSPENT, %d confirmations, %s BTC" % (o["confirmations"], o["value"]) if o else "NOT FOUND/SPENT")
except Exception as e:
    print("PROXY FAIL:", type(e).__name__, str(e)[:160])
PY

sec "6. minter state for the deposit"
"$PY" - "$RUN/minter-progress.json" "$TXID" <<'PY' 2>&1 | hide
import json, sys, time
data = json.load(open(sys.argv[1])); txid = sys.argv[2]
print("scanned to block", data.get("_scanned_to"))
for k, e in data.items():
    if k.startswith(txid):
        now = time.time()
        print(k[:16] + "…", {x: e.get(x) for x in ("phase", "session", "satoshis", "recipient", "alerted")})
        if e.get("deadline"): print("  deadline", time.strftime("%F %H:%M", time.localtime(e["deadline"])), "(%.1f days left)" % ((e["deadline"] - now) / 86400))
        if e.get("retry_at"): print("  next attempt in %d s" % max(0, e["retry_at"] - now))
PY

sec "7. sign log, last events (no loop lines)"
grep -v '"loop"' "$H/sign.log" 2>/dev/null | tail -12 | cut -c1-230 | hide

sec "8. SDK view of the mint admission and the relay (read-only commands)"
SB=$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1]))["signing_board"])' "$H/minter.json")
COMMON=(--board "$BOARD" --signing-board "$SB" --role btc_ceremony --rpc "$(cat "$RUN/router.url")"
        --identity-file "$H/identity.json" --state "$P/btc_ceremony.enc" --password-file "$P/password"
        --bitcoin-rpc "http://127.0.0.1:$PORT" --bitcoin-cookie "$H/btc-rpc.cookie")
"$FS" dkg btc-mint-status "${COMMON[@]}" --mint-admission "$ADMISSION" 2>&1 | tail -1 | cut -c1-600 | hide
"$FS" dkg btc-network-status "${COMMON[@]}" 2>&1 | tail -1 | cut -c1-600 | hide
echo; echo "== end"
