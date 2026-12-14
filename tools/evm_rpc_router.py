#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Local Ethereum JSON-RPC router: current-state traffic to a public full node, archive state to an
archive provider. One deterministic rule, no retry on the other upstream:

  archive  = state reads (eth_getBalance, eth_getCode, eth_getStorageAt, eth_call,
             eth_getTransactionCount, eth_getProof) at an explicit block number at least
             --archive-depth blocks below the head, or at "earliest";
             transactions and receipts looked up by hash (eth_getTransactionReceipt,
             eth_getTransactionByHash): a public full node keeps only a recent transaction index
  current  = everything else (logs, blocks, finalized, state pinned to a recent block, sending)

Recent data always comes from one upstream, so the SDK never compares two providers' heads.
The archive URL carries a key: it is read from a file and never printed.

  evm_rpc_router.py --current https://ethereum-rpc.publicnode.com --archive-file ~/.satoshifi/evm-rpc.url \
                    --archive-depth 0 --logs-archive-depth 5000 --port 8545
"""
import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_BLOCK_ARG = {"eth_getBalance": 1, "eth_getCode": 1, "eth_getStorageAt": 2, "eth_call": 1,
                   "eth_getTransactionCount": 1, "eth_getProof": 2}
# The public node keeps recent state only: probed 2026-12-08, publicnode answered state reads up to
# 100 blocks below the head and HTTP 403 from 104 on, but not on every backend behind the name. A read
# pinned to a block at least --archive-depth below the head goes to the archive provider. The launch
# ran on 0 (every pinned state read to the archive); since 13 Dec the release uses 32
# (satoshifi-start.json evm_router_archive_depth): reads at the confirmed head (12 blocks) stay on the
# public node, and the paid archive serves only older state. Infura's daily credits were exhausted by
# pinned reads at the head.
# Event logs reach further back but not to the start: probed 2026-12-09, publicnode answered
# eth_getLogs 10000 blocks below the head and HTTP 403 ("Archive requests require a personal token")
# from 20000. A log filter starting --logs-archive-depth blocks or more below the head, at "earliest",
# or by blockHash (age unknown) goes to the archive provider: contract provenance proofs query the
# creation block of contracts deployed days earlier (evm_router_logs_archive_depth: 5000).
# Lookups by transaction hash need a full transaction index; the public node answers null for a
# transaction a few days old, and the SDK must re-check the receipts of its earlier transactions.
ARCHIVE_METHODS = {"eth_getTransactionReceipt", "eth_getTransactionByHash"}
HEAD_TTL = 6.0
# Archive spending guard. Infura bills credits per method and resets the daily quota at 00:00 UTC; an
# exhausted key answers HTTP 402 for everything until then. The router counts the credits it sends to
# the archive, logs them every --usage-log-seconds, and refuses archive calls (a visible router error,
# never a silent switch to another upstream) once --archive-daily-credits is reached for the UTC day.
CREDITS = {"eth_getLogs": 255}
DEFAULT_CREDITS = 80


class Router:
    def __init__(self, current, archive, depth, logs_depth, timeout=60, daily_credits=None, clock=time.time):
        for value in (depth, logs_depth):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError("ROUTER_ARCHIVE_DEPTH_INVALID")
        if logs_depth < 1:
            raise ValueError("ROUTER_ARCHIVE_DEPTH_INVALID")
        self.current, self.archive, self.depth, self.timeout = current, archive, depth, timeout
        self.logs_depth = logs_depth
        self._head, self._head_at, self._lock = None, 0.0, threading.Lock()
        if daily_credits is not None and (not isinstance(daily_credits, int) or daily_credits < 1):
            raise ValueError("ROUTER_ARCHIVE_BUDGET_INVALID")
        self.daily_credits, self.clock = daily_credits, clock
        self._day, self.credits, self.calls, self.refused = None, 0, {}, 0
        self.errors, self.last_error = {}, None
        self._usage_lock = threading.Lock()

    def note(self, error, payload):
        """Count a failed request by upstream, HTTP status (or exception) and method; keep the last one.
        Logged with the usage line, so a failing upstream is visible without reading client logs.
        Provider URLs (they carry keys) never reach the record."""
        calls = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
        upstream = getattr(error, "upstream", "router")
        code = "HTTP%d" % error.code if isinstance(error, urllib.error.HTTPError) else type(error).__name__
        methods = sorted({str(c.get("method")) for c in calls if isinstance(c, dict)}) or ["?"]
        key = "%s:%s:%s" % (upstream, code, ",".join(methods)[:60])
        detail = re.sub(r"[a-z][a-z0-9+.-]*://\S+", "<url>", str(error))[:120]
        with self._usage_lock:
            self.errors[key] = self.errors.get(key, 0) + 1
            self.last_error = dict(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), key=key, detail=detail)

    def charge(self, calls):
        """Count archive calls of the current UTC day; refuse the whole request beyond the budget."""
        day = int(self.clock() // 86400)
        cost = sum(CREDITS.get(c.get("method"), DEFAULT_CREDITS) for c in calls)
        with self._usage_lock:
            if day != self._day:
                self._day, self.credits, self.calls, self.refused = day, 0, {}, 0
                self.errors = {}
            if self.daily_credits is not None and self.credits + cost > self.daily_credits:
                self.refused += len(calls)
                raise ValueError("ARCHIVE_DAILY_BUDGET_EXHAUSTED")
            self.credits += cost
            for c in calls:
                self.calls[c.get("method")] = self.calls.get(c.get("method"), 0) + 1

    def usage(self):
        with self._usage_lock:
            return dict(status="ARCHIVE_USAGE", utc_day=self._day, credits=self.credits,
                        budget=self.daily_credits, refused=self.refused, calls=dict(sorted(self.calls.items())),
                        errors=dict(sorted(self.errors.items())), last_error=self.last_error)

    def post(self, url, payload):
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def head(self):
        with self._lock:
            if self._head is None or time.monotonic() - self._head_at > HEAD_TTL:
                try:
                    reply = self.post(self.current, {"jsonrpc": "2.0", "id": 0, "method": "eth_blockNumber", "params": []})
                except Exception as error:
                    error.upstream = "current-head"
                    raise
                self._head, self._head_at = int(reply["result"], 16), time.monotonic()
            return self._head

    def target(self, call):
        if call.get("method") in ARCHIVE_METHODS:
            return "archive"
        if call.get("method") == "eth_getLogs":
            return self.logs_target(call)
        index = STATE_BLOCK_ARG.get(call.get("method"))
        params = call.get("params") or []
        if index is None or len(params) <= index:
            return "current"
        block = params[index]
        if isinstance(block, dict):  # EIP-1898 {"blockNumber": ...} / {"blockHash": ...}
            block = block.get("blockNumber", "latest")
        if block == "earliest":
            return "archive"
        if isinstance(block, str) and block.startswith("0x"):
            return "archive" if int(block, 16) <= self.head() - self.depth else "current"
        return "current"

    def logs_target(self, call):
        params = call.get("params") or []
        query = params[0] if params and isinstance(params[0], dict) else {}
        if "blockHash" in query:
            return "archive"
        start = query.get("fromBlock", "latest")
        if start == "earliest":
            return "archive"
        if isinstance(start, str) and start.startswith("0x"):
            return "archive" if int(start, 16) <= self.head() - self.logs_depth else "current"
        return "current"

    def handle(self, payload):
        calls = payload if isinstance(payload, list) else [payload]
        groups = {"current": [], "archive": []}
        for position, call in enumerate(calls):
            groups[self.target(call)].append((position, call))
        replies = [None] * len(calls)
        for name, items in groups.items():
            if not items:
                continue
            url = self.current if name == "current" else self.archive
            if name == "archive":
                self.charge([c for _, c in items])
            try:
                answer = self.post(url, [c for _, c in items] if isinstance(payload, list) else items[0][1])
            except Exception as error:
                error.upstream = name
                raise
            answer = answer if isinstance(answer, list) else [answer]
            by_id = {json.dumps(a.get("id")): a for a in answer}
            for position, call in items:
                replies[position] = by_id.get(json.dumps(call.get("id")))
                if replies[position] is None:
                    raise ValueError("ROUTER_REPLY_MISSING")
        return replies if isinstance(payload, list) else replies[0]


def make_handler(router):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                body, status = json.dumps(router.handle(payload)).encode(), 200
            except Exception as error:  # the upstream URL is never echoed
                router.note(error, locals().get("payload"))
                body = json.dumps({"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32603, "message": "router: %s" % type(error).__name__}}).encode()
                status = 502
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Handler


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--current", required=True, help="public full node URL (no key)")
    a.add_argument("--archive-file", required=True, help="file holding the archive provider URL")
    a.add_argument("--archive-depth", type=int, required=True,
                   help="state pinned this many blocks or more below the head goes to the archive provider")
    a.add_argument("--logs-archive-depth", type=int, required=True,
                   help="log filters starting this many blocks or more below the head go to the archive provider")
    a.add_argument("--port", type=int, required=True)
    a.add_argument("--archive-daily-credits", type=int,
                   help="refuse archive calls beyond this many provider credits per UTC day")
    a.add_argument("--usage-log-seconds", type=int, default=600, help="how often archive usage is logged")
    args = a.parse_args(argv)
    archive = open(args.archive_file).read().strip()
    if not args.current.startswith("https://") or not archive.startswith("https://"):
        sys.exit("both upstreams must be https://")
    router = Router(args.current, archive, args.archive_depth, args.logs_archive_depth,
                    daily_credits=args.archive_daily_credits)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(router))
    print(json.dumps({"status": "ROUTER_LISTENING", "port": args.port, "archive_depth": args.archive_depth,
                      "logs_archive_depth": args.logs_archive_depth,
                      "archive_daily_credits": args.archive_daily_credits}), flush=True)

    def report():
        while True:
            time.sleep(args.usage_log_seconds)
            print(json.dumps(dict(router.usage(), at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))), flush=True)
    threading.Thread(target=report, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
