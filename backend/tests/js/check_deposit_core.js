// SPDX-License-Identifier: Apache-2.0
// Checks site/js/deposit-core.js against the Python SDK commitment vector and a simulated wallet.
// Run: npm install && node check_deposit_core.js
const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const SITE = path.join(__dirname, '..', '..', '..', 'site', 'js');

globalThis.window = globalThis;
for (const f of [require.resolve('ethers/dist/ethers.umd.min.js'), path.join(SITE, 'lib', 'satfi-btc-lib-1.0.0.min.js'), path.join(SITE, 'deposit-core.js')]) {
  vm.runInThisContext(fs.readFileSync(f, 'utf8'), { filename: f });
}
const ctx = globalThis;
const D = ctx.DepositCore, { btc, hex } = ctx.SatFiBtcLib;
const RESERVE = '0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265';
const RECIPIENT = '0x200e2E1cEFD40708a43Fa4ec88D6C9c3FcBEBc58';
const PAYOUT = '5120814b980f5061cf3342669a10c4bc56d1d97d8c5b9731bee0c403dfaeaf3cb357';

// 1. Commitment equals `frost-signer bitcoin deposit-commitment`.
const PY = '6a38534d5031200e2e1cefd40708a43fa4ec88d6c9c3fcbebc58157f33b53a2fd67bd30eaa3ad43e015d67941b71884a18cf7eef570fc38609ab';
assert.strictEqual(D.commitment(1, RESERVE, 0, RECIPIENT, 2000n * D.SAT).script, PY);

// 2. Amount parsing.
assert.strictEqual(D.parseBtc('0.00002'), 2000n);
assert.strictEqual(D.parseBtc('1'), 100000000n);
for (const bad of ['', '-1', '1e-5', '0.000000001', 'abc', '01']) assert.throws(() => D.parseBtc(bad));
assert.strictEqual(D.formatBtc(2000n), '0.00002');

// 3. A test key plays the wallet (derived from a public string, never fund it).
const priv = crypto.createHash('sha256').update('deposit core test wallet').digest();
const ecdh = crypto.createECDH('secp256k1'); ecdh.setPrivateKey(priv); const pub = new Uint8Array(ecdh.getPublicKey(null, 'compressed'));
const pay = btc.p2wpkh(pub);
const fromScript = hex.encode(pay.script);
const utxos = [
  { txid: 'aa'.repeat(32), vout: 0, value: 1500, confirmations: 3 },
  { txid: 'bb'.repeat(32), vout: 1, value: 9000, confirmations: 1 },
  { txid: 'cc'.repeat(32), vout: 2, value: 50000, confirmations: 0 }   // unconfirmed: never used
];
const params = { utxos, amount: 2000n, feeRate: 2, dust: 294n, fromScript, payoutScript: PAYOUT,
  chainId: 1, reserve: RESERVE, recipient: RECIPIENT };
const built = D.buildPsbt(params);
assert.strictEqual(built.inputs.length, 1);                       // 9000 covers 2000 + fee
assert.strictEqual(built.inputs[0].txid, 'bb'.repeat(32));
assert.strictEqual(built.outputs.length, 3);
assert.strictEqual(built.outputs[1].script, PY);
assert.strictEqual(built.fee, BigInt(Math.ceil(D.vsize(1, true) * 2)));
assert.strictEqual(9000n - 2000n - built.fee, built.outputs[2].amount);

// txid = reversed double SHA-256 of the unsigned (non-witness) transaction.
const unsigned = btc.Transaction.fromPSBT(built.psbt, { allowUnknownOutputs: true }).unsignedTx;
const h = crypto.createHash('sha256').update(crypto.createHash('sha256').update(Buffer.from(unsigned)).digest()).digest();
assert.strictEqual(Buffer.from(h).reverse().toString('hex'), built.txid);

