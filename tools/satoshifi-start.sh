#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SatoshiFi custodian start script (Linux, Windows WSL2, macOS).
# Usage: bash satoshifi-start.sh --commit <40-hex SatFiSetup commit sent by the operator in Telegram>
# Rerun the same command at any time: finished steps are skipped.
set -euo pipefail
umask 022

COMMIT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --commit) COMMIT="${2:-}"; shift 2 ;;
    *) echo "Unknown argument: $1"; exit 2 ;;
  esac
done
if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Нужен аргумент --commit <40 hex символов>, его присылает оператор в Telegram."; exit 2
fi

SDK="$HOME/satfi-sdk"
H="$HOME/.satoshifi"
mkdir -p "$H" && chmod 700 "$H"
DONE="$H/start.done"; touch "$DONE"; chmod 600 "$DONE"
LOG="$H/start.log"
exec > >(tee -a "$LOG") 2>&1

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   ✔ %s\n' "$*"; }
die()  { printf '\n✘ %s\n' "$1"; exit "${2:-1}"; }
done_step() { grep -qx "$1" "$DONE"; }
mark()  { echo "$1" >> "$DONE"; }
ask() {
  local answer
  while true; do
    read -r -p "   $1 [да/нет]: " answer </dev/tty
    case "$answer" in да|Да|ДА|y|Y|yes) return 0 ;; нет|Нет|НЕТ|n|N|no) return 1 ;; esac
  done
}
cfg() { python3 -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])" "$SDK/tools/satoshifi-start.json" "$1"; }
# Background process that outlives the terminal; macOS has no setsid.
detach() { if command -v setsid >/dev/null 2>&1; then setsid nohup "$@"; else nohup "$@"; fi; }

OS="$(uname -s)"; ARCH="$(uname -m)"
IS_WSL=0; grep -qi microsoft /proc/version 2>/dev/null && IS_WSL=1
if [ "$OS" = Darwin ]; then RAM_MB=$(( $(sysctl -n hw.memsize) / 1048576 )); else RAM_MB=$(( $(awk '/^MemTotal:/{print $2}' /proc/meminfo) / 1024 )); fi

# ---------------------------------------------------------------- 1. computer
if ! done_step computer; then
  say "1. Проверка компьютера"
  case "$OS-$ARCH" in
    Linux-x86_64) ok "Linux x86-64$([ $IS_WSL = 1 ] && echo ' (WSL2)')" ;;
    Darwin-arm64) ok "macOS Apple Silicon" ;;
    *) die "Платформа $OS-$ARCH не поддерживается. Windows: запустите внутри WSL2 Ubuntu." 10 ;;
  esac
  FREE_GB=$(df -Pk "$HOME" | awk 'NR==2{print int($4/1048576)}')
  [ "$FREE_GB" -ge 30 ] || die "Свободно ${FREE_GB} ГБ, нужно не меньше 30 ГБ." 10
  ok "Свободно на диске: ${FREE_GB} ГБ"
  [ "$RAM_MB" -ge 7500 ] || die "Оперативной памяти $((RAM_MB/1024)) ГБ, нужно не меньше 8 ГБ$([ $IS_WSL = 1 ] && echo ' внутри WSL2 (по умолчанию WSL получает половину памяти Windows)')." 10
  ok "Оперативная память: $((RAM_MB/1024)) ГБ"
  command -v nvidia-smi >/dev/null && ok "GPU: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader | head -1)" \
    || echo "   ! GPU NVIDIA не найдена — для церемонии не нужна, понадобится позже для доказательств."
  mark computer
fi

# ---------------------------------------------------------------- 2. packages
if ! done_step packages; then
  say "2. Установка системных программ"
  if [ "$OS" = Linux ]; then
    echo "   Будут установлены через apt: git curl build-essential pkg-config libssl-dev python3-venv python3-dev"
    ask "Установить (понадобится пароль sudo)?" || die "Отказ от установки." 30
    sudo apt-get update -y
    sudo apt-get install -y git curl build-essential pkg-config libssl-dev python3-venv python3-dev
  else
    xcode-select -p >/dev/null 2>&1 || { xcode-select --install; die "Установите Command Line Tools и запустите скрипт снова." 40; }
    command -v python3 >/dev/null || die "Нужен Python 3.11+ (brew install python@3.12)." 10
  fi
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' || die "Нужен Python 3.11 или новее." 10
  ok "Python $(python3 -V | cut -d' ' -f2)"
  mark packages
