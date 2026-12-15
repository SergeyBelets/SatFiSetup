"""tools/satoshifi_withdrawals.py (operator) and satoshifi_btcsign.py (custodians): S -> BTC automation."""
import argparse
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wd = load("satoshifi_withdrawals")
minter = load("satoshifi_minter")
btcsign = load("satoshifi_btcsign")

P2WPKH = "0014" + "11" * 20
KEY = "ab" * 32


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t


class FakeSDK:
    def __init__(self, answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []

    def __call__(self, argv):
        action = argv[3] if argv[1] == "dao" else argv[2]
        if action in ("btc-propose", "btc-execute"):
            action += " " + argv[argv.index("--operation") + 1]
        self.calls.append((action, argv))
        answer = self.answers[action].pop(0)
        return (1 if answer.get("status") == "ERROR" else 0), answer

    def actions(self):
        return [a for a, _ in self.calls]


class FakeChain:
    def __init__(self):
        self.counter = 1
        self.req = dict(op="00" * 32, processed=False, cancelled=False, prepared=False, key=KEY, escrow_state=1,
                        principal=3400, script=P2WPKH, fee_cap=1000, authorized=False, custodians=False)
        self.final = set()
        self.paid = set()
        self.utxos = [dict(outpoint="cd" * 32 + ":0", sats=3811)]
        self.rate, self.conf, self.min_change = 2, 0, 330

    def snapshot(self):
        return {}

    def count(self, s):
        return self.counter

    def request(self, s, wid):
        return dict(self.req)

    def finalized(self, s, session):
        return session in self.final

    def settled(self, s, batch):
        return batch in self.paid

    def minimum_change(self, s):
        return self.min_change

    def depth(self, s):
        return 6

    def backing(self, s):
        return list(self.utxos)

    def fee_rate(self):
        return self.rate

    def confirmations(self, txid):
        return self.conf


def margs(tmp_path, **over):
    rpc = tmp_path / "rpc"
    rpc.write_text("https://rpc.example/SECRET\n")
    argv = ["--reserve", "0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265", "--from-block", "900", "--logs-chunk", "100",
            "--rpc-file", str(rpc), "--confirmations", "12", "--board", "0xb", "--signing-board", "0xs",
            "--role", "btc_ceremony", "--state", "btc.enc", "--password-file", "pw", "--identity-file", "id.json",
            "--frost-signer", "frost-signer", "--bitcoin-rpc", "http://127.0.0.1:8332", "--bitcoin-cookie", "c",
            "--progress", str(tmp_path / "minter.json"), "--lock", str(tmp_path / "lock"), "--interval", "30",
            "--deadline-seconds", "86400", "--unseen-alert-seconds", "7200", "--retry-seconds", "600",
            "--withdrawals", "--factory", "0xf", "--confederation-id", "satfi-m1-conf", "--dao-state", "dao.sqlite",
            "--btc-signers", "1", "2", "--session-seconds", "172800", "--payment-deadline-seconds", "259200",
            "--max-fee-rate", "20", "--fee-target-blocks", "6"]
    for k, v in over.items():
        argv += ["--" + k.replace("_", "-")] + ([] if v is True else [str(v)])
    return minter.parse(argv)


def make(tmp_path, answers=None, **over):
    chain, sdk, clock = FakeChain(), FakeSDK(answers or {}), Clock()
    m = minter.Minter(margs(tmp_path, **over), chain=FakeDeposits(), cli=sdk, now=clock, withdrawal_chain=chain)
    return m.withdrawals, chain, sdk, clock


class FakeDeposits:
    bitcoin = None

    def snapshot(self):
        return dict(block=1000, depth=6, script="5120" + "81" * 32)

    def events(self, snap, start, end):
        return []


def entry(w, wid=0):
    return w.progress.data["w:%d" % wid]


def val(argv, flag):
    return argv[argv.index(flag) + 1]


# --- input selection and size -----------------------------------------------------------------------
def c(sats, n=0):
    return dict(outpoint="%064x:%d" % (sats, n), sats=sats)


def test_select_exact_and_change_rules():
    assert wd.select_inputs([c(3400)], 3400, 330) == ([c(3400)], 0)
    assert wd.select_inputs([c(3811)], 3400, 330) == ([c(3811)], 411)
    chosen, change = wd.select_inputs([c(3500), c(2000)], 3400, 330)   # 100 sats change is dust: add one more
    assert [i["sats"] for i in chosen] == [3500, 2000] and change == 2100
    with pytest.raises(ValueError, match="BTC_CHANGE_BELOW_MINIMUM"):
        wd.select_inputs([c(3500)], 3400, 330)
    with pytest.raises(ValueError, match="INSUFFICIENT_BITCOIN_INPUTS"):
        wd.select_inputs([c(1000), c(1000)], 3400, 330)
    with pytest.raises(ValueError, match="INSUFFICIENT_BITCOIN_INPUTS"):
        wd.select_inputs([c(10)] * 20, 3400, 330)                       # at most 16 inputs


def test_vsize_by_output_type():
    assert wd.vsize(1, P2WPKH, 0) == 11 + 58 + 31
    assert wd.vsize(2, "5120" + "22" * 32, 411) == 11 + 116 + 43 + 43
    with pytest.raises(ValueError, match="SCRIPT_UNSUPPORTED"):
        wd.vsize(1, "6a00", 0)


# --- operator automaton ----------------------------------------------------------------------------
FULL = {
    "withdrawal-propose": [dict(status="AWAITING_PARTICIPANTS", session="41")],
    "withdrawal-process": [dict(status="VERIFIED")],
    "btc-prepare": [dict(status="BTC_PLAN_PREPARED")],
    "btc-propose reserve": [dict(status="AWAITING_PARTICIPANTS", session="42")],
    "btc-execute reserve": [dict(status="BTC_OPERATION_EXECUTED")],
    "btc-publish-plan": [dict(status="PLAN_PUBLISHED")],
    "btc-propose bind": [dict(status="AWAITING_PARTICIPANTS", session="43")],
    "btc-execute bind": [dict(status="BTC_OPERATION_EXECUTED")],
    "btc-broadcast": [dict(status="ERROR", code="BTC_SIGNATURE_PACKETS_MISSING"), dict(status="BROADCAST", txid="ee" * 32)],
    "btc-settle": [dict(status="AWAITING_ZK_HEADER_MATERIALIZATION"), dict(status="BTC_PAYMENT_SETTLED")],
}


def test_full_withdrawal_in_order(tmp_path):
    w, chain, sdk, clock = make(tmp_path, FULL)
    w.tick()
    assert entry(w)["session"] == "41" and entry(w)["attempt"] == 1
    propose = sdk.calls[0][1]
    assert val(propose, "--withdrawal") == "0" and val(propose, "--id") == "w0-a1" and "--send" in propose
    assert int(val(propose, "--deadline")) == clock.t + 172800 and val(propose, "--board") == "0xb"
    clock.t += 600
    w.tick()                                       # not finalized yet: nothing, next look spaced
    chain.final.add("41")
    w.tick()                                       # spaced: not even looked at
    clock.t += 600
    w.tick()                                       # finalized but custodians not yet: nothing
    assert sdk.actions() == ["withdrawal-propose"]
    chain.req["custodians"] = True
    clock.t += 600
    w.tick()
    process = sdk.calls[-1][1]
    assert val(process, "--session") == "41" and val(process, "--id") == "w0-a1-process"
    assert entry(w)["phase"] == "plan"
    chain.req["prepared"] = True
    w.tick()
    prepare = sdk.calls[-1][1]
    fee = (11 + 58 + 31 + 43) * 2                  # one input, P2WPKH payout, change 411 >= 330
    assert val(prepare, "--input") == "cd" * 32 + ":0" and val(prepare, "--withdrawal") == KEY
    assert val(prepare, "--fee") == val(prepare, "--max-fee") == str(fee) == str(entry(w)["fee"])
    assert prepare[prepare.index("--signers") + 1:] == ["1", "2"]
    assert val(prepare, "--batch") == entry(w)["batch"] and int(val(prepare, "--deadline")) == clock.t + 259200
    assert entry(w)["phase"] == "reserve"
    w.tick()
    assert entry(w)["reserve_session"] == "42"
    clock.t += 600
    w.tick()                                       # reserve session not finalized: nothing
    chain.final.add("42")
    w.tick()
    assert sdk.actions()[-2:] == ["btc-execute reserve", "btc-publish-plan"] and entry(w)["phase"] == "bind"
    w.tick()
    clock.t += 600
    chain.final.add("43")
    w.tick()
    assert entry(w)["phase"] == "broadcast"
    w.tick()                                       # shares missing: waits, spaced
    assert entry(w)["phase"] == "broadcast"
    w.tick()
    assert sdk.actions()[-1] == "btc-broadcast" and len([a for a in sdk.actions() if a == "btc-broadcast"]) == 1
    clock.t += 600
    w.tick()
    assert entry(w)["phase"] == "settle" and entry(w)["txid"] == "ee" * 32
    w.tick()                                       # 0 confirmations: no SDK call
    assert sdk.actions()[-1] == "btc-broadcast"
    chain.conf = 6
    w.tick()
    clock.t += 600
    w.tick()
    assert entry(w)["phase"] == "done"
    batch_args = {val(argv, "--batch") for action, argv in sdk.calls if action.startswith("btc-")}
    assert batch_args == {entry(w)["batch"]}       # one batch id from prepare to settle
    assert all("SECRET" not in " ".join(argv) or val(argv, "--rpc").endswith("SECRET") for _, argv in sdk.calls)


def test_unconfirmed_propose_keeps_its_attempt_id(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [
        dict(status="ERROR", code="TRANSACTION_UNCONFIRMED"), dict(status="AWAITING_PARTICIPANTS", session="7")]})
    w.tick()
    clock.t += 600
    w.tick()
    assert [val(argv, "--id") for _, argv in sdk.calls] == ["w0-a1", "w0-a1"]
    assert entry(w)["session"] == "7" and "proposing" not in entry(w)


