#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Automatic Bitcoin signing of bound S -> BTC payment batches (custodian side).

Policy (chosen by the deployment operator): every batch the withdrawal escrow has bound to an exact
transaction (event PaymentBound) is committed and signed with this custodian's btc_ceremony key when
`frost-signer dkg btc-commit` / `btc-sign` accept it. Those commands keep all of their own checks
(signing board and plan hash, escrow binding and request keys, Core UTXOs, amounts, relay health,
spent-nonce journal); anything they reject is NOT signed and is reported once as NEEDS_HUMAN.

Only bound batches are signed: a reserved but unbound plan, a cancelled batch or a settled payment
is never touched. Steps per batch: commit -> sign -> done. A settled payment closes at once.
Used inside satoshifi_autosign.Signer (and so inside the mint operator's minter), never as a
second process: the caller's loop is the single writer for this address.
"""
import time
from pathlib import Path

ESCROW_ABI = [
    {"type": "event", "name": "PaymentBound", "anonymous": False, "inputs": [
        {"name": "batch", "type": "bytes32", "indexed": True}, {"name": "txid", "type": "bytes32", "indexed": False}]},
    {"type": "function", "name": "payment", "stateMutability": "view",
     "inputs": [{"name": "batch", "type": "bytes32"}],
     "outputs": [{"name": "", "type": "tuple", "components": [
         {"name": "txid", "type": "bytes32"}, {"name": "blockHash", "type": "bytes32"},
         {"name": "settled", "type": "bool"}, {"name": "requests", "type": "bytes32[]"}]}]},
]
# Results that only mean "not yet": the other signer has not committed, the relay or RPC is behind.
WAIT_CODES = {
    "BTC_COMMITMENTS_MISSING", "BTC_SIGNATURE_PACKETS_MISSING", "MAINNET_RELAY_STALE", "EVM_RPC_BEHIND",
    "EVM_CONFIRMATIONS_PENDING", "BTC_TRANSACTION_UNCONFIRMED", "BOARD_TRANSACTION_UNCONFIRMED",
    "TRANSACTION_UNCONFIRMED", "BITCOIN_OBSERVATION_UNAVAILABLE", "BITCOIN_RPC_FAILED",
    "MAINNET_CORE_NOT_SYNCED", "MAINNET_TXINDEX_NOT_SYNCED", "MAINNET_CORE_REORG_DURING_CHECK",
    "CREATE_SIMULATION_WAIT_FOR_PRIOR_NONCE", "BlockNotFound", "AWAITING_ZK_STATE",
}
STEPS = {"commit": ("btc-commit", "COMMITTED"), "sign": ("btc-sign", "SIGNED")}


class Chain:
    def __init__(self, a, rpc_url):
        from web3 import Web3
        self.a, self.Web3, self.rpc_url = a, Web3, rpc_url

    def snapshot(self):
        from signer_agent.evm_network import read_block
        w3 = self.Web3(self.Web3.HTTPProvider(self.rpc_url(), request_kwargs=dict(timeout=30)))
        escrow = w3.eth.contract(address=self.Web3.to_checksum_address(self.a.btc_escrow), abi=ESCROW_ABI)
        return dict(block=read_block(w3, self.a.confirmations).number, escrow=escrow)

    def bound(self, snap, start, end):
        out = []
        for lo in range(start, end + 1, self.a.btc_logs_chunk):
            hi = min(end, lo + self.a.btc_logs_chunk - 1)
            for log in snap["escrow"].events.PaymentBound().get_logs(from_block=lo, to_block=hi):
                out.append(dict(batch=bytes(log.args.batch).hex(), txid=bytes(log.args.txid)[::-1].hex(),
                                block=int(log.blockNumber)))
        return out

    def settled(self, snap, batch):
        return bool(snap["escrow"].functions.payment(bytes.fromhex(batch)).call(block_identifier=snap["block"])[2])


class PaymentSigner:
    """Progress keys: "btc:<batch>" -> {"phase": "commit"|"sign"|"done", ...}; "_btc_scanned_to"."""

    def __init__(self, a, progress, *, rpc_url, cli, outcome, emit, alert, chain=None, now=time.time):
        self.a, self.progress, self.rpc_url = a, progress, rpc_url
        self.cli, self.outcome, self.emit, self.alert, self.now = cli, outcome, emit, alert, now
        self.chain = chain or Chain(a, rpc_url)
        if not (Path(a.directory) / "btc_ceremony.enc").is_file():
            raise SystemExit("BTC_SIGN_STATE_MISSING btc_ceremony")

    def command(self, action, batch):
        directory = Path(self.a.directory)
        return [self.a.frost_signer, "dkg", action, "--board", self.a.board, "--role", "btc_ceremony",
                "--rpc", self.rpc_url(), "--identity-file", self.a.identity_file,
                "--state", str(directory / "btc_ceremony.enc"), "--password-file", str(directory / "password"),
                "--signing-board", self.a.btc_signing_board, "--batch", batch,
                "--bitcoin-rpc", self.a.bitcoin_rpc, "--bitcoin-cookie", self.a.bitcoin_cookie]

    def step(self, snap, key, entry):
        if entry["phase"] == "done" or self.now() < entry.get("retry_at", 0):
            return
        if self.chain.settled(snap, entry["batch"]):
            entry["phase"] = "done"
            entry.pop("alerted", None)
            self.emit(batch=entry["batch"], step="settled", status="PAID")
            return
        action, success = STEPS[entry["phase"]]
        code, result = self.cli(self.command(action, entry["batch"]))
        status = self.outcome(result)
        self.emit(batch=entry["batch"], step=action, status=status)
        if status == success:
            entry["phase"] = "sign" if entry["phase"] == "commit" else "done"
            entry.pop("alerted", None)
            if entry["phase"] == "sign":
                return                              # the other signer's commitments arrive later
        elif status in WAIT_CODES:
            entry["retry_at"] = int(self.now()) + self.a.btc_retry_seconds
        else:
            self.alert(entry, "btc:" + entry["batch"], "NEEDS_HUMAN", "%s: %s" % (action, status))
            entry["retry_at"] = int(self.now()) + self.a.btc_retry_seconds

    def tick(self):
        try:
            snap = self.chain.snapshot()
            start = int(self.progress.data.get("_btc_scanned_to", self.a.btc_from_block - 1)) + 1
            for e in self.chain.bound(snap, start, snap["block"]) if start <= snap["block"] else []:
                key = "btc:" + e["batch"]
                if key not in self.progress.data:
                    self.progress.data[key] = dict(phase="commit", batch=e["batch"], txid=e["txid"], bound_block=e["block"])
                    self.emit(batch=e["batch"], step="bound", txid=e["txid"])
            self.progress.data["_btc_scanned_to"] = snap["block"]
            self.progress.save()
            for key in sorted(k for k in self.progress.data if k.startswith("btc:")):
                self.step(snap, key, self.progress.data[key])
                self.progress.save()
        except Exception as exc:                    # one bad pass must not stop the loop; it is logged
            self.emit(step="btc-pass", status="ERROR", code=type(exc).__name__, detail=str(exc)[:200])


def add_arguments(p):
    p.add_argument("--btc-escrow", help="BitcoinWithdrawalEscrowV2: enables signing of bound payment batches")
    p.add_argument("--btc-signing-board")
    p.add_argument("--btc-from-block", type=int)
    p.add_argument("--btc-logs-chunk", type=int)
    p.add_argument("--btc-retry-seconds", type=int)


def check_arguments(p, a):
    if a.btc_escrow and not (a.btc_signing_board and a.btc_from_block and a.btc_logs_chunk and a.btc_retry_seconds):
        p.error("--btc-escrow needs --btc-signing-board, --btc-from-block, --btc-logs-chunk and --btc-retry-seconds")
    if a.btc_escrow and not 30 <= a.btc_retry_seconds <= 3600:
        p.error("--btc-retry-seconds must be between 30 and 3600")
