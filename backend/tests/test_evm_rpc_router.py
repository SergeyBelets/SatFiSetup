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
    x = router.Router("http://current", "http://archive", 90)
    x.head = lambda: 1000
    return x


def call(method, *params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}


@pytest.mark.parametrize("method", ["eth_getTransactionReceipt", "eth_getTransactionByHash"])
def test_lookups_by_hash_go_to_the_archive(r, method):
    assert r.target(call(method, "0x" + "33" * 32)) == "archive"


@pytest.mark.parametrize("c,expected", [
    (call("eth_getBalance", "0xabc", "0x3e8"), "current"),          # pinned at the head
    (call("eth_getBalance", "0xabc", hex(1000 - 12)), "current"),   # confirmed read, 12 deep
    (call("eth_call", {"to": "0x1"}, hex(1000 - 89)), "current"),   # last block on the public node
    (call("eth_call", {"to": "0x1"}, hex(1000 - 90)), "archive"),   # first block at the archive depth
    (call("eth_getCode", "0xabc", hex(1000 - 900)), "archive"),   # old block
    (call("eth_getBalance", "0xabc", hex(1001)), "current"),        # above a cached head
    (call("eth_call", {"to": "0x1"}, {"blockNumber": hex(1000 - 12)}), "current"),  # EIP-1898, recent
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


@pytest.mark.parametrize("depth", [0, -1, None, "90", 1.5, True])
def test_an_invalid_archive_depth_is_refused(depth):
    with pytest.raises(ValueError, match="ROUTER_ARCHIVE_DEPTH_INVALID"):
        router.Router("http://current", "http://archive", depth)


def test_the_archive_depth_is_a_required_launch_argument(tmp_path, capsys):
    url = tmp_path / "url"
    url.write_text("https://archive.example\n")
    with pytest.raises(SystemExit):
        router.main(["--current", "https://current.example", "--archive-file", str(url), "--port", "1"])
    assert "--archive-depth" in capsys.readouterr().err


def test_launch_scripts_pass_the_configured_depth():
    import json
    config = json.loads((ROOT / "tools" / "satoshifi-start.json").read_text())
    assert config["evm_router_archive_depth"] == 90
    for script in ("satoshifi-run.sh", "satoshifi-start.sh"):
        assert '--archive-depth "$(cfg evm_router_archive_depth)"' in (ROOT / "tools" / script).read_text()
