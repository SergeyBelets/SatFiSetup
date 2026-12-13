# Депозит BTC → обёртка со страницы btcyield.online/deposit.html

Три части: страница в браузере пользователя, прокси Bitcoin-данных на `api.btcyield.online`
и автомат выпуска у оператора.

## Страница

`site/deposit.html`, `site/js/deposit.js`, `site/js/deposit-core.js`; настройки — `CONFIG.DEPOSIT`
в `site/js/config.js`. Кошельки: MetaMask и Trust Wallet, у каждого Ethereum- и Bitcoin-аккаунт.

1. Ethereum-кошелёк подключается как на остальных страницах; его адрес — получатель обёртки.
2. Обёртки читаются из `ConfederationFactory`: активные конфедерации, чей резерв зарегистрирован
   в `BitcoinDepositRegistry`. По умолчанию `CONFIG.DEPOSIT.defaultWrapper`.
3. Bitcoin-аккаунт: MetaMask через Multichain API (`bip122:000000000019d6689c085ae165831e93`,
   `signPsbt` с `fill: false`), Trust Wallet через Bitcoin Wallet Standard (`bitcoin:connect`,
   `bitcoin:signTransaction`). Пока поддерживаются только адреса `bc1q` (P2WPKH).
4. Страница сама собирает транзакцию: выход 0 — скрипт резерва, выход 1 — `OP_RETURN SMP1`
   (как `frost-signer bitcoin deposit-commitment`), выход 2 — сдача; только подтверждённые
   монеты, `sequence = 0xffffffff`, комиссия по умолчанию — самая дешёвая, не ниже
   `minFeeRateSatVb`. Минимум депозита — `minDepositSats`.
5. Подпись 1: `lockDirectDepositQuote(txid, 0, sats, minimum)` из Ethereum-кошелька;
   txid передаётся во внутреннем порядке байт, как в SDK (`txid[::-1]`).
6. Подпись 2: кошелёк подписывает PSBT. Страница сверяет txid и выходы с котировкой и при
   любом расхождении ничего не отправляет. Отправка — через прокси.
7. История — по событиям `DirectDepositQuoted` получателя начиная с `eventsFromBlock`;
   выпуск виден по `BitcoinDepositRegistry.consumed`.

Зависимости вне репозитория: `/js/lib/ethers-5.7.2.umd.min.js` лежит только в бакете.
`site/js/lib/satfi-btc-lib-1.0.0.min.js` — собранные один раз
`@metamask/multichain-api-client 0.12.0`, `@wallet-standard/app 1.1.1`, `@scure/btc-signer 2.5.0`,
`@scure/base 2.5.1` (esbuild, IIFE, глобальное имя `SatFiBtcLib`; браузерного хранилища нет).

## Прокси Bitcoin-данных

`backend/src/satoshifi/api/btc.py`, параметр стека `BtcIndexers` (по умолчанию mempool.space,
затем Blockstream). Недоступный индексатор пропускается, любой другой ответ окончательный.

| Маршрут | Что делает |
| --- | --- |
| `GET /v1/btc/fees` | ставки `fast` / `normal` / `cheap` (цели 1 / 6 / 144 блока), sat/vB |
| `GET /v1/btc/address/{address}/utxo` | монеты адреса `bc1q`/`bc1p`, подтверждения, scriptPubKey |
| `GET /v1/btc/tx/{txid}` | известна ли транзакция и сколько подтверждений |
| `POST /v1/btc/tx` | отправка `{"hex": ...}`; отказ сети — `TX_REJECTED` (422) |

IP пользователя индексатору не виден; адреса индексатор видит.

## Автомат выпуска

`tools/satoshifi_minter.py`. Открыть выпуск может только оператор `BitcoinMintAdmission`
(`operator()`, в satfi-m1 — рабочий адрес Владимира), и только с активным ключом `btc_ceremony`;
оператор конфедерации (Fox) в Bitcoin-церемонию не входит и выпуск открыть не может.

Поэтому автомат работает на машине оператора выпуска вместо `satoshifi_autosign.py`:
`satoshifi-run.sh sign` запускает его, если есть локальный файл `~/.satoshifi/minter.json`
(`reserve`, `from_block`, `logs_chunk`, `signing_board`, `deadline_seconds`,
`unseen_alert_seconds`, `retry_seconds`). Тот же процесс подписывает доли этого участника (`evm_ceremony`,
`conf_ceremony`, custodian state), так что с рабочего адреса отправляет транзакции один процесс.

Для каждого `DirectDepositQuoted`: ждёт `depth` подтверждений неизрасходованного выхода с нужным
скриптом и суммой → `btc-mint-propose` (срок фиксируется и сохраняется до вызова) → подписи
участников → `btc-mint-execute` до `BTC_FUNDING_EXECUTED`. Отказы SDK, кроме ожидания, уходят в бота
один раз как `NEEDS_HUMAN`. Незавершённый propose/execute повторяется не чаще `retry_seconds`:
каждая попытка заново читает весь граф реестра через архивный RPC. Перед выпуском ZK-воркер
должен материализовать заголовок блока депозита (`zk-worker request` с `kind: deposit`);
до этого SDK отвечает `BTC_MINT_PROOF_OR_ALLOCATION`, и автомат просто ждёт. Состояние: `~/.satoshifi/run/minter-progress.json`, лог — `sign.log`.
