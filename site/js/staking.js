/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — ULR staking page: read wallet and staked ULR, stake (approve + stake) or unstake. No browser storage. */
(function () {
  'use strict';

  const NET = window.CONFIG.network;
  const CFG = window.CONFIG.STAKING;
  const STAKING_ABI = [
    'function stakeToken() view returns (address)',
    'function stakedBalance(address) view returns (uint256)',
    'function isCustodianCandidate(address) view returns (bool)',
    'function CUSTODIAN_THRESHOLD() view returns (uint256)',
    'function stake(uint256)',
    'function unstake(uint256)',
    'error InvalidAmount()',
    'error InvalidTransfer()'
  ];
  const TOKEN_ABI = [
    'function balanceOf(address) view returns (uint256)',
    'function allowance(address,address) view returns (uint256)',
    'function approve(address,uint256) returns (bool)',
    'function decimals() view returns (uint8)',
    'function symbol() view returns (string)'
  ];
  const AMOUNT_RE = /^(0|[1-9][0-9]*)(\.[0-9]+)?$/;

  const $ = (id) => document.getElementById(id);
  const statusEl = $('stake-status');
  let direction = 'stake';
  let state = null;   /* { account, decimals, symbol, wallet, staked, allowance, candidate, threshold } */
  let busy = false;

  function status(text, kind, txHash) {
    statusEl.className = 'status' + (kind ? ' ' + kind : '');
    statusEl.textContent = text;
    if (txHash) {
      const link = document.createElement('a');
      link.href = NET.explorerUrl + '/tx/' + txHash;
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = txHash;
      statusEl.appendChild(document.createTextNode(' '));
      statusEl.appendChild(link);
    }
  }

  /* Decode a custom error of the staking contract, otherwise the wallet's own message. */
  function explain(err) {
    const iface = new ethers.utils.Interface(STAKING_ABI.concat([
      'error ERC20InsufficientBalance(address,uint256,uint256)', 'error ERC20InsufficientAllowance(address,uint256,uint256)'
    ]));
    const candidates = [err, err && err.data, err && err.error, err && err.error && err.error.data,
      err && err.error && err.error.error, err && err.error && err.error.error && err.error.error.data];
    for (const c of candidates) {
      const data = typeof c === 'string' ? c : (c && typeof c.data === 'string' ? c.data : null);
      if (!data || !ethers.utils.isHexString(data) || data.length < 10) continue;
      const fragment = Object.values(iface.errors).find((f) => iface.getSighash(f) === data.slice(0, 10));
      if (fragment) return 'Contract error: ' + fragment.name;
    }
    if (err && err.code === 4001) return 'Rejected in the wallet.';
    return (err && (err.reason || (err.error && err.error.message) || err.message)) || String(err);
  }

  async function contracts(withSigner) {
    const provider = App.provider();
    const network = await provider.getNetwork();
    if (network.chainId !== NET.chainId) throw new Error('Switch the wallet to ' + NET.name + '.');
    const runner = withSigner ? App.signer() : provider;
    const staking = new ethers.Contract(CFG.stakingContract, STAKING_ABI, runner);
    const tokenAddress = await staking.stakeToken();
    if (ethers.utils.getAddress(tokenAddress) !== ethers.utils.getAddress(CFG.ulrToken)) {
      throw new Error('The staking contract uses token ' + tokenAddress + ', not the configured ULR ' + CFG.ulrToken + '.');
    }
    return { staking, token: new ethers.Contract(tokenAddress, TOKEN_ABI, runner) };
  }

  const fmt = (value) => ethers.utils.commify(ethers.utils.formatUnits(value, state.decimals)).replace(/\.0$/, '') + ' ' + state.symbol;

  function kv(dl, pairs) {
    dl.textContent = '';
    pairs.forEach(([label, value]) => {
      const dt = document.createElement('dt');
      const dd = document.createElement('dd');
      dt.textContent = label;
      dd.textContent = String(value);
      dl.appendChild(dt);
      dl.appendChild(dd);
    });
  }

  async function load(account) {
    const { staking, token } = await contracts(false);
    const [decimals, symbol, wallet, staked, allowance, candidate, threshold] = await Promise.all([
      token.decimals(), token.symbol(), token.balanceOf(account), staking.stakedBalance(account),
      token.allowance(account, CFG.stakingContract), staking.isCustodianCandidate(account), staking.CUSTODIAN_THRESHOLD()
    ]);
    state = { account, decimals, symbol, wallet, staked, allowance, candidate, threshold };
    kv($('balances'), [
      ['Address', account],
      ['In the wallet', fmt(wallet)],
      ['Staked', fmt(staked)],
      ['Custodian candidate', candidate ? 'yes' : 'no (needs stake and ' + fmt(threshold) + ' in wallet + stake)']
    ]);
    render();
  }

  function available() {
    return direction === 'stake' ? state.wallet : state.staked;
  }

  /* Parsed amount in base units, or throws with a reason shown to the user. */
  function amount() {
    const raw = $('amount').value.trim().replace(/,/g, '');
    if (!AMOUNT_RE.test(raw)) throw new Error('Enter a positive number, for example 1000000.');
    const parts = raw.split('.');
    if (parts[1] && parts[1].length > state.decimals) throw new Error('At most ' + state.decimals + ' decimal places.');
    const value = ethers.utils.parseUnits(raw, state.decimals);
    if (value.isZero()) throw new Error('The amount must be greater than zero.');
    if (value.gt(available())) throw new Error('Not more than ' + fmt(available()) + '.');
    return value;
  }

  function render() {
    document.querySelectorAll('#direction button').forEach((b) => {
      const on = b.dataset.direction === direction;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    $('available').textContent = 'Available: ' + fmt(available());
    $('stake-note').hidden = direction !== 'stake';
    $('unstake-note').hidden = direction !== 'unstake';
    let label = direction === 'stake' ? 'Stake' : 'Unstake';
    try {
      const value = amount();
      if (direction === 'stake' && state.allowance.lt(value)) label = 'Approve and stake';
      $('submit').disabled = busy;
      $('amount-error').textContent = '';
    } catch (err) {
      $('submit').disabled = true;
      $('amount-error').textContent = $('amount').value.trim() ? err.message : '';
    }
    $('submit').textContent = label;
  }

  async function sendTx(text, call) {
    status(text + ': confirm in your wallet…');
    const tx = await call();
    status(text + ': pending', null, tx.hash);
    const receipt = await tx.wait();
    if (receipt.status !== 1) throw new Error(text + ' failed in block ' + receipt.blockNumber + '.');
    status(text + ': confirmed in block ' + receipt.blockNumber, 'ok', tx.hash);
    return receipt;
  }

  async function submit() {
    if (busy) return;
    busy = true;
    $('submit').disabled = true;
    try {
      await load(App.account());
      const value = amount();
      const { staking, token } = await contracts(true);
      if (direction === 'stake') {
        if (state.allowance.lt(value)) {
          await sendTx('Approval of ' + fmt(value), () => token.approve(CFG.stakingContract, value));
        }
        await sendTx('Stake of ' + fmt(value), () => staking.stake(value));
      } else {
        await sendTx('Unstake of ' + fmt(value), () => staking.unstake(value));
      }
      $('amount').value = '';
      await load(App.account());
    } catch (err) {
      status(explain(err), 'error');
    } finally {
      busy = false;
      if (state) render();
    }
  }

  function show(account) {
    $('ctx-connect').hidden = !!account;
    $('ctx-stake').hidden = !account;
    if (!account) { state = null; return; }
    status('Reading balances…');
    load(account).then(() => status('')).catch((err) => status(explain(err), 'error'));
  }

  document.querySelectorAll('#direction button').forEach((b) => b.addEventListener('click', () => {
    direction = b.dataset.direction;
    $('amount').value = '';
    status('');
    if (state) render();
  }));
  $('amount').addEventListener('input', () => { if (state) render(); });
  $('max').addEventListener('click', () => {
    if (!state) return;
    $('amount').value = ethers.utils.formatUnits(available(), state.decimals).replace(/\.0$/, '');
    render();
  });
  $('submit').addEventListener('click', submit);
  $('staking-contract').textContent = CFG.stakingContract;
  $('staking-contract').href = NET.explorerUrl + '/address/' + CFG.stakingContract;

  App.onWallet((account, err) => {
    if (err) { $('page-error').hidden = false; $('page-error').textContent = explain(err); }
    show(account);
  });
})();
