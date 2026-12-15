#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Operator mint automaton for direct BTC -> wrapper deposits of one confederation reserve.

Every DirectDepositQuoted event of the reserve becomes a deposit to issue. For each one, in order:
  wait     the deposit output is unspent on Bitcoin with the reserve script and the quoted amount,
           and has at least registry.depth() confirmations (registry.consumed() closes it at once);
  propose  `frost-signer dkg btc-mint-propose` opens the FROST authorization; the deadline is chosen
           and saved BEFORE the call, because every later call must repeat it exactly;
  execute  `frost-signer dkg btc-mint-execute` once custodians have signed and the relay holds the
           block; repeated until BTC_FUNDING_EXECUTED.
Anything the SDK rejects for a reason other than waiting is reported once (op-event NEEDS_HUMAN)
and retried on later passes; nothing is skipped silently.

It runs on the machine of the mint admission operator (BitcoinMintAdmission.operator()), which must
hold an active btc_ceremony key: only that address may open mints. Single writer for that address:
one instance at a time (lock file), and with --sign-roles the same loop also signs this participant's
share of published intents (satoshifi_autosign.Signer), so no second process sends transactions from
it. On custodian machines satoshifi-run.sh starts it in place of satoshifi_autosign.py when
~/.satoshifi/minter.json exists.

