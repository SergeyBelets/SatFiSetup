#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SatoshiFi custodian supervisor (macOS bash 3.2 compatible).
#
#   satoshifi-run.sh router|shim|report|dkg|sign  keep one process alive: restart it after a crash, adopt an
#                                      instance started earlier, report crash loops to the bot
#   satoshifi-run.sh install           register the three supervisors with launchd (macOS) or
#                                      systemd --user (Linux) so they also survive a reboot
#   satoshifi-run.sh stop ROLE...      stop supervisors and their processes (explicit stop)
#   satoshifi-run.sh retire            the release names a new board: archive the old enrollment
#   satoshifi-run.sh unit ROLE OS      print the service definition (Darwin|Linux) without installing
#
# The supervisor never kills its child. Stopping or reloading a service leaves the running process
# in place and the next supervisor adopts it, so a reinstall never interrupts a ceremony step, and
# two instances of one process never run at the same time.
set -o pipefail
export PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

SDK="$HOME/satfi-sdk"
H="$HOME/.satoshifi"
PY="$SDK/signer-agent/.venv/bin/python"
FS="$SDK/signer-agent/.venv/bin/frost-signer"
CONF="$SDK/tools/satoshifi-start.json"
SELF="$SDK/tools/satoshifi-run.sh"
RUN="$H/run"
ROLES="router shim report dkg sign"
LABEL="online.btcyield.satoshifi"

cfg() { "$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$CONF" "$1"; }
# Local, per-machine: present only on the mint admission operator (BitcoinMintAdmission.operator()).
MINTER="$H/minter.json"
mcfg() { "$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$MINTER" "$1"; }
# Local, per-machine: present on custodians holding a Bitcoin signer share (sign bound S -> BTC batches).
PAYMENTS="$H/btc-payments.json"
pcfg() { "$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$PAYMENTS" "$1"; }
pget() { "$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2],''))" "$PAYMENTS" "$1"; }
# Local, per-machine: present only on the operator of S -> BTC withdrawals (next to minter.json).
WITHDRAWALS="$H/withdrawals.json"
wcfg() { "$PY" -c "import json,sys;v=json.load(open(sys.argv[1]))[sys.argv[2]];print(' '.join(v) if isinstance(v,list) else v)" "$WITHDRAWALS" "$1"; }

pattern() {
  case "$1" in
    router) echo "evm_rpc_router.py --current" ;;
    shim)   echo "btc_rpc_shim.py --upstream" ;;
    report) echo "satoshifi_api.py report" ;;
    dkg)    echo "flow dkg --board" ;;
    sign)   echo "satoshifi_(autosign|minter).py --" ;;   # the minter replaces autosign on the mint operator
    *)      return 1 ;;
  esac
}

output_file() {
  case "$1" in
    router) echo "$H/evm_rpc_router.log" ;;
    shim) echo "$H/btc_rpc_shim.log" ;; report) echo "$H/report.log" ;; dkg) echo "$H/dkg.log" ;;
    sign) echo "$H/sign.log" ;;
  esac
}

# ------------------------------------------------------------------ service definitions
unit() {
  local role="$1" os="$2"
  pattern "$role" >/dev/null || { echo "unknown role: $role" >&2; return 2; }
  if [ "$os" = Darwin ]; then
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL.$role</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SELF</string><string>$role</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>$RUN/$role.service.log</string>
  <key>StandardErrorPath</key><string>$RUN/$role.service.log</string>
</dict>
</plist>
EOF
  elif [ "$os" = Linux ]; then
    cat <<EOF
[Unit]
Description=SatoshiFi custodian supervisor ($role)
After=network-online.target

[Service]
ExecStart=/bin/bash $SELF $role
Restart=on-failure
RestartSec=30
KillMode=process
StandardOutput=append:$RUN/$role.service.log
StandardError=append:$RUN/$role.service.log

[Install]
WantedBy=default.target
EOF
  else
    echo "unsupported OS: $os" >&2; return 2
  fi
}

