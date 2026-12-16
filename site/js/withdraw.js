/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — withdraw page: wrapper (BTCY by default) -> BTC to the holder's Bitcoin address.
   Flow: the holder enters an amount and a bc1q/bc1p address -> quoteWithdrawal shows the terms ->
   requestWithdrawal locks the wrapper in the pool; custodians approve and pay automatically.
   No browser storage: past requests are read back from WithdrawalRequested events. */
(function () {
  'use strict';

  const NET = window.CONFIG.network;
  const DEP = window.CONFIG.DEPOSIT;
  const CFG = window.CONFIG.WITHDRAW;
  const D = window.DepositCore;
  const W = window.WithdrawCore;

  const FACTORY_ABI = [
    'function getAllConfederations() view returns (string[])',
    'function getConfederation(string) view returns (tuple(string confederationId, string[] federationIds, uint256 federationCount, uint256 custodianCount, uint256 totalThreshold, uint256 minCustodians, bytes groupPubkey, address frostMultisig, address custodianValidator, address multiPool, address shareToken, address confederationToken, address feeManager, address nftModifier, address walletRegistry, uint32 spvConfirmationDepth, uint256 createdAt, bool isActive))'
  ];
  const POOL_ABI = [
    'function bitcoinReserve() view returns (address)',
    'function withdrawalEscrow() view returns (address)',
    'function reservedS() view returns (uint256)',
    'function quoteWithdrawal(uint256 shares, bytes script, uint64 feeLimit, bool useNFT, uint256 nftId) view returns (uint256 protocolFee, uint256 grossSats, uint64 effectiveFeeLimit, uint256 scriptMinimumSats)',
    'function requestWithdrawal(uint256 shares, bytes script, uint64 feeLimit, uint64 minimum, uint64 deadline) returns (uint256)',
    'function cancelWithdrawal(uint256 id)',
    'function getWithdrawal(uint256 id) view returns (tuple(address requester, address token, uint256 shareAmount, uint256 principalAmount, bytes btcScript, bytes metadata, bool isProcessed, uint256 timestamp, bytes32 operationHash))',
    'function withdrawalPrepared(uint256) view returns (bool)',
    'function withdrawalCancelled(uint256) view returns (bool)',
    'function WITHDRAWAL_CANCEL_DELAY() view returns (uint256)',
    'event WithdrawalRequested(uint256 indexed withdrawalId, address indexed user, uint256 shareAmount, bytes32 operationHash)',
    'error WithdrawalMinimumNotCovered()',
    'error WithdrawalDeadlineExpired()',
    'error InsufficientReserve()',
    'error InvalidWithdrawal()',
    'error InvalidBinding()',
    'error ZeroAmount()'
  ];
  const RESERVE_ABI = ['function deposits() view returns (address)'];
  const REGISTRY_ABI = ['function totalBackingSats() view returns (uint256)'];
  const ESCROW_ABI = [
    'function minP2TRSats() view returns (uint256)',
    'function requestKey(address pool, uint256 id) view returns (bytes32)',
    'function requests(bytes32) view returns (address pool, uint256 localId, address token, address owner, uint256 amount, bytes script, bytes32 batch, uint8 state)',
    'function payment(bytes32 batch) view returns (tuple(bytes32 txid, bytes32 blockHash, bool settled, bytes32[] requests))',
    'error InvalidWithdrawalDestination()'
  ];
  const TOKEN_ABI = ['function symbol() view returns (string)', 'function decimals() view returns (uint8)', 'function balanceOf(address) view returns (uint256)'];
  const ESCROW_STATE = ['None', 'Pending', 'Bound', 'Paid', 'Refunded'];

  const $ = (id) => document.getElementById(id);
  let wrappers = [];      /* [{ id, symbol, decimals, token, pool, escrow, registry }] */
  let wrapper = null;
  let account = null;
  let balance = null;     /* ethers.BigNumber, wrapper base units */
  let maxShares = null;   /* set by the Max button: the exact balance, including fractions of a satoshi */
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
    const ifaces = [new ethers.utils.Interface(POOL_ABI), new ethers.utils.Interface(ESCROW_ABI)];
    const candidates = [err, err && err.data, err && err.error, err && err.error && err.error.data,
      err && err.error && err.error.error, err && err.error && err.error.error && err.error.error.data];
    for (const c of candidates) {
      const data = typeof c === 'string' ? c : (c && typeof c.data === 'string' ? c.data : null);
      if (!data || !ethers.utils.isHexString(data) || data.length < 10) continue;
      for (const iface of ifaces) {
        const f = Object.values(iface.errors).find((e) => iface.getSighash(e) === data.slice(0, 10));
        if (f) return 'Contract error: ' + f.name;
      }
    }
    if (err && err.code === 4001) return 'Rejected in the wallet.';
    return (err && (err.reason || (err.error && err.error.message) || err.message)) || String(err);
  }

  const provider = () => App.provider();
  const contract = (address, abi, runner) => new ethers.Contract(address, abi, runner || provider());
  const units = (value, decimals) => ethers.utils.commify(ethers.utils.formatUnits(value, decimals)).replace(/\.0$/, '');
  const satsText = (sats) => D.formatBtc(BigInt(sats.toString())) + ' BTC';
  const displayTxid = (bytes32) => bytes32.slice(2).match(/../g).reverse().join('');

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

  /* ── wrappers with a withdrawal escrow, from the factory ── */
  async function loadWrappers() {
    const network = await provider().getNetwork();
    if (network.chainId !== NET.chainId) throw new Error('Switch the wallet to ' + NET.name + '.');
    const factory = contract(DEP.confederationFactory, FACTORY_ABI);
    const ids = await factory.getAllConfederations();
    const list = [];
    for (const id of ids) {
      const c = await factory.getConfederation(id);
      if (!c.isActive) continue;
      const pool = contract(c.multiPool, POOL_ABI);
      const [reserveAddress, escrow] = await Promise.all([pool.bitcoinReserve(), pool.withdrawalEscrow()]);
      if (reserveAddress === ethers.constants.AddressZero || escrow === ethers.constants.AddressZero) continue;
      const token = contract(c.shareToken, TOKEN_ABI);
      const [registry, symbol, decimals] = await Promise.all([
        contract(reserveAddress, RESERVE_ABI).deposits(), token.symbol(), token.decimals()]);
      list.push({ id, symbol, decimals, token: c.shareToken, pool: c.multiPool, escrow, registry });
    }
    if (!list.length) throw new Error('No wrapper accepts withdrawals right now.');
    wrappers = list;
    const select = $('wrapper');
    select.textContent = '';
    list.forEach((w, i) => {
      const o = document.createElement('option');
      o.value = String(i);
      o.textContent = w.symbol + ' — ' + w.id;
      o.selected = w.id === DEP.defaultWrapper;
      select.append(o);
    });
    wrapper = list[Number(select.value)];
  }

  async function loadBalance() {
    balance = await contract(wrapper.token, TOKEN_ABI).balanceOf(account);
    kv($('balance'), [['Your balance', units(balance, wrapper.decimals) + ' ' + wrapper.symbol]]);
  }

  /* ── amount, address, terms ── */
  function shares() {
    if (maxShares) return maxShares;
    return D.parseBtc($('amount').value) * W.SAT;
  }

  async function quote() {
    const s = shares();
    if (s <= 0n) throw new Error('Enter an amount.');
    if (ethers.BigNumber.from(s.toString()).gt(balance)) throw new Error('More than your balance.');
    const script = W.payoutScript($('address').value);
    const pool = contract(wrapper.pool, POOL_ABI);
    const escrow = contract(wrapper.escrow, ESCROW_ABI);
    const [q, backing, reservedS, changeMinimum] = await Promise.all([
      pool.quoteWithdrawal(s.toString(), '0x' + script, W.UINT64_MAX.toString(), false, 0, { from: account }),
      contract(wrapper.registry, REGISTRY_ABI).totalBackingSats(),
      pool.reservedS(),
      escrow.minP2TRSats()]);
    const t = W.terms(s, { protocolFee: q.protocolFee.toString(), grossSats: q.grossSats.toString(),
      effectiveFeeLimit: q.effectiveFeeLimit.toString(), scriptMinimumSats: q.scriptMinimumSats.toString() },
      { backingSats: backing.toString(), reservedSats: (reservedS.toBigInt() / W.SAT).toString(),
        changeMinimumSats: changeMinimum.toString() });
    return Object.assign(t, { script });
  }

  let previewSeq = 0;
  async function render() {
    if (!wrapper || !balance) return;
    const seq = ++previewSeq;
    if (!$('amount').value.trim() || !$('address').value.trim()) {
      kv($('preview'), []); $('form-error').textContent = ''; $('withdraw').disabled = true; return;
    }
    try {
      const t = await quote();
      if (seq !== previewSeq) return;
      kv($('preview'), [
        ['You give', units(t.shares.toString(), wrapper.decimals) + ' ' + wrapper.symbol],
        ['Withdrawal fee', units(t.protocolFee.toString(), wrapper.decimals) + ' ' + wrapper.symbol],
        ['Bitcoin sent', satsText(t.gross)],
        ['Network fee', 'paid from the bitcoin sent, at most ' + t.cap + ' sat'],
        ['You receive at least', satsText(t.minimum)]
      ]);
      $('form-error').textContent = '';
      $('withdraw').disabled = busy;
    } catch (err) {
      if (seq !== previewSeq) return;
      kv($('preview'), []);
      $('form-error').textContent = explain(err);
      $('withdraw').disabled = true;
    }
  }

  /* ── the request ── */
  async function withdraw() {
    if (busy) return;
    busy = true;
    $('withdraw').disabled = true;
    const st = $('withdraw-status');
    try {
      const t = await quote();
      const deadline = Math.floor(Date.now() / 1000) + CFG.deadlineDays * 86400;
      const pool = contract(wrapper.pool, POOL_ABI, App.signer());
      const args = [t.shares.toString(), '0x' + t.script, W.UINT64_MAX.toString(), t.minimum.toString(), deadline];
      await pool.callStatic.requestWithdrawal(...args);          /* the contract's own verdict before the wallet opens */
      status(st, 'Confirm the withdrawal in your wallet…');
      const tx = await pool.requestWithdrawal(...args);
      status(st, 'Waiting for Ethereum…', null, { href: NET.explorerUrl + '/tx/' + tx.hash, text: tx.hash });
      const receipt = await tx.wait(CFG.requestConfirmations);
      if (receipt.status !== 1) throw new Error('The request was not recorded.');
      status(st, 'Requested. Custodians approve and pay automatically; you can close this page, progress is shown below.', 'ok',
        { href: NET.explorerUrl + '/tx/' + tx.hash, text: tx.hash });
      $('amount').value = '';
      maxShares = null;
      await loadBalance();
      await loadRequests();
    } catch (err) {
      status(st, explain(err), 'error');
    } finally {
      busy = false;
      render();
    }
  }

  /* ── requests of this account, from chain events ── */
  async function requestState(pool, escrow, id, cancelDelay) {
    const [w, prepared, cancelled] = await Promise.all([pool.getWithdrawal(id), pool.withdrawalPrepared(id), pool.withdrawalCancelled(id)]);
    const r = await escrow.requests(await escrow.requestKey(wrapper.pool, id));
    const state = ESCROW_STATE[r.state];
    let txid = null;
    if (r.batch !== ethers.constants.HashZero) {
      const p = await escrow.payment(r.batch);
      if (p.txid !== ethers.constants.HashZero) txid = displayTxid(p.txid);
    }
    const cancelAt = w.timestamp.add(cancelDelay).toNumber();
    let text;
    if (cancelled || state === 'Refunded') text = 'Cancelled; the wrapper was returned';
    else if (w.isProcessed || state === 'Paid') text = 'Paid';
    else if (txid) text = 'Bitcoin sent; waiting for confirmations';
    else if (prepared) text = 'Approved; the bitcoin payment is being prepared';
    else text = 'Waiting for custodian approval';
    const canCancel = !cancelled && !w.isProcessed && state === 'Pending' && Date.now() / 1000 >= cancelAt;
    return { text, txid, canCancel, gross: w.principalAmount.toBigInt() / W.SAT };
  }

  async function loadRequests() {
    const list = $('requests');
    const pool = contract(wrapper.pool, POOL_ABI);
    const escrow = contract(wrapper.escrow, ESCROW_ABI);
    const filter = pool.filters.WithdrawalRequested(null, account);
    const tip = await provider().getBlockNumber();
    const events = [];
    try {
      for (let from = DEP.eventsFromBlock; from <= tip; from += DEP.logsChunkBlocks) {
        events.push(...await pool.queryFilter(filter, from, Math.min(tip, from + DEP.logsChunkBlocks - 1)));
      }
    } catch (err) {
      status($('requests-status'), 'Your wallet\'s Ethereum provider did not return the withdrawal history: ' + explain(err), 'error');
      return;
    }
    status($('requests-status'), '');
    const cancelDelay = await pool.WITHDRAWAL_CANCEL_DELAY();
    const rows = [];
    for (const e of events.reverse()) {
      rows.push({ id: e.args.withdrawalId, shares: e.args.shareAmount, ...(await requestState(pool, escrow, e.args.withdrawalId, cancelDelay)) });
    }
    list.textContent = '';
    if (!rows.length) { const li = document.createElement('li'); li.textContent = 'No withdrawals yet.'; list.append(li); return; }
    rows.forEach((r) => {
      const li = document.createElement('li');
      li.append('#' + r.id + ' · ' + units(r.shares, wrapper.decimals) + ' ' + wrapper.symbol + ' → ' + satsText(r.gross) + ' · ' + r.text);
      if (r.txid) {
        const a = document.createElement('a');
        a.href = DEP.bitcoinExplorerTx + r.txid;
        a.target = '_blank';
        a.rel = 'noopener';
        a.className = 'mono';
        a.textContent = r.txid.slice(0, 10) + '…' + r.txid.slice(-6);
        li.append(' · ', a);
      }
      if (r.canCancel) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'btn btn-ghost btn-small';
        b.textContent = 'Cancel';
        b.addEventListener('click', () => cancel(r.id));
        li.append(' ', b);
      }
      list.append(li);
    });
  }

  async function cancel(id) {
    const st = $('requests-status');
    try {
      const pool = contract(wrapper.pool, POOL_ABI, App.signer());
      await pool.callStatic.cancelWithdrawal(id);
      status(st, 'Confirm the cancellation in your wallet…');
      const tx = await pool.cancelWithdrawal(id);
      status(st, 'Waiting for Ethereum…', null, { href: NET.explorerUrl + '/tx/' + tx.hash, text: tx.hash });
      const receipt = await tx.wait(CFG.requestConfirmations);
      if (receipt.status !== 1) throw new Error('The cancellation was not recorded.');
      status(st, 'Cancelled; the wrapper is back in your wallet.', 'ok');
      await loadBalance();
      await loadRequests();
    } catch (err) {
      status(st, explain(err), 'error');
    }
  }

  /* ── wiring ── */
  async function show(addr) {
    account = addr;
    $('ctx-connect').hidden = !!addr;
    $('ctx-withdraw').hidden = !addr;
    clearInterval(timer);
    if (!addr) { balance = null; return; }
    try {
      status($('page-status'), 'Loading wrappers…');
      await loadWrappers();
      await loadBalance();
      status($('page-status'), '');
      render();
      await loadRequests();
      timer = setInterval(() => Promise.all([loadBalance(), loadRequests()])
        .catch((err) => status($('page-status'), explain(err), 'error')), CFG.statusRefreshSeconds * 1000);
    } catch (err) {
      status($('page-status'), explain(err), 'error');
    }
  }

  $('wrapper').addEventListener('change', () => {
    wrapper = wrappers[Number($('wrapper').value)];
    maxShares = null;
    Promise.all([loadBalance(), loadRequests()]).then(render).catch((err) => status($('page-status'), explain(err), 'error'));
  });
  $('amount').addEventListener('input', () => { maxShares = null; render(); });
  $('address').addEventListener('input', render);
  $('max').addEventListener('click', () => {
    if (!balance) return;
    maxShares = balance.toBigInt();
    $('amount').value = ethers.utils.formatUnits(balance, wrapper.decimals);
    render();
  });
  $('withdraw').addEventListener('click', withdraw);

  App.onWallet((addr, err) => {
    if (err) status($('page-status'), explain(err), 'error');
    show(addr);
  });
})();