// 4. Honest wallet: signs without changes -> raw tx whose txid is the quoted one.
const signer = btc.Transaction.fromPSBT(built.psbt, { allowUnknownOutputs: true });
signer.sign(priv);
const raw = D.finalizeSigned(signer.toPSBT(), built);
const parsed = btc.Transaction.fromRaw(hex.decode(raw), { allowUnknownOutputs: true });
assert.strictEqual(parsed.id, built.txid);
for (let i = 0; i < parsed.inputsLength; i++) assert.strictEqual(parsed.getInput(i).sequence, 0xffffffff);

// 5. Wallet that changes the fee/outputs or adds an input is refused.
const tampered = btc.Transaction.fromPSBT(built.psbt, { allowUnknownOutputs: true });
tampered.updateOutput(2, { amount: built.outputs[2].amount - 100n });
tampered.sign(priv);
assert.throws(() => D.finalizeSigned(tampered.toPSBT(), built), /changed the transaction/);
const extra = btc.Transaction.fromPSBT(built.psbt, { allowUnknownOutputs: true });
extra.addInput({ txid: 'aa'.repeat(32), index: 0, sequence: 0xffffffff, witnessUtxo: { script: pay.script, amount: 1500n } });
extra.sign(priv);
assert.throws(() => D.finalizeSigned(extra.toPSBT(), built), /changed the transaction/);

// 6. Selection edges.
assert.throws(() => D.buildPsbt({ ...params, amount: 60000n }), /Not enough confirmed/);
assert.throws(() => D.buildPsbt({ ...params, fromScript: PAYOUT }), /bc1q/);
const max = D.maxAmount(utxos, 2);
assert.strictEqual(max, 10500n - BigInt(Math.ceil(D.vsize(2, false) * 2)));
const all = D.buildPsbt({ ...params, amount: max });
assert.strictEqual(all.inputs.length, 2);
assert.strictEqual(all.outputs.length, 2);                         // no change at max
assert.throws(() => D.buildPsbt({ ...params, amount: max + 1n }));
// Change below dust goes to the fee instead of an output.
const nearMax = D.buildPsbt({ ...params, amount: max - 100n });
assert.strictEqual(nearMax.outputs.length, 2);
assert.strictEqual(nearMax.fee, 10500n - (max - 100n));

// 7. non_witness_utxo: the full previous transaction is attached and checked against the coin.
const fund = new btc.Transaction({ allowUnknownOutputs: true });
fund.addInput({ txid: '11'.repeat(32), index: 0, sequence: 0xffffffff, witnessUtxo: { script: pay.script, amount: 100000n } });
fund.addOutput({ script: hex.decode(PAYOUT), amount: 1000n });
fund.addOutput({ script: pay.script, amount: 20000n });
fund.sign(priv); fund.finalize();
const prevHex = hex.encode(fund.extract());
const coin = [{ txid: fund.id, vout: 1, value: 20000, confirmations: 2 }];
const withRaw = D.buildPsbt({ ...params, utxos: coin, rawTx: { [fund.id]: prevHex } });
const noRaw = D.buildPsbt({ ...params, utxos: coin });
assert.strictEqual(withRaw.txid, noRaw.txid);                       // txid unchanged by non_witness_utxo
const psbtIn = btc.Transaction.fromPSBT(withRaw.psbt, { allowUnknownOutputs: true }).getInput(0);
assert.ok(psbtIn.nonWitnessUtxo, 'non_witness_utxo present');
const s2 = btc.Transaction.fromPSBT(withRaw.psbt, { allowUnknownOutputs: true }); s2.sign(priv);
assert.strictEqual(btc.Transaction.fromRaw(hex.decode(D.finalizeSigned(s2.toPSBT(), withRaw)), { allowUnknownOutputs: true }).id, withRaw.txid);
assert.throws(() => D.buildPsbt({ ...params, utxos: coin, rawTx: {} }), /missing/);
assert.throws(() => D.buildPsbt({ ...params, utxos: [{ ...coin[0], value: 19999 }], rawTx: { [fund.id]: prevHex } }), /does not match the coin/);
assert.throws(() => D.buildPsbt({ ...params, utxos: [{ ...coin[0], txid: '22'.repeat(32) }], rawTx: { ['22'.repeat(32)]: prevHex } }), /does not match its id/);

console.log('deposit-core: all checks passed');