def test_expired_session_opens_a_new_attempt(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [
        dict(status="AWAITING_PARTICIPANTS", session="7"), dict(status="AWAITING_PARTICIPANTS", session="8")]})
    w.tick()
    clock.t += 172800
    w.tick()
    assert [val(argv, "--id") for _, argv in sdk.calls] == ["w0-a1", "w0-a2"] and entry(w)["session"] == "8"


def test_rejected_propose_alerts_once_and_retries_spaced(tmp_path, capsys):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [
        dict(status="ERROR", code="ULR_BOARD_OPERATOR_REQUIRED"), dict(status="ERROR", code="ULR_BOARD_OPERATOR_REQUIRED")]})
    w.tick()
    w.tick()                                       # spaced: no second call
    clock.t += 600
    w.tick()
    assert [val(argv, "--id") for _, argv in sdk.calls] == ["w0-a1", "w0-a2"]
    assert capsys.readouterr().out.count('"alert": "NEEDS_HUMAN"') == 1


def test_already_authorized_goes_straight_to_process(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-process": [dict(status="VERIFIED")]})
    chain.req["authorized"] = True
    w.tick()
    assert sdk.actions() == ["withdrawal-process"] and "--session" not in sdk.calls[0][1]


def test_fee_above_request_cap_alerts_without_prepare(tmp_path, capsys):
    w, chain, sdk, clock = make(tmp_path)
    entry_ = dict(phase="plan", id=0)
    w.progress.data.update({"_w_next": 1, "w:0": entry_})
    chain.req.update(prepared=True, fee_cap=100)
    w.tick()
    assert sdk.calls == [] and "BTC_WITHDRAWAL_FEE_CAP" in entry_["alerted"]
    chain.rate = 50
    chain.req["fee_cap"] = 100000
    clock.t += 600
    w.tick()
    assert sdk.calls == [] and "BTC_FEE_RATE_ABOVE_LIMIT" in entry_["alerted"]


def test_dust_change_waits_for_another_deposit(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"btc-prepare": [dict(status="BTC_PLAN_PREPARED")]})
    w.progress.data.update({"_w_next": 1, "w:0": dict(phase="plan", id=0)})
    chain.req.update(prepared=True, principal=3700)  # 111 sats change from the 3811 deposit
    w.tick()
    assert sdk.calls == [] and entry(w)["alerted"] == "BTC_CHANGE_BELOW_MINIMUM"
    chain.utxos.append(dict(outpoint="ef" * 32 + ":1", sats=2000))
    clock.t += 600
    w.tick()
    prepare = sdk.calls[0][1]
    assert [prepare[i + 1] for i, x in enumerate(prepare) if x == "--input"] == ["cd" * 32 + ":0", "ef" * 32 + ":1"]


