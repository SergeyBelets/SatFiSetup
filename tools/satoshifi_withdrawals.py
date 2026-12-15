#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Operator automaton for S -> BTC withdrawals of one confederation (runs inside satoshifi_minter.py).

Every request of the confederation pool (ids 0 .. withdrawalCounter-1) is carried, strictly one at a
time and in id order, through:
  approve   `dao in-kind withdrawal-propose` opens a FROST session for processWithdrawal(id) and
            publishes the intent; custodians sign it and approve it (autosign). Once the session is
            finalized and enough custodians approved, `withdrawal-process` authorizes and prepares it.
            An expired session is replaced by a new one (a new attempt id).
  plan      inputs = fully backed reserve outpoints (deposit registry), largest first, unreserved and
            unspent in Core, so that the change back to the reserve is 0 or at least the P2TR minimum;
            miner fee = estimated vsize x Core fee estimate (bounded by --max-fee-rate and by the
            request's own fee cap, which the SDK checks again). The batch id and deadline are saved
            BEFORE `dkg btc-prepare`, which builds and checks the v5 plan.
  reserve   `btc-propose --operation reserve`, then `btc-execute` once the session is finalized,
            then `btc-publish-plan`;
  bind      the same for `--operation bind` (fixes the exact txid);
  broadcast `btc-broadcast` once both custodians' Bitcoin shares are on the signing board;
  settle    `btc-settle` once the payment has the escrow depth in Core; the ZK worker materializes
            the payment header (satoshifi_zk_needs.py), until PAID.
Anything the SDK rejects for a reason other than waiting is reported once (NEEDS_HUMAN) and retried
no more often than --retry-seconds; nothing is skipped silently. Nothing here cancels or refunds.
"""
import math
import os
import time
from pathlib import Path

SAT = 10 ** 10
U64_MAX = 2 ** 64 - 1
POOL_ABI = [
    {"type": "function", "name": "withdrawalCounter", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "withdrawalPrepared", "stateMutability": "view",
     "inputs": [{"name": "", "type": "uint256"}], "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "withdrawalCancelled", "stateMutability": "view",
     "inputs": [{"name": "", "type": "uint256"}], "outputs": [{"name": "", "type": "bool"}]},
    {"type": "function", "name": "minerFeeLimitSats", "stateMutability": "view",
     "inputs": [{"name": "", "type": "uint256"}], "outputs": [{"name": "", "type": "uint64"}]},
    {"type": "function", "name": "withdrawalEscrow", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "frostMultisig", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "getCustodianValidator", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "getWithdrawal", "stateMutability": "view",
     "inputs": [{"name": "id", "type": "uint256"}],
     "outputs": [{"name": "", "type": "tuple", "components": [
         {"name": "requester", "type": "address"}, {"name": "token", "type": "address"},
         {"name": "shareAmount", "type": "uint256"}, {"name": "principalAmount", "type": "uint256"},
         {"name": "btcScript", "type": "bytes"}, {"name": "metadata", "type": "bytes"},
         {"name": "isProcessed", "type": "bool"}, {"name": "timestamp", "type": "uint256"},
         {"name": "operationHash", "type": "bytes32"}]}]},
]
RESERVE_ABI = [
    {"type": "function", "name": "confederationPool", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "deposits", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
]
ESCROW_ABI = [
    {"type": "function", "name": "requestKey", "stateMutability": "pure",
     "inputs": [{"name": "pool", "type": "address"}, {"name": "id", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bytes32"}]},
    {"type": "function", "name": "getRequest", "stateMutability": "view",
     "inputs": [{"name": "key", "type": "bytes32"}],
     "outputs": [{"name": "", "type": "tuple", "components": [
         {"name": "pool", "type": "address"}, {"name": "localId", "type": "uint256"},
         {"name": "token", "type": "address"}, {"name": "owner", "type": "address"},
         {"name": "amount", "type": "uint256"}, {"name": "script", "type": "bytes"},
         {"name": "batch", "type": "bytes32"}, {"name": "state", "type": "uint8"}]}]},
    {"type": "function", "name": "payment", "stateMutability": "view",
     "inputs": [{"name": "batch", "type": "bytes32"}],
     "outputs": [{"name": "", "type": "tuple", "components": [
         {"name": "txid", "type": "bytes32"}, {"name": "blockHash", "type": "bytes32"},
         {"name": "settled", "type": "bool"}, {"name": "requests", "type": "bytes32[]"}]}]},
    {"type": "function", "name": "batches", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "depth", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint32"}]},
    {"type": "function", "name": "minP2TRSats", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "defaultMinerFeeLimitSats", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint64"}]},
]
BATCHES_ABI = [
    {"type": "function", "name": "reservations", "stateMutability": "view",
     "inputs": [{"name": "", "type": "bytes32"}], "outputs": [{"name": "", "type": "bytes32"}]},
    {"type": "function", "name": "batchState", "stateMutability": "view",
     "inputs": [{"name": "id", "type": "bytes32"}], "outputs": [{"name": "", "type": "uint8"}]},
]
DEPOSITS_ABI = [
    {"type": "function", "name": "backingCount", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "backingAt", "stateMutability": "view",
     "inputs": [{"name": "i", "type": "uint256"}],
     "outputs": [{"name": "txid", "type": "bytes32"}, {"name": "vout", "type": "uint32"},
                 {"name": "sats", "type": "uint256"}]},
]
AUTH_ABI = [
    {"type": "function", "name": "coordinator", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "isOperationApproved", "stateMutability": "view",
     "inputs": [{"name": "op", "type": "bytes32"}, {"name": "target", "type": "address"}],
     "outputs": [{"name": "", "type": "bool"}]},
]
FRESH_ABI = [{"type": "function", "name": "isFresh", "stateMutability": "view", "inputs": [],
              "outputs": [{"name": "", "type": "bool"}]}]
SPV_ABI = [{"type": "function", "name": "spv", "stateMutability": "view", "inputs": [],
            "outputs": [{"name": "", "type": "address"}]}]
COORDINATOR_ABI = [
    {"type": "function", "name": "isFinalized", "stateMutability": "view",
     "inputs": [{"name": "sessionId", "type": "uint256"}], "outputs": [{"name": "", "type": "bool"}]},
]
VALIDATOR_ABI = [
    {"type": "function", "name": "meetsMinimumCustodians", "stateMutability": "view",
     "inputs": [{"name": "op", "type": "bytes32"}], "outputs": [{"name": "", "type": "bool"}]},
]

PENDING = {
    "TRANSACTION_UNCONFIRMED", "TRANSACTION_PENDING", "BOARD_TRANSACTION_UNCONFIRMED", "BTC_TRANSACTION_UNCONFIRMED",
    "EVM_CONFIRMATIONS_PENDING", "EVM_RPC_BEHIND", "BlockNotFound", "AWAITING_EVM_RPC",
    "CREATE_SIMULATION_WAIT_FOR_PRIOR_NONCE", "MAINNET_RELAY_STALE", "MAINNET_CORE_NOT_SYNCED",
    "MAINNET_TXINDEX_NOT_SYNCED", "BITCOIN_OBSERVATION_UNAVAILABLE", "BITCOIN_RPC_FAILED",
    "MAINNET_CORE_REORG_DURING_CHECK", "BTC_MEMPOOL_POLICY_UNAVAILABLE", "READ_REORG_RETRY", "BTC_OPERATION_REORG",
}
BROADCAST_WAIT = {"BTC_SIGNATURE_PACKETS_MISSING", "BTC_COMMITMENTS_MISSING"}
SETTLE_WAIT = {"AWAITING_BITCOIN_RELAY", "AWAITING_ZK_HEADER_MATERIALIZATION", "BITCOIN_PAYMENT_DEPTH_PENDING",
               "PAYMENT_DEPTH", "PAYMENT_NOT_CONFIRMED", "OBSERVATION_UNAVAILABLE"}
SETTLE_DONE = {"PAID", "BTC_PAYMENT_SETTLED"}
# Output vbytes by script template; P2TR key-path input 57.5 vB, transaction overhead 10.5 vB (rounded up).
OUTPUT_VBYTES = (("0014", 22, 31), ("5120", 34, 43), ("0020", 34, 43), ("76a9", 25, 34), ("a914", 23, 32))
INPUT_VBYTES, OVERHEAD_VBYTES = 58, 11


def output_vbytes(script):
    for prefix, length, vbytes in OUTPUT_VBYTES:
        if script.startswith(prefix) and len(script) == 2 * length:
            return vbytes
    raise ValueError("BTC_WITHDRAWAL_SCRIPT_UNSUPPORTED")


def select_inputs(candidates, principal, minimum_change, limit=16):
    """Largest first until the backing covers the principal with change 0 or >= minimum_change."""
    chosen, total = [], 0
    for item in sorted(candidates, key=lambda c: (-c["sats"], c["outpoint"])):
        if len(chosen) == limit:
            break
        if total >= principal and (total - principal == 0 or total - principal >= minimum_change):
            break
        chosen.append(item)
        total += item["sats"]
    change = total - principal
    if total < principal:
        raise ValueError("INSUFFICIENT_BITCOIN_INPUTS")
    if 0 < change < minimum_change:
        raise ValueError("BTC_CHANGE_BELOW_MINIMUM")
    return chosen, change


def vsize(inputs, payout_script, change):
    return OVERHEAD_VBYTES + INPUT_VBYTES * inputs + output_vbytes(payout_script) + (43 if change else 0)


class Chain:
    """Confirmed EVM reads of the withdrawal graph and Bitcoin Core reads; no transactions."""

    def __init__(self, a, rpc_url, bitcoin):
        from web3 import Web3
        self.a, self.Web3, self.rpc_url, self.bitcoin = a, Web3, rpc_url, bitcoin
        self.addresses = None

    def snapshot(self):
        from signer_agent.evm_network import read_block
        W = self.Web3
        w3 = W(W.HTTPProvider(self.rpc_url(), request_kwargs=dict(timeout=30)))
        at = read_block(w3, self.a.confirmations).number
        c = lambda address, abi: w3.eth.contract(address=W.to_checksum_address(address), abi=abi)
        get = lambda contract, name, *args: getattr(contract.functions, name)(*args).call(block_identifier=at)
        if self.addresses is None:
            # All links are immutable in this graph; resolve them once per process (archive reads cost money).
            reserve = c(self.a.reserve, RESERVE_ABI)
            pool = c(get(reserve, "confederationPool"), POOL_ABI)
            escrow = c(get(pool, "withdrawalEscrow"), ESCROW_ABI)
            auth = c(get(pool, "frostMultisig"), AUTH_ABI)
            self.addresses = dict(pool=pool.address, escrow=escrow.address, auth=auth.address,
                                  coordinator=get(auth, "coordinator"), validator=get(pool, "getCustodianValidator"),
                                  batches=get(escrow, "batches"), deposits=get(reserve, "deposits"))
            self.addresses["spv"] = get(c(self.addresses["deposits"], SPV_ABI), "spv")
        x = self.addresses
        fresh = bool(c(x["spv"], FRESH_ABI).functions.isFresh().call(block_identifier="latest"))
        return dict(at=at, get=get, fresh=fresh, pool=c(x["pool"], POOL_ABI), escrow=c(x["escrow"], ESCROW_ABI),
                    auth=c(x["auth"], AUTH_ABI), coordinator=c(x["coordinator"], COORDINATOR_ABI),
                    validator=c(x["validator"], VALIDATOR_ABI), batches=c(x["batches"], BATCHES_ABI),
                    deposits=c(x["deposits"], DEPOSITS_ABI))

    def count(self, s):
        return int(s["get"](s["pool"], "withdrawalCounter"))

    def request(self, s, wid):
        get, pool, escrow = s["get"], s["pool"], s["escrow"]
        w = get(pool, "getWithdrawal", wid)
        key = bytes(get(escrow, "requestKey", pool.address, wid))
        r = get(escrow, "getRequest", key)
        limit = int(get(pool, "minerFeeLimitSats", wid))
        if limit == U64_MAX:
            limit = int(get(escrow, "defaultMinerFeeLimitSats"))
        return dict(op=bytes(w[8]).hex(), processed=bool(w[6]), cancelled=bool(get(pool, "withdrawalCancelled", wid)),
                    prepared=bool(get(pool, "withdrawalPrepared", wid)), key=key.hex(), escrow_state=int(r[7]),
                    principal=int(r[4]) // SAT, script=bytes(r[5]).hex(), fee_cap=limit,
                    authorized=bool(get(s["auth"], "isOperationApproved", bytes(w[8]), pool.address)),
                    custodians=bool(get(s["validator"], "meetsMinimumCustodians", bytes(w[8]))))

    def finalized(self, s, session):
        return bool(s["get"](s["coordinator"], "isFinalized", int(session)))

    def settled(self, s, batch):
        return bool(s["get"](s["escrow"], "payment", bytes.fromhex(batch))[2])

    def minimum_change(self, s):
        return int(s["get"](s["escrow"], "minP2TRSats"))

    def depth(self, s):
        return int(s["get"](s["escrow"], "depth"))

    def backing(self, s):
        """Unreserved fully backed reserve outpoints that Core still sees unspent with the same value."""
        from eth_abi import encode
        from signer_agent.bitcoin_rpc import satoshis
        get, out = s["get"], []
        for i in range(int(get(s["deposits"], "backingCount"))):
            txid, vout, sats = get(s["deposits"], "backingAt", i)
            if not sats:
                continue
            key = self.Web3.keccak(encode(["bytes32", "uint32"], [bytes(txid), int(vout)]))
            if bytes(get(s["batches"], "reservations", key)) != bytes(32):
                continue
            display = bytes(txid)[::-1].hex()
            utxo = self.bitcoin.call("gettxout", display, int(vout), False)
            if not utxo or satoshis(utxo["value"]) != int(sats):
                continue
            out.append(dict(outpoint="%s:%d" % (display, int(vout)), sats=int(sats)))
        return out

    def fee_rate(self):
        """sat/vB: Core's estimate for --fee-target-blocks, never below its mempool minimum or 1."""
        estimate = self.bitcoin.call("estimatesmartfee", self.a.fee_target_blocks)
        floor = self.bitcoin.call("getmempoolinfo")["mempoolminfee"]
        if "feerate" not in estimate:
            raise ValueError("BTC_FEE_ESTIMATE_UNAVAILABLE")
        return max(1, math.ceil(float(estimate["feerate"]) * 1e5), math.ceil(float(floor) * 1e5))

    def confirmations(self, txid):
        tx = self.bitcoin.call("getrawtransaction", txid, True)
        return int(tx.get("confirmations", 0))


class Withdrawals:
    """Progress keys: "w:<id>" -> entry; "_w_next" -> next id not yet seen."""

    def __init__(self, a, progress, *, rpc_url, cli, outcome, emit, alert, chain, now=time.time):
        self.a, self.progress, self.rpc_url = a, progress, rpc_url
        self.cli, self.outcome, self.emit, self.alert, self.chain, self.now = cli, outcome, emit, alert, chain, now

    # --- SDK command lines -------------------------------------------------------------------------
    def dao(self, action, entry, *extra):
        argv = [self.a.frost_signer, "dao", "in-kind", action, "--rpc", self.rpc_url(),
                "--factory", self.a.factory, "--confederation-id", self.a.confederation_id, "--chain-id", "1",
                "--confirmations", str(max(12, self.a.confirmations)), "--withdrawal", str(entry["id"]),
                "--identity-file", self.a.identity_file, "--state", self.a.dao_state, *extra]
        return argv

    def btc(self, action, entry, *extra):
        return [self.a.frost_signer, "dkg", action, "--board", self.a.board, "--role", self.a.role,
                "--rpc", self.rpc_url(), "--identity-file", self.a.identity_file, "--state", self.a.state,
                "--password-file", self.a.password_file, "--signing-board", self.a.signing_board,
                "--batch", entry["batch"], "--bitcoin-rpc", self.a.bitcoin_rpc,
                "--bitcoin-cookie", self.a.bitcoin_cookie, *extra]

    def run(self, argv, entry, step):
        if self.a.dry_run:
            shown = list(argv)
            shown[shown.index("--rpc") + 1] = "<rpc-file>"
            self.emit(withdrawal=entry["id"], dry_run=" ".join(shown))
            return "DRY_RUN", {}
        code, result = self.cli(argv)
        status = self.outcome(result)
        self.emit(withdrawal=entry["id"], step=step, status=status, session=result.get("session"),
                  batch=entry.get("batch"))
        return status, result

    def later(self, entry):
        entry["retry_at"] = int(self.now()) + self.a.retry_seconds

    def fail(self, entry, step, status):
        if status not in PENDING and status != "DRY_RUN":
            self.alert(entry, "w:%d" % entry["id"], "%s: %s" % (step, status))
        self.later(entry)

    def advance(self, entry, phase):
        entry["phase"] = phase
        entry.pop("alerted", None)
        entry.pop("retry_at", None)
        self.progress.save()

    # --- phases ------------------------------------------------------------------------------------
    def approve(self, s, entry, r):
        if r["prepared"]:
            return self.advance(entry, "plan")
        if r["escrow_state"] != 1:
            self.alert(entry, "w:%d" % entry["id"], "ESCROW_REQUEST_STATE %d" % r["escrow_state"])
            return self.later(entry)
        open_session = entry.get("session") and self.now() < entry.get("session_deadline", 0)
        if r["authorized"] or (open_session and self.chain.finalized(s, entry["session"]) and r["custodians"]):
            extra = ["--session", entry["session"]] if entry.get("session") else []
            status, _ = self.run(self.dao("withdrawal-process", entry, *extra, "--id",
                                          "w%d-a%d-process" % (entry["id"], entry.get("attempt", 0)), "--send"),
                                 entry, "withdrawal-process")
            if status in ("VERIFIED", "S_WITHDRAWAL_PREPARED"):
                return self.advance(entry, "plan")
            return self.fail(entry, "withdrawal-process", status)
        if open_session:
            return self.later(entry)                # custodians are signing / approving; look again later
        if not entry.get("proposing"):
            # A new attempt id (and session deadline) only once the previous attempt has definitely ended;
            # an unconfirmed transaction is resumed under the same id from the SDK journal.
            entry["attempt"] = entry.get("attempt", 0) + 1
            entry["session_deadline"] = int(self.now()) + self.a.session_seconds
            entry["proposing"] = True
            entry.pop("session", None)
            self.progress.save()                    # the attempt id is fixed before the SDK sees it
        status, result = self.run(self.dao("withdrawal-propose", entry, "--board", self.a.board,
                                           "--deadline", str(entry["session_deadline"]),
                                           "--id", "w%d-a%d" % (entry["id"], entry["attempt"]), "--send"),
                                  entry, "withdrawal-propose")
        if status == "AWAITING_PARTICIPANTS":
            entry["session"] = str(result["session"])
            entry.pop("proposing", None)
            entry.pop("alerted", None)
            self.later(entry)
        elif status == "S_WITHDRAWAL_AUTHORIZED":
            entry.pop("proposing", None)
            entry["session"] = entry.get("session") or ""
        elif status == "S_WITHDRAWAL_PREPARED":
            entry.pop("proposing", None)
            self.advance(entry, "plan")
        elif status in PENDING or status == "DRY_RUN":
            self.later(entry)
        else:
            entry.pop("proposing", None)            # the next pass opens a new attempt
            entry["session_deadline"] = 0
            self.fail(entry, "withdrawal-propose", status)

    def plan(self, s, entry, r):
        if r["escrow_state"] != 1:
            self.alert(entry, "w:%d" % entry["id"], "ESCROW_REQUEST_STATE %d" % r["escrow_state"])
            return self.later(entry)
        try:
            rate = self.chain.fee_rate()
            if rate > self.a.max_fee_rate:
                raise ValueError("BTC_FEE_RATE_ABOVE_LIMIT %d" % rate)
            inputs, change = select_inputs(self.chain.backing(s), r["principal"], self.chain.minimum_change(s))
            fee = vsize(len(inputs), r["script"], change) * rate
            if fee > r["fee_cap"]:
                raise ValueError("BTC_WITHDRAWAL_FEE_CAP %d>%d" % (fee, r["fee_cap"]))
        except ValueError as exc:
            self.alert(entry, "w:%d" % entry["id"], str(exc))
            return self.later(entry)
        entry.update(batch=os.urandom(32).hex(), deadline=int(self.now()) + self.a.payment_deadline_seconds,
                     inputs=[i["outpoint"] for i in inputs], fee=fee, fee_rate=rate)
        self.progress.save()                        # the batch id and deadline are fixed before the SDK sees them
        argv = self.btc("btc-prepare", entry, *[x for i in entry["inputs"] for x in ("--input", i)],
                        "--withdrawal", r["key"], "--fee", str(fee), "--max-fee", str(fee),
                        "--deadline", str(entry["deadline"]), "--signers", *self.a.btc_signers)
        status, _ = self.run(argv, entry, "btc-prepare")
        if status == "BTC_PLAN_PREPARED":
            return self.advance(entry, "reserve")
        for k in ("batch", "deadline", "inputs", "fee", "fee_rate"):
            entry.pop(k, None)                      # nothing reached the chain; the next attempt plans afresh
        self.fail(entry, "btc-prepare", status)

    def operation(self, s, entry, operation, following):
        """propose -> (session finalized) -> execute, for reserve or bind."""
        if self.now() >= entry["deadline"]:
            return self.alert(entry, "w:%d" % entry["id"], "BATCH_EXPIRED before %s" % operation)
        session = entry.get(operation + "_session")
        if session is None:
            status, result = self.run(self.btc("btc-propose", entry, "--operation", operation), entry,
                                      "btc-propose " + operation)
            if status == "AWAITING_PARTICIPANTS":
                entry[operation + "_session"] = str(result["session"])
                entry.pop("alerted", None)
                return self.later(entry)
            if status != "BTC_OPERATION_EXECUTED":
                return self.fail(entry, "btc-propose " + operation, status)
        elif not self.chain.finalized(s, session):
            return
        else:
            status, _ = self.run(self.btc("btc-execute", entry, "--operation", operation), entry,
                                 "btc-execute " + operation)
            if status != "BTC_OPERATION_EXECUTED":
                return self.fail(entry, "btc-execute " + operation, status)
        if operation == "reserve":
            status, _ = self.run(self.btc("btc-publish-plan", entry), entry, "btc-publish-plan")
            if status != "PLAN_PUBLISHED":
                return self.fail(entry, "btc-publish-plan", status)
        self.advance(entry, following)

    def broadcast(self, s, entry):
        status, result = self.run(self.btc("btc-broadcast", entry), entry, "btc-broadcast")
        if status == "BROADCAST":
            entry["txid"] = result.get("txid")
            return self.advance(entry, "settle")
        if status in BROADCAST_WAIT:
            return self.later(entry)
        self.fail(entry, "btc-broadcast", status)

    def settle(self, s, entry):
        if self.chain.settled(s, entry["batch"]):
            self.emit(withdrawal=entry["id"], step="settled", status="PAID", txid=entry.get("txid"))
            return self.advance(entry, "done")
        if entry.get("txid") and self.chain.confirmations(entry["txid"]) < self.chain.depth(s):
            return
        status, _ = self.run(self.btc("btc-settle", entry), entry, "btc-settle")
        if status in SETTLE_DONE:
            return self.advance(entry, "done")
        if status in SETTLE_WAIT:
            return self.later(entry)
        self.fail(entry, "btc-settle", status)

    def step(self, s, entry):
        if entry["phase"] == "done" or self.now() < entry.get("retry_at", 0):
            return
        if entry["phase"] != "approve" and not s.get("fresh", True):
            return                                  # Bitcoin steps need a fresh relay: wait without archive reads
        if entry["phase"] in ("approve", "plan"):
            r = self.chain.request(s, entry["id"])
            if r["cancelled"] or r["processed"]:
                self.emit(withdrawal=entry["id"], step="closed", cancelled=r["cancelled"], processed=r["processed"])
                return self.advance(entry, "done")
            return self.approve(s, entry, r) if entry["phase"] == "approve" else self.plan(s, entry, r)
        if entry["phase"] == "reserve":
            return self.operation(s, entry, "reserve", "bind")
        if entry["phase"] == "bind":
            return self.operation(s, entry, "bind", "broadcast")
        if entry["phase"] == "broadcast":
            return self.broadcast(s, entry)
        if entry["phase"] == "settle":
            return self.settle(s, entry)

    def tick(self):
        try:
            s = self.chain.snapshot()
            first = int(self.progress.data.get("_w_next", self.a.withdrawals_from_id))
            count = self.chain.count(s)
            for wid in range(first, count):
                self.progress.data["w:%d" % wid] = dict(phase="approve", id=wid, seen_at=int(self.now()))
                self.emit(withdrawal=wid, step="requested")
            self.progress.data["_w_next"] = max(first, count)
            self.progress.save()
            # Strictly one request at a time: inputs and this address's transactions are never shared.
            open_ids = sorted(e["id"] for k, e in self.progress.data.items() if k.startswith("w:") and e["phase"] != "done")
            if open_ids:
                entry = self.progress.data["w:%d" % open_ids[0]]
                self.step(s, entry)
                self.progress.save()
        except Exception as exc:                    # one bad pass must not stop the loop; it is logged
            self.emit(step="withdrawals-pass", status="ERROR", code=type(exc).__name__, detail=str(exc)[:200])


def add_arguments(p):
    p.add_argument("--withdrawals", action="store_true", help="also carry S -> BTC withdrawals (operator)")
    p.add_argument("--withdrawals-from-id", type=int, default=0)
    p.add_argument("--factory")
    p.add_argument("--confederation-id")
    p.add_argument("--dao-state", help="journal of dao in-kind withdrawal transactions")
    p.add_argument("--btc-signers", nargs="+", help="BTC DKG signer indexes, exactly its threshold")
    p.add_argument("--session-seconds", type=int)
    p.add_argument("--payment-deadline-seconds", type=int)
    p.add_argument("--max-fee-rate", type=int, help="sat/vB above which no payment is planned")
    p.add_argument("--fee-target-blocks", type=int)


def check_arguments(p, a):
    if not a.withdrawals:
        return
    if not (a.factory and a.confederation_id and a.dao_state and a.btc_signers and a.session_seconds
            and a.payment_deadline_seconds and a.max_fee_rate and a.fee_target_blocks):
        p.error("--withdrawals needs --factory, --confederation-id, --dao-state, --btc-signers, --session-seconds, "
                "--payment-deadline-seconds, --max-fee-rate and --fee-target-blocks")
    if not 3600 <= a.session_seconds <= 7 * 86400 or not 3600 <= a.payment_deadline_seconds <= 7 * 86400:
        p.error("--session-seconds and --payment-deadline-seconds must be between 3600 and 604800")
    if not 1 <= a.max_fee_rate <= 1000 or not 1 <= a.fee_target_blocks <= 144:
        p.error("--max-fee-rate must be 1..1000 sat/vB and --fee-target-blocks 1..144")
    if any(not x.isdigit() or x.startswith("0") for x in a.btc_signers):
        p.error("--btc-signers are positive integers")