fi

# ---------------------------------------------------------------- 3. SDK source
if ! done_step source; then
  say "3. Загрузка SDK (коммит $COMMIT)"
  REPO="https://github.com/SergeyBelets/SatFiSetup.git"
  if [ ! -d "$SDK/.git" ]; then git clone --quiet "$REPO" "$SDK"; fi
  git -C "$SDK" fetch --quiet origin
  git -C "$SDK" -c advice.detachedHead=false checkout --quiet "$COMMIT"
  [ "$(git -C "$SDK" rev-parse HEAD)" = "$COMMIT" ] || die "Коммит не совпал." 20
  [ -z "$(git -C "$SDK" status --porcelain --untracked-files=no)" ] || die "Файлы SDK изменены локально." 20
  chmod -R go-w "$SDK"
  ok "SDK на коммите $COMMIT, файлы совпадают с репозиторием"
  mark source
elif [ "$(git -C "$SDK" rev-parse HEAD)" != "$COMMIT" ]; then
  # A newer release of the same SDK: switch to it here instead of asking for a manual checkout.
  [ -z "$(git -C "$SDK" status --porcelain --untracked-files=no)" ] || die "Файлы SDK изменены локально." 20
  OLD="$(git -C "$SDK" rev-parse HEAD)"
  git -C "$SDK" fetch --quiet origin
  git -C "$SDK" cat-file -e "$COMMIT^{commit}" 2>/dev/null || die "Коммит $COMMIT не найден в репозитории. Сверьте коммит с оператором." 20
  CHANGED="$(git -C "$SDK" diff --name-only "$OLD" "$COMMIT" | grep -v -E '^(tools|site|launch|backend|docs)/' || true)"
  git -C "$SDK" -c advice.detachedHead=false checkout --quiet "$COMMIT"
  [ "$(git -C "$SDK" rev-parse HEAD)" = "$COMMIT" ] || die "Коммит не совпал." 20
  chmod -R go-w "$SDK"
  if [ -n "$CHANGED" ]; then
    # Protocol sources changed: rebuild instead of reusing the old binaries.
    grep -vx build "$DONE" > "$DONE.tmp" || true; mv "$DONE.tmp" "$DONE"
    ok "SDK обновлён до $COMMIT, изменились исходники протокола — будет пересборка"
  else
    ok "SDK обновлён до $COMMIT (изменились только служебные файлы, пересборка не нужна)"
  fi
fi
[ "$(cfg chain_id)" = 1 ] || die "Конфигурация не для Ethereum mainnet." 20
OPERATOR="$(cfg operator)"; DEPLOYMENT="$(cfg deployment_id)"
# Bot, monitoring and wallet bindings stay under the deployment they were registered with; the
# on-chain deployment ID changes on a relaunch, the custodian's binding does not.
API_DEPLOYMENT="$(cfg api_deployment_id)"

# ---------------------------------------------------------------- 4. toolchains
export PATH="$HOME/.cargo/bin:$HOME/.foundry/bin:$PATH"
if ! done_step toolchains; then
  say "4. Rust $(cfg rust_toolchain) и Foundry $(cfg foundry_version)"
  if ! command -v rustup >/dev/null; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o "$H/rustup-init.sh"
    sh "$H/rustup-init.sh" -y --default-toolchain none --no-modify-path
  fi
  rustup toolchain install "$(cfg rust_toolchain)" --profile minimal
  if ! forge --version 2>/dev/null | grep -q "$(cfg foundry_version)"; then
    curl -sSfL https://foundry.paradigm.xyz -o "$H/foundry-install.sh"
    bash "$H/foundry-install.sh"
    "$HOME/.foundry/bin/foundryup" --install "v$(cfg foundry_version)"
  fi
  forge --version | grep -q "$(cfg foundry_version)" || die "Foundry $(cfg foundry_version) не установился." 10
  grep -q '.foundry/bin' "$HOME/.bashrc" 2>/dev/null || echo 'export PATH="$HOME/.cargo/bin:$HOME/.foundry/bin:$PATH"' >> "$HOME/.bashrc"
  ok "Rust и Foundry установлены"
  mark toolchains
