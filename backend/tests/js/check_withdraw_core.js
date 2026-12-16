// SPDX-License-Identifier: Apache-2.0
// Checks site/js/withdraw-core.js: payout address -> scriptPubKey and the request terms, positive and negative.
// Run: node check_withdraw_core.js
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const SITE = path.join(__dirname, '..', '..', '..', 'site', 'js');

globalThis.window = globalThis;
for (const f of [path.join(SITE, 'lib', 'satfi-btc-lib-1.0.0.min.js'), path.join(SITE, 'withdraw-core.js')]) {
  vm.runInThisContext(fs.readFileSync(f, 'utf8'), { filename: f });
}
const W = globalThis.WithdrawCore;

// 1. Addresses (BIP-173 / BIP-350 mainnet vectors and the satfi-m1 custody address).
const ok = {
  'bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4': '0014751e76e8199196d454941c45d1b3a323f1433bd6',
  'BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4': '0014751e76e8199196d454941c45d1b3a323f1433bd6',
  'bc1ps99esr6sv88nxsnxnggvf0zk68vhmrzmjucmacxyq006ateukdtskpu9kp': '5120814b980f5061cf3342669a10c4bc56d1d97d8c5b9731bee0c403dfaeaf3cb357',
  '  bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq ': '0014e8df018c7e326cc253faac7e46cdc51e68542c42'
};
for (const [a, script] of Object.entries(ok)) assert.strictEqual(W.payoutScript(a), script, a);
const bad = [
  '',                                                                   // empty
  'bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdx',                         // bad checksum
  '1BoatSLRHtKNngkdXEeobR76b53LETtpyT',                                 // P2PKH
  '3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy',                                 // P2SH
  'bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3',     // P2WSH
  'tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx',                         // testnet
  'bc1pw508d6qejxtdg4y5r3zarvary0c5xw7kw508d6qejxtdg4y5r3zarvary0c5xw7kt5nd6y', // v1 of 40 bytes
  'bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5',                         // bad checksum
  '0x200e2E1cEFD40708a43Fa4ec88D6C9c3FcBEBc58'                          // Ethereum address
];
for (const a of bad) assert.throws(() => W.payoutScript(a), Error, a);

// 2. Terms: values quoted on mainnet for 3400 sat of BTCY (fee 0.5%, escrow default cap 1000 sat).
const quote = (gross, cap = 1000n, min = 294n) => ({ protocolFee: (17n * W.SAT).toString(), grossSats: gross.toString(),
  effectiveFeeLimit: cap.toString(), scriptMinimumSats: min.toString() });
const reserve = (backing, reserved = 0n) => ({ backingSats: backing.toString(), reservedSats: reserved.toString(), changeMinimumSats: '330' });

let t = W.terms(3400n * W.SAT, quote(3383n), reserve(3811n));
assert.strictEqual(t.gross, 3383n);
assert.strictEqual(t.minimum, 2383n);
assert.strictEqual(t.cap, 1000n);
assert.strictEqual(t.shares, 3400n * W.SAT);

// change exactly 0 and exactly the minimum are accepted
assert.strictEqual(W.terms(1n, quote(3811n), reserve(3811n)).gross, 3811n);
assert.strictEqual(W.terms(1n, quote(3481n), reserve(3811n)).gross, 3481n);
// change of 1..329 sat is refused, with the largest allowed amount in the message
assert.throws(() => W.terms(1n, quote(3482n), reserve(3811n)), /at most 3481 sat right now/);
assert.throws(() => W.terms(1n, quote(3810n), reserve(3811n)), /at most 3481 sat right now/);
// reserved withdrawals reduce what is free
assert.throws(() => W.terms(1n, quote(3000n), reserve(3811n, 500n)), /at most 2981 sat right now/);
assert.throws(() => W.terms(1n, quote(3383n), reserve(3000n)), /holds less bitcoin/);
// the minimum payout must cover the script minimum after the fee cap
assert.strictEqual(W.terms(1n, quote(1294n), reserve(5000n)).minimum, 294n);
assert.throws(() => W.terms(1n, quote(1293n), reserve(5000n)), /at least 294 sat/);
assert.throws(() => W.terms(1n, quote(1329n, 1000n, 330n), reserve(5000n)), /at least 330 sat/);

assert.strictEqual(W.UINT64_MAX, 18446744073709551615n);
console.log('withdraw-core: all checks passed');
