# SPDX-License-Identifier: Apache-2.0
"""End-to-end: tools/satoshifi_api.py operator commands signed by the client, verified by the API handler."""

import io
import json
import os
import sys
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest
from eth_account import Account
from eth_utils import keccak

from test_site import DEP, OPERATOR, api  # noqa: F401  (fixture)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "tools"))
import satoshifi_api  # noqa: E402

VLADIMIR = "0xcb8AB2c047b43c5CA9974D6B9580AF20A9C17a77"
SECOND = Account.from_key(keccak(text="second custodian")).address
STRANGER = Account.from_key(keccak(text="not the operator"))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def client(api, monkeypatch, tmp_path):  # noqa: F811
    handler, _ = api

    def urlopen(request, timeout=None):
        url = urllib.parse.urlsplit(request.full_url)
        route = "%s %s" % (request.get_method(), url.path)
        event = {"routeKey": route, "rawPath": url.path, "rawQueryString": url.query,
                 "headers": dict(request.header_items()),
                 "requestContext": {"http": {"method": request.get_method()}},
                 "body": (request.data or b"").decode("utf-8")}
        response = handler.handler(event, None)
        if response["statusCode"] >= 400:
            raise urllib.error.HTTPError(request.full_url, response["statusCode"], "", {},
                                         io.BytesIO(response["body"].encode()))
        return _Response(response["body"].encode())

    monkeypatch.setattr(satoshifi_api.urllib.request, "urlopen", urlopen)

    def run(entries, key=OPERATOR.key, deployment=DEP):
        identity = tmp_path / "identity.json"
        identity.write_text(json.dumps({"private_key": "0x" + bytes(key).hex()}))
        os.chmod(identity, 0o600)
        config = tmp_path / "api.json"
        config.write_text(json.dumps({"api_base": "https://api.example", "deployment": deployment,
                                      "identity_file": str(identity)}))
        entries_file = tmp_path / "entries.json"
        entries_file.write_text(json.dumps(entries))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        satoshifi_api.cmd_op_allowlist(SimpleNamespace(config=str(config), entries=str(entries_file)))
        monkeypatch.setattr(sys, "stdout", sys.__stdout__)
        return json.loads(out.getvalue())

    return run


def rows():
    from satoshifi.api import site
    return {r["personal_address"]: r["label"] for r in site.allowlist_rows(DEP)}


def test_add_extend_and_remove(client):
    result = client([{"personal_address": VLADIMIR, "label": "Vladimir"}])
    assert result.get("entries") == 1 and result.get("removed") == []
    assert rows() == {VLADIMIR: "Vladimir"}

    result = client([{"personal_address": VLADIMIR, "label": "Vladimir"},
                     {"personal_address": SECOND, "label": "HKL"}])
    assert result["entries"] == 2 and result["removed"] == []
    assert rows() == {VLADIMIR: "Vladimir", SECOND: "HKL"}

    result = client([{"personal_address": SECOND, "label": "HKL"}])
    assert result["entries"] == 1 and result["removed"] == [VLADIMIR]
    assert rows() == {SECOND: "HKL"}


@pytest.mark.parametrize("entries", [
    [],
    [{"personal_address": VLADIMIR.lower(), "label": "Vladimir"}],
    [{"personal_address": VLADIMIR, "label": ""}],
    [{"personal_address": VLADIMIR, "label": "a"}, {"personal_address": VLADIMIR, "label": "b"}],
    [{"personal_address": VLADIMIR}],
    [{"personal_address": VLADIMIR, "label": "Vladimir", "extra": 1}],
    {"personal_address": VLADIMIR, "label": "Vladimir"},
])
def test_rejected_lists_change_nothing(client, entries):
    client([{"personal_address": VLADIMIR, "label": "Vladimir"}])
    result = client(entries)
    assert result.get("http") == 400, result
    assert rows() == {VLADIMIR: "Vladimir"}


def test_non_operator_rejected(client):
    result = client([{"personal_address": VLADIMIR, "label": "Vladimir"}], key=STRANGER.key)
    assert result.get("http") in (401, 403), result
    assert rows() == {}


def test_unknown_deployment_rejected(client):
    result = client([{"personal_address": VLADIMIR, "label": "Vladimir"}], deployment="satfi-x9")
    assert result.get("http", 0) >= 400, result
    assert rows() == {}
