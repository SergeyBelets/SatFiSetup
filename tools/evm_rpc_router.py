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
                    --archive-depth 90 --port 8545
"""
import argparse
import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_BLOCK_ARG = {"eth_getBalance": 1, "eth_getCode": 1, "eth_getStorageAt": 2, "eth_call": 1,
                   "eth_getTransactionCount": 1, "eth_getProof": 2}
# The public node keeps recent state only: probed 2026-12-08, publicnode answered state reads up to
# 100 blocks below the head and HTTP 403 from 104 on. A read pinned to a block at least --archive-depth
# below the head goes to the archive provider; a more recent one (confirmed reads 12 blocks deep, most
# finalized ones 64-90) stays on the public node, which keeps the archive provider's quota for
# history. The depth is a launch parameter (satoshifi-start.json evm_router_archive_depth: 90, ten
# blocks short of the public node's edge).
# Lookups by transaction hash need a full transaction index; the public node answers null for a
# transaction a few days old, and the SDK must re-check the receipts of its earlier transactions.
ARCHIVE_METHODS = {"eth_getTransactionReceipt", "eth_getTransactionByHash"}
HEAD_TTL = 6.0


class Router:
    def __init__(self, current, archive, depth, timeout=60):
        if not isinstance(depth, int) or isinstance(depth, bool) or depth < 1:
            raise ValueError("ROUTER_ARCHIVE_DEPTH_INVALID")
        self.current, self.archive, self.depth, self.timeout = current, archive, depth, timeout
        self._head, self._head_at, self._lock = None, 0.0, threading.Lock()

    def post(self, url, payload):
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def head(self):
        with self._lock:
            if self._head is None or time.monotonic() - self._head_at > HEAD_TTL:
                reply = self.post(self.current, {"jsonrpc": "2.0", "id": 0, "method": "eth_blockNumber", "params": []})
                self._head, self._head_at = int(reply["result"], 16), time.monotonic()
            return self._head

    def target(self, call):
        if call.get("method") in ARCHIVE_METHODS:
            return "archive"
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
            answer = self.post(url, [c for _, c in items] if isinstance(payload, list) else items[0][1])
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
    a.add_argument("--port", type=int, required=True)
    args = a.parse_args(argv)
    archive = open(args.archive_file).read().strip()
    if not args.current.startswith("https://") or not archive.startswith("https://"):
        sys.exit("both upstreams must be https://")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(Router(args.current, archive, args.archive_depth)))
    print(json.dumps({"status": "ROUTER_LISTENING", "port": args.port, "archive_depth": args.archive_depth}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