install() {
  mkdir -p "$RUN" && chmod 700 "$RUN"
  # A hand-started restart loop would race the supervisor for the same process: stop the loop
  # shell only. Its current child keeps running and is adopted below.
  if pkill -f "F=flow; while true" 2>/dev/null; then echo "   Ручной цикл перезапуска остановлен, процесс передан сервису"; fi
  local os role file tmp changed upgraded=0 digest
  os="$(uname -s)"
  # A new supervisor script needs fresh supervisors even when the service definitions are unchanged.
  # Restarting a supervisor never interrupts its child: the new one adopts the running process.
  digest=$("$PY" -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$SELF") || return 1
  [ "$(cat "$RUN/supervisor.sha256" 2>/dev/null)" = "$digest" ] || upgraded=1
  if [ "$os" = Darwin ]; then
    mkdir -p "$HOME/Library/LaunchAgents"
    for role in $ROLES; do
      file="$HOME/Library/LaunchAgents/$LABEL.$role.plist"; tmp="$file.tmp"
      unit "$role" Darwin > "$tmp" || return 1
      changed=1; cmp -s "$tmp" "$file" 2>/dev/null && [ "$upgraded" = 0 ] && changed=0
      mv "$tmp" "$file"
      if launchctl print "gui/$(id -u)/$LABEL.$role" >/dev/null 2>&1; then
        [ "$changed" = 0 ] && { echo "   ✔ $role: сервис уже работает"; continue; }
        launchctl bootout "gui/$(id -u)/$LABEL.$role" 2>/dev/null || true
        sleep 1
      fi
      launchctl bootstrap "gui/$(id -u)" "$file" || { echo "   ✘ $role: launchd не принял сервис"; return 1; }
      echo "   ✔ $role: сервис установлен (перезапуск при сбое и после перезагрузки)"
    done
  elif [ "$os" = Linux ] && systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p "$HOME/.config/systemd/user"
    for role in $ROLES; do
      file="$HOME/.config/systemd/user/satoshifi-$role.service"; tmp="$file.tmp"
      unit "$role" Linux > "$tmp" || return 1
      changed=1; cmp -s "$tmp" "$file" 2>/dev/null && [ "$upgraded" = 0 ] && changed=0
      mv "$tmp" "$file"
      systemctl --user daemon-reload
      if systemctl --user is-active --quiet "satoshifi-$role" && [ "$changed" = 0 ]; then
        echo "   ✔ $role: сервис уже работает"; continue
      fi
      systemctl --user enable --quiet "satoshifi-$role"
      systemctl --user restart "satoshifi-$role" || { echo "   ✘ $role: systemd не запустил сервис"; return 1; }
      echo "   ✔ $role: сервис установлен (перезапуск при сбое и после перезагрузки)"
    done
    loginctl enable-linger "$USER" 2>/dev/null \
      || echo "   ! Без 'loginctl enable-linger $USER' сервисы остановятся после выхода из системы"
  else
    # No user service manager (e.g. WSL2 without systemd): the supervisors still restart crashed
    # processes, but nothing restarts them after a reboot. Said explicitly, not hidden.
    for role in $ROLES; do
      if pgrep -f "satoshifi-run.sh $role" >/dev/null; then
        [ "$upgraded" = 0 ] && { echo "   ✔ $role: надзор уже работает"; continue; }
        pkill -f "satoshifi-run.sh $role"; sleep 1  # the old supervisor leaves its child running
      fi
      if command -v setsid >/dev/null 2>&1; then (setsid nohup /bin/bash "$SELF" "$role" >> "$RUN/$role.service.log" 2>&1 &)
      else (nohup /bin/bash "$SELF" "$role" >> "$RUN/$role.service.log" 2>&1 &); fi
      echo "   ✔ $role: надзор запущен"
    done
    echo "   ! Менеджера сервисов нет (WSL без systemd): после перезагрузки запустите эту же команду снова."
  fi
  echo "$digest" > "$RUN/supervisor.sha256"
}

# ------------------------------------------------------------------ stop and retire
stop() {  # stop the named supervisors AND their processes (explicit, unlike a service reload)
  local role pat
  for role in "$@"; do
    pat="$(pattern "$role")" || { echo "unknown role: $role" >&2; return 2; }
    if [ "$(uname -s)" = Darwin ]; then
      launchctl bootout "gui/$(id -u)/$LABEL.$role" 2>/dev/null || true
    elif systemctl --user show-environment >/dev/null 2>&1; then
      systemctl --user stop "satoshifi-$role" 2>/dev/null || true
    fi
    pkill -f "satoshifi-run.sh $role" 2>/dev/null || true
    pkill -f "$pat" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -f "$pat" >/dev/null || break; sleep 1; done
    pgrep -f "$pat" >/dev/null && pkill -9 -f "$pat"
    rm -rf "$RUN/$role.lock"
    echo "   ✔ $role остановлен"
  done
}

retire() {
  # The release names a new invitation board (relaunch): stop the previous enrollment's processes and
  # repeat step 11 into a new per-board directory. The previous participant directory stays in place:
  # the work key's transaction journal refers to its journals by absolute path. The work key, RPC,
  # binding and balance are kept.
  local inv="$H/invitation.json" old new tag
  [ -f "$inv" ] || return 0
  old=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))['board'])" "$inv") || return 1
  new=$(cfg board) || return 1
  [ "$(printf %s "$old" | tr 'A-F' 'a-f')" = "$(printf %s "$new" | tr 'A-F' 'a-f')" ] && return 0
  echo "   Новое приглашение: прежнее вступление ($old) остановлено"
  stop dkg sign || return 1
  tag="$(date +%Y%m%dT%H%M%S)-$(printf %s "$old" | cut -c1-10)"
  mkdir -p "$RUN" && chmod 700 "$RUN"
  mv "$inv" "$H/invitation-$tag.json"
  [ -f "$RUN/sign-progress.json" ] && mv "$RUN/sign-progress.json" "$RUN/sign-progress-$tag.json"
  rm -f "$RUN/dkg.complete"
  if [ -f "$H/start.done" ]; then
    grep -vx joined "$H/start.done" > "$H/start.done.tmp" || true
    mv "$H/start.done.tmp" "$H/start.done"
  fi
  echo "   ✔ Прежнее приглашение: $H/invitation-$tag.json"
}

