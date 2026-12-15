#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Automatic participant signing for the published bootstrap intents of one board.

Policy (chosen by the deployment operator): every intent published on the enrolled board for a
role this participant holds is signed when `frost-signer dkg sign-evm` accepts it. sign-evm keeps
all of its own checks (coordinator, role, DKG result, allowed contract types, operation hash, domain
reviews); anything it rejects is NOT signed and is reported to the bot as NEEDS_HUMAN.

After a session is finalized, a custodian also runs `setup approve-custodian` for it; intents that
need no custodian approval are recognised by the SDK (CUSTODIAN_TARGET_UNSUPPORTED) and closed.

One signing command at a time, never in parallel: the loop is strictly sequential, and a single
instance is guaranteed by the supervisor's lock. Progress is kept in a small JSON file so a restart
does not repeat closed sessions; the cryptographic journals of the SDK stay authoritative.
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location("satoshifi_btcsign", Path(__file__).resolve().parent / "satoshifi_btcsign.py")
btcsign = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(btcsign)

BOARD_ABI = [
    {"type": "function", "name": "intentCount", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "intentSessions", "stateMutability": "view",
     "inputs": [{"name": "", "type": "uint256"}], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "intents", "stateMutability": "view",
     "inputs": [{"name": "session", "type": "uint256"}], "outputs": [{"name": "", "type": "bytes"}]},
]
ROLES = ("evm_ceremony", "conf_ceremony")

# sign-evm results that only mean "come back on the next pass".
SIGN_PROGRESS = {"committed", "signed", "complete", "waiting", "standby"}
SIGN_DONE = {"finalized", "ALREADY_EXECUTED", "ALREADY_REGISTERED"}
PENDING_CODES = {
    "TRANSACTION_UNCONFIRMED", "TRANSACTION_PENDING", "BOARD_TRANSACTION_UNCONFIRMED",
    "EVM_CONFIRMATIONS_PENDING", "EVM_RPC_BEHIND", "BlockNotFound", "EVM_SIGNING_SNAPSHOT_REORG",
    "AWAITING_EVM_RPC", "CREATE_SIMULATION_WAIT_FOR_PRIOR_NONCE", "CUSTODIAN_TRANSACTION_UNCONFIRMED",
}
# Approval results that wait for the FROST group, not for a person.
APPROVE_WAIT = {"AWAITING_FROST_FINALIZATION", "FROST_APPROVAL_REQUIRED"}
APPROVE_DONE = {"CUSTODIAN_APPROVED", "ALREADY_EXECUTED"}
APPROVE_NOT_NEEDED = {"CUSTODIAN_TARGET_UNSUPPORTED"}


def emit(**fields):
    print(json.dumps(dict(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields), sort_keys=True), flush=True)


class Progress:
    """session -> {"phase": "sign"|"approve"|"done", "alerted": code} kept on disk."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def get(self, session):
        return self.data.setdefault(str(session), dict(phase="sign"))

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)


def run_cli(argv):
    """Run one SDK command; return (exit code, parsed last JSON line or an ERROR record)."""
    proc = subprocess.run(argv, capture_output=True, text=True)
    try:
        # approve-custodian prints one indented document, sign-evm one line.
        result = json.loads(proc.stdout)
    except ValueError:
        try:
            result = json.loads([x for x in proc.stdout.splitlines() if x.strip()][-1])
        except (ValueError, IndexError):
            result = dict(status="ERROR", code="UNPARSEABLE_OUTPUT")
    if not isinstance(result, dict):
        result = dict(status="ERROR", code="UNPARSEABLE_OUTPUT")
    return proc.returncode, result


def outcome(result):
    """Status or error code of an SDK result."""
    if result.get("status") == "ERROR":
        return result.get("code") or "ERROR"
    return result.get("status") or "UNKNOWN"


def read_sessions(rpc, board_address, confirmations):
    """(session, intent) pairs published on the board, read at a confirmed block."""
    from web3 import Web3
    from signer_agent.evm_network import read_block
    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs=dict(timeout=30)))
    block = read_block(w3, confirmations)
    board = w3.eth.contract(address=Web3.to_checksum_address(board_address), abi=BOARD_ABI)
    count = board.functions.intentCount().call(block_identifier=block.number)
    out = []
    for i in range(count):
        session = board.functions.intentSessions(i).call(block_identifier=block.number)
        raw = board.functions.intents(session).call(block_identifier=block.number)
        out.append((int(session), json.loads(bytes(raw).decode())))
    return out


class IntentReader:
    """read_sessions with memory: the board's intent list is append-only and a published intent never
    changes, so each index and each intent is read once per process. A pass then costs the confirmed
    head and intentCount() only, instead of two archive calls per intent ever published."""

    def __init__(self):
        self.sessions, self.intents = [], {}

    def __call__(self, rpc, board_address, confirmations):
        from web3 import Web3
        from signer_agent.evm_network import read_block
        w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs=dict(timeout=30)))
        block = read_block(w3, confirmations)
        board = w3.eth.contract(address=Web3.to_checksum_address(board_address), abi=BOARD_ABI)
        count = board.functions.intentCount().call(block_identifier=block.number)
        for i in range(len(self.sessions), count):
            self.sessions.append(int(board.functions.intentSessions(i).call(block_identifier=block.number)))
        for session in self.sessions:
            if session not in self.intents:
                raw = board.functions.intents(session).call(block_identifier=block.number)
                self.intents[session] = json.loads(bytes(raw).decode())
        return [(session, self.intents[session]) for session in self.sessions]


MINT_ABI = [
    {"type": "function", "name": n, "stateMutability": "view", "inputs": ins, "outputs": [{"name": "", "type": t}]}
    for n, ins, t in (("pool", [], "address"), ("nonce", [], "uint256"), ("deposits", [], "address"),
                      ("spv", [], "address"), ("isFresh", [], "bool"),
                      ("slotSession", [{"name": "n", "type": "uint256"}], "uint256"))]


class MintReader:
    """The open FROST session of a BitcoinMintAdmission slot, and whether the relay is fresh.

    Mint sessions are not intents on the DKG board: the admission contract opens them and sign-evm reads
    them with --mint-admission. Reads at "latest" only (public node, no archive credits); every check that
    matters (intent, proof, relay, committee) is sign-evm's own. Links are immutable: resolved once."""

    def __init__(self):
        self.links = None

    def __call__(self, rpc, admission):
        from web3 import Web3
        w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs=dict(timeout=30)))
        at = lambda address: w3.eth.contract(address=Web3.to_checksum_address(address), abi=MINT_ABI).functions
        if self.links is None:
            pool = at(admission).pool().call()
            self.links = dict(pool=pool, spv=at(at(pool).deposits().call()).spv().call())
        session = int(at(admission).slotSession(at(self.links["pool"]).nonce().call()).call())
        return session, bool(at(self.links["spv"]).isFresh().call())


