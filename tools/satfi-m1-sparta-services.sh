#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, ZK worker machine (Sparta), run once: bash ~/satfi-sdk/tools/satfi-m1-sparta-services.sh
# Moves the running ZK worker and the needs watcher under systemd --user, so both survive a reboot and
# are restarted after a crash:
#   satfi-zk-worker.service  the exact command line, working directory and environment of the worker
#                            that runs now (saved to ~/satfi-local/m1/service/), log zk-worker.out
#   satfi-zk-needs.service   satoshifi_zk_needs.py, logs read from the public RPC, log zk-needs.out
# The worker is stopped only while no proving stage runs. Stopping the service later never kills a
# running prover (KillMode=process). No transactions, no keys are read or printed.
set -euo pipefail
BASE="$HOME/satfi-local/m1"; CONF="$BASE/zk-worker.json"; SDK="$HOME/satfi-sdk"
SVC="$BASE/service"; UNITS="$HOME/.config/systemd/user"
RESERVE=0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265
ESCROW=0xD86505597015b858bbC760bA10Ba1cFDCd0721d7
FROM_BLOCK=26613600
PUBLIC_RPC=https://ethereum-rpc.publicnode.com
command -v systemctl >/dev/null || { echo "STOP: no systemd here"; exit 1; }
systemctl --user show-environment >/dev/null 2>&1 || { echo "STOP: systemd --user is not available in this session"; exit 1; }

if systemctl --user is-active -q satfi-zk-worker.service; then
  echo "worker: already a service"
else
  W=$(pgrep -f "frost-signer zk-worker run" || true)
  [ "$(echo "$W" | wc -w)" -eq 1 ] || { echo "STOP: expected exactly one worker process, found: '$W'"; exit 1; }
  if pgrep -P "$W" >/dev/null; then echo "BUSY: a proving stage is running, retry later:"; pgrep -aP "$W" | cut -c1-120; exit 1; fi
  mkdir -p "$SVC"; chmod 700 "$SVC"
  cp /proc/$W/cmdline "$SVC/worker.cmdline"; cp /proc/$W/environ "$SVC/worker.environ"; readlink /proc/$W/cwd > "$SVC/worker.cwd"
  chmod 600 "$SVC"/worker.*
  cat > "$SVC/zk-worker.sh" <<'EOF'
#!/bin/bash
# Started by satfi-zk-worker.service: the saved command line, directory and environment, unchanged.
SVC="$(dirname "$0")"
cd "$(cat "$SVC/worker.cwd")" || exit 1
mapfile -d '' ARGS < "$SVC/worker.cmdline"; mapfile -d '' ENVS < "$SVC/worker.environ"
exec env -i "${ENVS[@]}" "${ARGS[@]}"
EOF
  chmod 700 "$SVC/zk-worker.sh"
  echo "stopping the manual worker $W"
  kill "$W"; for _ in $(seq 1 30); do kill -0 "$W" 2>/dev/null || break; sleep 1; done
  kill -0 "$W" 2>/dev/null && { echo "STOP: worker did not exit"; exit 1; }
fi

PYBIN=$(tr '\0' '\n' < "$SVC/worker.cmdline" | head -1)
FS="$(dirname "$PYBIN")/frost-signer"
WORK="$BASE/zk-needs"; mkdir -p "$WORK"; chmod 700 "$WORK"
mkdir -p "$UNITS"
cat > "$UNITS/satfi-zk-worker.service" <<EOF
[Unit]
Description=SatoshiFi satfi-m1 ZK worker
After=network-online.target

[Service]
Type=simple
ExecStart=$SVC/zk-worker.sh
Restart=always
RestartSec=60
KillMode=process
StandardOutput=append:$BASE/zk-worker.out
StandardError=append:$BASE/zk-worker.out

[Install]
WantedBy=default.target
EOF
cat > "$UNITS/satfi-zk-needs.service" <<EOF
[Unit]
Description=SatoshiFi satfi-m1 deposit and withdrawal needs for the ZK worker
After=satfi-zk-worker.service

[Service]
Type=simple
WorkingDirectory=$(cat "$SVC/worker.cwd")
ExecStart=$PYBIN $SDK/tools/satoshifi_zk_needs.py --config $CONF --frost-signer $FS --evm-rpc $PUBLIC_RPC --reserve $RESERVE --escrow $ESCROW --from-block $FROM_BLOCK --logs-chunk 1000 --progress $WORK/progress.json --work-dir $WORK --lock $WORK/lock --interval 300 --retry-seconds 600
Restart=always
RestartSec=60
StandardOutput=append:$BASE/zk-needs.out
StandardError=append:$BASE/zk-needs.out

[Install]
WantedBy=default.target
EOF

N=$(pgrep -f "satoshifi_zk_needs.py --config" || true)
if [ -n "$N" ] && ! systemctl --user is-active -q satfi-zk-needs.service; then
  echo "stopping the manual needs watcher $N"; kill $N; sleep 2
fi
# Without lingering, user services stop at logout and do not start at boot.
loginctl enable-linger "$USER" 2>/dev/null || echo "NOTE: run once: sudo loginctl enable-linger $USER (services start at boot only then)"
systemctl --user daemon-reload
systemctl --user enable -q satfi-zk-worker.service satfi-zk-needs.service
systemctl --user restart satfi-zk-needs.service
systemctl --user is-active -q satfi-zk-worker.service || systemctl --user start satfi-zk-worker.service
sleep 60
systemctl --user --no-pager --lines=0 status satfi-zk-worker.service satfi-zk-needs.service | grep -E "●|Active:"
echo "linger: $(loginctl show-user "$USER" -p Linger --value 2>/dev/null)"
tail -2 "$BASE/zk-worker.out" | cut -c1-200
tail -3 "$BASE/zk-needs.out" | cut -c1-200
echo "DONE"