fi

# ---------------------------------------------------------------- 5. build
PY="$SDK/signer-agent/.venv/bin/python"
FS="$SDK/signer-agent/.venv/bin/frost-signer"
if ! done_step build; then
  say "5. Сборка SDK (20–60 минут)"
  [ -x "$PY" ] || python3 -m venv "$SDK/signer-agent/.venv"
  echo "   Сборка идёт в 1–2 потока, чтобы не исчерпать память; браузер и другие программы можно не закрывать."
  # Parallel solc/rustc can exhaust RAM and freeze the machine in swap. Fewer
  # threads, and on Linux a memory ceiling: if it is exceeded only the build is
  # killed, with a visible error, instead of the whole computer hanging.
  export FOUNDRY_THREADS=1 CARGO_BUILD_JOBS=2
  LIMIT=()
  CG="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers"
  if [ "$OS" = Linux ] && command -v systemd-run >/dev/null && grep -qw memory "$CG" 2>/dev/null; then
    LIMIT=(systemd-run --user --scope --quiet -p "MemoryMax=$((RAM_MB / 2))M" -p MemorySwapMax=0)
    ok "Предел памяти для сборки: $((RAM_MB / 2)) МБ"
  fi
  if ! (cd "$SDK" && ${LIMIT[@]+"${LIMIT[@]}"} "$PY" ops/bootstrap_host.py build); then
    (cd "$SDK" && "$PY" ops/bootstrap_host.py check) || true
    die "Сборка прервалась. Если выше есть «Killed» — не хватило памяти: закройте лишние программы и запустите ту же команду снова." 10
  fi
  chmod -R go-w "$SDK"
  STATUS=$(cd "$SDK" && "$PY" ops/bootstrap_host.py check | "$PY" -c "import json,sys;print(json.load(sys.stdin)['status'])")
  [ "$STATUS" = READY_TO_CONFIGURE ] || { (cd "$SDK" && "$PY" ops/bootstrap_host.py check); die "Сборка не готова." 10; }
  ok "READY_TO_CONFIGURE"
  mark build
fi

# ---------------------------------------------------------------- 6. work key
ID="$H/identity.json"
if ! done_step identity; then
  say "6. Рабочий адрес"
  if [ -e "$ID" ]; then
    echo "   Ключ рабочего адреса уже сохранён прошлым запуском, новый не создаётся."
  else
  "$PY" - "$ID" <<'PY'
# This program arrives on stdin, so every answer is read from the terminal itself.
import getpass, json, os, sys
from eth_account import Account
from signer_agent.dkg import atomic_private
Account.enable_unaudited_hdwallet_features()
tty = open("/dev/tty", encoding="utf-8")
def ask(prompt):
    print(prompt, end="", flush=True)
    return tty.readline().rstrip("\n")
old = " ".join(getpass.getpass("   Если сид-фраза рабочего адреса уже записана (прошлый запуск), введите её — на экране\n"
                               "   не отобразится. Для новой сид-фразы просто нажмите Enter: ").split())
if old:
    try:
        account = Account.from_mnemonic(old)
    except Exception:
        sys.exit("Сид-фраза не распознана. Запустите скрипт снова.")
    print("   Восстановлен рабочий адрес:", account.address)
else:
    account, words = Account.create_with_mnemonic(num_words=12)
    print("\n   Сид-фраза рабочего адреса (запишите на бумагу, никому не показывайте):\n")
    print("   " + words + "\n")
    ask("   Записали? Нажмите Enter — экран очистится. ")
    print("\033[2J\033[H", end="", flush=True)
    check = ask("   Для проверки введите 3-е и 9-е слова через пробел: ").split()
    w = words.split()
    if check != [w[2], w[8]]:
        sys.exit("Слова не совпали. Запустите скрипт снова — сид-фраза будет новой.")
