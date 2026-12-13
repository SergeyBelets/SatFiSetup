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
    x = router.Router("http://current", "http://archive", 0, 5000)
    x.head = lambda: 1000
    return x


def call(method, *params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}


@pytest.mark.parametrize("method", ["eth_getTransactionReceipt", "eth_getTransactionByHash"])
def test_lookups_by_hash_go_to_the_archive(r, method):
    assert r.target(call(method, "0x" + "33" * 32)) == "archive"


@pytest.mark.parametrize("c,expected", [
    (call("eth_getBalance", "0xabc", "0x3e8"), "archive"),          # pinned at the head (release depth 0)
    (call("eth_getBalance", "0xabc", hex(1000 - 12)), "archive"),   # confirmed read, 12 deep
    (call("eth_getCode", "0xabc", hex(1000 - 900)), "archive"),     # old block
    (call("eth_getBalance", "0xabc", hex(1001)), "current"),        # above a cached head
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


@pytest.mark.parametrize("depth", [-1, None, "90", 1.5, True])
def test_an_invalid_archive_depth_is_refused(depth):
    with pytest.raises(ValueError, match="ROUTER_ARCHIVE_DEPTH_INVALID"):
        router.Router("http://current", "http://archive", depth, 5000)


def test_the_archive_depth_is_a_required_launch_argument(tmp_path, capsys):
    url = tmp_path / "url"
    url.write_text("https://archive.example\n")
    with pytest.raises(SystemExit):
        router.main(["--current", "https://current.example", "--archive-file", str(url), "--port", "1"])
    assert "--archive-depth" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        router.main(["--current", "https://current.example", "--archive-file", str(url), "--archive-depth", "0",
                     "--port", "1"])
    assert "--logs-archive-depth" in capsys.readouterr().err


def test_launch_scripts_pass_the_configured_depth():
    import json
    config = json.loads((ROOT / "tools" / "satoshifi-start.json").read_text())
    assert config["evm_router_archive_depth"] == 32  # confirmed-head reads stay on the public node
    assert config["evm_router_logs_archive_depth"] == 5000
    for script in ("satoshifi-run.sh", "satoshifi-start.sh"):
        text = (ROOT / "tools" / script).read_text()
        assert '--archive-depth "$(cfg evm_router_archive_depth)"' in text
        assert '--logs-archive-depth "$(cfg evm_router_logs_archive_depth)"' in text


def logs(query):
    return {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [query]}


@pytest.mark.parametrize("query,where", [
    ({"fromBlock": hex(100000 - 4999), "toBlock": "latest"}, "current"),  # inside the public window
    ({"fromBlock": hex(0), "toBlock": hex(0)}, "archive"),
    ({"fromBlock": "earliest", "toBlock": "latest"}, "archive"),
    ({"blockHash": "0x" + "ab" * 32}, "archive"),                         # age unknown
    ({"fromBlock": "latest"}, "current"),
    ({"address": "0x1"}, "current"),                                     # defaults to latest
])
def test_old_log_filters_go_to_the_archive(query, where):
    x = router.Router("http://current", "http://archive", 0, 5000)
    x.head = lambda: 100000
    assert x.target(logs(query)) == where


def test_the_logs_depth_boundary():
    x = router.Router("http://current", "http://archive", 0, 5000)
    x.head = lambda: 100000
    assert x.target(logs({"fromBlock": hex(100000 - 4999), "toBlock": "latest"})) == "current"
    assert x.target(logs({"fromBlock": hex(100000 - 5000), "toBlock": hex(100000 - 5000)})) == "archive"


@pytest.mark.parametrize("logs_depth", [0, -1, None, "5000"])
def test_an_invalid_logs_depth_is_refused(logs_depth):
    with pytest.raises(ValueError, match="ROUTER_ARCHIVE_DEPTH_INVALID"):
        router.Router("http://current", "http://archive", 0, logs_depth)


def test_a_positive_state_depth_keeps_recent_pinned_reads_on_the_public_node():
    x = router.Router("http://current", "http://archive", 90, 5000)
    x.head = lambda: 1000
    assert x.target(call("eth_call", {"to": "0x1"}, hex(1000 - 89))) == "current"
    assert x.target(call("eth_call", {"to": "0x1"}, hex(1000 - 90))) == "archive"