# ------------------------------------------------------------------ supervision
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$RUN/$ROLE.log"; }
nap() { sleep "$1" & wait $!; }  # interruptible: a stop signal is handled at once, not after the sleep

event() {  # verdict, reason; delivery failures are logged, never fatal
  local verdict="$1" reason="$2"
  "$PY" "$SDK/tools/satoshifi_api.py" event --config "$H/report.json" --kind watchdog \
    --verdict "$verdict" --reason "$reason" --dedup-key "watchdog:$ROLE:$verdict" >> "$RUN/$ROLE.log" 2>&1 \
    || log "event $verdict not delivered"
}

last_code() {  # error code of the last JSON line the child printed
  tail -n 1 "$OUT" 2>/dev/null | "$PY" -c "
import json,sys
try:
    d=json.loads(sys.stdin.read()); print(d.get('code') or d.get('status') or 'UNKNOWN')
except Exception:
    print('UNKNOWN')"
}

recent_starts() {
  local now; now=$(date +%s)
  awk -v edge=$((now - CRASH_WINDOW)) '$1 > edge' "$RUN/$ROLE.starts" 2>/dev/null | wc -l | tr -d ' '
}

lock() {
  local dir="$RUN/$ROLE.lock" pid
  if ! mkdir "$dir" 2>/dev/null; then
    pid=$(cat "$dir/pid" 2>/dev/null)
    if [ -n "$pid" ] && ps -p "$pid" -o command= 2>/dev/null | grep -q "satoshifi-run.sh $ROLE"; then
      echo "already supervised by pid $pid"; exit 0
    fi
    rm -rf "$dir"; mkdir "$dir" || exit 1
  fi
  echo $$ > "$dir/pid"
  trap 'rm -rf "$RUN/$ROLE.lock"' EXIT
  # Stopping the supervisor leaves the child running; the next supervisor adopts it.
  trap 'log "supervisor stopped, child left running"; exit 0' TERM INT HUP
}

