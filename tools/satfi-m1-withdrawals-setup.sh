#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# satfi-m1, custodian machine holding a Bitcoin signer share (both BTC custodians), run once:
#   bash ~/satfi-sdk/tools/satfi-m1-withdrawals-setup.sh
# Writes ~/.satoshifi/btc-payments.json: the sign role then also commits and signs every S -> BTC payment
# batch the withdrawal escrow has bound (satoshifi_btcsign.py; each step is checked by the SDK).
# On the mint operator (the machine with ~/.satoshifi/minter.json) it also writes withdrawals.json: the
# minter then carries S -> BTC withdrawals (satoshifi_withdrawals.py).
# Restarts the sign role only while it is idle (no SDK command running). No transactions.
set -euo pipefail
H="$HOME/.satoshifi"; SDK="$HOME/satfi-sdk"
PY="$SDK/signer-agent/.venv/bin/python"
BOARD=0xf2579DF58287563DD7D41e3032dd4BEC52383719
P="$H/participants/$(echo $BOARD | tr 'A-F' 'a-f')"
for f in "$PY" "$H/identity.json" "$P/btc_ceremony.enc" "$SDK/tools/satoshifi_btcsign.py"; do
  [ -e "$f" ] || { echo "STOP: $f not found (BTC custodian machine on the current SDK?)"; exit 1; }
done

write() {  # file json: written 0600 only when absent or different
  local tmp; tmp=$(mktemp "$H/.cfg.XXXXXX")
  printf '%s\n' "$2" > "$tmp"; chmod 600 "$tmp"
  if [ -f "$1" ] && cmp -s "$1" "$tmp"; then rm -f "$tmp"; echo "unchanged: $1"; else mv "$tmp" "$1"; echo "written: $1"; fi
}
write "$H/btc-payments.json" '{"escrow": "0xD86505597015b858bbC760bA10Ba1cFDCd0721d7",
 "signing_board": "0x4843E466b95E73425919458b378A98ADB053Eb6D",
 "from_block": 26620000, "logs_chunk": 1000, "retry_seconds": 120,
 "mint_admission": "0xb94b139d7C954D803C0E845842F664019609ed0d"}'
if [ -f "$H/minter.json" ]; then
  write "$H/withdrawals.json" '{"from_id": 0, "factory": "0x05975573f38250c4d97771CbDb3cdf85d761E03e",
 "confederation_id": "satfi-m1-conf", "btc_signers": ["1", "2"], "session_seconds": 172800,
 "payment_deadline_seconds": 259200, "max_fee_rate": 20, "fee_target_blocks": 6}'
fi

[ "${SETUP_NO_RESTART:-}" = 1 ] && exit 0   # satfi-m1-custodian-apply.sh restarts the role itself, when idle
S=$(pgrep -f 'satoshifi_(autosign|minter).py --' | paste -sd, - || true)
if [ -n "$S" ] && pgrep -P "$S" >/dev/null; then echo "BUSY: the sign role is running an SDK command, repeat in a minute"; exit 0; fi
bash "$SDK/tools/satoshifi-run.sh" stop sign
bash "$SDK/tools/satoshifi-run.sh" install
sleep 30
grep -v '"loop"' "$H/sign.log" | grep '"start"' | tail -1 | cut -c1-300
echo "DONE"