def test_failed_prepare_forgets_the_batch(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"btc-prepare": [dict(status="ERROR", code="BTC_PLAN_BELOW_MEMPOOL_FEE"),
                                                           dict(status="BTC_PLAN_PREPARED")]})
    w.progress.data.update({"_w_next": 1, "w:0": dict(phase="plan", id=0)})
    chain.req["prepared"] = True
    w.tick()
    first = val(sdk.calls[0][1], "--batch")
    assert "batch" not in entry(w)
    clock.t += 600
    w.tick()
    assert val(sdk.calls[1][1], "--batch") != first and entry(w)["phase"] == "reserve"


def test_closed_request_is_done_and_next_one_starts(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [dict(status="AWAITING_PARTICIPANTS", session="9")]})
    chain.counter = 2
    chain.req["cancelled"] = True
    w.tick()
    assert entry(w, 0)["phase"] == "done" and sdk.calls == []
    chain.req["cancelled"] = False
    w.tick()
    assert val(sdk.calls[0][1], "--withdrawal") == "1"


def test_one_request_at_a_time(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [dict(status="AWAITING_PARTICIPANTS", session="9")]})
    chain.counter = 3
    w.tick()
    clock.t += 600
    w.tick()
    assert [val(argv, "--withdrawal") for _, argv in sdk.calls] == ["0"]
    assert sorted(k for k in w.progress.data if k.startswith("w:")) == ["w:0", "w:1", "w:2"]


