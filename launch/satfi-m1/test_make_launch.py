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


PERSONAL = {label: Account.from_key(keccak(text="personal " + label)).address
            for label in ("Vladimir", "Custodian 2", "HKL", "Stranger")}
ALLOWLIST = [{"personal_address": PERSONAL[l], "label": l} for l in ("Vladimir", "Custodian 2", "HKL")]


def bindings(*rows):
    """Rows as GET /v1/operator/bindings returns them: no label (it lives in the allowlist)."""
    return {"status": "OK", "deployment": "satfi-m1", "bindings": [
        {"deployment_id": "satfi-m1", "personal_address": PERSONAL[label], "work_address": w, "code": "c" * 64,
         "bound_at": 1, "wsig": "0x", "wsig_message": "m", "siwe_message": "m", "siwe_signature": "0x",
         "allowlisted": allowed}
        for label, w, allowed in rows]}


def run(tmp_path, data, order=("Vladimir", "Custodian 2"), operator=OPERATOR, days=5, allowlist=None):
    b = tmp_path / "b.json"
    b.write_text(json.dumps(data))
    al = tmp_path / "allowlist.json"
    al.write_text(json.dumps(ALLOWLIST if allowlist is None else allowlist))
    out = tmp_path / "launch.json"
    args = ["--params", str(HERE / "invite-params.env"), "--bindings", str(b), "--allowlist", str(al), "--operator", operator,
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
    (bindings(("Vladimir", W1, True), ("Stranger", W2, True)), ("Vladimir", "Custodian 2"), "BINDING_NOT_IN_ALLOWLIST_FILE"),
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


# --- build_invitation.py: adopt the deployed ZK state contract -------------------------

ADOPTION = {"address": "0x5c7446264557b7E7eb279A772d75b3BE1C75a7a9", "tx_hash": "0x" + "ab" * 32}


def built_launch(tmp_path):
    code, result, out = run(tmp_path, bindings(("Vladimir", W1, True), ("Custodian 2", W2, True)))
    assert code == 0, result
    return out


def build_inv(tmp_path, config, adoption, output="inv"):
    zk = tmp_path / "zk-relay.json"
    zk.write_text(json.dumps(adoption))
    p = subprocess.run([sys.executable, str(HERE / "build_invitation.py"), "--config", str(config),
                        "--zk-relay", str(zk), "--output", str(tmp_path / output)], capture_output=True, text=True)
    return p.returncode, p.stdout


def test_invitation_adopts_deployed_state_and_changes_nothing_else(tmp_path):
    config = built_launch(tmp_path)
    code, out = build_inv(tmp_path, config, ADOPTION)
    assert code == 0, out
    adopted = json.loads((tmp_path / "inv" / "invitation.json").read_text())
    assert adopted["zk_relay"] == ADOPTION
    plain = subprocess.run(["frost-signer", "configure", "build", "--config", str(config),
                            "--output", str(tmp_path / "plain")], capture_output=True, text=True)
    assert plain.returncode == 0
    reference = json.loads((tmp_path / "plain" / "invitation.json").read_text())
    assert "zk_relay" not in reference
    strip = lambda d: {k: v for k, v in d.items() if k not in ("sessions", "zk_relay")}  # sessions are random
    assert strip(adopted) == strip(reference)
    inspected = subprocess.run(["frost-signer", "setup", "inspect", "--invite", str(tmp_path / "inv" / "invitation.json")],
                               capture_output=True, text=True)
    assert inspected.returncode == 0 and json.loads(inspected.stdout)["invitation"]["zk_relay"] == ADOPTION


@pytest.mark.parametrize("adoption", [
    {"address": ADOPTION["address"].lower(), "tx_hash": ADOPTION["tx_hash"]},
    {"address": ADOPTION["address"], "tx_hash": "0x" + "AB" * 32},
    {"address": ADOPTION["address"]},
    {"address": "0x" + "0" * 40, "tx_hash": ADOPTION["tx_hash"]},
    dict(ADOPTION, extra=1),
])
def test_bad_adoption_rejected_nothing_written(tmp_path, adoption):
    config = built_launch(tmp_path)
    code, out = build_inv(tmp_path, config, adoption)
    assert code == 2 and "ZK_RELAY_ADOPTION_SCHEMA" in out, out
    assert not (tmp_path / "inv").exists()


@pytest.mark.parametrize("allowlist", [
    [],
    [{"personal_address": PERSONAL["Vladimir"].lower(), "label": "Vladimir"}],
    [{"personal_address": PERSONAL["Vladimir"], "label": ""}],
    [{"personal_address": PERSONAL["Vladimir"], "label": "A"}, {"personal_address": PERSONAL["Custodian 2"], "label": "A"}],
])
def test_bad_allowlist_file_rejected(tmp_path, allowlist):
    code, result, out = run(tmp_path, bindings(("Vladimir", W1, True), ("Custodian 2", W2, True)), allowlist=allowlist)
    assert code == 2 and ("ALLOWLIST_FILE" in result["detail"] or "NOT_CHECKSUMMED:allowlist" in result["detail"]), result
    assert not out.exists()