With --withdrawals the same loop also carries S -> BTC withdrawals (satoshifi_withdrawals.py), and
with --btc-escrow the embedded signer adds this custodian's Bitcoin shares of bound payment batches
(satoshifi_btcsign.py).
"""
import argparse
import fcntl
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("satoshifi_autosign", HERE / "satoshifi_autosign.py")
autosign = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autosign)
emit, run_cli, outcome = autosign.emit, autosign.run_cli, autosign.outcome
_spec = importlib.util.spec_from_file_location("satoshifi_withdrawals", HERE / "satoshifi_withdrawals.py")
withdrawals = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(withdrawals)

RESERVE_ABI = [
    {"type": "event", "name": "DirectDepositQuoted", "anonymous": False, "inputs": [
        {"name": "txid", "type": "bytes32", "indexed": True}, {"name": "vout", "type": "uint32", "indexed": True},
        {"name": "recipient", "type": "address", "indexed": True}, {"name": "satoshis", "type": "uint64", "indexed": False},
        {"name": "fee", "type": "uint256", "indexed": False}, {"name": "net", "type": "uint256", "indexed": False}]},
    {"type": "function", "name": "deposits", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "payoutScript", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "bytes"}]},
]
REGISTRY_ABI = [
    {"type": "function", "name": "depth", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint32"}]},
    {"type": "function", "name": "spv", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "consumed", "stateMutability": "view",
     "inputs": [{"name": "", "type": "bytes32"}], "outputs": [{"name": "", "type": "bool"}]},
]
SAT = 10 ** 10

# Results of btc-mint-execute that only mean "not yet": custodians still signing, relay behind the block.
EXECUTE_WAIT = {"AWAITING_PARTICIPANTS", "BTC_MINT_AUTHORIZATION_NOT_APPROVED", "BTC_MINT_AUTHORIZATION_NOT_FINALIZED",
                "BTC_MINT_PROOF_OR_ALLOCATION", "MAINNET_RELAY_STALE"}
EXECUTE_DONE = {"BTC_FUNDING_EXECUTED"}
FRESH_ABI = [{"type": "function", "name": "isFresh", "stateMutability": "view", "inputs": [],
              "outputs": [{"name": "", "type": "bool"}]}]
PROPOSE_DONE = {"AWAITING_PARTICIPANTS"}


class Chain:
    """Confirmed EVM reads of one reserve and Bitcoin reads of its deposit outputs."""

    def __init__(self, a):
        from web3 import Web3
        from signer_agent.bitcoin_rpc import BitcoinRPC
        self.a = a
        self.Web3 = Web3
        self.bitcoin = BitcoinRPC(a.bitcoin_rpc, a.bitcoin_cookie, "mainnet")
        self.spv = None

    def w3(self):
        return self.Web3(self.Web3.HTTPProvider(Path(self.a.rpc_file).read_text().strip(), request_kwargs=dict(timeout=30)))

    def snapshot(self):
        from signer_agent.evm_network import read_block
        w3 = self.w3()
        block = read_block(w3, self.a.confirmations).number
        reserve = w3.eth.contract(address=self.Web3.to_checksum_address(self.a.reserve), abi=RESERVE_ABI)
        registry = w3.eth.contract(address=reserve.functions.deposits().call(block_identifier=block), abi=REGISTRY_ABI)
        if self.spv is None:                        # immutable link: the SPV adapter of the deposit registry
            self.spv = registry.functions.spv().call(block_identifier=block)
        # Relay freshness is a function of time, read at "latest" (public node, no archive credits). Every
        # SDK attempt on a stale relay only returns MAINNET_RELAY_STALE after hundreds of archive reads.
        fresh = bool(w3.eth.contract(address=self.spv, abi=FRESH_ABI).functions.isFresh().call(block_identifier="latest"))
        return dict(w3=w3, block=block, reserve=reserve, registry=registry, fresh=fresh,
                    depth=int(registry.functions.depth().call(block_identifier=block)),
                    script=bytes(reserve.functions.payoutScript().call(block_identifier=block)).hex())

    def events(self, snap, start, end):
        out = []
        for lo in range(start, end + 1, self.a.logs_chunk):
            hi = min(end, lo + self.a.logs_chunk - 1)
            for log in snap["reserve"].events.DirectDepositQuoted().get_logs(from_block=lo, to_block=hi):
                out.append(dict(txid=bytes(log.args.txid)[::-1].hex(), vout=int(log.args.vout),
                                recipient=log.args.recipient, satoshis=int(log.args.satoshis), block=int(log.blockNumber)))
        return out

    def consumed(self, snap, txid, vout):
        from eth_abi import encode
        key = self.Web3.keccak(encode(["bytes32", "uint32"], [bytes.fromhex(txid)[::-1], vout]))
        return bool(snap["registry"].functions.consumed(key).call(block_identifier=snap["block"]))

    def txout(self, txid, vout):
        """(confirmations, script hex, satoshis) of an unspent output, or None."""
        from signer_agent.bitcoin_rpc import satoshis
        utxo = self.bitcoin.call("gettxout", txid, vout, True)
        if not utxo:
            return None
        return int(utxo["confirmations"]), utxo["scriptPubKey"]["hex"], satoshis(utxo["value"])


class Progress(autosign.Progress):
    """deposit key "txid:vout" -> entry; "_scanned_to" -> last EVM block whose events are recorded."""

    def scanned_to(self, default):
        return int(self.data.get("_scanned_to", default))

    def set_scanned(self, block):
        self.data["_scanned_to"] = block


class Minter:
    def __init__(self, a, *, chain=None, cli=run_cli, now=time.time, signer=None, withdrawal_chain=None):
        self.a = a
        self.chain = chain or Chain(a)
        self.cli = cli
        self.now = now
        self.progress = Progress(a.progress)
        self.signer = signer
        self.withdrawals = None
        if a.withdrawals:
            rpc_url = lambda: Path(a.rpc_file).read_text().strip()
            self.withdrawals = withdrawals.Withdrawals(
                a, self.progress, rpc_url=rpc_url, cli=cli, outcome=outcome, emit=emit, alert=self.alert, now=now,
                chain=withdrawal_chain or withdrawals.Chain(a, rpc_url, self.chain.bitcoin))

    def alert(self, entry, key, code):
        if entry.get("alerted") == code:
            return
        entry["alerted"] = code
        kind = "withdrawal" if str(key).startswith("w:") else "deposit"
        emit(**{kind: key}, alert="NEEDS_HUMAN", code=code)
        if self.a.event_config:
            import subprocess
            sent = subprocess.run([sys.executable, self.a.api, self.a.event_command, "--config", self.a.event_config,
                                   "--kind", "minter", "--verdict", "NEEDS_HUMAN", "--reason", "%s %s: %s" % (kind, key, code),
                                   "--dedup-key", "minter:%s:%s" % (key, code)], capture_output=True, text=True)
            if sent.returncode != 0:                # the alert must not fail silently
                emit(deposit=key, step="alert", status="EVENT_NOT_SENT", code=sent.returncode,
                     detail=(sent.stdout + sent.stderr)[-300:])

    def command(self, action, entry):
        return [self.a.frost_signer, "dkg", action,
                "--board", self.a.board, "--signing-board", self.a.signing_board, "--role", self.a.role,
                "--rpc", Path(self.a.rpc_file).read_text().strip(),
                "--bitcoin-rpc", self.a.bitcoin_rpc, "--bitcoin-cookie", self.a.bitcoin_cookie,
                "--identity-file", self.a.identity_file, "--state", self.a.state, "--password-file", self.a.password_file,
                "--txid", entry["txid"], "--vout", str(entry["vout"]),
                "--recipient", entry["recipient"], "--amount", str(entry["satoshis"] * SAT),
                "--deadline", str(entry["deadline"])]

    def run_sdk(self, action, entry, key):
        if self.a.dry_run:
            argv = self.command(action, entry)
            argv[argv.index("--rpc") + 1] = "<rpc-file>"
            emit(deposit=key, dry_run=" ".join(argv))
            return "DRY_RUN"
        code, result = self.cli(self.command(action, entry))
        status = outcome(result)
        emit(deposit=key, step=action, status=status, session=result.get("session"))
        if result.get("session") is not None:
            entry["session"] = result["session"]
        return status

    def later(self, entry):
        """Every SDK attempt re-reads the whole Bitcoin registry graph; space them out."""
        entry["retry_at"] = int(self.now()) + self.a.retry_seconds

    def step(self, snap, key, entry):
        if entry["phase"] == "done":
            return
        if self.now() < entry.get("retry_at", 0):
            return
        if self.chain.consumed(snap, entry["txid"], entry["vout"]):
            entry["phase"] = "done"
            entry.pop("alerted", None)
            emit(deposit=key, step="consumed", status="ISSUED")
            return
        if entry["phase"] == "wait":
            out = self.chain.txout(entry["txid"], entry["vout"])
            if out is None:
                if self.now() - entry["seen_at"] > self.a.unseen_alert_seconds:
                    self.alert(entry, key, "BTC_DEPOSIT_NOT_SEEN")
                return
            confirmations, script, sats = out
            if script != snap["script"] or sats != entry["satoshis"]:
                self.alert(entry, key, "BTC_DEPOSIT_OUTPUT_MISMATCH")
                return
            if confirmations < snap["depth"]:
                return
            entry["deadline"] = int(self.now()) + self.a.deadline_seconds
            entry["phase"] = "propose"
            self.progress.save()                    # the deadline is fixed before the SDK sees it
        if entry["phase"] in ("propose", "execute") and not snap.get("fresh", True):
            return                                  # relay stale: wait without spending archive reads
        if entry["phase"] == "propose":
            status = self.run_sdk("btc-mint-propose", entry, key)
            if status in PROPOSE_DONE:
                entry["phase"] = "execute"
                entry.pop("alerted", None)
                self.later(entry)                   # custodians need minutes to sign
            elif status not in autosign.PENDING_CODES and status != "DRY_RUN":
                if status not in EXECUTE_WAIT:      # header not yet materialized / relay behind: only wait
                    self.alert(entry, key, "propose: " + status)
                self.later(entry)
            return
        if entry["phase"] == "execute":
            if self.now() > entry["deadline"]:
                self.alert(entry, key, "MINT_DEADLINE_PASSED")   # btc-mint-renew / retire is a person's call
                return
            status = self.run_sdk("btc-mint-execute", entry, key)
            if status in EXECUTE_DONE:
                entry["phase"] = "done"
                entry.pop("alerted", None)
            elif status not in autosign.PENDING_CODES and status != "DRY_RUN":
                if status not in EXECUTE_WAIT:
                    self.alert(entry, key, "execute: " + status)
                self.later(entry)

    def tick(self):
        if self.signer is not None:
            self.signer.tick()                      # operator's own FROST shares, same writer
        try:
            snap = self.chain.snapshot()
            start = self.progress.scanned_to(self.a.from_block - 1) + 1
            for e in self.chain.events(snap, start, snap["block"]) if start <= snap["block"] else []:
                key = "%s:%d" % (e["txid"], e["vout"])
                if key not in self.progress.data:
                    self.progress.data[key] = dict(phase="wait", txid=e["txid"], vout=e["vout"], recipient=e["recipient"],
                                                   satoshis=e["satoshis"], quoted_block=e["block"], seen_at=int(self.now()))
                    emit(deposit=key, step="quoted", satoshis=e["satoshis"], recipient=e["recipient"])
            self.progress.set_scanned(snap["block"])
            self.progress.save()
            for key in sorted(k for k in self.progress.data if not k.startswith(("_", "w:"))):
                self.step(snap, key, self.progress.data[key])
                self.progress.save()
        except Exception as exc:                    # one bad pass must not stop the loop; it is logged
            emit(step="pass", status="ERROR", code=type(exc).__name__, detail=str(exc)[:200])
        if self.withdrawals is not None:
            self.withdrawals.tick()

    def run(self):
        emit(step="start", reserve=self.a.reserve, dry_run=self.a.dry_run, signs=bool(self.signer),
             withdrawals=self.withdrawals is not None)
        while True:
            self.tick()
            if self.a.once:
                return
            time.sleep(self.a.interval)


def parse(argv):
    p = argparse.ArgumentParser(prog="satoshifi_minter.py")
    p.add_argument("--reserve", required=True, help="ConfederationBitcoinReserve address")
    p.add_argument("--from-block", type=int, required=True, help="reserve deployment block")
    p.add_argument("--logs-chunk", type=int, required=True)
    p.add_argument("--rpc-file", required=True, help="file with the EVM RPC URL (read at every pass, never printed)")
    p.add_argument("--confirmations", type=int, required=True)
    p.add_argument("--board", required=True)
    p.add_argument("--signing-board", required=True)
    p.add_argument("--role", required=True, help="Bitcoin key role for --state, e.g. btc_ceremony")
    p.add_argument("--state", required=True)
    p.add_argument("--password-file", required=True)
    p.add_argument("--identity-file", required=True)
    p.add_argument("--frost-signer", required=True)
    p.add_argument("--bitcoin-rpc", required=True)
    p.add_argument("--bitcoin-cookie", required=True)
    p.add_argument("--progress", required=True)
    p.add_argument("--lock", required=True)
    p.add_argument("--interval", type=int, required=True)
    p.add_argument("--deadline-seconds", type=int, required=True, help="mint window, at most 7 days")
    p.add_argument("--unseen-alert-seconds", type=int, required=True)
    p.add_argument("--retry-seconds", type=int, required=True,
                   help="pause before repeating a propose/execute that did not finish (each attempt is RPC-heavy)")
    p.add_argument("--sign-roles", nargs="+", choices=autosign.ROLES, help="also sign the operator's share of these roles")
    p.add_argument("--sign-directory")
    p.add_argument("--sign-progress")
    p.add_argument("--sign-custodian-state", help="custodian state for approve-custodian (custodian machines)")
    p.add_argument("--value-error-limit", type=int)
    p.add_argument("--api")
    p.add_argument("--event-config")
    p.add_argument("--event-command", choices=("event", "op-event"),
                   help="event (custodian report.json) or op-event (operator api.json)")
    p.add_argument("--dry-run", action="store_true", help="print SDK commands instead of running them")
    p.add_argument("--once", action="store_true")
    withdrawals.add_arguments(p)
    autosign.btcsign.add_arguments(p)
    p.add_argument("--mint-admission", help="embedded signer also signs the admission's open mint session")
    a = p.parse_args(argv)
    if a.btc_escrow and not a.btc_signing_board:
        a.btc_signing_board = a.signing_board      # the minter's own Bitcoin signing board
    withdrawals.check_arguments(p, a)
    autosign.btcsign.check_arguments(p, a)
    if a.btc_escrow and not a.sign_roles:
        p.error("--btc-escrow signs through the embedded signer and needs --sign-roles")
    if not 60 <= a.retry_seconds <= 3600:
        p.error("--retry-seconds must be between 60 and 3600")
    if not 3600 <= a.deadline_seconds <= 7 * 86400:
        p.error("--deadline-seconds must be between 3600 and 604800")
    if a.sign_roles and not (a.sign_directory and a.sign_progress and a.value_error_limit):
        p.error("--sign-roles needs --sign-directory, --sign-progress and --value-error-limit")
    if a.event_config and not (a.api and a.event_command):
        p.error("--event-config needs --api and --event-command")
    return a


def signer_for(a):
    if not a.sign_roles or a.dry_run:
        return None
    ns = argparse.Namespace(board=a.board, rpc_file=a.rpc_file, identity_file=a.identity_file, directory=a.sign_directory,
                            roles=a.sign_roles, frost_signer=a.frost_signer, bitcoin_rpc=a.bitcoin_rpc,
                            bitcoin_cookie=a.bitcoin_cookie, progress=a.sign_progress, confirmations=a.confirmations,
                            interval=a.interval, value_error_limit=a.value_error_limit,
                            custodian_state=a.sign_custodian_state,
                            api=a.api, event_config=a.event_config, event_command=a.event_command,
                            btc_escrow=a.btc_escrow, btc_signing_board=a.btc_signing_board,
                            btc_from_block=a.btc_from_block, btc_logs_chunk=a.btc_logs_chunk,
                            btc_retry_seconds=a.btc_retry_seconds, mint_admission=a.mint_admission)
    return autosign.Signer(ns)


def main(argv):
    a = parse(argv)
    lock = open(a.lock, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("MINTER_ALREADY_RUNNING")
    Minter(a, signer=signer_for(a)).run()


if __name__ == "__main__":
    main(sys.argv[1:])