atomic_private(sys.argv[1], json.dumps(dict(private_key=account.key.hex())).encode())
print("   Рабочий адрес:", account.address)
PY
  fi
  [ -e "$ID" ] || die "Ключ не сохранён." 30
  "$PY" -c "import json,sys;from eth_account import Account;print('   Рабочий адрес:', Account.from_key(json.load(open(sys.argv[1]))['private_key']).address)" "$ID"
  mark identity
fi
ME=$("$PY" -c "import json,sys;from eth_account import Account;print(Account.from_key(json.load(open(sys.argv[1]))['private_key']).address)" "$ID")

# ---------------------------------------------------------------- 7. Ethereum RPC
RPCF="$H/evm-rpc.url"
if ! done_step evm_rpc; then
  say "7. Ethereum RPC"
  echo "   Нужен свой URL Ethereum mainnet с архивными запросами (например, Alchemy)."
  while true; do
    read -r -s -p "   Вставьте URL и нажмите Enter (на экране не отобразится): " URL </dev/tty; echo
    URL="$(printf '%s' "$URL" | tr -d '[:space:]')"
    # The URL carries a secret key: it goes through the environment and is never printed.
    if SATOSHIFI_RPC_URL="$URL" "$PY" - <<'PY'
import os, sys
url = os.environ["SATOSHIFI_RPC_URL"].strip()
def fail(message):
    print("   ✘ " + message)
    sys.exit(2)
pastes = url.count("://")
if pastes > 1:
    fail("адрес вставлен %d раз подряд. Вставьте его ровно один раз и сразу нажмите Enter." % pastes)
if not url.startswith("https://"):
    fail("нужен адрес, начинающийся с https:// (не wss:// и не пустой).")
try:
    from web3 import Web3
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs=dict(timeout=30)))
    chain = w3.eth.chain_id
    if chain != 1:
        fail("это не Ethereum mainnet (chain %d). Выберите сеть Ethereum Mainnet." % chain)
    w3.eth.get_block("finalized")
    code = w3.eth.get_code("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", block_identifier=6100000)
except Exception as error:
    status = getattr(getattr(error, "response", None), "status_code", None)
    fail("RPC не ответил (%s%s). Проверьте, что ключ действующий и сеть Ethereum Mainnet."
         % (type(error).__name__, ", HTTP %s" % status if status else ""))
if len(code) == 0:
    fail("RPC не отвечает на архивные запросы. Нужен архивный доступ (у Alchemy он есть).")
print("   ✔ chain 1, finalized и архивные запросы работают")
PY
    then break; fi
    echo "   Попробуйте ещё раз (Ctrl+C — выйти)."
  done
  printf '%s\n' "$URL" > "$RPCF"; chmod 600 "$RPCF"; unset URL
  mark evm_rpc
