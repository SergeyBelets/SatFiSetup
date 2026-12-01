# SPDX-License-Identifier: Apache-2.0
"""make_launch.py: launch.json from invite-params.env + op-bindings, accepted by the real configurator."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from eth_account import Account
from eth_utils import keccak

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import make_launch  # noqa: E402

OPERATOR = "0x46CbF0964BCE33B818BC08e9224bEC1e99e9496A"
W1 = Account.from_key(keccak(text="w1")).address
W2 = Account.from_key(keccak(text="w2")).address
W3 = Account.from_key(keccak(text="w3")).address


def bindings(*rows):
    return {"status": "OK", "deployment": "satfi-m1", "bindings": [
        {"personal_address": "0x" + "1" * 40, "work_address": w, "label": label, "allowlisted": allowed}
        for label, w, allowed in rows]}


def run(tmp_path, data, order=("Vladimir", "Custodian 2"), operator=OPERATOR, days=5):
    b = tmp_path / "b.json"
    b.write_text(json.dumps(data))
    out = tmp_path / "launch.json"
    args = ["--params", str(HERE / "invite-params.env"), "--bindings", str(b), "--operator", operator,
            "--order", *order, "--evm-from-block", "26530000", "--btc-watch-height", "978200",
            "--deadline-days", str(days), "--output", str(out)]
    p = subprocess.run([sys.executable, str(HERE / "make_launch.py"), *args], capture_output=True, text=True)
    return p.returncode, json.loads(p.stdout), out


def test_two_custodians_build_with_real_configurator(tmp_path):
    code, result, out = run(tmp_path, bindings(("Vladimir", W1, True), ("Custodian 2", W2, True)))
    assert code == 0, result
    assert result["participants"] == [OPERATOR, W1, W2]
    assert (result["threshold"], result["custody_threshold"], result["min_custodians"]) == ("3", "2", "2")
    built = subprocess.run(["frost-signer", "configure", "build", "--config", str(out),
                            "--output", str(tmp_path / "launch-v1")], capture_output=True, text=True)
    assert built.returncode == 0, built.stdout[-500:] + built.stderr[-500:]
    invite = json.loads((tmp_path / "launch-v1" / "invitation.json").read_text())
    assert invite["participants"] == [OPERATOR, W1, W2] and invite["operator"] == OPERATOR
    assert invite["chain_id"] == "1" and invite["bitcoin_network"] == "mainnet"
    assert invite["ulr"]["candidate_threshold_wei"] == str(10_000_000 * 10**18)
    assert invite["ulr"]["default_miner_fee_sats"] == "1000"
    assert invite["bitcoin_custody"]["threshold"] == "2" and invite["min_custodians"] == "2"
    assert invite["converter_funding"] == "3000000" and invite["deployment_fee"]["amount"] == "1000000"
    assert (invite["wrap_fee_bps"], invite["unwrap_fee_bps"]) == ("50", "50")
    assert invite["evm_confirmations"] == "12" and invite["bitcoin_confirmations"] == "6"
    assert invite["bitcoin_policy"]["checkpoint_height"] == "975744"


def test_three_custodians_threshold(tmp_path):
    code, result, _ = run(tmp_path, bindings(("Vladimir", W1, True), ("Custodian 2", W2, True), ("HKL", W3, True)),
                          order=("Vladimir", "Custodian 2", "HKL"))
    assert code == 0 and (result["threshold"], result["custody_threshold"]) == ("4", "3")


@pytest.mark.parametrize("data,order,code_part", [
    (bindings(("Vladimir", W1, True)), ("Vladimir", "Custodian 2"), "BINDINGS_ROSTER_MISMATCH"),
    (bindings(("Vladimir", W1, True), ("Custodian 2", W2, False)), ("Vladimir", "Custodian 2"), "BINDINGS_ROSTER_MISMATCH"),
    (bindings(("Vladimir", W1, True), ("Custodian 2", W2, True), ("HKL", W3, True)), ("Vladimir", "Custodian 2"), "extra=['HKL']"),
    (bindings(("Vladimir", W1, True), ("Vladimir", W2, True)), ("Vladimir", "Custodian 2"), "BINDINGS_DUPLICATE_LABEL"),
    (bindings(("Vladimir", W1.lower(), True), ("Custodian 2", W2, True)), ("Vladimir", "Custodian 2"), "ADDRESS_NOT_CHECKSUMMED"),
    (bindings(("Vladimir", W1, True), ("Custodian 2", W1, True)), ("Vladimir", "Custodian 2"), "PARTICIPANTS_NOT_UNIQUE"),
    (bindings(("Vladimir", OPERATOR, True), ("Custodian 2", W2, True)), ("Vladimir", "Custodian 2"), "PARTICIPANTS_NOT_UNIQUE"),
    (bindings(("Vladimir", W1, True)), ("Vladimir",), "ORDER_NEEDS_TWO"),
    ({"status": "OK", "deployment": "satfi-m1", "http": 403}, ("Vladimir", "Custodian 2"), "BINDINGS_RESPONSE"),
])
def test_rejected_inputs_write_nothing(tmp_path, data, order, code_part):
    code, result, out = run(tmp_path, data, order=order)
    assert code == 2 and result["status"] == "ERROR" and code_part in result["detail"], result
    assert not out.exists()


def test_bad_operator_and_deadline(tmp_path):
    data = bindings(("Vladimir", W1, True), ("Custodian 2", W2, True))
    assert run(tmp_path, data, operator=OPERATOR.lower())[1]["status"] == "ERROR"
    assert "DEADLINE_DAYS_RANGE" in run(tmp_path, data, days=0)[1]["detail"]
    assert "DEADLINE_DAYS_RANGE" in run(tmp_path, data, days=31)[1]["detail"]


def test_never_overwrites(tmp_path):
    data = bindings(("Vladimir", W1, True), ("Custodian 2", W2, True))
    (tmp_path / "launch.json").write_text("keep")
    code, result, out = run(tmp_path, data)
    assert code == 2 and result["code"] == "FileExistsError" and out.read_text() == "keep"
