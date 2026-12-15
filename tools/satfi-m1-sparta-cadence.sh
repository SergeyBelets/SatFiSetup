#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, ZK worker machine (Sparta): keep the relay fresh. Run AFTER topping up the worker wallet.
#   SATOSHIFI_MAX_FEE_PER_GAS_WEI           -> 1000000000 (1 gwei): the 0.3 gwei cap of 14 Dec stalled the relay
#                                              for 2.4 h and 1.8 h on the evening of 14 Dec, when the base fee
#                                              rose to 0.25-0.3 gwei
#   zk-worker.json max_transaction_cost_wei -> 600000000000000 (0.0006 ETH, ~530k gas x 1 gwei)
#   heartbeat.interval_seconds               -> 2400 (only if longer now): the next update is due 40 min after
#                                              the last accepted one (contract limit 60 min), instead of ~54 min
# The heartbeat is part of the worker's stored scope: like the consumer admissions, the config and the stored
# scope are changed together, nothing else (checked). The SDK's own heartbeat validation runs before any write.
# Waits (up to 60 min) until no proving stage runs, keeps backups, restarts satfi-zk-worker.service.
set -euo pipefail
BASE="$HOME/satfi-local/m1"; CONF="$BASE/zk-worker.json"; SVC="$BASE/service"
MAX_FEE=1000000000; MAX_COST=600000000000000; INTERVAL=2400
systemctl --user is-active -q satfi-zk-worker.service || { echo "STOP: satfi-zk-worker.service is not running"; exit 1; }
PYBIN=$(tr '\0' '\n' < "$SVC/worker.cmdline" | head -1)
cd "$(cat "$SVC/worker.cwd")"
"$PYBIN" - "$CONF" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
print("current heartbeat:", json.dumps(c["heartbeat"], sort_keys=True))
print("max_state_age_seconds:", c["bitcoin_policy"]["zk_spv"]["max_state_age_seconds"],
      "max_tip_lag_seconds:", c["bitcoin_policy"]["zk_spv"]["max_tip_lag_seconds"])
PY

for i in $(seq 1 60); do
  W=$(systemctl --user show -p MainPID --value satfi-zk-worker.service)
  [ "$W" != 0 ] && ! pgrep -P "$W" >/dev/null && break
  [ "$i" = 60 ] && { echo "BUSY: a proving stage ran for 60 minutes, run again later"; exit 1; }
  sleep 60
done

DIR=$("$PYBIN" -c "import json,sys;print(json.load(open(sys.argv[1]))['directory'])" "$CONF")
TS=$(date +%Y%m%dT%H%M%S)
cp -p "$SVC/worker.environ" "$SVC/worker.environ.bak-$TS"; cp -p "$CONF" "$CONF.bak-$TS"
cp -p "$DIR/worker.sqlite" "$DIR/worker.sqlite.bak-$TS"
"$PYBIN" - "$SVC/worker.environ" "$CONF" "$DIR/worker.sqlite" "$MAX_FEE" "$MAX_COST" "$INTERVAL" <<'PY'
import json, os, sqlite3, sys
from signer_agent.operations import canonical
from signer_agent.zk_worker_heartbeat import validate_heartbeat
env_path, conf_path, db_path = sys.argv[1:4]
max_fee, max_cost, interval = map(int, sys.argv[4:])
conf = json.load(open(conf_path))
new = json.loads(json.dumps(conf))
new["max_transaction_cost_wei"] = str(max_cost)
new["heartbeat"]["interval_seconds"] = str(min(interval, int(conf["heartbeat"]["interval_seconds"])))
validate_heartbeat(new)                      # raises ZK_HEARTBEAT_* before anything is written
db = sqlite3.connect(db_path, isolation_level=None)
old_scope = json.loads(db.execute("SELECT body FROM meta WHERE key='scope'").fetchone()[0])
if "heartbeat" not in old_scope or old_scope["heartbeat"] != conf["heartbeat"]:
    raise SystemExit("STOP: stored scope heartbeat differs from the config; nothing changed")
new_scope = dict(old_scope, heartbeat=new["heartbeat"])
changed = sorted(k for k in set(old_scope) | set(new_scope) if old_scope.get(k) != new_scope.get(k))
assert changed in ([], ["heartbeat"]), changed   # [] when the interval is already 40 min or shorter
items = [x for x in open(env_path, "rb").read().split(b"\0") if x]
env = dict(x.split(b"=", 1) for x in items)
old_fee = env.get(b"SATOSHIFI_MAX_FEE_PER_GAS_WEI", b"-").decode()
tip = env.get(b"SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI", b"0").decode()
if not tip.isdigit() or int(tip) > max_fee:
    raise SystemExit("STOP: priority fee %s above the new max fee; nothing changed" % tip)
env[b"SATOSHIFI_MAX_FEE_PER_GAS_WEI"] = str(max_fee).encode()
# All checks passed: write scope, config, environment.
if changed:
    db.execute("UPDATE meta SET body=? WHERE key='scope'", (canonical(new_scope),))
for path, data, mode in ((conf_path, json.dumps(new, indent=1).encode(), 0o600),
                         (env_path, b"".join(k + b"=" + v + b"\0" for k, v in env.items()), 0o600)):
    with open(path + ".new", "wb") as f:
        f.write(data)
    os.chmod(path + ".new", mode); os.replace(path + ".new", path)
g = lambda v: "%.3f gwei" % (int(v) / 1e9) if str(v).isdigit() else v
print("max fee per gas   %s -> %s (priority %s unchanged)" % (g(old_fee), g(max_fee), g(tip)))
print("max tx cost       %.6f -> %.6f ETH" % (int(conf["max_transaction_cost_wei"]) / 1e18, max_cost / 1e18))
print("heartbeat interval %s -> %s s | scope keys changed: %s" % (conf["heartbeat"]["interval_seconds"], new["heartbeat"]["interval_seconds"], changed))
PY
systemctl --user restart satfi-zk-worker.service
sleep 90
systemctl --user --no-pager --lines=0 status satfi-zk-worker.service | grep -E "Active:"
tail -3 "$BASE/zk-worker.out" | cut -c1-200
echo "DONE"