fi
RPC="$(cat "$RPCF")"
# Local EVM router: current and recent state, logs and sending go to a public full node; state reads
# pinned evm_router_archive_depth blocks or more below the head and lookups by transaction hash go to
# the archive provider (the key file). Every SDK command below uses it.
ROUTER="http://127.0.0.1:$(cfg evm_router_port)"
start_router() {
  # A release that changes the router's routing rules restarts the running router (it holds no state).
  local digest; digest=$("$PY" -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$SDK/tools/evm_rpc_router.py")
  mkdir -p "$H/run"; chmod 700 "$H/run"
  if [ "$(cat "$H/run/router.sha256" 2>/dev/null)" != "$digest" ] && pgrep -f "evm_rpc_router.py --current" >/dev/null; then
    pkill -f "evm_rpc_router.py --current"; sleep 2
  fi
  echo "$digest" > "$H/run/router.sha256"
  if ! pgrep -f "evm_rpc_router.py --current" >/dev/null; then
    (detach "$PY" "$SDK/tools/evm_rpc_router.py" --current "$(cfg evm_public_rpc)" --archive-file "$RPCF" \
       --archive-depth "$(cfg evm_router_archive_depth)" --logs-archive-depth "$(cfg evm_router_logs_archive_depth)" --port "$(cfg evm_router_port)" >> "$H/evm_rpc_router.log" 2>&1 &)
  fi
  "$PY" - "$ROUTER" <<'PY' || die "Локальный RPC-роутер не отвечает — пришлите этот экран оператору." 10
import json, sys, time, urllib.request
for _ in range(30):
    try:
        req = urllib.request.Request(sys.argv[1], json.dumps(dict(jsonrpc="2.0", id=1, method="eth_blockNumber", params=[])).encode(),
                                     {"content-type": "application/json"})
        if int(json.loads(urllib.request.urlopen(req, timeout=10).read())["result"], 16) > 0:
            sys.exit(0)
    except Exception:
        pass
    time.sleep(1)
sys.exit(1)
PY
}
start_router

# ---------------------------------------------------------------- 8. Bitcoin RPC
COOKIE="$H/btc-rpc.cookie"; PORT="$(cfg bitcoin_shim_port)"
start_shim() {
  if ! pgrep -f "btc_rpc_shim.py --upstream" >/dev/null; then
    (detach "$PY" "$SDK/tools/btc_rpc_shim.py" --upstream "$(cfg bitcoin_upstream)" \
       --upstream-timeout "$(cfg bitcoin_upstream_timeout_s)" --port "$PORT" >> "$H/btc_rpc_shim.log" 2>&1 &)
    sleep 2
  fi
}
if ! done_step btc_rpc; then
  say "8. Bitcoin RPC (локальный прокси к $(cfg bitcoin_upstream))"
  [ -e "$COOKIE" ] || { "$PY" -c "import secrets;print('satoshifi:'+secrets.token_hex(16))" > "$COOKIE"; chmod 600 "$COOKIE"; }
  start_shim
  "$PY" - "$PORT" <<'PY'
import json, sys, urllib.request
def call(method, params):
    body = json.dumps(dict(jsonrpc="1.0", id=1, method=method, params=params)).encode()
    req = urllib.request.Request("http://127.0.0.1:%s" % sys.argv[1], body, {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=60))["result"]
info = call("getblockchaininfo", [])
assert info["chain"] == "main" and not info["pruned"] and not info["initialblockdownload"], info
assert call("getindexinfo", ["txindex"])["txindex"]["synced"]
print("   ✔ Bitcoin mainnet, блок", info["blocks"], ", txindex синхронизирован")
PY
  mark btc_rpc
fi
start_shim

# ---------------------------------------------------------------- 9. monitoring
if ! done_step monitor; then
  say "9. Мониторинг (отчёт боту каждые 5 минут)"
  "$PY" - "$H/report.json" "$(cfg api_base)" "$API_DEPLOYMENT" "$ID" "$ROUTER" "$(cfg low_balance_wei)" "$(cfg bind_page)" <<'PY'
import json, os, sys
p, api, dep, ident, rpc, minb, page = sys.argv[1:]
fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, json.dumps(dict(api_base=api, deployment=dep, identity_file=ident, rpc_url=rpc,
                             min_balance_wei=minb, report_period_s=300, bind_page=page, chain_id=1),
                        indent=1).encode()); os.close(fd)
PY
  mark monitor
fi
# Reports read the balance through the local router too (an install made before the router existed
# still points at the archive provider): rewrite that one field and let the supervisor restart the reporter.
if [ -f "$H/report.json" ] && "$PY" - "$H/report.json" "$ROUTER" <<'PY'
import json, os, sys
p, router = sys.argv[1:]
c = json.load(open(p))
if c.get("rpc_url") == router:
    sys.exit(1)
c["rpc_url"] = router
tmp = p + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, json.dumps(c, indent=1).encode()); os.close(fd)
os.replace(tmp, p)
PY
then
  pkill -f "satoshifi_api.py report" || true
  ok "Отчёты боту переведены на локальный RPC-роутер"
fi
if ! pgrep -f "satoshifi_api.py report" >/dev/null; then
  (detach "$PY" "$SDK/tools/satoshifi_api.py" report --config "$H/report.json" >> "$H/report.log" 2>&1 &)
fi

