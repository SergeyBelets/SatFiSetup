"""tools/satoshifi_minter.py: deposit discovery, waiting rules, fixed deadline, execute retries, alerts."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("satoshifi_minter", ROOT / "tools" / "satoshifi_minter.py")
minter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(minter)

SCRIPT = "5120" + "81" * 32
TXID = "ab" * 31 + "cd"
RCPT = "0x200e2E1cEFD40708a43Fa4ec88D6C9c3FcBEBc58"


class FakeChain:
    def __init__(self):
        self.block, self.depth = 1000, 6
        self.quotes = [dict(txid=TXID, vout=0, recipient=RCPT, satoshis=2000, block=990)]
        self.outputs = {}          # (txid, vout) -> (confirmations, script, sats)
        self.issued = set()
        self.scans = []

    def snapshot(self):
        return dict(block=self.block, depth=self.depth, script=SCRIPT)

    def events(self, snap, start, end):
        self.scans.append((start, end))
        return [q for q in self.quotes if start <= q["block"] <= end]

    def consumed(self, snap, txid, vout):
        return (txid, vout) in self.issued

    def txout(self, txid, vout):
        return self.outputs.get((txid, vout))


class FakeSDK:
    def __init__(self, answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []

    def __call__(self, argv):
        action = argv[2]
        self.calls.append(argv)
        answer = self.answers[action].pop(0)
        return (1 if answer.get("status") == "ERROR" else 0), answer


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t


def args(tmp_path, **over):
    rpc = tmp_path / "rpc"
    rpc.write_text("https://rpc.example/SECRET\n")
    argv = ["--reserve", "0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265", "--from-block", "900", "--logs-chunk", "100",
            "--rpc-file", str(rpc), "--confirmations", "12", "--board", "0xb", "--signing-board", "0xs",
            "--role", "btc_ceremony", "--state", "btc.enc", "--password-file", "pw", "--identity-file", "id.json",
            "--frost-signer", "frost-signer", "--bitcoin-rpc", "http://127.0.0.1:8332", "--bitcoin-cookie", "c",
            "--progress", str(tmp_path / "minter.json"), "--lock", str(tmp_path / "lock"), "--interval", "30",
            "--deadline-seconds", "86400", "--unseen-alert-seconds", "7200", "--retry-seconds", "600"]
    for k, v in over.items():
        argv += ["--" + k.replace("_", "-")] + ([] if v is True else [str(v)])
    return minter.parse(argv)


def make(tmp_path, answers=None, **over):
    chain, sdk, clock = FakeChain(), FakeSDK(answers or {}), Clock()
    m = minter.Minter(args(tmp_path, **over), chain=chain, cli=sdk, now=clock)
    return m, chain, sdk, clock


def entry(m):
    return m.progress.data["%s:0" % TXID]


def test_waits_for_depth_then_proposes_with_saved_deadline(tmp_path):
    m, chain, sdk, clock = make(tmp_path, {"btc-mint-propose": [{"status": "AWAITING_PARTICIPANTS", "session": 77}]})
    m.tick()
    assert entry(m)["phase"] == "wait" and sdk.calls == []                 # not seen on Bitcoin yet
    chain.outputs[(TXID, 0)] = (5, SCRIPT, 2000)
    m.tick()
    assert entry(m)["phase"] == "wait" and sdk.calls == []                 # 5 of 6 confirmations
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    m.tick()
    e = entry(m)
    assert e["phase"] == "execute" and e["session"] == 77 and e["deadline"] == clock.t + 86400
    argv = sdk.calls[0]
    assert argv[argv.index("--amount") + 1] == str(2000 * 10**10)
    assert argv[argv.index("--txid") + 1] == TXID and argv[argv.index("--deadline") + 1] == str(e["deadline"])
    saved = json.loads(Path(m.a.progress).read_text())
    assert saved["%s:0" % TXID]["deadline"] == e["deadline"] and saved["_scanned_to"] == 1000


def test_execute_waits_then_finishes_and_repeats_same_deadline(tmp_path):
    m, chain, sdk, clock = make(tmp_path, {
        "btc-mint-propose": [{"status": "AWAITING_PARTICIPANTS", "session": 5}],
        "btc-mint-execute": [{"status": "ERROR", "code": "BTC_MINT_AUTHORIZATION_NOT_APPROVED"},
                             {"status": "ERROR", "code": "BTC_MINT_PROOF_OR_ALLOCATION"},
                             {"status": "BTC_FUNDING_EXECUTED", "session": 5}]})
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    m.tick()                                   # propose
    deadline = entry(m)["deadline"]
    for _ in range(3):                         # two waits, then executed; each attempt spaced by --retry-seconds
        m.tick()
        assert len(sdk.calls) == 1 + _          # nothing before the pause is over
        clock.t += 600
        m.tick()
    assert entry(m)["phase"] == "done" and "alerted" not in entry(m)
    assert all(a[a.index("--deadline") + 1] == str(deadline) for a in sdk.calls)
    clock.t += 600
    m.tick()
    assert len(sdk.calls) == 4                 # nothing more once done


def test_consumed_deposit_closes_without_sdk(tmp_path):
    m, chain, sdk, _ = make(tmp_path)
    chain.issued.add((TXID, 0))
    m.tick()
    assert entry(m)["phase"] == "done" and sdk.calls == []


def test_mismatching_output_alerts_once_and_never_proposes(tmp_path, capsys):
    m, chain, sdk, _ = make(tmp_path)
    chain.outputs[(TXID, 0)] = (9, SCRIPT, 1999)
    m.tick(); m.tick()
    assert sdk.calls == [] and entry(m)["alerted"] == "BTC_DEPOSIT_OUTPUT_MISMATCH"
    assert capsys.readouterr().out.count("BTC_DEPOSIT_OUTPUT_MISMATCH") == 1


def test_unseen_deposit_alerts_after_timeout(tmp_path):
    m, chain, sdk, clock = make(tmp_path)
    m.tick()
    assert "alerted" not in entry(m)
    clock.t += 7201
    m.tick()
    assert entry(m)["alerted"] == "BTC_DEPOSIT_NOT_SEEN" and entry(m)["phase"] == "wait"


def test_rejected_propose_alerts_and_retries(tmp_path):
    m, chain, sdk, clock = make(tmp_path, {"btc-mint-propose": [{"status": "ERROR", "code": "BTC_MINT_DEPOSIT_COMMITMENT"},
                                                            {"status": "ERROR", "code": "EVM_RPC_BEHIND"},
                                                            {"status": "AWAITING_PARTICIPANTS", "session": 9}]})
    chain.outputs[(TXID, 0)] = (7, SCRIPT, 2000)
    m.tick()
    assert entry(m)["alerted"] == "propose: BTC_MINT_DEPOSIT_COMMITMENT" and entry(m)["phase"] == "propose"
    m.tick()
    assert len(sdk.calls) == 1                 # spaced: no second attempt within --retry-seconds
    clock.t += 600
    m.tick()                                   # EVM_RPC_BEHIND is a pending code: retried on the next pass
    assert entry(m)["phase"] == "propose" and len(sdk.calls) == 2
    m.tick()
    assert entry(m)["phase"] == "execute" and "alerted" not in entry(m)


def test_deadline_passed_stops_execute(tmp_path):
    m, chain, sdk, clock = make(tmp_path, {"btc-mint-propose": [{"status": "AWAITING_PARTICIPANTS", "session": 1}]})
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    m.tick()
    clock.t += 86401
    m.tick()
    assert entry(m)["alerted"] == "MINT_DEADLINE_PASSED" and len(sdk.calls) == 1


def test_scanning_resumes_after_last_block(tmp_path):
    m, chain, _, _ = make(tmp_path)
    m.tick()
    chain.block = 1010
    chain.quotes.append(dict(txid="ef" * 32, vout=2, recipient=RCPT, satoshis=5000, block=1005))
    m2 = minter.Minter(m.a, chain=chain, cli=FakeSDK({}), now=Clock())     # restart from the saved file
    m2.tick()
    assert chain.scans == [(900, 1000), (1001, 1010)]
    assert m2.progress.data["%s:2" % ("ef" * 32)]["satoshis"] == 5000


def test_dry_run_prints_commands_without_rpc_secret(tmp_path, capsys):
    m, chain, sdk, _ = make(tmp_path, dry_run=True)
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    m.tick()
    out = capsys.readouterr().out
    assert "btc-mint-propose" in out and "SECRET" not in out and sdk.calls == []
    assert entry(m)["phase"] == "propose"


def test_pass_error_is_logged_not_raised(tmp_path, capsys):
    m, chain, _, _ = make(tmp_path)
    chain.snapshot = lambda: (_ for _ in ()).throw(ConnectionError("rpc down"))
    m.tick()
    assert '"status": "ERROR"' in capsys.readouterr().out


@pytest.mark.parametrize("bad", [{"deadline_seconds": 600}, {"deadline_seconds": 700000}, {"sign_roles": "conf_ceremony"},
                                 {"retry_seconds": 30}, {"retry_seconds": 7200},
                                 {"api": "api.py", "event_config": "report.json"}])
def test_argument_checks(tmp_path, bad):
    with pytest.raises(SystemExit):
        args(tmp_path, **bad)


def test_custodian_signer_mode(tmp_path):
    a = args(tmp_path, sign_roles="evm_ceremony", sign_directory=str(tmp_path), sign_progress=str(tmp_path / "s.json"),
             value_error_limit=10, sign_custodian_state=str(tmp_path / "custodian.sqlite"),
             api="api.py", event_config="report.json", event_command="event")
    seen = {}
    real = minter.autosign.Signer
    minter.autosign.Signer = lambda ns: seen.setdefault("ns", ns)
    try:
        minter.signer_for(a)
    finally:
        minter.autosign.Signer = real
    ns = seen["ns"]
    assert ns.custodian_state.endswith("custodian.sqlite") and ns.event_command == "event" and ns.roles == ["evm_ceremony"]


def test_alert_uses_event_command(tmp_path, monkeypatch):
    calls = []
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv))
    m, chain, _, _ = make(tmp_path, api="api.py", event_config="report.json", event_command="event")
    chain.outputs[(TXID, 0)] = (9, SCRIPT, 1)
    m.tick()
    assert calls and calls[0][2] == "event" and "--kind" in calls[0]


def test_header_not_ready_waits_quietly_and_spaced(tmp_path, capsys):
    m, chain, sdk, clock = make(tmp_path, {"btc-mint-propose": [{"status": "ERROR", "code": "BTC_MINT_PROOF_OR_ALLOCATION"}] * 3})
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    for _ in range(10):
        m.tick()
    assert len(sdk.calls) == 1 and "alerted" not in entry(m)
    clock.t += 599
    m.tick()
    assert len(sdk.calls) == 1
    clock.t += 1
    m.tick()
    assert len(sdk.calls) == 2 and "NEEDS_HUMAN" not in capsys.readouterr().out


def test_failed_alert_is_logged(tmp_path, monkeypatch, capsys):
    import subprocess
    class R: returncode, stdout, stderr = 3, "", "boom"
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: R())
    m, chain, _, _ = make(tmp_path, api="api.py", event_config="report.json", event_command="event")
    chain.outputs[(TXID, 0)] = (9, SCRIPT, 1)
    m.tick()
    assert "EVENT_NOT_SENT" in capsys.readouterr().out


def test_stale_relay_spends_no_sdk_attempts(tmp_path):
    m, chain, sdk, clock = make(tmp_path, {"btc-mint-propose": [{"status": "AWAITING_PARTICIPANTS", "session": 9}],
                                           "btc-mint-execute": [{"status": "BTC_FUNDING_EXECUTED"}]})
    chain.outputs[(TXID, 0)] = (6, SCRIPT, 2000)
    fresh = [False]
    plain = chain.snapshot
    chain.snapshot = lambda: dict(plain(), fresh=fresh[0])
    for _ in range(3):
        m.tick()
        clock.t += 600
    assert sdk.calls == [] and entry(m)["phase"] == "propose"    # matured, but nothing runs while stale
    fresh[0] = True
    m.tick()
    assert [a[2] for a in sdk.calls] == ["btc-mint-propose"]
    fresh[0] = False
    clock.t += 600
    m.tick()
    assert len(sdk.calls) == 1                                   # execute waits for freshness too
    fresh[0] = True
    m.tick()
    assert entry(m)["phase"] == "done"
