"""tools/satoshifi_autosign.py: signing decisions, sequencing and persistence."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("satoshifi_autosign", ROOT / "tools" / "satoshifi_autosign.py")
autosign = importlib.util.module_from_spec(spec)
spec.loader.exec_module(autosign)

RPC = "https://eth-mainnet.example/v2/SECRET"
OP = "0x" + "ab" * 32


def intent(role="conf_ceremony", op=OP):
    return dict(role=role, operation_hash=op, artifact="ConfederationPoolV2", target="0x" + "11" * 20)


class Chain:
    """Scripted SDK: each command pops the next answer queued for (step, session)."""

    def __init__(self, sessions, answers):
        self.sessions = sessions
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []

    def read(self, rpc, board, confirmations):
        assert rpc == RPC and confirmations == 12
        return self.sessions

    def cli(self, argv):
        step = "sign" if argv[1:3] == ["dkg", "sign-evm"] else "approve"
        session = int(argv[argv.index("--session") + 1])
        self.calls.append((step, session, argv))
        answer = self.answers[(step, session)].pop(0)
        return (0 if answer.get("status") != "ERROR" else 1), answer


@pytest.fixture
def setup(tmp_path):
    part = tmp_path / "participant"
    part.mkdir()
    (part / "conf_ceremony.enc").write_text("x")
    (part / "evm_ceremony.enc").write_text("x")
    (part / "password").write_text("p")
    (tmp_path / "rpc.url").write_text(RPC + "\n")
    events = tmp_path / "events.jsonl"
    api = tmp_path / "api.py"
    api.write_text("import json,sys\nopen(%r,'a').write(json.dumps(sys.argv[1:])+'\\n')\n" % str(events))
    (tmp_path / "report.json").write_text("{}")

    def make(chain, *extra, custodian=True, roles=("evm_ceremony", "conf_ceremony")):
        argv = ["--board", "0x" + "e7" * 20, "--rpc-file", str(tmp_path / "rpc.url"),
                "--identity-file", str(tmp_path / "id.json"), "--directory", str(part), "--roles", *roles,
                "--frost-signer", "/sdk/frost-signer", "--bitcoin-rpc", "http://127.0.0.1:8399",
                "--bitcoin-cookie", str(tmp_path / "cookie"), "--progress", str(tmp_path / "progress.json"),
                "--confirmations", "12", "--interval", "1", "--value-error-limit", "3",
                "--api", str(api), "--event-config", str(tmp_path / "report.json"), *extra]
        if custodian:
            argv += ["--custodian-state", str(tmp_path / "custodian.sqlite")]
        return autosign.Signer(autosign.parse(argv), sessions=chain.read, cli=chain.cli)

    def sent():
        return [json.loads(x) for x in events.read_text().splitlines()] if events.exists() else []

    return make, sent, tmp_path


def progress(tmp_path):
    return json.loads((tmp_path / "progress.json").read_text())


def test_session_is_signed_until_finalized_then_custodian_approves(setup):
    make, sent, tmp = setup
    chain = Chain([(7, intent())], {
        ("sign", 7): [dict(status="committed"), dict(status="signed"), dict(status="finalized")],
        ("approve", 7): [dict(status="AWAITING_FROST_FINALIZATION"), dict(status="CUSTODIAN_APPROVED")],
    })
    s = make(chain)
    for _ in range(4):
        s.tick()
    assert [c[0] for c in chain.calls] == ["sign", "sign", "sign", "approve", "approve"]
    assert progress(tmp)["7"]["phase"] == "done"
    s.tick()
    assert len(chain.calls) == 5  # closed sessions are never touched again
    assert sent() == []


def test_sign_command_carries_role_state_and_bitcoin_args(setup):
    make, _, tmp = setup
    chain = Chain([(9, intent("evm_ceremony"))], {("sign", 9): [dict(status="committed")]})
    make(chain).tick()
    argv = chain.calls[0][2]
    assert argv[:3] == ["/sdk/frost-signer", "dkg", "sign-evm"]
    assert argv[argv.index("--role") + 1] == "evm_ceremony"
    assert argv[argv.index("--state") + 1] == str(tmp / "participant/evm_ceremony.enc")
    assert argv[argv.index("--password-file") + 1] == str(tmp / "participant/password")
    assert argv[argv.index("--rpc") + 1] == RPC
    assert argv[argv.index("--bitcoin-rpc") + 1] == "http://127.0.0.1:8399"


def test_rejected_intent_is_not_retried_into_a_signature_and_alerts_once(setup):
    make, sent, tmp = setup
    chain = Chain([(5, intent())], {("sign", 5): [dict(status="ERROR", code="POLICY_TARGET_TYPE")] * 3})
    s = make(chain)
    for _ in range(3):
        s.tick()
    alerts = sent()
    assert len(alerts) == 1
    argv = alerts[0]
    assert argv[0] == "event" and argv[argv.index("--verdict") + 1] == "NEEDS_HUMAN"
    assert argv[argv.index("--reason") + 1] == "session 5: POLICY_TARGET_TYPE"
    assert progress(tmp)["5"]["phase"] == "sign"  # still open: a person decides


def test_sessions_are_processed_strictly_one_after_another(setup):
    make, _, _ = setup
    chain = Chain([(1, intent()), (2, intent()), (3, intent())], {
        ("sign", 1): [dict(status="finalized")], ("approve", 1): [dict(status="ALREADY_EXECUTED")],
        ("sign", 2): [dict(status="committed")],
        ("sign", 3): [dict(status="committed")],
    })
    make(chain).tick()
    assert [(c[0], c[1]) for c in chain.calls] == [("sign", 1), ("approve", 1), ("sign", 2), ("sign", 3)]


def test_role_not_listed_is_closed_without_commands_even_with_a_state_file(setup):
    make, _, tmp = setup
    chain = Chain([(4, intent("conf_ceremony"))], {})
    make(chain, roles=("evm_ceremony",)).tick()  # the operator: conf state exists, but it is not a member
    assert chain.calls == []
    assert progress(tmp)["4"] == {"phase": "done", "note": "not a participant of conf_ceremony"}


def test_listed_role_without_state_refuses_to_start(setup):
    make, _, tmp = setup
    (tmp / "participant/evm_ceremony.enc").unlink()
    with pytest.raises(SystemExit, match="AUTOSIGN_ROLE_STATE_MISSING evm_ceremony"):
        make(Chain([], {}))


def test_operator_mode_skips_custodian_approval(setup):
    make, _, tmp = setup
    chain = Chain([(8, intent("evm_ceremony"))], {("sign", 8): [dict(status="finalized")]})
    make(chain, custodian=False).tick()
    assert [c[0] for c in chain.calls] == ["sign"]
    assert progress(tmp)["8"]["phase"] == "done"


def test_target_without_custodian_approval_is_closed(setup):
    make, _, tmp = setup
    chain = Chain([(6, intent())], {("sign", 6): [dict(status="ALREADY_EXECUTED")],
                                    ("approve", 6): [dict(status="ERROR", code="CUSTODIAN_TARGET_UNSUPPORTED")]})
    make(chain).tick()
    assert progress(tmp)["6"]["phase"] == "done"


def test_pending_and_transient_results_keep_the_session_open_without_alerts(setup):
    make, sent, tmp = setup
    chain = Chain([(3, intent())], {("sign", 3): [
        dict(status="ERROR", code="EVM_CONFIRMATIONS_PENDING"), dict(status="TRANSACTION_PENDING"),
        dict(status="waiting", detail="message hash is not bound"), dict(status="ERROR", code="ValueError"),
        dict(status="finalized")], ("approve", 3): [dict(status="CUSTODIAN_APPROVED")]})
    s = make(chain)
    for _ in range(5):
        s.tick()
    assert sent() == [] and progress(tmp)["3"]["phase"] == "done"


def test_persistent_value_errors_alert(setup):
    make, sent, _ = setup
    chain = Chain([(2, intent())], {("sign", 2): [dict(status="ERROR", code="ValueError")] * 3})
    s = make(chain)
    for _ in range(3):
        s.tick()
    assert [a[a.index("--reason") + 1] for a in sent()] == ["session 2: ValueError x3"]


def test_expired_session_is_closed_and_reported(setup):
    make, sent, tmp = setup
    chain = Chain([(11, intent())], {("sign", 11): [dict(status="blocked", detail="session is not open")]})
    make(chain).tick()
    assert progress(tmp)["11"]["phase"] == "done"
    assert sent()[0][sent()[0].index("--reason") + 1] == "session 11: SESSION_NOT_OPEN"


def test_skipped_session_is_closed(setup):
    make, _, tmp = setup
    chain = Chain([(12, intent())], {("sign", 12): [
        dict(status="skipped", detail="configured EVM sender is not a participant")]})
    make(chain).tick()
    assert progress(tmp)["12"] == {"phase": "done", "note": "configured EVM sender is not a participant"}


def test_progress_survives_a_restart(setup):
    make, _, _ = setup
    chain = Chain([(1, intent())], {("sign", 1): [dict(status="finalized")],
                                    ("approve", 1): [dict(status="CUSTODIAN_APPROVED")]})
    make(chain).tick()
    again = Chain([(1, intent())], {})
    make(again).tick()
    assert again.calls == []


def test_board_read_failure_is_logged_not_fatal(setup, capsys):
    make, _, _ = setup

    class Broken(Chain):
        def read(self, *a):
            raise ConnectionError("down")
    make(Broken([], {})).tick()
    assert '"code": "ConnectionError"' in capsys.readouterr().out


def test_rpc_url_never_printed(setup, capsys):
    make, sent, _ = setup
    chain = Chain([(5, intent())], {("sign", 5): [dict(status="ERROR", code="POLICY_MISMATCH")]})
    make(chain).tick()
    assert "SECRET" not in capsys.readouterr().out
    assert "SECRET" not in json.dumps(sent())


def test_run_cli_parses_indented_and_single_line_output(tmp_path):
    script = tmp_path / "s.py"
    script.write_text("import json,sys\nprint('noise')\nprint(json.dumps(dict(status='committed')))\n")
    assert autosign.run_cli(["python3", str(script)]) == (0, {"status": "committed"})
    script.write_text("import json\nprint(json.dumps(dict(status='CUSTODIAN_APPROVED'), indent=2))\n")
    assert autosign.run_cli(["python3", str(script)])[1] == {"status": "CUSTODIAN_APPROVED"}
    script.write_text("print('garbage')\n")
    assert autosign.run_cli(["python3", str(script)])[1]["code"] == "UNPARSEABLE_OUTPUT"


ADMISSION = "0xb94b139d7C954D803C0E845842F664019609ed0d"


def mint_signer(setup, chain, reader):
    make, sent, tmp = setup
    s = make(chain, "--mint-admission", ADMISSION)
    s.mint_reader = reader
    return s


def test_open_mint_session_is_signed_with_conf_key_until_finalized(setup):
    _, sent, tmp = setup
    chain = Chain([], {("sign", 20): [dict(status="committed"), dict(status="signed"), dict(status="finalized")]})
    state = dict(session=20, fresh=True)
    s = mint_signer(setup, chain, lambda rpc, admission: (state["session"], state["fresh"]))
    for _ in range(4):
        s.tick()
    assert [c[1] for c in chain.calls] == [20, 20, 20]             # no custodian approval for mint sessions
    argv = chain.calls[0][2]
    assert argv[argv.index("--mint-admission") + 1] == ADMISSION
    assert argv[argv.index("--role") + 1] == "conf_ceremony"
    assert argv[argv.index("--state") + 1].endswith("conf_ceremony.enc")
    assert progress(tmp)["mint:20"]["phase"] == "done" and sent() == []


def test_mint_session_waits_for_a_fresh_relay_and_ignores_empty_slots(setup):
    chain = Chain([], {("sign", 21): [dict(status="committed")]})
    state = dict(session=0, fresh=True)
    s = mint_signer(setup, chain, lambda rpc, admission: (state["session"], state["fresh"]))
    s.tick()
    state.update(session=21, fresh=False)
    s.tick()
    assert chain.calls == []
    state["fresh"] = True
    s.tick()
    assert [c[1] for c in chain.calls] == [21]


def test_mint_signing_is_off_without_the_flag_or_the_conf_key(setup):
    make, _, tmp = setup
    called = []
    s = make(Chain([], {}))
    s.mint_reader = lambda *a: called.append(1) or (20, True)
    s.tick()
    s2 = make(Chain([], {}), "--mint-admission", ADMISSION, roles=("evm_ceremony",))
    s2.mint_reader = lambda *a: called.append(1) or (20, True)
    s2.tick()
    assert called == []


def test_mint_read_failure_is_logged_not_raised(setup, capsys):
    def boom(*a):
        raise ConnectionError("down")
    s = mint_signer(setup, Chain([], {}), boom)
    s.tick()
    assert '"step": "mint-read"' in capsys.readouterr().out
