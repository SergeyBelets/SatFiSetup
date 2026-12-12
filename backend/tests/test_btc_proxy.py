# SPDX-License-Identifier: Apache-2.0
"""Bitcoin proxy routes: address checks against BIP173/BIP350 vectors, indexer order,
skip only on unreachable indexers, final answers otherwise."""

import json

import pytest

from satoshifi.api import btc, handler
from satoshifi.common.http import ApiError

A = "https://a.example/api"
B = "https://b.example/api"
P2TR = "bc1ps99esr6sv88nxsnxnggvf0zk68vhmrzmjucmacxyq006ateukdtskpu9kp"
P2WPKH = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"


@pytest.fixture(autouse=True)
def indexers(monkeypatch):
    monkeypatch.setenv("BTC_INDEXERS", "%s,%s" % (A, B))


def route(key, path=None, body=None):
    event = {"routeKey": key, "pathParameters": path or {}}
    if body is not None:
        event["body"] = body
    resp = handler.handler(event, None)
    return resp["statusCode"], json.loads(resp["body"])


class Upstream:
    """Scripted indexers: {(base, path): (status, body) | 'down'}; records calls."""

    def __init__(self, monkeypatch, answers):
        self.answers, self.calls = answers, []
        monkeypatch.setattr(btc, "_request", self.request)

    def request(self, base, path, data=None):
        self.calls.append((base, path, data))
        answer = self.answers.get((base, path), "down")
        if answer == "down":
            raise btc.Unreachable(base)
        status, body = answer
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def test_address_scripts_follow_bip_vectors():
    assert btc.address_script(P2WPKH) == "0014751e76e8199196d454941c45d1b3a323f1433bd6"
    assert btc.address_script(P2TR) == "5120814b980f5061cf3342669a10c4bc56d1d97d8c5b9731bee0c403dfaeaf3cb357"


@pytest.mark.parametrize("bad", [
    "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5",           # checksum
    "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4",           # uppercase
    "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx",           # testnet
    "bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3",  # P2WSH
    "bc1pw508d6qejxtdg4y5r3zarvary0c5xw7kw508d6qejxtdg4y5r3zarvary0c5xw7kt5nd6y",  # v1, 40 bytes
    "bc1qs99esr6sv88nxsnxnggvf0zk68vhmrzmjucmacxyq006ateukdtskpu9kp",  # v0 with bech32m body
    "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2",                   # legacy
    "", 7,
])
def test_address_script_rejects(bad):
    with pytest.raises(ApiError):
        btc.address_script(bad)


def test_fees_from_first_indexer_and_targets(monkeypatch):
    up = Upstream(monkeypatch, {(A, "/fee-estimates"): (200, {"1": 9.5, "2": 8, "6": 3.2, "144": 0.4, "1008": 0.1})})
    status, body = route("GET /v1/btc/fees")
    assert status == 200 and body["fees"] == {"fast": 9.5, "normal": 3.2, "cheap": 0.4}
    assert [c[0] for c in up.calls] == [A]


def test_fees_skip_unreachable_indexer(monkeypatch):
    up = Upstream(monkeypatch, {(B, "/fee-estimates"): (200, {"1": 5, "3": 2, "25": 1})})
    status, body = route("GET /v1/btc/fees")
    assert status == 200 and body["fees"] == {"fast": 5, "normal": 2, "cheap": 1}
    assert [c[0] for c in up.calls] == [A, B]


def test_all_indexers_down_is_502(monkeypatch):
    Upstream(monkeypatch, {})
    status, body = route("GET /v1/btc/fees")
    assert status == 502 and body["code"] == "UPSTREAM_UNAVAILABLE"


def test_fees_missing_targets(monkeypatch):
    Upstream(monkeypatch, {(A, "/fee-estimates"): (200, {"6": 2})})
    status, body = route("GET /v1/btc/fees")
    assert status == 502


def test_utxos_with_confirmations(monkeypatch):
    up = Upstream(monkeypatch, {
        (A, "/address/%s/utxo" % P2WPKH): (200, [
            {"txid": "aa" * 32, "vout": 1, "value": 5000, "status": {"confirmed": True, "block_height": 100}},
            {"txid": "bb" * 32, "vout": 0, "value": 700, "status": {"confirmed": False}}]),
        (A, "/blocks/tip/height"): (200, b"105"),
    })
    status, body = route("GET /v1/btc/address/{address}/utxo", {"address": P2WPKH})
    assert status == 200 and body["script"].startswith("0014") and body["tip"] == 105
    assert [(u["value"], u["confirmations"]) for u in body["utxos"]] == [(5000, 6), (700, 0)]


