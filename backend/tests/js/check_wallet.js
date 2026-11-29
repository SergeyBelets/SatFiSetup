// SPDX-License-Identifier: Apache-2.0
// Wallet picker in site/js/app.js: EIP-6963 discovery, legacy injected providers, restore, events.
// Runs the real config.js, ethers and app.js in a vm with a minimal DOM.
// Usage: ETHERS_UMD=<ethers-5.7.2.umd.min.js> node check_wallet.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const SITE = path.join(__dirname, '..', '..', '..', 'site');
const src = (p) => fs.readFileSync(path.join(SITE, p), 'utf8');
// ethers is served from the bucket root (/js/lib), not from the repo: pass its path in ETHERS_UMD.
if (!process.env.ETHERS_UMD) { console.error('set ETHERS_UMD=/path/to/ethers-5.7.2.umd.min.js'); process.exit(2); }
const ETHERS = fs.readFileSync(process.env.ETHERS_UMD, 'utf8');
const CONFIG = src('js/config.js');
const APP = src('js/app.js');

const A_TRUST = '0x1111111111111111111111111111111111111111';
const A_MM = '0x2222222222222222222222222222222222222222';
const A_RABBY = '0x3333333333333333333333333333333333333333';

class El extends EventTarget {
  constructor(attrs = {}) {
    super();
    this.dataset = attrs.dataset || {};
    this.attrs = {};
    this.style = {};
    this.textContent = '';
    this.children = attrs.children || [];
    const set = new Set();
    this.classList = { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c),
      toggle: (c, on) => { const v = on === undefined ? !set.has(c) : !!on; v ? set.add(c) : set.delete(c); return v; } };
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  querySelector(sel) { return sel === '.wallet-label' ? this.children[0] || null : null; }
  querySelectorAll() { return []; }
  click() { this.dispatchEvent(new Event('click')); }
}

function wallet(name, address, flags = {}, chainId = '0x1') {
  const handlers = {};
  const calls = [];
  return Object.assign({
    name, calls, handlers, chainId,
    async request({ method, params }) {
      calls.push(method);
      if (method === 'eth_requestAccounts') { this.authorized = true; return [address]; }
      if (method === 'eth_accounts') return this.authorized ? [address] : [];
      if (method === 'eth_chainId') return this.chainId;
      if (method === 'wallet_switchEthereumChain') { this.chainId = params[0].chainId; return null; }
      if (method === 'personal_sign') return '0x' + '11'.repeat(65);
      if (method === 'eth_sendTransaction') return '0x' + 'ab'.repeat(32);
      throw new Error('unexpected ' + method);
    },
    on(ev, fn) { (handlers[ev] = handlers[ev] || []).push(fn); },
    removeListener(ev, fn) { handlers[ev] = (handlers[ev] || []).filter((f) => f !== fn); },
    emit(ev, arg) { (handlers[ev] || []).forEach((f) => f(arg)); },
    authorized: false
  }, flags);
}

const RDNS = { trust: 'com.trustwallet.app', metamask: 'io.metamask', rabby: 'io.rabby' };

