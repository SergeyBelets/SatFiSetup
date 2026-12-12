/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — deposit page core: pure functions for the SMP1 commitment, coin selection and the PSBT.
   Depends on window.ethers (5.7.2) and window.SatFiBtcLib (vendored @scure/btc-signer). No DOM, no storage. */
(function (root) {
  'use strict';

  const SAT = 10n ** 10n;                      /* share base units per satoshi */
  const ALLOCATION_TAG = 'SATOHSI_DEPOSIT_ALLOCATION_V1';
  const SEQUENCE_FINAL = 0xffffffff;            /* no opt-in RBF: the SDK and the quote expect a fixed txid */
  const P2WPKH_RE = /^0014[0-9a-f]{40}$/;
  const P2TR_RE = /^5120[0-9a-f]{64}$/;
  const VBYTES = { overhead: 10.5, p2wpkhIn: 68, p2trOut: 43, opReturnOut: 67, p2wpkhOut: 31 };

  /* The OP_RETURN payload bound to (chain, reserve, deposit vout, recipient, gross shares): same as
     `frost-signer bitcoin deposit-commitment`. Returns { data, script, allocationHash } in lowercase hex. */
  function commitment(chainId, reserve, vout, recipient, grossShares) {
    const E = root.ethers;
    const tag = E.utils.keccak256(E.utils.toUtf8Bytes(ALLOCATION_TAG));
    const encoded = E.utils.defaultAbiCoder.encode(
      ['bytes32', 'uint256', 'address', 'uint32', 'address[]', 'uint256[]'],
      [tag, chainId, E.utils.getAddress(reserve), vout, [E.utils.getAddress(recipient)], [grossShares.toString()]]);
    const allocationHash = E.utils.keccak256(encoded).slice(2);
    const data = '534d5031' + E.utils.getAddress(recipient).slice(2).toLowerCase() + allocationHash;
    return { data, script: '6a38' + data, allocationHash };
  }

  function vsize(inputs, withChange) {
    return Math.ceil(VBYTES.overhead + VBYTES.p2wpkhIn * inputs + VBYTES.p2trOut + VBYTES.opReturnOut
      + (withChange ? VBYTES.p2wpkhOut : 0));
  }

  const feeFor = (inputs, withChange, rate) => BigInt(Math.ceil(vsize(inputs, withChange) * rate));

  /* Largest-first selection over confirmed P2WPKH coins. Returns { inputs, fee, change } or throws. */
  function select(utxos, amount, rate, dust) {
    if (typeof amount !== 'bigint' || amount <= 0n) throw new Error('Amount must be positive.');
    if (!(rate > 0)) throw new Error('Fee rate must be positive.');
    const coins = utxos.filter((u) => u.confirmations > 0).slice()
      .sort((a, b) => (b.value - a.value) || (a.txid < b.txid ? -1 : 1));
    const picked = [];
    let sum = 0n;
    for (const coin of coins) {
      picked.push(coin);
      sum += BigInt(coin.value);
      const withChange = feeFor(picked.length, true, rate);
      if (sum >= amount + withChange && sum - amount - withChange >= dust) {
        return { inputs: picked, fee: withChange, change: sum - amount - withChange };
      }
      const noChange = feeFor(picked.length, false, rate);
      if (sum >= amount + noChange) return { inputs: picked, fee: sum - amount, change: 0n };
    }
    throw new Error('Not enough confirmed bitcoin for this amount and fee.');
  }

  /* Largest amount that can be deposited with every confirmed coin and no change. */
  function maxAmount(utxos, rate) {
    const coins = utxos.filter((u) => u.confirmations > 0);
    if (!coins.length) return 0n;
    const sum = coins.reduce((s, u) => s + BigInt(u.value), 0n);
    const left = sum - feeFor(coins.length, false, rate);
    return left > 0n ? left : 0n;
  }

  /* Unsigned deposit transaction: output 0 = reserve payout script, output 1 = SMP1, output 2 = change.
     Returns { psbt (Uint8Array), txid, vout, outputs } — the txid is final for native SegWit inputs. */
  function buildPsbt(p) {
    const { btc, hex } = root.SatFiBtcLib;
    if (!P2WPKH_RE.test(p.fromScript)) throw new Error('Only native SegWit (bc1q) source addresses are supported.');
    if (!P2TR_RE.test(p.payoutScript)) throw new Error('Unexpected reserve payout script.');
    const plan = select(p.utxos, p.amount, p.feeRate, p.dust);
    const marker = commitment(p.chainId, p.reserve, 0, p.recipient, p.amount * SAT);
    const tx = new btc.Transaction({ allowUnknownOutputs: true });
    /* p.rawTx (txid -> raw hex), when given, adds non_witness_utxo: BDK-based wallets (MetaMask) refuse to
       sign a SegWit v0 input without the full previous transaction. It does not change the txid. */
    plan.inputs.forEach((u) => {
      const input = { txid: u.txid, index: u.vout, sequence: SEQUENCE_FINAL,
        witnessUtxo: { script: hex.decode(p.fromScript), amount: BigInt(u.value) } };
      if (p.rawTx) {
        const raw = p.rawTx[u.txid];
        if (!raw) throw new Error('Previous transaction ' + u.txid + ' is missing.');
        const prev = btc.Transaction.fromRaw(hex.decode(raw), { allowUnknownOutputs: true });
        if (prev.id !== u.txid) throw new Error('Previous transaction ' + u.txid + ' does not match its id.');
        const out = prev.getOutput(u.vout);
        if (!out || hex.encode(out.script) !== p.fromScript || out.amount !== BigInt(u.value)) {
          throw new Error('Previous output ' + u.txid + ':' + u.vout + ' does not match the coin.');
        }
        input.nonWitnessUtxo = hex.decode(raw);
      }
      tx.addInput(input);
    });
    const outputs = [
      { script: p.payoutScript, amount: p.amount },
      { script: marker.script, amount: 0n }
    ];
    if (plan.change > 0n) outputs.push({ script: p.fromScript, amount: plan.change });
    outputs.forEach((o) => tx.addOutput({ script: hex.decode(o.script), amount: o.amount }));
    return { psbt: tx.toPSBT(), txid: tx.id, vout: 0, outputs, fee: plan.fee, inputs: plan.inputs, marker };
  }

  /* Check that the wallet returned exactly the transaction we quoted, finalize it, return raw hex. */
  function finalizeSigned(signedPsbt, expected) {
    const { btc, hex } = root.SatFiBtcLib;
    const tx = btc.Transaction.fromPSBT(signedPsbt, { allowUnknownOutputs: true });
    if (!tx.isFinal) tx.finalize();
    if (tx.id !== expected.txid) {
      throw new Error('The wallet changed the transaction (txid ' + tx.id + ' instead of ' + expected.txid
        + '). Nothing was sent.');
    }
    if (tx.outputsLength !== expected.outputs.length) throw new Error('The wallet changed the outputs. Nothing was sent.');
    for (let i = 0; i < tx.outputsLength; i++) {
      const out = tx.getOutput(i);
      if (hex.encode(out.script) !== expected.outputs[i].script || out.amount !== expected.outputs[i].amount) {
        throw new Error('The wallet changed output ' + i + '. Nothing was sent.');
      }
    }
    return hex.encode(tx.extract());
  }

  /* "0.0001" BTC -> 10000n sats; throws with a user-readable reason. */
  function parseBtc(raw) {
    const s = String(raw).trim().replace(/,/g, '');
    if (!/^(0|[1-9][0-9]*)(\.[0-9]+)?$/.test(s)) throw new Error('Enter an amount in BTC, for example 0.001.');
    const [whole, frac = ''] = s.split('.');
    if (frac.length > 8) throw new Error('At most 8 decimal places (1 satoshi).');
    return BigInt(whole) * 100000000n + BigInt((frac + '00000000').slice(0, 8));
  }

  function formatBtc(sats) {
    const v = BigInt(sats);
    const frac = (v % 100000000n).toString().padStart(8, '0').replace(/0+$/, '');
    return (v / 100000000n).toString() + (frac ? '.' + frac : '');
  }

  root.DepositCore = Object.freeze({ SAT, commitment, vsize, select, maxAmount, buildPsbt, finalizeSigned, parseBtc, formatBtc });
})(typeof window !== 'undefined' ? window : globalThis);