command_for() {
  case "$ROLE" in
    router)
      # Public full node for current traffic and recent pinned state, archive provider (key file, never
      # printed) for state pinned evm_router_archive_depth blocks or more below the head.
      CMD=("$PY" "$SDK/tools/evm_rpc_router.py" --current "$(cfg evm_public_rpc)" --archive-file "$H/evm-rpc.url"
           --archive-depth "$(cfg evm_router_archive_depth)" --logs-archive-depth "$(cfg evm_router_logs_archive_depth)" --port "$(cfg evm_router_port)"
           --archive-daily-credits "$(cat "$H/archive-daily-credits" 2>/dev/null || cfg evm_router_archive_daily_credits)") ;;
    shim)
      CMD=("$PY" "$SDK/tools/btc_rpc_shim.py" --upstream "$(cfg bitcoin_upstream)"
           --upstream-timeout "$(cfg bitcoin_upstream_timeout_s)" --port "$(cfg bitcoin_shim_port)") ;;
    report)
      CMD=("$PY" "$SDK/tools/satoshifi_api.py" report --config "$H/report.json" --local-status) ;;
    dkg|sign)
      # Mainnet transaction limits; without them every DKG transaction fails with BUDGET_REQUIRED.
      SATOSHIFI_MAX_FEE_PER_GAS_WEI="$(cfg max_fee_per_gas_wei)" || return 1
      SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI="$(cfg max_priority_fee_per_gas_wei)" || return 1
      SATOSHIFI_MAX_TX_GAS="$(cfg max_tx_gas)" || return 1
      export SATOSHIFI_MAX_FEE_PER_GAS_WEI SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI SATOSHIFI_MAX_TX_GAS
      local board pdir; board=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))['board'])" "$H/invitation.json") || return 1
      pdir="$H/participants/$(printf %s "$board" | tr 'A-F' 'a-f')"
      # The RPC URL is read at every start, so a replaced key takes effect after the next restart.
      local router; router="http://127.0.0.1:$(cfg evm_router_port)" || return 1
      if [ "$ROLE" = sign ]; then
        printf '%s\n' "$router" > "$RUN/router.url"
        local pay draw; pay=(); draw=()
        if [ -f "$PAYMENTS" ]; then
          # The minter signs on its own --signing-board; the autosigner gets it explicitly (see below).
          pay=(--btc-escrow "$(pcfg escrow)" --btc-from-block "$(pcfg from_block)"
               --btc-logs-chunk "$(pcfg logs_chunk)" --btc-retry-seconds "$(pcfg retry_seconds)")
          # Mint sessions of the confederation's BitcoinMintAdmission are signed by the same custodians.
          ma=$(pget mint_admission); if [ -n "$ma" ]; then pay+=(--mint-admission "$ma"); fi
        fi
        if [ -f "$MINTER" ] && [ -f "$WITHDRAWALS" ]; then
          local signers; signers=$(wcfg btc_signers) || return 1
          # shellcheck disable=SC2206  # indexes are digits only, checked by the minter
          draw=(--withdrawals --withdrawals-from-id "$(wcfg from_id)" --factory "$(wcfg factory)"
                --confederation-id "$(wcfg confederation_id)" --dao-state "$H/withdrawals.sqlite"
                --btc-signers $signers --session-seconds "$(wcfg session_seconds)"
                --payment-deadline-seconds "$(wcfg payment_deadline_seconds)"
                --max-fee-rate "$(wcfg max_fee_rate)" --fee-target-blocks "$(wcfg fee_target_blocks)")
        fi
        if [ -f "$MINTER" ]; then
          # Mint operator: one process signs this participant's shares (same roles and custodian state as
          # autosign) and issues BTC deposits; see satoshifi_minter.py. Its log is the sign log.
          CMD=("$PY" "$SDK/tools/satoshifi_minter.py"
               --reserve "$(mcfg reserve)" --from-block "$(mcfg from_block)" --logs-chunk "$(mcfg logs_chunk)"
               --rpc-file "$RUN/router.url" --confirmations "$(cfg autosign_confirmations)"
               --board "$board" --signing-board "$(mcfg signing_board)" --role btc_ceremony
               --state "$pdir/btc_ceremony.enc" --password-file "$pdir/password"
               --identity-file "$H/identity.json" --frost-signer "$FS"
               --bitcoin-rpc "http://127.0.0.1:$(cfg bitcoin_shim_port)" --bitcoin-cookie "$H/btc-rpc.cookie"
               --progress "$RUN/minter-progress.json" --lock "$RUN/minter.lock"
               --interval "$(cfg autosign_interval_s)" --deadline-seconds "$(mcfg deadline_seconds)"
               --unseen-alert-seconds "$(mcfg unseen_alert_seconds)" --retry-seconds "$(mcfg retry_seconds)"
               --sign-roles evm_ceremony conf_ceremony --sign-directory "$pdir" --sign-progress "$RUN/sign-progress.json"
               --value-error-limit "$(cfg autosign_value_error_limit)" --sign-custodian-state "$H/custodian.sqlite"
               --api "$SDK/tools/satoshifi_api.py" --event-config "$H/report.json" --event-command event
               ${pay[@]+"${pay[@]}"} ${draw[@]+"${draw[@]}"})
          return 0
        fi
        # Signs every intent of this board that sign-evm accepts; see satoshifi_autosign.py for the policy.
        CMD=("$PY" "$SDK/tools/satoshifi_autosign.py" --board "$board" --rpc-file "$RUN/router.url"
             --identity-file "$H/identity.json" --directory "$pdir" --roles evm_ceremony conf_ceremony
             --frost-signer "$FS"
             --bitcoin-rpc "http://127.0.0.1:$(cfg bitcoin_shim_port)" --bitcoin-cookie "$H/btc-rpc.cookie"
             --progress "$RUN/sign-progress.json" --confirmations "$(cfg autosign_confirmations)"
             --interval "$(cfg autosign_interval_s)" --value-error-limit "$(cfg autosign_value_error_limit)"
             --custodian-state "$H/custodian.sqlite"
             --api "$SDK/tools/satoshifi_api.py" --event-config "$H/report.json"
             ${pay[@]+"${pay[@]}"})
        if [ -f "$PAYMENTS" ]; then CMD+=(--btc-signing-board "$(pcfg signing_board)"); fi
        return 0
      fi
      CMD=("$FS" flow dkg --board "$board" --rpc "$router" --identity-file "$H/identity.json"
           --directory "$pdir" --bitcoin-rpc "http://127.0.0.1:$(cfg bitcoin_shim_port)"
           --bitcoin-cookie "$H/btc-rpc.cookie" --interval 15 --timeout 604800) ;;
  esac
}