# ---------------------------------------------------------------- 9b. binding
open_url() {
  if [ $IS_WSL = 1 ]; then powershell.exe -NoProfile -Command "Start-Process '$1'" >/dev/null 2>&1 || true
  elif [ "$OS" = Darwin ]; then open "$1" >/dev/null 2>&1 || true
  else xdg-open "$1" >/dev/null 2>&1 || true; fi
}
if ! done_step bound; then
  say "9b. Привязка рабочего адреса к вашему кошельку"
  echo "   Рабочий адрес: $ME"
  echo "   Откроется страница btcyield.online. Подключите тот личный кошелёк, адрес которого вы сообщили"
  echo "   оператору, и подпишите сообщение. Это не транзакция и ничего не стоит."
  if ! "$PY" "$SDK/tools/satoshifi_api.py" bind --config "$H/report.json" | while IFS= read -r line; do
      case "$line" in
        BIND_LINK*)     echo; echo "   Если браузер не открылся, откройте ссылку вручную:"; echo "   ${line#BIND_LINK }"; echo
                        echo "   Жду подписи (ссылка действует час, затем появится новая)..."; open_url "${line#BIND_LINK }" ;;
        BIND_ACCEPTED*) ok "Привязка принята" ;;
        BIND_REJECTED*) echo "   ✘ Привязка отклонена: ${line#BIND_REJECTED }" ;;
        BIND_EXPIRED*)  echo "   Ссылка истекла." ;;
      esac
    done; then
    die "Привязка не принята. NOT_ALLOWLISTED — оператор ещё не внёс ваш личный адрес; сообщите ему и запустите скрипт снова." 30
  fi
  mark bound
fi

# ---------------------------------------------------------------- 10. ETH
balance() { "$PY" -c "import sys;from web3 import Web3;w=Web3(Web3.HTTPProvider(sys.argv[1]));print(w.eth.get_balance(sys.argv[2]))" "$ROUTER" "$ME"; }
if ! done_step funded; then
  say "10. ETH на рабочий адрес"
  echo "   Рабочий адрес: $ME"
  echo "   Отправьте на него $("$PY" -c 'import sys;from decimal import Decimal;print(format((Decimal(sys.argv[1])/10**18).normalize(),"f").replace(".",","))' "$(cfg min_balance_wei)") ETH (сеть Ethereum). Жду поступления..."
  until [ "$(balance)" -ge "$(cfg min_balance_wei)" ]; do sleep 30; done
  ok "Баланс: $("$PY" -c "print($(balance)/1e18)") ETH"
  mark funded
fi

export SATOSHIFI_MAX_FEE_PER_GAS_WEI="$(cfg max_fee_per_gas_wei)"
export SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI="$(cfg max_priority_fee_per_gas_wei)"
export SATOSHIFI_MAX_TX_GAS="$(cfg max_tx_gas)"
# One participant directory per invitation board. A previous enrollment's directory is never moved:
# the work key's transaction journal refers to its journals by absolute path, and recovery of any
# earlier transaction must still find them.
mkdir -p "$H/participants"; chmod 700 "$H/participants"
PDIR="$H/participants/$(cfg board | tr 'A-F' 'a-f')"; mkdir -p "$PDIR"; chmod 700 "$PDIR"
# Mainnet requires a nonce ledger outside the signer state directory (anti-rollback of signing nonces).
# One ledger directory per invitation board: a relaunch never meets the previous enrollment's ledger.
NONCE_DIR="$HOME/.satoshifi-nonce-ledger/$(cfg board | tr 'A-F' 'a-f')"
mkdir -p "$NONCE_DIR"; chmod 700 "$HOME/.satoshifi-nonce-ledger" "$NONCE_DIR"
INV="$H/invitation.json"
# A release with a new board (relaunch) stops the previous enrollment's processes and repeats step 11.
bash "$SDK/tools/satoshifi-run.sh" retire || die "Не удалось убрать прежнее вступление в архив — пришлите этот экран оператору." 10

# ---------------------------------------------------------------- 11. invitation
if ! done_step joined; then
  say "11. Готов, жду приглашения от оператора $OPERATOR"
  # The board is read directly at its address from the release config: invitation() proves the board
  # from its creation transaction, so no log search is needed (free RPC plans limit eth_getLogs).
  until SATOSHIFI_RPC_URL="$ROUTER" "$PY" - "$(cfg board)" "$(cfg board_block)" "$OPERATOR" "$DEPLOYMENT" "$INV" <<'PY'
