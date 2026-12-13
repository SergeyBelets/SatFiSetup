#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hands every deposit and withdrawal payment of one confederation to the local ZK worker.

Runs next to `frost-signer zk-worker run` (same machine, same config). The worker proves and
materializes a Bitcoin header only for a need in its inbox; this loop puts the needs there:
  deposit     each DirectDepositQuoted of the reserve  -> {"kind": "deposit", consumer: reserve, txid, vout}
  withdrawal  each PaymentBound of the withdrawal escrow -> {"kind": "withdrawal", consumer: escrow, txid, batch}
through `frost-signer zk-worker request`, which observes the need itself and enqueues it once
(the same request is idempotent). A request is repeated no more often than --retry-seconds until
the worker accepts it (e.g. while the Bitcoin transaction is not yet known to Core); after that the
worker carries it. No transactions, no keys: it only reads the EVM chain and calls the local CLI.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RESERVE_ABI = [
    {"type": "event", "name": "DirectDepositQuoted", "anonymous": False, "inputs": [
        {"name": "txid", "type": "bytes32", "indexed": True}, {"name": "vout", "type": "uint32", "indexed": True},
        {"name": "recipient", "type": "address", "indexed": True}, {"name": "satoshis", "type": "uint64", "indexed": False},
        {"name": "fee", "type": "uint256", "indexed": False}, {"name": "net", "type": "uint256", "indexed": False}]},
]
ESCROW_ABI = [
    {"type": "event", "name": "PaymentBound", "anonymous": False, "inputs": [
        {"name": "batch", "type": "bytes32", "indexed": True}, {"name": "txid", "type": "bytes32", "indexed": False}]},
]
ACCEPTED = {"NEEDS_STATE", "READY", "WAITING_BITCOIN", "WAITING_BITCOIN_REORG", "COMPLETED", "COVERED_BY_STATE",
            "AWAITING_SERVICE_PAYMENT", "HEADER_PROGRESS", "CONFIRMING"}


def emit(**fields):
    print(json.dumps(dict(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields), sort_keys=True), flush=True)


def safe(text):
    """Provider URLs carry API keys: never let one reach the log."""
    return re.sub(r"[a-z][a-z0-9+.-]*://\S+", "<url>", str(text))


def run_cli(argv):
    proc = subprocess.run(argv, capture_output=True, text=True)
    lines = [x for x in proc.stdout.splitlines() if x.strip()]
    try:
        result = json.loads(lines[-1])
    except (ValueError, IndexError):
        result = dict(status="ERROR", code="UNPARSEABLE_OUTPUT", detail=safe((proc.stderr or "")[-200:]))
    return proc.returncode, result if isinstance(result, dict) else dict(status="ERROR", code="UNPARSEABLE_OUTPUT")


class Chain:
    def __init__(self, a, config):
        from web3 import Web3
        self.a, self.Web3, self.config = a, Web3, config

    def needs(self, start):
        """(confirmed block, needs found in start..block)."""
        from signer_agent.evm_network import read_block
        W = self.Web3
        # Logs and the confirmed head are public data; the worker re-verifies every need it is given.
        w3 = W(W.HTTPProvider(self.a.evm_rpc or self.config["evm_rpc"], request_kwargs=dict(timeout=30)))
        end = read_block(w3, int(self.config["evm_confirmations"])).number
        reserve = w3.eth.contract(address=W.to_checksum_address(self.a.reserve), abi=RESERVE_ABI)
        escrow = w3.eth.contract(address=W.to_checksum_address(self.a.escrow), abi=ESCROW_ABI)
        out = []
        for lo in range(start, end + 1, self.a.logs_chunk):
            hi = min(end, lo + self.a.logs_chunk - 1)
            for log in reserve.events.DirectDepositQuoted().get_logs(from_block=lo, to_block=hi):
                txid = bytes(log.args.txid)[::-1].hex()
                out.append(("deposit:%s:%d" % (txid, log.args.vout),
                            dict(consumer=reserve.address, kind="deposit", txid=txid, vout=str(log.args.vout))))
            for log in escrow.events.PaymentBound().get_logs(from_block=lo, to_block=hi):
                batch = bytes(log.args.batch).hex()
                out.append(("withdrawal:%s" % batch, dict(consumer=escrow.address, kind="withdrawal",
                                                          txid=bytes(log.args.txid)[::-1].hex(), batch=batch)))
        return end, out