def test_expired_batch_alerts_instead_of_proposing(tmp_path):
    w, chain, sdk, clock = make(tmp_path)
    w.progress.data.update({"_w_next": 1, "w:0": dict(phase="bind", id=0, batch="aa" * 32, deadline=clock.t - 1)})
    w.tick()
    assert sdk.calls == [] and entry(w)["alerted"].startswith("BATCH_EXPIRED")


def test_dry_run_hides_rpc(tmp_path, capsys):
    w, chain, sdk, clock = make(tmp_path, dry_run=True)
    w.tick()
    out = capsys.readouterr().out
    assert "withdrawal-propose" in out and "<rpc-file>" in out and "SECRET" not in out and sdk.calls == []


def test_deposit_loop_ignores_withdrawal_entries(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [dict(status="AWAITING_PARTICIPANTS", session="9")]})
    m = minter.Minter(margs(tmp_path), chain=FakeDeposits(), cli=sdk, now=clock, withdrawal_chain=chain)
    m.tick()
    m.tick()
    assert [a for a in sdk.actions()] == ["withdrawal-propose"]


@pytest.mark.parametrize("bad", [dict(session_seconds=60), dict(max_fee_rate=0), dict(btc_signers="0")])
def test_withdrawal_argument_checks(tmp_path, bad):
    with pytest.raises(SystemExit):
        margs(tmp_path, **bad)