class Signer:
    def __init__(self, a, *, sessions=None, cli=run_cli, mint_reader=None):
        self.a = a
        self.read_sessions = sessions or IntentReader()
        self.mint_reader = mint_reader or MintReader()
        self.cli = cli
        self.progress = Progress(a.progress)
        # Roles are stated explicitly: a state file alone does not prove membership (the operator's
        # directory also holds custodian-only roles it is NOT_A_PARTICIPANT in).
        self.enrolled = set(a.roles)
        missing = [r for r in a.roles if not (Path(a.directory) / (r + ".enc")).is_file()]
        if missing:
            raise SystemExit("AUTOSIGN_ROLE_STATE_MISSING " + " ".join(missing))
        # Optional: Bitcoin shares of bound S -> BTC payments, in this same loop (satoshifi_btcsign.py).
        self.payments = (btcsign.PaymentSigner(a, self.progress, rpc_url=self.rpc, cli=cli, outcome=outcome,
                                               emit=emit, alert=self.alert)
                         if getattr(a, "btc_escrow", None) else None)

    def rpc(self):
        return Path(self.a.rpc_file).read_text().strip()

    def alert(self, entry, session, verdict, code):
        """Report once per session and code; the bot deduplicates repeats as well."""
        if entry.get("alerted") == code:
            return
        entry["alerted"] = code
        emit(session=session, alert=verdict, code=code)
        if self.a.event_config:
            subprocess.run([sys.executable, self.a.api, self.a.event_command, "--config", self.a.event_config,
                            "--kind", "autosign", "--verdict", verdict,
                            "--reason", "session %s: %s" % (session, code),
                            "--dedup-key", "autosign:%s:%s" % (session, code)],
                           capture_output=True, text=True)

    def common(self):
        return ["--board", self.a.board, "--rpc", self.rpc(), "--identity-file", self.a.identity_file]

    def sign(self, session, intent, entry, extra=()):
        role = intent.get("role")
        state = Path(self.a.directory) / (role + ".enc")
        code, result = self.cli([self.a.frost_signer, "dkg", "sign-evm", "--role", role, "--session", str(session),
                                 *self.common(), "--state", str(state),
                                 "--password-file", str(Path(self.a.directory) / "password"),
                                 "--bitcoin-rpc", self.a.bitcoin_rpc, "--bitcoin-cookie", self.a.bitcoin_cookie,
                                 *extra])
        status = outcome(result)
        detail = result.get("detail", "")
        emit(session=session, role=role, step="sign", status=status, detail=detail)
        if status in SIGN_DONE:
            entry["phase"] = "approve" if self.a.custodian_state else "done"
            entry.pop("alerted", None)
        elif status == "skipped":
            # Not a signing request for this key (e.g. this address is not in the session's committee).
            entry["phase"] = "done"
            entry["note"] = detail
        elif status == "blocked" and detail == "session is not open":
            # Expired or replaced: nothing left to sign here; a person decides on a new session.
            entry["phase"] = "done"
            self.alert(entry, session, "NEEDS_HUMAN", "SESSION_NOT_OPEN")
        elif status in SIGN_PROGRESS or status in PENDING_CODES:
            pass
        elif status == "ValueError":
            # Transient RPC validation failures are frequent on free providers; repeated ones are visible
            # in the log and alert only once they persist.
            entry["value_errors"] = entry.get("value_errors", 0) + 1
            if entry["value_errors"] >= self.a.value_error_limit:
                self.alert(entry, session, "NEEDS_HUMAN", "ValueError x%d" % entry["value_errors"])
        else:
            self.alert(entry, session, "NEEDS_HUMAN", "%s %s" % (status, detail) if detail else status)

    def approve(self, session, intent, entry):
        code, result = self.cli([self.a.frost_signer, "setup", "approve-custodian", "--session", str(session),
                                 "--operation-hash", intent["operation_hash"], *self.common(),
                                 "--state", self.a.custodian_state])
        status = outcome(result)
        emit(session=session, step="approve", status=status)
        if status in APPROVE_DONE or status in APPROVE_NOT_NEEDED:
            entry["phase"] = "done"
            entry.pop("alerted", None)
        elif status in APPROVE_WAIT or status in PENDING_CODES or status == "ValueError":
            pass
        else:
            self.alert(entry, session, "NEEDS_HUMAN", "approve: " + status)

    def tick(self):
        self.tick_intents()
        if getattr(self.a, "mint_admission", None):
            self.tick_mint()
        if self.payments is not None:
            self.payments.tick()

    def tick_mint(self):
        """Sign the open BTC -> S mint session of the admission slot (conf_ceremony), like a board intent.
        Mint execution needs only the FROST authorization: no custodian approval step."""
        if "conf_ceremony" not in self.enrolled:
            return
        try:
            session, fresh = self.mint_reader(self.rpc(), self.a.mint_admission)
        except Exception as exc:
            emit(step="mint-read", status="ERROR", code=type(exc).__name__)
            return
        if not session:
            return
        entry = self.progress.get("mint:%d" % session)
        if entry["phase"] != "sign":
            return
        if not fresh:
            return                                  # the mint intent's proof needs a fresh relay; no archive reads
        self.sign(session, {"role": "conf_ceremony"}, entry, extra=("--mint-admission", self.a.mint_admission))
        if entry["phase"] == "approve":
            entry["phase"] = "done"
        self.progress.save()

    def tick_intents(self):
        try:
            published = self.read_sessions(self.rpc(), self.a.board, self.a.confirmations)
        except Exception as exc:
            emit(step="read", status="ERROR", code=type(exc).__name__)
            return
        for session, intent in published:
            entry = self.progress.get(session)
            if entry["phase"] == "done":
                continue
            if intent.get("role") not in self.enrolled:
                entry["phase"] = "done"
                entry["note"] = "not a participant of %s" % intent.get("role")
            elif entry["phase"] == "sign":
                self.sign(session, intent, entry)
            if entry["phase"] == "approve":
                self.approve(session, intent, entry)
            self.progress.save()

    def run(self):
        emit(step="start", roles=sorted(self.enrolled), board=self.a.board, btc_payments=self.payments is not None)
        while True:
            self.tick()
            time.sleep(self.a.interval)