import json, os, sys
from web3 import Web3
from signer_agent.onchain_transport import invitation
from signer_agent.onboarding import fingerprint
board, block, operator, deployment, out = sys.argv[1:6]
try:
    w3 = Web3(Web3.HTTPProvider(os.environ["SATOSHIFI_RPC_URL"], request_kwargs=dict(timeout=60)))
    found, invite = invitation(w3, Web3.to_checksum_address(board), birth_hint=int(block))
except Exception as error:
    print("   чтение приглашения: %s, повтор через минуту" % type(error).__name__, flush=True)
    sys.exit(1)
if invite["operator"] != Web3.to_checksum_address(operator) or invite.get("deployment_id") != deployment:
    print("   ✘ доска не от оператора %s / развёртывания %s — свяжитесь с оператором" % (operator, deployment), flush=True)
    sys.exit(1)
json.dump(dict(board=found.address, block=str(block), fingerprint=fingerprint(invite), invitation=invite),
          open(out, "w"), indent=1)
PY
  do sleep 60; done
  rm -f "$INV.tmp"
  "$PY" - "$INV" "$ME" <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); i = d["invitation"]
parts = i.get("participants", [])
print("\n   Приглашение найдено")
print("   deployment ID:   ", i.get("deployment_id"))
print("   участники:       ", len(parts))
for n, p in enumerate(parts, 1): print("      %d. %s%s" % (n, p, "   ← это вы" if p.lower() == sys.argv[2].lower() else ""))
for k in ("threshold", "min_custodians", "chain_id", "evm_confirmations"):
    if k in i: print("   %-17s %s" % (k + ":", i[k]))
if "approval_deadline" in i:
    import datetime
    when = datetime.datetime.fromtimestamp(int(i["approval_deadline"]), datetime.timezone.utc)
    print("   вступить до:      %s UTC" % when.strftime("%Y-%m-%d %H:%M"))
if "deployment_fee" in i: print("   deployment_fee:   ", i["deployment_fee"])
print("\n   КОД ПРИГЛАШЕНИЯ (fingerprint):", d["fingerprint"])
if sys.argv[2].lower() not in [p.lower() for p in parts]:
    sys.exit("Вашего рабочего адреса нет в составе — свяжитесь с оператором.")
PY
  echo
  BOARD=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))['board'])" "$INV")
  FP=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))['fingerprint'])" "$INV")
  # The invitation code is pinned in the release (whose script hash the custodian checked), so it is
  # compared here instead of asking a person to compare two long strings by eye.
  [ "$FP" = "$(cfg invitation_fingerprint)" ] \
    || die "Код приглашения $FP не совпадает с релизом — не вступайте, сообщите оператору." 30
  ok "Код приглашения совпал с релизом"
  "$FS" setup join-chain --board "$BOARD" --rpc "$ROUTER" \
    --accept-fingerprint "$FP" --identity-file "$ID" --directory "$PDIR" \
    --bitcoin-rpc "http://127.0.0.1:$PORT" --bitcoin-cookie "$COOKIE" --nonce-ledger-dir "$NONCE_DIR"
  mark joined
fi
BOARD=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1]))['board'])" "$INV")

# ---------------------------------------------------------------- 12. DKG
say "12. Церемония создания ключей"
if pgrep -f "flow dkg --board $BOARD" >/dev/null; then
  ok "Церемония уже идёт (лог: $H/dkg.log)"
fi
# Supervisors restart the Bitcoin proxy, the bot reporter and the ceremony after a crash or a
# reboot; a process that is already running is adopted, not restarted.
echo "   Сервисы надзора (перезапуск после сбоя и перезагрузки):"
bash "$SDK/tools/satoshifi-run.sh" install || die "Сервисы надзора не установились — пришлите этот экран оператору." 10
ok "Церемония идёт под надзором (лог: $H/dkg.log)"
echo
echo "   Оставьте компьютер включённым. Проверка в любой момент: bash ~/satfi-sdk/tools/satoshifi-check.sh"
echo "   После перезагрузки ничего запускать не нужно — сервисы поднимутся сами."
