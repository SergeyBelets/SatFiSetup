/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — shared UI and wallet (window.App). Injected EIP-1193 wallets (EIP-6963 discovery); no browser storage. */
(function () {
  'use strict';

  const NET = window.CONFIG.network;

  /* ── Nav scroll effect ── */
  const nav = document.getElementById('nav');
  window.addEventListener('scroll', () => nav.classList.toggle('scrolled', window.scrollY > 50), { passive: true });

  /* ── Mobile menu ── */
  const mobileToggle = document.querySelector('.mobile-toggle');
  const navLinks = document.querySelector('.nav-links');
  const navOverlay = document.getElementById('nav-overlay');
  function closeMenu() {
    mobileToggle.classList.remove('active');
    navLinks.classList.remove('open');
    navOverlay.classList.remove('active');
    document.body.style.overflow = '';
  }
  if (mobileToggle) {
    mobileToggle.addEventListener('click', () => {
      const isOpen = navLinks.classList.toggle('open');
      mobileToggle.classList.toggle('active');
      navOverlay.classList.toggle('active', isOpen);
      document.body.style.overflow = isOpen ? 'hidden' : '';
    });
    navLinks.querySelectorAll('a').forEach((link) => link.addEventListener('click', closeMenu));
    navOverlay.addEventListener('click', closeMenu);
  }

  /* ── Scroll reveal ── */
  const observer = new IntersectionObserver((entries) => {
    entries.forEach((entry, i) => {
      if (entry.isIntersecting) {
        setTimeout(() => entry.target.classList.add('visible'), i * 60);
        observer.unobserve(entry.target);
      }
    });
  }, { threshold: 0.1 });
  document.querySelectorAll('.reveal').forEach((el) => observer.observe(el));

  /* ── Wallet ── */
  const walletBtns = Array.from(document.querySelectorAll('[data-wallet-button]'));
  const modalOverlay = document.getElementById('wallet-modal');
  const modalClose = document.getElementById('wallet-modal-close');
  const listeners = [];
  let account = null;
  let wallet = null;            /* EIP-1193 provider of the wallet the user picked */
  const announced = new Map();  /* EIP-6963 rdns -> provider */

  window.addEventListener('eip6963:announceProvider', (event) => {
    const detail = event.detail;
    if (detail && detail.info && detail.provider) announced.set(detail.info.rdns, detail.provider);
  });
  window.dispatchEvent(new Event('eip6963:requestProvider'));

  function walletConfig(key) {
    const w = window.CONFIG.wallets[key];
    if (!w) throw new Error('Unknown wallet: ' + key);
    return w;
  }

  /* The provider of this wallet, or null when it is not installed in this browser. */
  function findProvider(key) {
    const w = walletConfig(key);
    if (announced.has(w.rdns)) return announced.get(w.rdns);
    const injected = window.ethereum;
    if (injected && injected[w.flag] === true && !w.notFlags.some((f) => injected[f] === true)) return injected;
    return null;
  }

  function onAccounts(accounts) { setAccount(accounts.length ? accounts[0] : null); }
  function onChain() { window.location.reload(); }

  function useWallet(provider) {
    if (wallet === provider) return;
    if (wallet && wallet.removeListener) {
      wallet.removeListener('accountsChanged', onAccounts);
      wallet.removeListener('chainChanged', onChain);
    }
    wallet = provider;
    if (wallet && wallet.on) {
      wallet.on('accountsChanged', onAccounts);
      wallet.on('chainChanged', onChain);
    }
  }

  const truncate = (addr) => addr.slice(0, 6) + '…' + addr.slice(-4);

  function setAccount(address) {
    const next = address ? ethers.utils.getAddress(address) : null;
    if (next === account) return;
    account = next;
    walletBtns.forEach((btn) => {
      btn.classList.toggle('connected', !!account);
      const label = btn.querySelector('.wallet-label') || btn;
      label.textContent = account ? truncate(account) : 'Connect Wallet';
    });
    listeners.forEach((cb) => cb(account));
  }

  function openModal() {
    if (account) { setAccount(null); useWallet(null); return; }
    modalOverlay.classList.add('active');
    document.body.style.overflow = 'hidden';
  }
  function closeModal() {
    modalOverlay.classList.remove('active');
    document.body.style.overflow = '';
  }

  async function connect(key) {
    closeModal();
    const provider = findProvider(key);
    if (!provider) {
      window.open(walletConfig(key).downloadUrl, '_blank', 'noopener');
      return;
    }
    const accounts = await provider.request({ method: 'eth_requestAccounts' });
    const chainId = await provider.request({ method: 'eth_chainId' });
    if (chainId.toLowerCase() !== NET.chainIdHex) {
      await provider.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: NET.chainIdHex }] });
    }
    useWallet(provider);
    setAccount(accounts[0]);
  }

  walletBtns.forEach((btn) => btn.addEventListener('click', openModal));
  if (modalClose) modalClose.addEventListener('click', closeModal);
  if (modalOverlay) modalOverlay.addEventListener('click', (e) => { if (e.target === modalOverlay) closeModal(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });
  document.querySelectorAll('.wallet-option').forEach((opt) => {
    opt.setAttribute('role', 'button');
    opt.setAttribute('tabindex', '0');
    opt.addEventListener('click', () => connect(opt.dataset.wallet).catch((err) => listeners.forEach((cb) => cb(null, err))));
    opt.addEventListener('keydown', (e) => { if (e.key === 'Enter') opt.click(); });
  });

  /* Restore an already authorized wallet on the configured network (the wallet keeps it, not the page).
     Only when exactly one installed wallet is authorized: the page does not remember which one was picked. */
  const installed = Array.from(new Set(Object.keys(window.CONFIG.wallets).map(findProvider).filter(Boolean)));
  Promise.all(installed.map((provider) => Promise.all([
    provider.request({ method: 'eth_accounts' }),
    provider.request({ method: 'eth_chainId' })
  ]).then(([accounts, chainId]) => (accounts.length > 0 && chainId.toLowerCase() === NET.chainIdHex
    ? { provider, address: accounts[0] } : null)))).then((results) => {
    const authorized = results.filter(Boolean);
    if (authorized.length === 1 && !wallet) { useWallet(authorized[0].provider); setAccount(authorized[0].address); }
  });

  window.App = Object.freeze({
    account: () => account,
    truncate,
    connect: openModal,
    onWallet: (cb) => { listeners.push(cb); cb(account); },
    signer: () => {
      if (!account) throw new Error('Connect a wallet on ' + NET.name + ' first.');
      return new ethers.providers.Web3Provider(wallet).getSigner();
    },
    provider: () => {
      if (!wallet) throw new Error('Connect a wallet on ' + NET.name + ' first.');
      return new ethers.providers.Web3Provider(wallet);
    },
    request: (args) => {
      if (!wallet) throw new Error('Connect a wallet on ' + NET.name + ' first.');
      return wallet.request(args);
    }
  });
})();
