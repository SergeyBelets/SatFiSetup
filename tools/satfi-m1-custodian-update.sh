#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, custodian machine, run once: bash ~/satfi-sdk/tools/satfi-m1-custodian-update.sh
#   1. Archive RPC -> Infura: takes the key from INFURA_KEY or asks for it (hidden input, never printed), checks it answers
#      old eth_getLogs on Ethereum mainnet, keeps the previous file as evm-rpc.url.bak-<time>, restarts the router.
#   2. Bitcoin registry: inspect-bitcoin-registry, checks the result against the published satfi-m1 values,
#      then trust-bitcoin-registry with that fingerprint. Writes only the local btc_ceremony state.
# No transactions. Any failed check stops the script and changes nothing further.
# SKIP_ROUTER=1 runs only step 2, SKIP_PIN=1 only step 1 (used by satfi-m1-custodian-apply.sh).
# On success step 2 writes ~/.satoshifi/btc-registry.pinned (the accepted fingerprint).
set -euo pipefail
SDK="$HOME/satfi-sdk"; H="$HOME/.satoshifi"
FS="$SDK/signer-agent/.venv/bin/frost-signer"; PY="$SDK/signer-agent/.venv/bin/python"
BOARD=0xf2579DF58287563DD7D41e3032dd4BEC52383719
BOARD_BLOCK=26554902
P="$H/participants/$(echo $BOARD | tr 'A-F' 'a-f')"
for f in "$FS" "$H/identity.json" "$P/btc_ceremony.enc" "$P/password" "$H/run/router.url" "$H/evm-rpc.url"; do
  [ -e "$f" ] || { echo "STOP: $f not found (is this a satfi-m1 custodian machine?)"; exit 1; }
done

rpc() {  # url method params-json -> result json, or exits
  "$PY" - "$1" "$2" "$3" <<'PY'
import json, sys, urllib.request
url, method, params = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                             {"content-type": "application/json"})
try:
    d = json.loads(urllib.request.urlopen(req, timeout=60).read())
except Exception as exc:
    sys.exit("%s: %s" % (method, type(exc).__name__))
if "error" in d:
    sys.exit("%s: %s" % (method, str(d["error"].get("message"))[:200]))
print(json.dumps(d["result"]))
PY
}

ROUTER=$(cat "$H/run/router.url")
if [ "${SKIP_ROUTER:-}" != 1 ]; then
echo "== 1/2 archive RPC -> Infura"
if [ -n "${INFURA_KEY:-}" ]; then KEY="$INFURA_KEY"; unset INFURA_KEY
else printf "Infura API key (input hidden): "; read -rs KEY < /dev/tty; echo; fi
[[ "$KEY" =~ ^[0-9a-f]{32}$ ]] || { echo "STOP: the key must be 32 lowercase hex characters"; exit 1; }
URL="https://mainnet.infura.io/v3/$KEY"; unset KEY
[ "$(rpc "$URL" eth_chainId '[]')" = '"0x1"' ] || { echo "STOP: not Ethereum mainnet"; exit 1; }
FROM=$(printf '0x%x' "$BOARD_BLOCK"); TO=$(printf '0x%x' $((BOARD_BLOCK + 2000)))
N=$(rpc "$URL" eth_getLogs "[{\"address\":\"$BOARD\",\"fromBlock\":\"$FROM\",\"toBlock\":\"$TO\"}]" | "$PY" -c 'import json,sys;print(len(json.load(sys.stdin)))')
echo "Infura answers old logs: $N board events in 2000 blocks"
cp -p "$H/evm-rpc.url" "$H/evm-rpc.url.bak-$(date +%Y%m%dT%H%M%S)"
( umask 077; printf '%s\n' "$URL" > "$H/evm-rpc.url.new" ) && mv "$H/evm-rpc.url.new" "$H/evm-rpc.url"; unset URL
bash "$SDK/tools/satoshifi-run.sh" stop router
bash "$SDK/tools/satoshifi-run.sh" install
ROUTER=$(cat "$H/run/router.url")
for _ in $(seq 1 30); do rpc "$ROUTER" eth_blockNumber '[]' >/dev/null 2>&1 && break; sleep 2; done
N=$(rpc "$ROUTER" eth_getLogs "[{\"address\":\"$BOARD\",\"fromBlock\":\"$FROM\",\"toBlock\":\"$TO\"}]" | "$PY" -c 'import json,sys;print(len(json.load(sys.stdin)))')
echo "router restarted, old logs through the router: $N events"
fi
[ "${SKIP_PIN:-}" = 1 ] && exit 0

echo "== 2/2 Bitcoin registry"
COMMON=(--board "$BOARD" --role btc_ceremony --rpc "$ROUTER" --identity-file "$H/identity.json"
        --state "$P/btc_ceremony.enc" --password-file "$P/password"
        --bitcoin-rpc http://127.0.0.1:8399 --bitcoin-cookie "$H/btc-rpc.cookie")
OUT=$(mktemp)
"$FS" dkg inspect-bitcoin-registry "${COMMON[@]}" > "$OUT" 2>&1 || true
FP=$("$PY" - "$OUT" <<'PY'
import json, sys
raw = open(sys.argv[1]).read()
d = json.loads(raw[raw.index("{"):])
if d.get("status") == "ERROR":
    sys.exit("STOP, inspect failed: %s %s" % (d.get("code"), d.get("message", "")))
g = d["graph"]
c = {k: v["address"].lower() for k, v in g["contracts"].items()}
expected = {
    "bitcoin_network": (g.get("bitcoin_network"), "mainnet"),
    "chain_id": (g.get("chain_id"), "1"),
    "confirmations": (g.get("bitcoin_confirmations"), {"withdrawal": "6", "deposit": "6"}),
    "escrow": (c.get("escrow"), "0xd86505597015b858bbc760ba10ba1cfdcd0721d7"),
    "batches": (c.get("batches"), "0x5cf59aef9ba74de6b710c943a111b81a1549d17e"),
    "relay": (c.get("relay"), "0x5c7446264557b7e7eb279a772d75b3be1c75a7a9"),
}
bad = [k for k, (got, want) in expected.items() if got != want]
mins = g.get("withdrawal_policy", {})
if str(mins.get("min_p2wpkh_sats")) != "294" or str(mins.get("min_p2tr_sats")) != "330":
    bad.append("withdrawal_policy %s" % mins)
for k, (got, _) in expected.items():
    print("%-16s %s" % (k, got), file=sys.stderr)
print("%-16s %s" % ("withdrawal_policy", mins), file=sys.stderr)
if bad:
    sys.exit("STOP, mismatch, nothing pinned: %s" % bad)
print(d["fingerprint"])
PY
)
rm -f "$OUT"
echo "fingerprint: $FP"
RESULT=$("$FS" dkg trust-bitcoin-registry "${COMMON[@]}" --accept-fingerprint "$FP" | tail -1 | cut -c1-300)
echo "$RESULT"
case "$RESULT" in *BTC_REGISTRY_PINNED*) ( umask 077; printf '%s\n' "$FP" > "$H/btc-registry.pinned" ) ;;
  *) echo "STOP: registry not pinned"; exit 1 ;; esac
echo "DONE"
