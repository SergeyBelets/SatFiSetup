#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, custodian machine: ONE idempotent command that brings the machine to the current release and
# never stops halfway. Safe to run again at any time; it returns within about a minute.
#
#   INFURA_KEY=<32 hex> ARCHIVE_CREDITS=<credits/day> bash ~/satfi-sdk/tools/satfi-m1-custodian-apply.sh  (both optional)
#
# Now:   - archive RPC -> Infura with this key, only when a key is given and differs from the current one
#          (satfi-m1-custodian-update.sh step 1; the router restart does not touch signing);
#        - writes btc-payments.json (BTC custodians) and withdrawals.json (mint operator), unchanged if equal.
# Later, in the background (survives closing the terminal; one instance; log ~/.satoshifi/apply.log):
#        - waits until the sign role runs no SDK command (never interrupts a signature), stops it,
#          pins the Bitcoin registry if not yet pinned (the btc_ceremony state is never shared with a
#          running signer), restarts sign and report on the current code;
#        - if pinning could not finish (e.g. MAINNET_RELAY_STALE), repeats the same once an hour, 24 times.
# Progress reaches the operator through the report heartbeat (satoshifi_api.py report --local-status).
set -uo pipefail
SDK="$HOME/satfi-sdk"; H="$HOME/.satoshifi"; LOG="$H/apply.log"
RUN="bash $SDK/tools/satoshifi-run.sh"
say() { printf '%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$*" >> "$LOG"; }
[ -f "$H/identity.json" ] && [ -f "$SDK/tools/satoshifi-run.sh" ] || { echo "STOP: not a satfi-m1 custodian machine"; exit 1; }
VERSION=$(git -C "$SDK" rev-parse --short HEAD 2>/dev/null || echo unknown)

if [ "${1:-}" = --finish ]; then
  # One finisher per machine (mkdir is atomic; macOS has no flock); a lock left by a reboot is taken over.
  L="$H/apply.lock.d"
  if ! mkdir "$L" 2>/dev/null; then
    kill -0 "$(cat "$L/pid" 2>/dev/null)" 2>/dev/null && exit 0
    rm -rf "$L"; mkdir "$L" || exit 0
  fi
  echo $$ > "$L/pid"; trap 'rm -rf "$L"' EXIT
  for round in $(seq 1 24); do
    for _ in $(seq 1 72); do                     # up to 12 h for an idle moment
      S=$(pgrep -f 'satoshifi_(autosign|minter).py --' | paste -sd, - || true)
      [ -n "$S" ] && pgrep -P "$S" >/dev/null || break
      sleep 600
    done
    $RUN stop sign >/dev/null 2>&1
    if [ ! -s "$H/btc-registry.pinned" ]; then
      if SKIP_ROUTER=1 bash "$SDK/tools/satfi-m1-custodian-update.sh" > "$H/apply-pin.out" 2>&1; then
        say "v=$VERSION registry pinned $(cut -c1-12 "$H/btc-registry.pinned")"
      else
        say "v=$VERSION registry pin pending: $(grep -o 'STOP[^\"]*' "$H/apply-pin.out" | head -1 | cut -c1-120)"
      fi
    fi
    $RUN stop report >/dev/null 2>&1
    $RUN stop router >/dev/null 2>&1          # nothing signs now: the router can take the new code too
    $RUN install >/dev/null 2>&1
    say "v=$VERSION router, sign and report restarted (round $round)"
    [ -s "$H/btc-registry.pinned" ] && { say "v=$VERSION APPLIED"; exit 0; }
    sleep 3600
  done
  say "v=$VERSION registry pin gave up after 24 rounds"
  exit 0
fi

ROUTER_STATE=unchanged
if [ -n "${INFURA_KEY:-}" ]; then
  if grep -q "/$INFURA_KEY\$" "$H/evm-rpc.url" 2>/dev/null; then
    ROUTER_STATE="key already set"
  elif INFURA_KEY="$INFURA_KEY" SKIP_PIN=1 bash "$SDK/tools/satfi-m1-custodian-update.sh" > "$H/apply-router.out" 2>&1; then
    ROUTER_STATE="switched to the new key"
  else
    echo "STOP: archive RPC not switched: $(grep -m1 STOP "$H/apply-router.out")"; exit 1
  fi
fi
unset INFURA_KEY
# Several machines share one provider key: each gets its own share of the key's daily credits.
if [ -n "${ARCHIVE_CREDITS:-}" ]; then
  case "$ARCHIVE_CREDITS" in *[!0-9]*|"") echo "STOP: ARCHIVE_CREDITS must be a number"; exit 1 ;; esac
  ( umask 077; printf '%s\n' "$ARCHIVE_CREDITS" > "$H/archive-daily-credits" )
  say "v=$VERSION archive budget $ARCHIVE_CREDITS credits/day (router restart in the background)"
fi
SETUP_NO_RESTART=1 bash "$SDK/tools/satfi-m1-withdrawals-setup.sh" > "$H/apply-setup.out" 2>&1 \
  || { echo "STOP: $(grep -m1 STOP "$H/apply-setup.out")"; exit 1; }
say "v=$VERSION applied now: router $ROUTER_STATE; config $(grep -c written "$H/apply-setup.out") written"
if command -v setsid >/dev/null 2>&1; then (setsid nohup bash "$SDK/tools/satfi-m1-custodian-apply.sh" --finish >/dev/null 2>&1 < /dev/null &)
else (nohup bash "$SDK/tools/satfi-m1-custodian-apply.sh" --finish >/dev/null 2>&1 < /dev/null &); fi
echo "OK v=$VERSION: router $ROUTER_STATE; the rest finishes by itself in the background. Nothing else to do."