def parse(argv):
    p = argparse.ArgumentParser(prog="satoshifi_autosign.py")
    p.add_argument("--board", required=True)
    p.add_argument("--rpc-file", required=True, help="file with the EVM RPC URL (read at every pass, never printed)")
    p.add_argument("--identity-file", required=True)
    p.add_argument("--directory", required=True, help="participant directory with <role>.enc and password")
    p.add_argument("--roles", required=True, nargs="+", choices=ROLES, help="roles this participant signs for")
    p.add_argument("--frost-signer", required=True)
    p.add_argument("--bitcoin-rpc", required=True)
    p.add_argument("--bitcoin-cookie", required=True)
    p.add_argument("--progress", required=True)
    p.add_argument("--confirmations", type=int, required=True)
    p.add_argument("--interval", type=int, required=True)
    p.add_argument("--value-error-limit", type=int, required=True)
    p.add_argument("--custodian-state", help="journal for setup approve-custodian; omit for a non-custodian")
    p.add_argument("--api", help="satoshifi_api.py for bot events")
    p.add_argument("--event-config")
    p.add_argument("--event-command", choices=("event", "op-event"), default="event")
    btcsign.add_arguments(p)
    p.add_argument("--mint-admission", help="BitcoinMintAdmission: also sign its open mint session (conf_ceremony)")
    a = p.parse_args(argv)
    if a.event_config and not a.api:
        p.error("--event-config needs --api")
    btcsign.check_arguments(p, a)
    return a


if __name__ == "__main__":
    Signer(parse(sys.argv[1:])).run()