def test_withdrawals_need_their_settings(tmp_path):
    rpc = tmp_path / "rpc"
    rpc.write_text("x")
    base = ["--reserve", "0x1", "--from-block", "1", "--logs-chunk", "1", "--rpc-file", str(rpc), "--confirmations", "1",
            "--board", "b", "--signing-board", "s", "--role", "r", "--state", "s", "--password-file", "p",
            "--identity-file", "i", "--frost-signer", "f", "--bitcoin-rpc", "u", "--bitcoin-cookie", "c", "--progress", "p",
            "--lock", "l", "--interval", "1", "--deadline-seconds", "3600", "--unseen-alert-seconds", "1",
            "--retry-seconds", "60"]
    with pytest.raises(SystemExit):
        minter.parse(base + ["--withdrawals"])
    with pytest.raises(SystemExit):
        minter.parse(base + ["--btc-escrow", "0xe", "--btc-from-block", "1", "--btc-logs-chunk", "1",
                             "--btc-retry-seconds", "60"])          # needs the embedded signer


# --- custodian Bitcoin signing ---------------------------------------------------------------------
class BoundChain:
    def __init__(self):
        self.events = [dict(batch="aa" * 32, txid="ee" * 32, block=950)]
        self.paid = set()
        self.scans = []

    def snapshot(self):
        return dict(block=1000)

    def bound(self, snap, start, end):
        self.scans.append((start, end))
        return [e for e in self.events if start <= e["block"] <= end]

    def settled(self, snap, batch):
        return batch in self.paid


def signer(tmp_path, answers, chain=None):
    (tmp_path / "btc_ceremony.enc").write_text("x")
    a = argparse.Namespace(directory=str(tmp_path), board="0xb", identity_file="id.json", frost_signer="frost-signer",
                           bitcoin_rpc="http://127.0.0.1:8332", bitcoin_cookie="c", btc_signing_board="0xs",
                           btc_from_block=900, btc_logs_chunk=100, btc_retry_seconds=120, confirmations=12)
    progress = minter.autosign.Progress(tmp_path / "sign.json")
    sdk, clock, alerts, log = FakeSDK(answers), Clock(), [], []
    s = btcsign.PaymentSigner(a, progress, rpc_url=lambda: "https://rpc/SECRET", cli=sdk,
                              outcome=minter.autosign.outcome, emit=lambda **f: log.append(f),
                              alert=lambda e, k, v, c: alerts.append((k, c)) or e.update(alerted=c),
                              chain=chain or BoundChain(), now=clock)
    return s, sdk, clock, alerts, progress


def test_bound_batch_is_committed_then_signed(tmp_path):
    s, sdk, clock, alerts, progress = signer(tmp_path, {
        "btc-commit": [dict(status="COMMITTED")],
        "btc-sign": [dict(status="ERROR", code="BTC_COMMITMENTS_MISSING"), dict(status="SIGNED")]})
    s.tick()
    assert sdk.actions() == ["btc-commit"] and progress.data["btc:" + "aa" * 32]["phase"] == "sign"
    argv = sdk.calls[0][1]
    assert val(argv, "--batch") == "aa" * 32 and val(argv, "--signing-board") == "0xs"
    assert val(argv, "--role") == "btc_ceremony" and val(argv, "--state").endswith("btc_ceremony.enc")
    s.tick()
    s.tick()                                       # waiting for the other signer: spaced
    assert sdk.actions() == ["btc-commit", "btc-sign"]
    clock.t += 120
    s.tick()
    assert progress.data["btc:" + "aa" * 32]["phase"] == "done" and alerts == []
    assert progress.data["_btc_scanned_to"] == 1000