function boot({ announce = {}, injected, keys = ['metamask', 'trust', 'rabby', 'coinbase'] } = {}) {
  const opened = [];
  let reloads = 0;
  const win = new EventTarget();
  // wallets that implement EIP-6963 answer the request event
  win.addEventListener('eip6963:requestProvider', () => {
    for (const [key, provider] of Object.entries(announce)) {
      const ev = new Event('eip6963:announceProvider');
      ev.detail = { info: { rdns: RDNS[key], name: key, uuid: key }, provider };
      win.dispatchEvent(ev);
    }
  });
  const options = keys.map((k) => new El({ dataset: { wallet: k } }));
  const label = new El();
  const btn = new El({ children: [label] });
  const els = { nav: new El(), 'wallet-modal': new El(), 'wallet-modal-close': new El(), 'nav-overlay': new El() };
  const document = new EventTarget();
  Object.assign(document, {
    body: { style: {} },
    getElementById: (id) => els[id] || null,
    querySelector: () => null,
    querySelectorAll: (sel) => (sel === '[data-wallet-button]' ? [btn] : sel === '.wallet-option' ? options : [])
  });
  Object.assign(win, {
    document, scrollY: 0, ethereum: injected, crypto: globalThis.crypto,
    location: { reload: () => { reloads += 1; } },
    open: (url) => opened.push(url)
  });
  const ctx = vm.createContext({
    window: win, document, console, setTimeout, clearTimeout, Promise, Event, EventTarget,
    IntersectionObserver: class { observe() {} unobserve() {} },
    TextEncoder, TextDecoder, Uint8Array, ArrayBuffer, crypto: globalThis.crypto, atob, btoa
  });
  win.window = win;
  vm.runInContext(ETHERS + '\nwindow.ethers = ethers;', ctx);
  ctx.ethers = win.ethers;
  vm.runInContext(CONFIG, ctx);
  ctx.CONFIG = win.CONFIG;
  vm.runInContext(APP, ctx);
  const App = win.App;
  const errors = [];
  App.onWallet((acc, err) => { if (err) errors.push(err.message); });
  const pick = (key) => options.find((o) => o.dataset.wallet === key).click();
  return { App, pick, opened, errors, label, reloads: () => reloads };
}

const tick = () => new Promise((r) => setTimeout(r, 0));
const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('Trust via EIP-6963 next to MetaMask: only Trust is asked, requests go to Trust', async () => {
  const trust = wallet('trust', A_TRUST); const mm = wallet('mm', A_MM);
  const t = boot({ announce: { trust, metamask: mm }, injected: mm });
  await tick();
  assert.strictEqual(t.App.account(), null);
  t.pick('trust'); await tick();
  assert.strictEqual(t.App.account(), A_TRUST);
  assert.ok(!mm.calls.includes('eth_requestAccounts'));
  await t.App.request({ method: 'eth_sendTransaction', params: [{}] });
  assert.ok(trust.calls.includes('eth_sendTransaction') && !mm.calls.includes('eth_sendTransaction'));
  await t.App.signer().signMessage('hello');
  assert.ok(trust.calls.includes('personal_sign'));
  assert.ok(t.label.textContent.startsWith('0x1111'));
});

test('Trust legacy injected (mobile app browser): Trust connects, MetaMask is not mistaken for it', async () => {
  const trust = wallet('trust', A_TRUST, { isTrust: true, isTrustWallet: true, isMetaMask: true });
  const t = boot({ injected: trust });
  t.pick('metamask'); await tick();
  assert.strictEqual(t.App.account(), null);
  assert.deepStrictEqual(t.opened, ['https://metamask.io/download/']);
  t.pick('trust'); await tick();
  assert.strictEqual(t.App.account(), A_TRUST);
});

test('Trust not installed: download page, no account, no request to other wallets', async () => {
  const mm = wallet('mm', A_MM, { isMetaMask: true });
  const t = boot({ injected: mm });
  t.pick('trust'); await tick();
  assert.strictEqual(t.App.account(), null);
  assert.deepStrictEqual(t.opened, ['https://trustwallet.com/download']);
  assert.ok(!mm.calls.includes('eth_requestAccounts'));
  assert.throws(() => t.App.request({ method: 'eth_chainId' }), /Connect a wallet/);
  assert.throws(() => t.App.provider(), /Connect a wallet/);
});

test('Wrong network: switch to mainnet is requested from the picked wallet', async () => {
  const trust = wallet('trust', A_TRUST, {}, '0xaa36a7');
  const t = boot({ announce: { trust } });
  t.pick('trust'); await tick();
  assert.ok(trust.calls.includes('wallet_switchEthereumChain'));
  assert.strictEqual(t.App.account(), A_TRUST);
});

