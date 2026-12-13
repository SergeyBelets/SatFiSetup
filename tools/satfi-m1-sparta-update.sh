#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, ZK worker machine (Sparta), run from anywhere: bash ~/satfi-sdk/tools/satfi-m1-sparta-update.sh
#   1. Admits the withdrawal escrow as a consumer of the running ZK worker (needed to settle S -> BTC
#      payments). Same procedure as the reserve admission on 13 Dec: stop only when no proving stage
#      runs, back up config and worker directory, change allowed_consumers in the config AND in the
#      stored scope (nothing else), restart with the exact same command line, directory and environment.
#      Skipped when the escrow is already admitted.
#   2. Starts satoshifi_zk_needs.py (hands every deposit and withdrawal payment to the worker) unless
#      it already runs. No transactions, no keys.
set -euo pipefail
CONF="$HOME/satfi-local/m1/zk-worker.json"
BASE="$HOME/satfi-local/m1"
RESERVE=0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265
ESCROW=0xD86505597015b858bbC760bA10Ba1cFDCd0721d7
FROM_BLOCK=26613600          # just before the first deposit quote (26613622); no withdrawals before it
LOGS_CHUNK="${LOGS_CHUNK:-1000}"
SDK="$HOME/satfi-sdk"
TS=$(date +%Y%m%dT%H%M%S)

W=$(pgrep -f "frost-signer zk-worker run" || true)
[ "$(echo "$W" | wc -w)" -eq 1 ] || { echo "STOP: expected exactly one worker process, found: '$W'"; exit 1; }
PYBIN=$(tr '\0' '\n' < /proc/$W/cmdline | head -1)
FS="$(dirname "$PYBIN")/frost-signer"
[ -x "$FS" ] || { echo "STOP: $FS not found next to the worker's python"; exit 1; }

echo "== 1/2 withdrawal escrow as a ZK worker consumer"
if "$PYBIN" -c "import json,sys;sys.exit(0 if sys.argv[2] in json.load(open(sys.argv[1]))['allowed_consumers'] else 1)" "$CONF" "$ESCROW"; then
  echo "already admitted"
else
  if systemctl --user is-active -q satfi-zk-worker.service 2>/dev/null; then
    echo "STOP: the worker runs as satfi-zk-worker.service; change its config while it is idle, then restart the service"; exit 1
  fi
  if pgrep -P "$W" >/dev/null; then echo "BUSY: a proving stage is running, retry later:"; pgrep -aP "$W" | cut -c1-120; exit 1; fi
  SNAP="$BASE/restart-$TS"; mkdir -p "$SNAP"; chmod 700 "$SNAP"
  cp /proc/$W/cmdline "$SNAP/cmdline"; cp /proc/$W/environ "$SNAP/environ"; readlink /proc/$W/cwd > "$SNAP/cwd"
  DIR=$("$PYBIN" -c "import json,sys;print(json.load(open(sys.argv[1]))['directory'])" "$CONF")
  echo "worker pid $W, directory $DIR, snapshot $SNAP"
  kill "$W"; for _ in $(seq 1 30); do kill -0 "$W" 2>/dev/null || break; sleep 1; done
  kill -0 "$W" 2>/dev/null && { echo "STOP: worker did not exit"; exit 1; }
  cp -p "$CONF" "$CONF.bak-$TS"; cp -a "$DIR" "$DIR.bak-$TS"
  cd "$(cat "$SNAP/cwd")"
  "$PYBIN" - "$CONF" "$DIR/worker.sqlite" "$ESCROW" <<'PY'
import json, sqlite3, sys
from signer_agent.operations import canonical
conf_path, db_path, escrow = sys.argv[1:]
conf = json.load(open(conf_path))
conf["allowed_consumers"] = {**conf["allowed_consumers"], escrow: "BitcoinWithdrawalEscrowV2"}
with open(conf_path, "w") as f:
    json.dump(conf, f, indent=1)
db = sqlite3.connect(db_path, isolation_level=None)
old = json.loads(db.execute("SELECT body FROM meta WHERE key='scope'").fetchone()[0])
new = dict(old, allowed_consumers=conf["allowed_consumers"])
changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
assert changed == ["allowed_consumers"], changed
db.execute("UPDATE meta SET body=? WHERE key='scope'", (canonical(new),))
print("allowed_consumers:", conf["allowed_consumers"], "| scope keys changed:", changed)
PY
  chmod 600 "$CONF"
  mapfile -d '' ARGS < "$SNAP/cmdline"; mapfile -d '' ENVS < "$SNAP/environ"
  setsid nohup env -i "${ENVS[@]}" "${ARGS[@]}" >> "$BASE/zk-worker.out" 2>&1 < /dev/null &
  sleep 60
  pgrep -af "frost-signer zk-worker run" | cut -c1-120; tail -3 "$BASE/zk-worker.out" | cut -c1-250
  W=$(pgrep -f "frost-signer zk-worker run" || true)
  [ "$(echo "$W" | wc -w)" -eq 1 ] || { echo "STOP: worker did not come back"; exit 1; }
fi

echo "== 2/2 deposit and withdrawal needs -> worker"
if pgrep -f "satoshifi_zk_needs.py --config" >/dev/null; then
  echo "already running: $(pgrep -af 'satoshifi_zk_needs.py --config' | cut -c1-100)"
else
  WORK="$BASE/zk-needs"; mkdir -p "$WORK"; chmod 700 "$WORK"
  cd "$(readlink /proc/$W/cwd)"
  ENVS=(); mapfile -d '' ENVS < /proc/$W/environ
  setsid nohup env -i "${ENVS[@]}" "$PYBIN" "$SDK/tools/satoshifi_zk_needs.py" --config "$CONF" --frost-signer "$FS" \
    --reserve "$RESERVE" --escrow "$ESCROW" --from-block "$FROM_BLOCK" --logs-chunk "$LOGS_CHUNK" \
    --progress "$WORK/progress.json" --work-dir "$WORK" --lock "$WORK/lock" --interval 300 --retry-seconds 600 \
    >> "$BASE/zk-needs.out" 2>&1 < /dev/null &
  sleep 45
fi
tail -5 "$BASE/zk-needs.out" | cut -c1-250
echo "DONE"