supervise() {
  mkdir -p "$RUN" && chmod 700 "$RUN"
  PATTERN="$(pattern "$ROLE")"; OUT="$(output_file "$ROLE")"
  RESTART_S=$(cfg supervisor_restart_s); CRASH_WINDOW=$(cfg supervisor_crash_window_s)
  CRASH_LIMIT=$(cfg supervisor_crash_limit); BACKOFF_S=$(cfg supervisor_backoff_s)
  REVIEW_S=$(cfg supervisor_review_s); ADOPT_S=$(cfg supervisor_adopt_poll_s)
  lock
  [ "$(uname -s)" = Darwin ] && [ "$ROLE" = dkg ] && { caffeinate -is -w $$ & }
  rm -f "$RUN/$ROLE.complete"
  log "supervisor started (pid $$)"
  local adopted=0 rc code n
  while true; do
    if pgrep -f "$PATTERN" >/dev/null; then
      [ "$adopted" = 1 ] || { log "adopted running instance"; adopted=1; }
      nap "$ADOPT_S"; continue
    fi
    [ "$adopted" = 1 ] && log "adopted instance exited"
    adopted=0
    command_for || { log "cannot build command"; event NEEDS_HUMAN "$ROLE: missing start inputs"; nap "$REVIEW_S"; continue; }
    date +%s >> "$RUN/$ROLE.starts"
    tail -n 200 "$RUN/$ROLE.starts" > "$RUN/$ROLE.starts.tmp" && mv "$RUN/$ROLE.starts.tmp" "$RUN/$ROLE.starts"
    "${CMD[@]}" >> "$OUT" 2>&1 &
    wait $!; rc=$?
    code=$(last_code)
    log "exit $rc ($code)"
    if [ "$ROLE" = dkg ] && [ "$rc" = 0 ]; then
      date +%s > "$RUN/$ROLE.complete"
      event DKG_COMPLETE "dkg: all ceremonies active"
      log "ceremony complete, supervisor exits"; exit 0
    fi
    # The SDK exits 2 for every error, transient ones included; only a review or recovery stop
    # needs a person. Everything else (ValueError from a flaky RPC, TIMEOUT) is a plain restart.
    if [ "$ROLE" = dkg ] && [ "$rc" = 2 ] && case "$code" in *REVIEW_REQUIRED|*RECOVERY_REQUIRED) true ;; *) false ;; esac; then
      event NEEDS_HUMAN "dkg: $code"
      nap "$REVIEW_S"; continue
    fi
    n=$(recent_starts)
    if [ "$n" -ge "$CRASH_LIMIT" ]; then
      event CRASH_LOOP "$ROLE: $n starts in $((CRASH_WINDOW / 60)) min, last $code"
      nap "$BACKOFF_S"
    else
      # A single restart after a transient error is routine: logged, not sent to the chat. The chat
      # hears about restarts only when they pile up (CRASH_LOOP) or a person is needed.
      log "restart after $code"
      nap "$RESTART_S"
    fi
  done
}

case "${1:-}" in
  install) install ;;
  stop)    shift; stop "$@" ;;
  retire)  retire ;;
  unit)    unit "${2:-}" "${3:-}" ;;
  router|shim|report|dkg|sign) ROLE="$1"; supervise ;;
  *) echo "usage: satoshifi-run.sh router|shim|report|dkg|sign|install|stop ROLE...|retire|unit ROLE OS" >&2; exit 2 ;;
esac