def test_utxos_reject_bad_address_without_upstream(monkeypatch):
    up = Upstream(monkeypatch, {})
    status, body = route("GET /v1/btc/address/{address}/utxo", {"address": "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2"})
    assert status == 400 and up.calls == []


def test_utxos_malformed_upstream(monkeypatch):
    Upstream(monkeypatch, {(A, "/address/%s/utxo" % P2TR): (200, [{"txid": "zz", "vout": 0, "value": 1}]),
                           (A, "/blocks/tip/height"): (200, b"1")})
    status, _ = route("GET /v1/btc/address/{address}/utxo", {"address": P2TR})
    assert status == 502


def test_tx_status(monkeypatch):
    txid = "cd" * 32
    Upstream(monkeypatch, {(A, "/tx/%s" % txid): (200, {"txid": txid, "status": {"confirmed": True, "block_height": 10, "block_hash": "ef" * 32}}),
                           (A, "/blocks/tip/height"): (200, b"15")})
    status, body = route("GET /v1/btc/tx/{txid}", {"txid": txid})
    assert status == 200 and body["confirmations"] == 6 and body["known"] is True


def test_tx_in_mempool(monkeypatch):
    txid = "cd" * 32
    Upstream(monkeypatch, {(A, "/tx/%s" % txid): (200, {"txid": txid, "status": {"confirmed": False}})})
    status, body = route("GET /v1/btc/tx/{txid}", {"txid": txid})
    assert status == 200 and body["known"] is True and body["confirmations"] == 0


def test_tx_unknown_and_bad_txid(monkeypatch):
    txid = "cd" * 32
    Upstream(monkeypatch, {(A, "/tx/%s" % txid): (404, b"Transaction not found")})
    assert route("GET /v1/btc/tx/{txid}", {"txid": txid})[1]["known"] is False
    assert route("GET /v1/btc/tx/{txid}", {"txid": "CD" * 32})[0] == 400


def test_broadcast_ok(monkeypatch):
    up = Upstream(monkeypatch, {(A, "/tx"): (200, ("ab" * 32).encode())})
    status, body = route("POST /v1/btc/tx", body=json.dumps({"hex": "0200aa"}))
    assert status == 200 and body["txid"] == "ab" * 32 and up.calls[0][2] == b"0200aa"


def test_broadcast_rejection_is_final(monkeypatch):
    up = Upstream(monkeypatch, {(A, "/tx"): (400, b"sendrawtransaction RPC error: bad-txns-inputs-missingorspent"),
                                (B, "/tx"): (200, ("ab" * 32).encode())})
    status, body = route("POST /v1/btc/tx", body=json.dumps({"hex": "0200aa"}))
    assert status == 422 and "missingorspent" in body["message"] and len(up.calls) == 1


@pytest.mark.parametrize("body", ["", "{}", '{"hex": "0200AA"}', '{"hex": "abc"}', '{"hex": "aa", "x": 1}', "not json"])
def test_broadcast_bad_body(monkeypatch, body):
    up = Upstream(monkeypatch, {})
    assert route("POST /v1/btc/tx", body=body)[0] == 400 and up.calls == []


def test_indexers_must_be_https(monkeypatch):
    monkeypatch.setenv("BTC_INDEXERS", "http://x.example")
    with pytest.raises(Exception):
        btc.indexers()


def test_tx_hex(monkeypatch):
    txid = "cd" * 32
    Upstream(monkeypatch, {(A, "/tx/%s/hex" % txid): (200, b"0200aabb\n")})
    status, body = route("GET /v1/btc/tx/{txid}/hex", {"txid": txid})
    assert status == 200 and body["hex"] == "0200aabb"


def test_tx_hex_unknown_and_garbage(monkeypatch):
    txid = "cd" * 32
    Upstream(monkeypatch, {(A, "/tx/%s/hex" % txid): (404, b"Transaction not found")})
    assert route("GET /v1/btc/tx/{txid}/hex", {"txid": txid})[0] == 404
    Upstream(monkeypatch, {(A, "/tx/%s/hex" % txid): (200, b"<html>")})
    assert route("GET /v1/btc/tx/{txid}/hex", {"txid": txid})[0] == 502
