/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — deposit page: BTC -> wrapper (BTCY by default) from MetaMask or Trust Wallet.
   Flow: build the deposit transaction -> fix the terms on Ethereum (quote) -> the wallet signs the
   unchanged PSBT -> broadcast through api.btcyield.online -> track until the operator issues the wrapper.
   No browser storage: past deposits are read back from DirectDepositQuoted events. */
(function () {
  'use strict';

  const NET = window.CONFIG.network;
  const CFG = window.CONFIG.DEPOSIT;
  const API = window.CONFIG.CONFEDERATION.API_BASE;
  const D = window.DepositCore;
  const L = window.SatFiBtcLib;

  const FACTORY_ABI = [
    'function getAllConfederations() view returns (string[])',
    'function getConfederation(string) view returns (tuple(string confederationId, string[] federationIds, uint256 federationCount, uint256 custodianCount, uint256 totalThreshold, uint256 minCustodians, bytes groupPubkey, address frostMultisig, address custodianValidator, address multiPool, address shareToken, address confederationToken, address feeManager, address nftModifier, address walletRegistry, uint32 spvConfirmationDepth, uint256 createdAt, bool isActive))'
  ];
  const POOL_ABI = ['function bitcoinReserve() view returns (address)', 'function previewDirectDepositFee(uint256) view returns (uint256)'];
  const RESERVE_ABI = [
    'function payoutScript() view returns (bytes)',
    'function deposits() view returns (address)',
    'function lockDirectDepositQuote(bytes32 txid, uint32 vout, uint64 satoshis, uint256 minimumShares) returns (uint256 fee, uint256 net)',
    'function directDepositQuote(bytes32 txid, uint32 vout, address recipient, uint64 satoshis) view returns (uint256 fee, uint256 net)',
    'event DirectDepositQuoted(bytes32 indexed txid, uint32 indexed vout, address indexed recipient, uint64 satoshis, uint256 fee, uint256 net)',
    'error InvalidDirectDepositQuote()',
    'error BitcoinRecoveryPaused()'
  ];
  const REGISTRY_ABI = ['function depth() view returns (uint32)', 'function consumed(bytes32) view returns (bool)', 'function poolScripts(address) view returns (bytes32)'];
  const TOKEN_ABI = ['function symbol() view returns (string)', 'function decimals() view returns (uint8)', 'function balanceOf(address) view returns (uint256)'];
  const ZK_ABI = ['function isFresh() view returns (bool)'];

  const $ = (id) => document.getElementById(id);
  let wrappers = [];      /* [{ id, symbol, decimals, token, pool, reserve, payoutScript, registry, depth }] */
  let wrapper = null;
  let account = null;     /* EVM recipient */
  let bitcoin = null;     /* { kind, address, script, sign(psbtBytes, inputCount) -> signed bytes } */
  let utxos = [];
  let fees = null;
  let pending = null;     /* built transaction waiting for the user's signatures */
  let busy = false;
  let timer = null;

  /* ── helpers ── */
  function status(el, text, kind, link) {
    el.className = 'status' + (kind ? ' ' + kind : '');
    el.textContent = text;
    if (link) {
      const a = document.createElement('a');
      a.href = link.href;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = link.text;
      el.append(' ', a);
    }
  }

  function explain(err) {
    const iface = new ethers.utils.Interface(RESERVE_ABI);
    const candidates = [err, err && err.data, err && err.error, err && err.error && err.error.data,
      err && err.error && err.error.error, err && err.error && err.error.error && err.error.error.data];
    for (const c of candidates) {
      const data = typeof c === 'string' ? c : (c && typeof c.data === 'string' ? c.data : null);
      if (!data || !ethers.utils.isHexString(data) || data.length < 10) continue;
      const f = Object.values(iface.errors).find((e) => iface.getSighash(e) === data.slice(0, 10));
      if (f) return 'Contract error: ' + f.name;
    }
    if (err && err.code === 4001) return 'Rejected in the wallet.';
    return (err && (err.reason || (err.error && err.error.message) || err.message)) || String(err);
  }

  async function api(path, init) {
    const res = await fetch(API + path, init);
    const body = await res.json();
    if (body.status !== 'OK') throw new Error((body.message || body.code) + ' (' + path + ')');
    return body;
  }

  const provider = () => App.provider();
  const contract = (address, abi, runner) => new ethers.Contract(address, abi, runner || provider());
  const units = (value, decimals) => ethers.utils.commify(ethers.utils.formatUnits(value, decimals)).replace(/\.0$/, '');
  /* Contracts take the txid in internal byte order (the reverse of the displayed hex), like the SDK's txid[::-1]. */
  const reverseHex = (h) => h.match(/../g).reverse().join('');
  const txidBytes = (txid) => '0x' + reverseHex(txid);
  const displayTxid = (bytes32) => reverseHex(bytes32.slice(2));
  const outpointKey = (txid, vout) => ethers.utils.keccak256(ethers.utils.defaultAbiCoder.encode(['bytes32', 'uint32'], [txidBytes(txid), vout]));

  function kv(dl, pairs) {
    dl.textContent = '';
    pairs.forEach(([k, v]) => {
      const dt = document.createElement('dt');
      const dd = document.createElement('dd');
      dt.textContent = k;
      dd.textContent = String(v);
      dl.append(dt, dd);
    });
  }

  /* ── wrappers from the factory ── */
  async function loadWrappers() {
    const network = await provider().getNetwork();
    if (network.chainId !== NET.chainId) throw new Error('Switch the wallet to ' + NET.name + '.');
    const factory = contract(CFG.confederationFactory, FACTORY_ABI);
    const ids = await factory.getAllConfederations();
    const list = [];
    for (const id of ids) {
      const c = await factory.getConfederation(id);
      if (!c.isActive) continue;
      const pool = contract(c.multiPool, POOL_ABI);
      const reserveAddress = await pool.bitcoinReserve();
      if (reserveAddress === ethers.constants.AddressZero) continue;
      const reserve = contract(reserveAddress, RESERVE_ABI);
      const [script, registryAddress] = await Promise.all([reserve.payoutScript(), reserve.deposits()]);
      const registry = contract(registryAddress, REGISTRY_ABI);
      const token = contract(c.shareToken, TOKEN_ABI);
      const [registered, depth, symbol, decimals] = await Promise.all([
        registry.poolScripts(reserveAddress), registry.depth(), token.symbol(), token.decimals()]);
      if (registered !== ethers.utils.keccak256(script)) continue;   /* reserve not registered for deposits */
      list.push({ id, symbol, decimals, token: c.shareToken, pool: c.multiPool, reserve: reserveAddress,
        payoutScript: script.slice(2).toLowerCase(), registry: registryAddress, depth });
    }
    if (!list.length) throw new Error('No wrapper accepts deposits right now.');
    wrappers = list;
    const select = $('wrapper');
    select.textContent = '';
    list.forEach((w, i) => {
      const o = document.createElement('option');
      o.value = String(i);
      o.textContent = w.symbol + ' — ' + w.id;
      o.selected = w.id === CFG.defaultWrapper;
      select.append(o);
    });
    wrapper = list[Number(select.value)];
  }

  /* ── Bitcoin wallets ── */
  function trustWallet() {
    return L.getWallets().get().find((w) => 'bitcoin:connect' in w.features && 'bitcoin:signTransaction' in w.features
      && /trust/i.test(w.name)) || null;
  }

  async function renderBitcoinWallets() {
    const box = $('btc-wallets');
    box.textContent = '';
    const options = [];
    if (await L.isMetamaskInstalled().catch(() => false)) options.push(['MetaMask', connectMetaMask]);
    if (trustWallet()) options.push(['Trust Wallet', connectTrust]);
    if (!options.length) {
      box.textContent = 'No Bitcoin-capable MetaMask or Trust Wallet extension found in this browser.';
      return;
    }
    options.forEach(([name, fn]) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn';
      b.textContent = 'Connect ' + name + ' Bitcoin';
      b.addEventListener('click', () => fn().then(useBitcoin).catch((err) => status($('btc-status'), explain(err), 'error')));
      box.append(b);
    });
  }

  async function connectMetaMask() {
    const client = L.getMultichainClient({ transport: L.getDefaultTransport() });
    const scope = CFG.bitcoinScope;
    const session = await client.createSession({
      optionalScopes: { [scope]: { methods: [], notifications: [] } },
      sessionProperties: { bip122_accountChanged_notifications: true }
    });
    const ids = (session.sessionScopes[scope] && session.sessionScopes[scope].accounts) || [];
    const address = ids.length ? ids[0].slice(scope.length + 1) : null;
    if (!address) throw new Error('MetaMask did not share a Bitcoin account.');
    return {
      kind: 'MetaMask', address,
      /* fill:false — MetaMask must sign the PSBT as built, without adding inputs or change. */
      sign: async (psbt) => {
        const res = await client.invokeMethod({ scope, request: { method: 'signPsbt', params: {
          psbt: L.base64.encode(psbt), options: { fill: false, broadcast: false }, account: { address } } } });
        return L.base64.decode(res.psbt);
      }
    };
  }

  async function connectTrust() {
    const w = trustWallet();
    const { accounts } = await w.features['bitcoin:connect'].connect({ purposes: ['payment'] });
    const acc = (accounts || []).find((a) => /^bc1q/.test(a.address)) || (accounts || [])[0];
    if (!acc) throw new Error('Trust Wallet did not share a Bitcoin account.');
    return {
      kind: 'Trust Wallet', address: acc.address,
      sign: async (psbt, inputCount) => {
        const [out] = await w.features['bitcoin:signTransaction'].signTransaction({
          psbt, chain: 'bitcoin:mainnet',
          inputsToSign: [{ account: acc, signingIndexes: Array.from({ length: inputCount }, (_, i) => i) }] });
        return out.signedPsbt;
      }
    };
  }

  async function useBitcoin(wallet) {
    status($('btc-status'), 'Reading your bitcoin…');
    const [info, fee] = await Promise.all([api('/btc/address/' + wallet.address + '/utxo'), api('/btc/fees')]);
    bitcoin = Object.assign(wallet, { script: info.script });
    utxos = info.utxos;
    fees = fee.fees;
    const confirmed = utxos.filter((u) => u.confirmations > 0).reduce((s, u) => s + BigInt(u.value), 0n);
    const waiting = utxos.filter((u) => u.confirmations === 0).reduce((s, u) => s + BigInt(u.value), 0n);
    kv($('btc-info'), [
      ['Bitcoin wallet', wallet.kind + ' · ' + wallet.address],
      ['Available', D.formatBtc(confirmed) + ' BTC' + (waiting > 0n ? ' (+' + D.formatBtc(waiting) + ' BTC unconfirmed)' : '')]
    ]);
    if (!/^0014/.test(info.script)) {
      status($('btc-status'), 'This page supports native SegWit (bc1q) Bitcoin addresses for now.', 'error');
      return;
    }
    status($('btc-status'), '');
    $('btc-connect').hidden = true;
    $('amount-panel').hidden = false;
    render();
  }

  /* ── amount, preview ── */
  const feeRate = () => Math.max(fees[$('speed').value], CFG.minFeeRateSatVb);

  async function preview(rawTx) {
    const sats = D.parseBtc($('amount').value);
    if (sats < BigInt(CFG.minDepositSats)) throw new Error('Minimum deposit is ' + D.formatBtc(CFG.minDepositSats) + ' BTC.');
    const built = D.buildPsbt({ utxos, amount: sats, feeRate: feeRate(), dust: BigInt(CFG.changeDustSats),
      fromScript: bitcoin.script, payoutScript: wrapper.payoutScript, chainId: NET.chainId,
      reserve: wrapper.reserve, recipient: account, rawTx });
    const gross = ethers.BigNumber.from((sats * D.SAT).toString());
    const fee = await contract(wrapper.pool, POOL_ABI).previewDirectDepositFee(gross);
    return { sats, built, gross, net: gross.sub(fee) };
  }

  let previewSeq = 0;
  async function render() {
    if (!bitcoin || !wrapper) return;
    const seq = ++previewSeq;
    $('max').textContent = 'Max ' + D.formatBtc(D.maxAmount(utxos, feeRate())) + ' BTC';
    if (!$('amount').value.trim()) { kv($('preview'), []); $('amount-error').textContent = ''; $('wrap').disabled = true; return; }
    try {
      const p = await preview();
      if (seq !== previewSeq) return;
      kv($('preview'), [
        ['You receive', units(p.net, wrapper.decimals) + ' ' + wrapper.symbol],
        ['Network fee', p.built.fee.toString() + ' sat (' + feeRate() + ' sat/vB)'],
        ['Total from your wallet', D.formatBtc(p.sats + p.built.fee) + ' BTC']
      ]);
      $('amount-error').textContent = '';
      $('wrap').disabled = busy;
    } catch (err) {
      if (seq !== previewSeq) return;
      kv($('preview'), []);
      $('amount-error').textContent = explain(err);
      $('wrap').disabled = true;
    }
  }

  /* ── the deposit ── */
  async function wrap() {
    if (busy) return;
    busy = true;
    $('wrap').disabled = true;
    const st = $('wrap-status');
    try {
      /* Fresh coins and fees right before building, so the quoted txid spends what exists now. */
      await useBitcoin(bitcoin);
      const first = await preview();
      /* Full previous transactions of the selected coins, then the same (deterministic) selection again. */
      const rawTx = {};
      for (const u of first.built.inputs) {
        if (!rawTx[u.txid]) rawTx[u.txid] = (await api('/btc/tx/' + u.txid + '/hex')).hex;
      }
      const p = await preview(rawTx);
      if (p.built.txid !== first.built.txid) throw new Error('Coin selection changed; try again.');
      pending = p;
      const reader = contract(wrapper.reserve, RESERVE_ABI);
      const quoted = () => reader.directDepositQuote(txidBytes(p.built.txid), p.built.vout, account, p.sats.toString());
      let [qfee, qnet] = await quoted();
      if (qnet.isZero()) {
        const reserve = contract(wrapper.reserve, RESERVE_ABI, App.signer());
        status(st, 'Step 1 of 2: confirm the terms in your wallet (an Ethereum transaction)…');
        const tx = await reserve.lockDirectDepositQuote(txidBytes(p.built.txid), p.built.vout, p.sats.toString(), p.net);
        status(st, 'Step 1 of 2: waiting for Ethereum…', null, { href: NET.explorerUrl + '/tx/' + tx.hash, text: tx.hash });
        const receipt = await tx.wait(CFG.quoteConfirmations);
        if (receipt.status !== 1) throw new Error('The terms were not recorded.');
        [qfee, qnet] = await quoted();
      }
      /* An earlier attempt with the same coins, amount and fee has the same txid: its terms are reused. */
      if (qnet.lt(p.net) || !qfee.add(qnet).eq(p.gross)) throw new Error('Recorded terms differ from the preview.');

      status(st, 'Step 2 of 2: confirm sending ' + D.formatBtc(p.sats) + ' BTC in ' + bitcoin.kind + '…');
      const signed = await bitcoin.sign(p.built.psbt, p.built.inputs.length);
      const raw = D.finalizeSigned(signed, p.built);
      const sent = await api('/btc/tx', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ hex: raw }) });
      if (sent.txid !== p.built.txid) throw new Error('Broadcast returned another txid: ' + sent.txid);
      status(st, 'Sent. You can close this page; progress is shown below whenever you come back.', 'ok',
        { href: CFG.bitcoinExplorerTx + p.built.txid, text: p.built.txid });
      $('amount').value = '';
      pending = null;
      await loadDeposits();
    } catch (err) {
      status(st, explain(err), 'error');
    } finally {
      busy = false;
      render();
    }
  }

  /* ── deposits of this account, from chain events ── */
  async function loadDeposits() {
    const list = $('deposits');
    const reserve = contract(wrapper.reserve, RESERVE_ABI);
    const registry = contract(wrapper.registry, REGISTRY_ABI);
    const filter = reserve.filters.DirectDepositQuoted(null, null, account);
    const tip = await provider().getBlockNumber();
    const events = [];
    try {
      for (let from = CFG.eventsFromBlock; from <= tip; from += CFG.logsChunkBlocks) {
        events.push(...await reserve.queryFilter(filter, from, Math.min(tip, from + CFG.logsChunkBlocks - 1)));
      }
    } catch (err) {
      status($('deposits-status'), 'Your wallet\'s Ethereum provider did not return the deposit history: ' + explain(err), 'error');
      return;
    }
    status($('deposits-status'), '');
    const fresh = await contract(CFG.zkState, ZK_ABI).isFresh();
    const rows = [];
    for (const e of events.reverse()) {
      const txid = displayTxid(e.args.txid);
      const vout = e.args.vout;
      let state;
      if (await registry.consumed(outpointKey(txid, vout))) {
        state = 'Issued: ' + units(e.args.net, wrapper.decimals) + ' ' + wrapper.symbol;
      } else {
        const t = await api('/btc/tx/' + txid);
        if (!t.known) state = 'Bitcoin transaction not found (not sent, or not yet seen)';
        else if (t.confirmations < wrapper.depth) state = 'Bitcoin confirmations: ' + t.confirmations + ' of ' + wrapper.depth;
        else state = fresh ? 'Confirmed; waiting for issuance' : 'Confirmed; waiting for the Bitcoin relay update';
      }
      rows.push([D.formatBtc(e.args.satoshis) + ' BTC', txid, state]);
    }
    list.textContent = '';
    if (!rows.length) { const li = document.createElement('li'); li.textContent = 'No deposits yet.'; list.append(li); return; }
    rows.forEach(([amount, txid, state]) => {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = CFG.bitcoinExplorerTx + txid;
      a.target = '_blank';
      a.rel = 'noopener';
      a.className = 'mono';
      a.textContent = txid.slice(0, 10) + '…' + txid.slice(-6);
      li.append(amount + ' · ', a, ' · ' + state);
      list.append(li);
    });
  }

  async function addToken() {
    await App.request({ method: 'wallet_watchAsset', params: { type: 'ERC20',
      options: { address: wrapper.token, symbol: wrapper.symbol, decimals: wrapper.decimals } } });
  }

  /* ── wiring ── */
  async function show(addr) {
    account = addr;
    $('ctx-connect').hidden = !!addr;
    $('ctx-deposit').hidden = !addr;
    clearInterval(timer);
    if (!addr) { bitcoin = null; return; }
    $('recipient').textContent = addr;
    try {
      status($('page-status'), 'Loading wrappers…');
      await loadWrappers();
      status($('page-status'), '');
      await renderBitcoinWallets();
      await loadDeposits();
      timer = setInterval(() => loadDeposits().catch((err) => status($('page-status'), explain(err), 'error')),
        CFG.statusRefreshSeconds * 1000);
    } catch (err) {
      status($('page-status'), explain(err), 'error');
    }
  }

  $('wrapper').addEventListener('change', () => {
    wrapper = wrappers[Number($('wrapper').value)];
    render();
    loadDeposits().catch((err) => status($('page-status'), explain(err), 'error'));
  });
  $('amount').addEventListener('input', render);
  $('speed').addEventListener('change', render);
  $('max').addEventListener('click', () => { $('amount').value = D.formatBtc(D.maxAmount(utxos, feeRate())); render(); });
  $('wrap').addEventListener('click', wrap);
  $('add-token').addEventListener('click', () => addToken().catch((err) => status($('page-status'), explain(err), 'error')));
  L.getWallets().on('register', () => { if (account && !bitcoin) renderBitcoinWallets(); });

  App.onWallet((addr, err) => {
    if (err) status($('page-status'), explain(err), 'error');
    show(addr);
  });
})();