def test_settled_batch_is_never_signed(tmp_path):
    chain = BoundChain()
    chain.paid.add("aa" * 32)
    s, sdk, clock, alerts, progress = signer(tmp_path, {}, chain)
    s.tick()
    assert sdk.calls == [] and progress.data["btc:" + "aa" * 32]["phase"] == "done"


def test_rejected_commit_alerts_and_is_not_signed(tmp_path):
    s, sdk, clock, alerts, progress = signer(tmp_path, {"btc-commit": [dict(status="ERROR", code="ESCROW_PAYMENT_MISMATCH")]})
    s.tick()
    assert alerts == [("btc:" + "aa" * 32, "btc-commit: ESCROW_PAYMENT_MISMATCH")]
    assert progress.data["btc:" + "aa" * 32]["phase"] == "commit"


def test_scan_resumes_after_last_block(tmp_path):
    s, sdk, clock, alerts, progress = signer(tmp_path, {"btc-commit": [dict(status="COMMITTED")]})
    s.tick()
    s.chain.events = []
    s.tick()
    assert s.chain.scans == [(900, 1000)]          # the second pass has nothing new to scan


def test_autosign_runs_payment_signer_only_when_configured(tmp_path):
    autosign = minter.autosign
    (tmp_path / "evm_ceremony.enc").write_text("x")
    (tmp_path / "btc_ceremony.enc").write_text("x")
    rpc = tmp_path / "rpc"
    rpc.write_text("u")
    base = ["--board", "0xb", "--rpc-file", str(rpc), "--identity-file", "i", "--directory", str(tmp_path),
            "--roles", "evm_ceremony", "--frost-signer", "f", "--bitcoin-rpc", "u", "--bitcoin-cookie", "c",
            "--progress", str(tmp_path / "p.json"), "--confirmations", "12", "--interval", "60", "--value-error-limit", "3"]
    assert autosign.Signer(autosign.parse(base), sessions=lambda *a: []).payments is None
    with pytest.raises(SystemExit):
        autosign.parse(base + ["--btc-escrow", "0xe"])
    a = autosign.parse(base + ["--btc-escrow", "0xe", "--btc-signing-board", "0xs", "--btc-from-block", "1",
                               "--btc-logs-chunk", "100", "--btc-retry-seconds", "120"])
    assert autosign.Signer(a, sessions=lambda *a: []).payments is not None


def test_minter_signs_bitcoin_payments_on_its_own_signing_board(tmp_path):
    a = margs(tmp_path, sign_roles="evm_ceremony", sign_directory=str(tmp_path), sign_progress=str(tmp_path / "s.json"),
              value_error_limit=3, btc_escrow="0xe", btc_from_block=1, btc_logs_chunk=100, btc_retry_seconds=120)
    assert a.btc_signing_board == "0xs"
    (tmp_path / "evm_ceremony.enc").write_text("x")
    (tmp_path / "btc_ceremony.enc").write_text("x")
    signer = minter.signer_for(a)
    assert signer.payments is not None and signer.payments.a.btc_signing_board == "0xs"


def test_stale_relay_holds_bitcoin_steps_but_not_approval(tmp_path):
    w, chain, sdk, clock = make(tmp_path, {"withdrawal-propose": [dict(status="AWAITING_PARTICIPANTS", session="5")],
                                           "btc-prepare": [dict(status="BTC_PLAN_PREPARED")]})
    chain.snapshot = lambda: dict(fresh=False)
    w.tick()
    assert sdk.actions() == ["withdrawal-propose"]               # EVM-only approval does not need the relay
    w.progress.data["w:0"].update(phase="plan")
    chain.req["prepared"] = True
    clock.t += 600
    w.tick()
    assert sdk.actions() == ["withdrawal-propose"]
    chain.snapshot = lambda: dict(fresh=True)
    w.tick()
    assert sdk.actions()[-1] == "btc-prepare"
