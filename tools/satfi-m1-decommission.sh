#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Retired custodian machine (e.g. after moving to a new computer): prove that nothing of SatoshiFi can run
# here any more, and if asked, make it so. Two machines signing with one key share and its journals can
# reuse a signing nonce and expose the share; the SDK cannot detect such a clone (docs/MIGRATION.md, 9).
#
#   bash satfi-m1-decommission.sh          read-only check, ends with FULLY STOPPED or NOT STOPPED
#   bash satfi-m1-decommission.sh --stop   stop everything, remove the services from start-up, then check
#
# --stop never deletes anything: service definitions go to ~/satoshifi-retired-<time>/, and ~/.satoshifi
# (keys, journals, state) is renamed to ~/.satoshifi.retired-<time>, so no script finds it by accident.
# Run it only on the OLD machine, after the new one has taken over.
set -uo pipefail
LABEL="online.btcyield.satoshifi"
PATTERNS="satoshifi-run.sh|evm_rpc_router.py|btc_rpc_shim.py|satoshifi_api.py|satoshifi_autosign.py|satoshifi_minter.py|satoshifi_withdrawals.py|satoshifi-start.sh|frost-signer|signer_agent|flow dkg|sign-loop|minter-loop"
OS=$(uname -s); TS=$(date +%Y%m%dT%H%M%S); ME=$$

procs() {  # "pid command" of every SatoshiFi process (POSIX ps: same on macOS and Linux)
  ps -A -o pid= -o command= 2>/dev/null | grep -E "$PATTERNS" \
    | grep -v -E "grep -E|satfi-m1-decommission" | awk -v me="$ME" '$1 != me {sub(/^ +/, ""); print}' || true
}
services() {
  if [ "$OS" = Darwin ]; then
    launchctl list 2>/dev/null | grep -i satoshifi | awk '{print "loaded: " $3}'
    ls "$HOME/Library/LaunchAgents" 2>/dev/null | grep -i satoshifi | sed 's/^/start-up file: /'
  else
    systemctl --user list-units --all --no-legend 'satoshifi-*' 2>/dev/null | awk '{print "unit: " $1 " " $3 "/" $4}'
    systemctl --user list-unit-files --no-legend 'satoshifi-*' 2>/dev/null | awk '$2=="enabled"{print "start-up: " $1}'
  fi
  crontab -l 2>/dev/null | grep -i -E "satoshifi|satfi" | sed 's/^/crontab: /'
}

if [ "${1:-}" = --stop ]; then
  echo "== stopping"
  if [ -x "$HOME/satfi-sdk/tools/satoshifi-run.sh" ] || [ -f "$HOME/satfi-sdk/tools/satoshifi-run.sh" ]; then
    bash "$HOME/satfi-sdk/tools/satoshifi-run.sh" stop router shim report dkg sign 2>&1 | sed 's/^/   /'
  fi
  KEEP="$HOME/satoshifi-retired-$TS"; mkdir -p "$KEEP"
  if [ "$OS" = Darwin ]; then
    for f in "$HOME"/Library/LaunchAgents/*satoshifi*; do
      [ -e "$f" ] || continue
      launchctl bootout "gui/$(id -u)" "$f" 2>/dev/null || true
      mv "$f" "$KEEP/" && echo "   start-up file moved: $(basename "$f")"
    done
  else
    for u in $(systemctl --user list-unit-files --no-legend 'satoshifi-*' 2>/dev/null | awk '{print $1}'); do
      systemctl --user disable --now "$u" 2>/dev/null || true
      f="$HOME/.config/systemd/user/$u"; [ -e "$f" ] && mv "$f" "$KEEP/" && echo "   unit moved: $u"
    done
    systemctl --user daemon-reload 2>/dev/null || true
  fi
  if crontab -l 2>/dev/null | grep -q -i -E "satoshifi|satfi"; then
    crontab -l > "$KEEP/crontab.before"
    grep -v -i -E "satoshifi|satfi" "$KEEP/crontab.before" | crontab - && echo "   crontab entries removed (copy kept)"
  fi
  P=$(procs | awk '{print $1}')
  if [ -n "$P" ]; then
    kill $P 2>/dev/null; sleep 5
    P=$(procs | awk '{print $1}'); [ -n "$P" ] && kill -9 $P 2>/dev/null
    echo "   remaining processes stopped"
  fi
  if [ -d "$HOME/.satoshifi" ]; then
    mv "$HOME/.satoshifi" "$HOME/.satoshifi.retired-$TS" && echo "   ~/.satoshifi renamed to ~/.satoshifi.retired-$TS"
  fi
  rmdir "$KEEP" 2>/dev/null || echo "   kept: $KEEP"
fi

echo "== check $(date '+%F %T') on $(hostname)"
P=$(procs); S=$(services)
[ -n "$P" ] && { echo "running processes:"; echo "$P" | cut -c1-150 | sed 's/^/   /'; }
[ -n "$S" ] && { echo "services and start-up entries:"; echo "$S" | sed 's/^/   /'; }
STATE=""; [ -d "$HOME/.satoshifi" ] && STATE="~/.satoshifi still present (keys and journals usable by a manual start)"
[ -n "$STATE" ] && echo "$STATE"
if [ -z "$P" ] && [ -z "$S" ]; then
  if [ -z "$STATE" ]; then echo "FULLY STOPPED: nothing runs, nothing starts at boot, the state is retired"
  else echo "FULLY STOPPED: nothing runs, nothing starts at boot (run with --stop to retire ~/.satoshifi as well)"; fi
else
  echo "NOT STOPPED: run   bash $0 --stop"
fi
