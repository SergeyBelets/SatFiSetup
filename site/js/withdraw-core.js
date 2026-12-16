/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — withdraw page core: pure functions for the payout address and the request terms.
   Depends on window.SatFiBtcLib (vendored @scure/btc-signer). No DOM, no storage. */
(function (root) {
  'use strict';

  const SAT = 10n ** 10n;                      /* share base units per satoshi */
  const UINT64_MAX = (1n << 64n) - 1n;         /* fee limit "use the escrow default" */

  /* Mainnet bc1q (P2WPKH) or bc1p (P2TR) address -> scriptPubKey hex. The escrow accepts only these two. */
  function payoutScript(address) {
    const L = root.SatFiBtcLib;
    const text = String(address || '').trim();
    if (!text) throw new Error('Enter your Bitcoin address.');
    let decoded;
    try {
      decoded = L.btc.Address(L.btc.NETWORK).decode(text);
    } catch (err) {
      throw new Error('This is not a valid Bitcoin mainnet address.');
    }
    if (decoded.type !== 'wpkh' && decoded.type !== 'tr') {
      throw new Error('Use a native SegWit (bc1q…) or Taproot (bc1p…) address.');
    }
    return L.hex.encode(L.btc.OutScript.encode(decoded));
  }

  /* Request terms from quoteWithdrawal(shares, script, UINT64_MAX, false, 0):
     the miner fee is taken from the payout, up to the effective cap; the minimum payout is what is left at the cap.
     reserve: { backingSats, reservedSats, changeMinimumSats } — the reserve's change must be 0 or >= changeMinimumSats. */
  function terms(shares, quote, reserve) {
    const gross = BigInt(quote.grossSats);
    const cap = BigInt(quote.effectiveFeeLimit);
    const scriptMinimum = BigInt(quote.scriptMinimumSats);
    const minimum = gross - cap;
    if (minimum < scriptMinimum) {
      throw new Error('Too small: after the network fee allowance (' + cap + ' sat) at least ' + scriptMinimum
        + ' sat must reach your address.');
    }
    const free = BigInt(reserve.backingSats) - BigInt(reserve.reservedSats);
    if (gross > free) throw new Error('The reserve holds less bitcoin than this withdrawal right now.');
    const change = free - gross;
    if (change > 0n && change < BigInt(reserve.changeMinimumSats)) {
      throw new Error('The reserve must keep at least ' + reserve.changeMinimumSats + ' sat as change: the bitcoin sent can be at most '
        + (free - BigInt(reserve.changeMinimumSats)) + ' sat right now.');
    }
    return { shares: BigInt(shares), protocolFee: BigInt(quote.protocolFee), gross, cap, minimum };
  }

  root.WithdrawCore = Object.freeze({ SAT, UINT64_MAX, payoutScript, terms });
})(typeof window !== 'undefined' ? window : globalThis);
