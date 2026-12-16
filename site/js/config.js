/* SPDX-License-Identifier: Apache-2.0 */
/* BTCyield — single configuration entry point. All addresses, URLs and constants live here only. */
window.CONFIG = Object.freeze({
  network: Object.freeze({
    name: 'Ethereum',
    chainId: 1,
    chainIdHex: '0x1',
    explorerUrl: 'https://etherscan.io'
  }),
  walletDownloadUrl: 'https://metamask.io/download/',
  /* Wallet picker: EIP-6963 rdns first; `flag` identifies a legacy injected window.ethereum
     (mobile in-app browsers) only when the wallet did not announce itself via EIP-6963. */
  wallets: Object.freeze({
    metamask: Object.freeze({ name: 'MetaMask', rdns: 'io.metamask', flag: 'isMetaMask',
      notFlags: Object.freeze(['isRabby', 'isTrust', 'isTrustWallet', 'isCoinbaseWallet', 'isBraveWallet']),
      downloadUrl: 'https://metamask.io/download/' }),
    trust: Object.freeze({ name: 'Trust Wallet', rdns: 'com.trustwallet.app', flag: 'isTrust',
      notFlags: Object.freeze([]), downloadUrl: 'https://trustwallet.com/download' }),
    rabby: Object.freeze({ name: 'Rabby', rdns: 'io.rabby', flag: 'isRabby',
      notFlags: Object.freeze([]), downloadUrl: 'https://rabby.io/' }),
    coinbase: Object.freeze({ name: 'Coinbase Wallet', rdns: 'com.coinbase.wallet', flag: 'isCoinbaseWallet',
      notFlags: Object.freeze([]), downloadUrl: 'https://www.coinbase.com/wallet/downloads' })
  }),
  /* ULR staking of confederation satfi-m1 (ConfederationDAOStake). The page checks that stakeToken() equals ulrToken. */
  STAKING: Object.freeze({
    PAGE_PATH: '/staking.html',
    stakingContract: '0x336C3df2DB91aB8641bD22c11A05d52b5Ad2844D',
    ulrToken: '0x553De912f23B5dF3CAb1cA2597ad703d1C616299'
  }),
  /* BTC -> wrapper deposits. Wrappers are read from the factory; BTC data goes through CONFEDERATION.API_BASE /btc/*. */
  DEPOSIT: Object.freeze({
    PAGE_PATH: '/deposit.html',
    confederationFactory: '0x05975573f38250c4d97771CbDb3cdf85d761E03e',
    defaultWrapper: 'satfi-m1-conf',
    zkState: '0x5c7446264557b7E7eb279A772d75b3BE1C75a7a9',
    eventsFromBlock: 26582182,          /* deployment block of the satfi-m1 reserve */
    logsChunkBlocks: 10000,
    minDepositSats: 2000,
    minFeeRateSatVb: 1,
    changeDustSats: 294,
    quoteConfirmations: 1,
    statusRefreshSeconds: 30,
    bitcoinScope: 'bip122:000000000019d6689c085ae165831e93',
    bitcoinExplorerTx: 'https://mempool.space/tx/'
  }),
  /* Wrapper -> BTC withdrawals. Contracts, event range and explorer links are those of CONFIG.DEPOSIT. */
  WITHDRAW: Object.freeze({
    PAGE_PATH: '/withdraw.html',
    deadlineDays: 7,                    /* request deadline written into the withdrawal terms */
    requestConfirmations: 1,
    statusRefreshSeconds: 60
  }),
  CONFEDERATION: Object.freeze({
    API_BASE: 'https://api.btcyield.online/v1',
    SITE_ORIGIN: 'https://btcyield.online',
    SIWE_DOMAIN: 'btcyield.online',
    PAGE_PATH: '/confederation.html',
    OPERATOR_EMAIL: 'sb@unilayer.solutions',
    OPERATOR_TELEGRAM: 'sergebelets',
    OPERATOR_ADDRESS: '0x46CbF0964BCE33B818BC08e9224bEC1e99e9496A',
    MIN_PARTICIPANTS: 1,
    MAX_PARTICIPANTS: 100,
    DASHBOARD_REFRESH_SECONDS: 60,
    SESSION_SIGNIN_SECONDS: 240,
    RELEASE: Object.freeze({
      repository: 'https://github.com/SergeyBelets/SatFiSetup',
      rawBase: 'https://raw.githubusercontent.com/SergeyBelets/SatFiSetup',
      checkScript: 'tools/satoshifi-check.sh',
      commit: '714b116ffd5d008e0a8e6dff16716fc02d490387',
      script: 'tools/satoshifi-start.sh',
      scriptSha256: 'f0619a3f00e9caf2460579a99d6382cb26f8cda12ec5150f39126ba46947c0d6'
    }),
    LINKS: Object.freeze({
      telegram: 'https://t.me/',
      repository: 'https://github.com/SergeyBelets/SatFiSetup',
      whitepaper: 'satoshifi-whitepaper.html'
    })
  })
});
