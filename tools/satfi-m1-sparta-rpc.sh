#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, ZK worker machine (Sparta): replace the worker's Ethereum RPC (zk-worker.json evm_rpc).
#   bash satfi-m1-sparta-rpc.sh          asks for the new URL without echoing it
# The URL is checked first (mainnet, current head, logs, state), never printed. evm_rpc is not part of
# the worker's stored scope, so only the config changes. Waits (up to 60 min) until no proving stage runs,
# keeps a backup, restarts satfi-zk-worker.service; the needs watcher reads its own public RPC.
set -euo pipefail
BASE="$HOME/satfi-local/m1"; CONF="$BASE/zk-worker.json"; SVC="$BASE/service"
systemctl --user is-active -q satfi-zk-worker.service || { echo "STOP: satfi-zk-worker.service is not running"; exit 1; }
PYBIN=$(tr '\0' '\n' < "$SVC/worker.cmdline" | head -1)
if [ -z "${EVM_RPC:-}" ]; then read -r -s -p "New Ethereum RPC URL (hidden): " EVM_RPC; echo; fi
export EVM_RPC
"$PYBIN" - <<'PY'
import json, os, sys, time, urllib.request
url = os.environ["EVM_RPC"].strip()
if not url.startswith("https://"):
    sys.exit("STOP: the URL must start with https://")
def call(method, params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"content-type": "application/json", "user-agent": "satoshifi-worker"})
    try:
        reply = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except Exception as e:
        sys.exit("STOP: the new RPC does not answer %s: %s" % (method, type(e).__name__))
    if "error" in reply:
        sys.exit("STOP: the new RPC refuses %s: %s" % (method, str(reply["error"])[:120]))
    return reply["result"]
if int(call("eth_chainId", []), 16) != 1:
    sys.exit("STOP: not Ethereum mainnet")
head = int(call("eth_blockNumber", []), 16)
block = call("eth_getBlockByNumber", [hex(head), False])
if time.time() - int(block["timestamp"], 16) > 300:
    sys.exit("STOP: the new RPC is behind (head older than 5 minutes)")
call("eth_getLogs", [{"address": "0x5c7446264557b7E7eb279A772d75b3BE1C75a7a9", "fromBlock": hex(head - 9), "toBlock": hex(head)}])
call("eth_getBalance", ["0xF66458BB45059b0E817d9ECE6504Acf322aA94f4", hex(head - 12)])
print("new RPC ok: mainnet, head", head)
PY

for i in $(seq 1 60); do
  W=$(systemctl --user show -p MainPID --value satfi-zk-worker.service)
  [ "$W" != 0 ] && ! pgrep -P "$W" >/dev/null && break
  [ "$i" = 60 ] && { echo "BUSY: a proving stage ran for 60 minutes, run again later"; exit 1; }
  sleep 60
done
cp -p "$CONF" "$CONF.bak-$(date +%Y%m%dT%H%M%S)"
"$PYBIN" - "$CONF" <<'PY'
import json, os, sys
path = sys.argv[1]
conf = json.load(open(path))
same = conf["evm_rpc"] == os.environ["EVM_RPC"].strip()
conf["evm_rpc"] = os.environ["EVM_RPC"].strip()
with open(path + ".new", "w") as f:
    json.dump(conf, f, indent=1)
os.chmod(path + ".new", 0o600); os.replace(path + ".new", path)
print("evm_rpc", "unchanged" if same else "replaced")
PY
unset EVM_RPC
systemctl --user restart satfi-zk-worker.service
sleep 90
systemctl --user --no-pager --lines=0 status satfi-zk-worker.service | grep -E "Active:"
tail -3 "$BASE/zk-worker.out" | cut -c1-200 | sed -E 's#https?://[^ "]+#<url>#g'
echo "DONE"
