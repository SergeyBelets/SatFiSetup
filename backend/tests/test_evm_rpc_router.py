"""tools/evm_rpc_router.py: one deterministic routing rule per call."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("evm_rpc_router", ROOT / "tools" / "evm_rpc_router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


@pytest.fixture
def r():
    x = router.Router("http://current", "http://archive")
    x.head = lambda: 1000
    return x


def call(method, *params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}


@pytest.mark.parametrize("method", ["eth_getTransactionReceipt", "eth_getTransactionByHash"])
def test_lookups_by_hash_go_to_the_archive(r, method):
    assert r.target(call(method, "0x" + "33" * 32)) == "archive"


@pytest.mark.parametrize("c,expected", [
    (call("eth_getBalance", "0xabc", "0x3e8"), "archive"),          # pinned at the head
    (call("eth_getBalance", "0xabc", "0x10"), "archive"),           # old block
    (call("eth_getBalance", "0xabc", "latest"), "current"),
    (call("eth_call", {"to": "0x1"}, "finalized"), "current"),
    (call("eth_call", {"to": "0x1"}, {"blockNumber": "0x10"}), "archive"),  # EIP-1898
    (call("eth_getStorageAt", "0x1", "0x0", "earliest"), "archive"),
    (call("eth_getTransactionCount", "0xabc"), "current"),           # no block argument
    (call("eth_getLogs", {"fromBlock": "0x1", "toBlock": "0x2"}), "current"),
    (call("eth_getBlockByNumber", "0x10", False), "current"),
    (call("eth_sendRawTransaction", "0xdead"), "current"),
    (call("eth_blockNumber"), "current"),
])
def test_routing_rules(r, c, expected):
    assert r.target(c) == expected


def test_a_batch_is_split_and_answers_keep_their_order(r):
    seen = {}

    def post(url, payload):
        seen[url] = payload
        items = payload if isinstance(payload, list) else [payload]
        return [{"jsonrpc": "2.0", "id": i["id"], "result": url} for i in items]
    r.post = post
    batch = [dict(call("eth_blockNumber"), id=1), dict(call("eth_getTransactionReceipt", "0x1"), id=2),
             dict(call("eth_getBalance", "0xabc", "latest"), id=3)]
    answer = r.handle(batch)
    assert [a["id"] for a in answer] == [1, 2, 3]
    assert [a["result"] for a in answer] == ["http://current", "http://archive", "http://current"]
    assert [c["id"] for c in seen["http://archive"]] == [2]