test('Rabby legacy (also sets isMetaMask): MetaMask button does not take Rabby', async () => {
  const rabby = wallet('rabby', A_RABBY, { isRabby: true, isMetaMask: true });
  const t = boot({ injected: rabby });
  t.pick('metamask'); await tick();
  assert.strictEqual(t.App.account(), null);
  t.pick('rabby'); await tick();
  assert.strictEqual(t.App.account(), A_RABBY);
});

test('Restore: exactly one authorized wallet is restored', async () => {
  const trust = wallet('trust', A_TRUST); trust.authorized = true;
  const mm = wallet('mm', A_MM);
  const t = boot({ announce: { trust, metamask: mm } });
  await tick(); await tick();
  assert.strictEqual(t.App.account(), A_TRUST);
});

test('Restore: two authorized wallets are ambiguous, nothing restored', async () => {
  const trust = wallet('trust', A_TRUST); trust.authorized = true;
  const mm = wallet('mm', A_MM); mm.authorized = true;
  const t = boot({ announce: { trust, metamask: mm } });
  await tick(); await tick();
  assert.strictEqual(t.App.account(), null);
});

test('Restore: authorized on another chain is not restored', async () => {
  const trust = wallet('trust', A_TRUST, {}, '0x5'); trust.authorized = true;
  const t = boot({ announce: { trust } });
  await tick(); await tick();
  assert.strictEqual(t.App.account(), null);
});

test('Same provider announced and injected is counted once for restore', async () => {
  const trust = wallet('trust', A_TRUST, { isTrust: true }); trust.authorized = true;
  const t = boot({ announce: { trust }, injected: trust });
  await tick(); await tick();
  assert.strictEqual(t.App.account(), A_TRUST);
});

test('Events: only the active wallet drives the account; disconnect drops the wallet', async () => {
  const trust = wallet('trust', A_TRUST); const mm = wallet('mm', A_MM);
  const t = boot({ announce: { trust, metamask: mm } });
  t.pick('trust'); await tick();
  t.App.connect();                     // connected -> disconnect
  assert.strictEqual(t.App.account(), null);
  assert.throws(() => t.App.request({ method: 'eth_chainId' }), /Connect a wallet/);
  t.pick('metamask'); await tick();
  assert.strictEqual(t.App.account(), A_MM);
  trust.emit('accountsChanged', [A_TRUST]);            // stale wallet: ignored
  assert.strictEqual(t.App.account(), A_MM);
  mm.emit('accountsChanged', []);                      // active wallet locked
  assert.strictEqual(t.App.account(), null);
  mm.emit('chainChanged', '0x5');
  assert.strictEqual(t.reloads(), 1);
  trust.emit('chainChanged', '0x5');
  assert.strictEqual(t.reloads(), 1);
});

test('Rejected connection is reported, account unchanged', async () => {
  const trust = wallet('trust', A_TRUST);
  const base = trust.request.bind(trust);
  trust.request = async (args) => { if (args.method === 'eth_requestAccounts') throw new Error('User rejected'); return base(args); };
  const t = boot({ announce: { trust } });
  t.pick('trust'); await tick();
  assert.strictEqual(t.App.account(), null);
  assert.deepStrictEqual(t.errors, ['User rejected']);
});

test('Unknown wallet key is an error, not a silent default', async () => {
  const t = boot({ keys: ['phantom'], injected: wallet('x', A_MM, { isMetaMask: true }) });
  t.pick('phantom'); await tick();
  assert.strictEqual(t.App.account(), null);
  assert.deepStrictEqual(t.errors, ['Unknown wallet: phantom']);
  assert.deepStrictEqual(t.opened, []);
});

(async () => {
  let failed = 0;
  for (const [name, fn] of tests) {
    try { await fn(); console.log('ok   ' + name); } catch (e) { failed += 1; console.log('FAIL ' + name + '\n     ' + String(e.message).slice(0, 300)); }
  }
  console.log(failed ? failed + ' failed' : 'all ' + tests.length + ' passed');
  process.exit(failed ? 1 : 0);
})();
