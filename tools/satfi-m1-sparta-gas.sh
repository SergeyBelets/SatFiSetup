#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, ZK worker machine (Sparta): lower what the worker may pay for gas, and so the balance Ethereum
# demands before it accepts each transaction (gas limit x max fee per gas).
#   SATOSHIFI_MAX_FEE_PER_GAS_WEI          -> 300000000 (0.3 gwei); priority fee kept if <= that, else 0.05 gwei
#   zk-worker.json max_transaction_cost_wei -> 200000000000000 (0.0002 ETH: ~525k gas x 0.3 gwei, rounded up)
# While the network asks more than 0.3 gwei the worker waits instead of paying more.
# Waits (up to 60 min) until no proving stage runs, keeps backups, changes nothing else (the stored scope
# does not contain these values), restarts satfi-zk-worker.service. No transactions, no keys read.
set -euo pipefail
BASE="$HOME/satfi-local/m1"; CONF="$BASE/zk-worker.json"; SVC="$BASE/service"
MAX_FEE=300000000; FALLBACK_PRIORITY=50000000; MAX_COST=200000000000000
systemctl --user is-active -q satfi-zk-worker.service || { echo "STOP: satfi-zk-worker.service is not running"; exit 1; }
[ -f "$SVC/worker.environ" ] || { echo "STOP: $SVC/worker.environ not found"; exit 1; }
PYBIN=$(tr '\0' '\n' < "$SVC/worker.cmdline" | head -1)

for i in $(seq 1 60); do
  W=$(systemctl --user show -p MainPID --value satfi-zk-worker.service)
  [ "$W" != 0 ] && ! pgrep -P "$W" >/dev/null && break
  [ "$i" = 60 ] && { echo "BUSY: a proving stage ran for 60 minutes, run again later"; exit 1; }
  sleep 60
done

TS=$(date +%Y%m%dT%H%M%S)
cp -p "$SVC/worker.environ" "$SVC/worker.environ.bak-$TS"; cp -p "$CONF" "$CONF.bak-$TS"
"$PYBIN" - "$SVC/worker.environ" "$CONF" "$MAX_FEE" "$FALLBACK_PRIORITY" "$MAX_COST" <<'PY'
import json, os, sys
env_path, conf_path, max_fee, fallback, max_cost = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:])
items = [x for x in open(env_path, "rb").read().split(b"\0") if x]
env = dict(x.split(b"=", 1) for x in items)
old_fee = env.get(b"SATOSHIFI_MAX_FEE_PER_GAS_WEI", b"-").decode()
old_tip = env.get(b"SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI", b"-").decode()
tip = int(old_tip) if old_tip.isdigit() and int(old_tip) <= max_fee else fallback
env[b"SATOSHIFI_MAX_FEE_PER_GAS_WEI"] = str(max_fee).encode()
env[b"SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI"] = str(tip).encode()
tmp = env_path + ".new"
with open(tmp, "wb") as f:
    f.write(b"".join(k + b"=" + v + b"\0" for k, v in env.items()))
os.chmod(tmp, 0o600); os.replace(tmp, env_path)
conf = json.load(open(conf_path))
old_cost = conf["max_transaction_cost_wei"]
conf["max_transaction_cost_wei"] = str(max_cost)
tmp = conf_path + ".new"
with open(tmp, "w") as f:
    json.dump(conf, f, indent=1)
os.chmod(tmp, 0o600); os.replace(tmp, conf_path)
gwei = lambda v: "%.3f gwei" % (int(v) / 1e9) if str(v).isdigit() else v
print("max fee per gas  %s -> %s" % (gwei(old_fee), gwei(max_fee)))
print("priority fee     %s -> %s" % (gwei(old_tip), gwei(tip)))
print("max tx cost      %.6f -> %.6f ETH" % (int(old_cost) / 1e18, max_cost / 1e18))
PY
systemctl --user restart satfi-zk-worker.service
sleep 90
systemctl --user --no-pager --lines=0 status satfi-zk-worker.service | grep -E "Active:"
tail -3 "$BASE/zk-worker.out" | cut -c1-200
echo "DONE"