class Watcher:
    def __init__(self, a, *, chain=None, cli=run_cli, now=time.time):
        self.a, self.cli, self.now = a, cli, now
        self.config = json.loads(Path(a.config).read_text())
        self.chain = chain or Chain(a, self.config)
        self.path = Path(a.progress)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def submit(self, key, entry):
        fd, name = tempfile.mkstemp(prefix="need-", suffix=".json", dir=self.a.work_dir)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(entry["need"], f)
            code, result = self.cli([self.a.frost_signer, "zk-worker", "request", "--config", self.a.config,
                                     "--request", name])
        finally:
            os.unlink(name)
        status = result.get("code") if result.get("status") == "ERROR" else result.get("status")
        emit(need=key, step="request", status=status, service_job_id=result.get("service_job_id"))
        if result.get("status") in ACCEPTED:
            entry.update(phase="accepted", service_job_id=result.get("service_job_id"), status=status)
        else:
            entry["last_error"] = status
            entry["retry_at"] = int(self.now()) + self.a.retry_seconds

    def tick(self):
        try:
            start = int(self.data.get("_scanned_to", self.a.from_block - 1)) + 1
            end, found = self.chain.needs(start)
            for key, need in found:
                if key not in self.data:
                    self.data[key] = dict(phase="new", need=need, seen_at=int(self.now()))
                    emit(need=key, step="found")
            self.data["_scanned_to"] = max(end, start - 1)
            self.save()
            for key in sorted(k for k in self.data if not k.startswith("_")):
                entry = self.data[key]
                if entry["phase"] == "new" and self.now() >= entry.get("retry_at", 0):
                    self.submit(key, entry)
                    self.save()
        except Exception as exc:                    # one bad pass must not stop the loop; it is logged
            emit(step="pass", status="ERROR", code=type(exc).__name__, detail=safe(exc)[:200])

    def run(self):
        emit(step="start", reserve=self.a.reserve, escrow=self.a.escrow)
        while True:
            self.tick()
            if self.a.once:
                return
            time.sleep(self.a.interval)


def parse(argv):
    p = argparse.ArgumentParser(prog="satoshifi_zk_needs.py")
    p.add_argument("--config", required=True, help="the running worker's zk-worker.json (evm_rpc read from it)")
    p.add_argument("--frost-signer", required=True)
    p.add_argument("--evm-rpc", help="RPC for reading logs and the head (default: the worker's evm_rpc)")
    p.add_argument("--reserve", required=True, help="ConfederationBitcoinReserve (deposit consumer)")
    p.add_argument("--escrow", required=True, help="BitcoinWithdrawalEscrowV2 (withdrawal consumer)")
    p.add_argument("--from-block", type=int, required=True)
    p.add_argument("--logs-chunk", type=int, required=True)
    p.add_argument("--progress", required=True)
    p.add_argument("--work-dir", required=True, help="private directory for request files")
    p.add_argument("--lock", required=True)
    p.add_argument("--interval", type=int, required=True)
    p.add_argument("--retry-seconds", type=int, required=True)
    p.add_argument("--once", action="store_true")
    a = p.parse_args(argv)
    if not 10 <= a.interval <= 3600 or not 60 <= a.retry_seconds <= 3600 or not 1 <= a.logs_chunk <= 100000:
        p.error("--interval 10..3600, --retry-seconds 60..3600, --logs-chunk 1..100000")
    return a


def main(argv):
    a = parse(argv)
    lock = open(a.lock, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("ZK_NEEDS_ALREADY_RUNNING")
    Watcher(a).run()


if __name__ == "__main__":
    main(sys.argv[1:])
