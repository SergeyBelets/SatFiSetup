"""tools/satoshifi-run.sh: the real script against a throwaway home with stand-in SDK programs."""
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SECRET_RPC = "https://eth-mainnet.example/v2/SECRET-KEY-123"

FROST = r'''#!PYTHON
import json, os, sys, time
home = os.environ["HOME"]
with open(home + "/calls.jsonl", "a") as f:
    f.write(json.dumps(dict(argv=sys.argv[1:], env={k: v for k, v in os.environ.items()
                                                     if k.startswith("SATOSHIFI_MAX")})) + "\n")
plan = open(home + "/plan").read().split("\n")
step, rest = plan[0], plan[1:]
open(home + "/plan", "w").write("\n".join(rest))
if step == "done":
    print(json.dumps(dict(status="ACTIVE"))); sys.exit(0)
if step == "review":
    print(json.dumps(dict(status="DKG_REVIEW_REQUIRED"))); sys.exit(2)
if step == "crash2":  # the SDK exits 2 for every error, transient ones included
    print(json.dumps(dict(status="ERROR", code="ValueError", message="x"))); sys.exit(2)
if step == "recovery":
    print(json.dumps(dict(status="ERROR", code="PRIOR_TRANSACTION_RECOVERY_REQUIRED"))); sys.exit(2)
if step == "timeout":
    print(json.dumps(dict(status="TIMEOUT", action="dkg"))); sys.exit(2)
if step.startswith("sleep"):
    time.sleep(float(step.split()[1]))
print(json.dumps(dict(status="ERROR", code="ValueError", message="x"))); sys.exit(1)
'''

API = r'''import json, os, sys, time
if sys.argv[1] == "report":
    time.sleep(3600)
with open(os.environ["HOME"] + "/events.jsonl", "a") as f:
    a = sys.argv
    f.write(json.dumps(dict(verdict=a[a.index("--verdict") + 1], reason=a[a.index("--reason") + 1],
                            dedup=a[a.index("--dedup-key") + 1])) + "\n")
'''

SHIM = "import time\ntime.sleep(3600)\n"


@pytest.fixture
def home(tmp_path):
    sdk = tmp_path / "satfi-sdk"
    (sdk / "tools").mkdir(parents=True)
    venv = sdk / "signer-agent" / ".venv" / "bin"
    venv.mkdir(parents=True)
    os.symlink(sys.executable, venv / "python")
    frost = venv / "frost-signer"
    frost.write_text(FROST.replace("PYTHON", sys.executable))
    frost.chmod(0o755)
    shutil.copy(ROOT / "tools" / "satoshifi-run.sh", sdk / "tools" / "satoshifi-run.sh")
    config = json.loads((ROOT / "tools" / "satoshifi-start.json").read_text())
    config.update(supervisor_restart_s=1, supervisor_crash_window_s=600, supervisor_crash_limit=3,
                  supervisor_backoff_s=1, supervisor_review_s=1, supervisor_adopt_poll_s=1)
    (sdk / "tools" / "satoshifi-start.json").write_text(json.dumps(config))
    (sdk / "tools" / "satoshifi_api.py").write_text(API)
    (sdk / "tools" / "btc_rpc_shim.py").write_text(SHIM)
    (sdk / "tools" / "evm_rpc_router.py").write_text(SHIM)
    h = tmp_path / ".satoshifi"
    h.mkdir(mode=0o700)
    (h / "invitation.json").write_text(json.dumps(dict(board=config["board"])))  # the release's board
    (h / "evm-rpc.url").write_text(SECRET_RPC + "\n")
    (h / "report.json").write_text("{}")
    yield tmp_path
    subprocess.run(["pkill", "-f", str(tmp_path)], check=False)


def env(home):
    return dict(os.environ, HOME=str(home))


def run(home, role, timeout=30):
    return subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), role],
                          env=env(home), capture_output=True, text=True, timeout=timeout)


def spawn(home, role):
    return subprocess.Popen(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), role],
                            env=env(home), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def events(home):
    p = home / "events.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def calls(home):
    p = home / "calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def wait_for(predicate, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def alive(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


def test_crash_is_restarted_and_completion_stops_the_supervisor(home):
    (home / "plan").write_text("crash\ndone")
    result = run(home, "dkg")
    assert result.returncode == 0
    assert [e["verdict"] for e in events(home)] == ["DKG_COMPLETE"]  # a single restart is not chat news
    assert "restart after ValueError" in (home / ".satoshifi/run/dkg.log").read_text()
    assert (home / ".satoshifi/run/dkg.complete").exists()
    assert len((home / ".satoshifi/run/dkg.starts").read_text().split()) == 2


def test_child_gets_mainnet_limits_and_the_local_router(home):
    (home / "plan").write_text("done")
    assert run(home, "dkg").returncode == 0
    call = calls(home)[0]
    assert call["env"] == {"SATOSHIFI_MAX_FEE_PER_GAS_WEI": "1000000000",
                           "SATOSHIFI_MAX_PRIORITY_FEE_PER_GAS_WEI": "10000000",
                           "SATOSHIFI_MAX_TX_GAS": "16777216"}
    argv = call["argv"]
    assert argv[:3] == ["flow", "dkg", "--board"]
    assert argv[argv.index("--rpc") + 1] == "http://127.0.0.1:18545"  # the local router, never the key URL
    assert SECRET_RPC not in argv
    assert argv[argv.index("--bitcoin-rpc") + 1] == "http://127.0.0.1:8399"
    board = argv[argv.index("--board") + 1].lower()
    assert argv[argv.index("--directory") + 1] == str(home / ".satoshifi/participants" / board)


def test_sign_role_runs_the_autosigner_with_limits_and_custodian_journal(home):
    shutil.copy(ROOT / "tools" / "satoshifi_autosign.py", home / "satfi-sdk/tools/satoshifi_autosign.py")
    board = json.loads((home / ".satoshifi/invitation.json").read_text())["board"].lower()
    pdir = home / ".satoshifi/participants" / board
    pdir.mkdir(parents=True)
    for role in ("evm_ceremony", "conf_ceremony"):
        (pdir / (role + ".enc")).write_text("x")
    sup = spawn(home, "sign")
    try:
        assert wait_for(lambda: alive(str(home / "satfi-sdk/tools/satoshifi_autosign.py")))
        pid = subprocess.run(["pgrep", "-f", str(home / "satfi-sdk/tools/satoshifi_autosign.py")],
                             capture_output=True, text=True).stdout.split()[0]
        argv = Path("/proc/%s/cmdline" % pid).read_bytes().decode().split("\0")
        environ = Path("/proc/%s/environ" % pid).read_bytes().decode().split("\0")
        assert "SATOSHIFI_MAX_TX_GAS=16777216" in environ
        assert argv[argv.index("--custodian-state") + 1] == str(home / ".satoshifi/custodian.sqlite")
        assert argv[argv.index("--rpc-file") + 1] == str(home / ".satoshifi/run/router.url")
        assert (home / ".satoshifi/run/router.url").read_text() == "http://127.0.0.1:18545\n"
        assert SECRET_RPC not in argv  # the autosigner reads the URL from its file
        assert argv[argv.index("--roles") + 1:argv.index("--roles") + 3] == ["evm_ceremony", "conf_ceremony"]
        assert argv[argv.index("--directory") + 1] == str(pdir)  # one participant directory per board
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)


def test_sign_role_runs_the_minter_on_the_mint_operator(home):
    # A stand-in minter: the real one needs live chains; the test checks what the supervisor starts.
    (home / "satfi-sdk/tools/satoshifi_minter.py").write_text("import time\ntime.sleep(3600)\n")
    (home / ".satoshifi/minter.json").write_text(json.dumps(dict(
        reserve="0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265", from_block=26611742, logs_chunk=1000,
        signing_board="0x4843E466b95E73425919458b378A98ADB053Eb6D", deadline_seconds=518400, unseen_alert_seconds=21600,
        retry_seconds=600)))
    board = json.loads((home / ".satoshifi/invitation.json").read_text())["board"].lower()
    pdir = home / ".satoshifi/participants" / board
    sup = spawn(home, "sign")
    try:
        script = str(home / "satfi-sdk/tools/satoshifi_minter.py")
        assert wait_for(lambda: alive(script))
        assert not alive(str(home / "satfi-sdk/tools/satoshifi_autosign.py"))
        pid = subprocess.run(["pgrep", "-f", script], capture_output=True, text=True).stdout.split()[0]
        argv = Path("/proc/%s/cmdline" % pid).read_bytes().decode().split("\0")
        environ = Path("/proc/%s/environ" % pid).read_bytes().decode().split("\0")
        val = lambda k: argv[argv.index(k) + 1]
        assert "SATOSHIFI_MAX_TX_GAS=16777216" in environ
        assert val("--role") == "btc_ceremony" and val("--state") == str(pdir / "btc_ceremony.enc")
        assert val("--password-file") == str(pdir / "password") and val("--board").lower() == board
        assert val("--signing-board") == "0x4843E466b95E73425919458b378A98ADB053Eb6D" and val("--from-block") == "26611742"
        assert val("--retry-seconds") == "600"
        assert argv[argv.index("--sign-roles") + 1:argv.index("--sign-roles") + 3] == ["evm_ceremony", "conf_ceremony"]
        assert val("--sign-custodian-state") == str(home / ".satoshifi/custodian.sqlite")
        assert val("--event-command") == "event" and val("--rpc-file") == str(home / ".satoshifi/run/router.url")
        assert SECRET_RPC not in argv
        time.sleep(2)
        assert subprocess.run(["pgrep", "-fc", script], capture_output=True, text=True).stdout.strip() == "1"
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)
        subprocess.run(["pkill", "-f", str(home / "satfi-sdk/tools/satoshifi_minter.py")])


def test_rpc_secret_never_reaches_supervisor_logs_or_events(home):
    (home / "plan").write_text("crash\ndone")
    run(home, "dkg")
    for path in (home / ".satoshifi/run").iterdir():
        assert "SECRET-KEY" not in path.read_text(errors="replace")
    assert "SECRET-KEY" not in json.dumps(events(home))


def test_crash_loop_is_reported_once_the_limit_is_reached(home):
    (home / "plan").write_text("crash\ncrash\ncrash\ncrash\ndone")
    assert run(home, "dkg").returncode == 0
    verdicts = [e["verdict"] for e in events(home)]
    assert "RESTARTED" not in verdicts
    assert "CRASH_LOOP" in verdicts and verdicts[-1] == "DKG_COMPLETE"
    loop = next(e for e in events(home) if e["verdict"] == "CRASH_LOOP")
    assert loop["reason"].startswith("dkg: 3 starts in 10 min") and loop["dedup"] == "watchdog:dkg:CRASH_LOOP"


def test_review_required_asks_a_human_instead_of_spinning(home):
    (home / "plan").write_text("review\ndone")
    assert run(home, "dkg").returncode == 0
    assert [e["verdict"] for e in events(home)] == ["NEEDS_HUMAN", "DKG_COMPLETE"]
    assert events(home)[0]["reason"] == "dkg: DKG_REVIEW_REQUIRED"


def test_transient_error_with_exit_2_is_a_restart_not_a_human_call(home):
    (home / "plan").write_text("crash2\ndone")
    assert run(home, "dkg").returncode == 0
    assert [e["verdict"] for e in events(home)] == ["DKG_COMPLETE"]  # no human call, no chat noise


def test_recovery_stop_asks_a_human(home):
    (home / "plan").write_text("recovery\ndone")
    assert run(home, "dkg").returncode == 0
    assert [e["verdict"] for e in events(home)] == ["NEEDS_HUMAN", "DKG_COMPLETE"]


def test_flow_timeout_is_a_plain_restart(home):
    (home / "plan").write_text("timeout\ndone")
    assert run(home, "dkg").returncode == 0
    assert [e["verdict"] for e in events(home)] == ["DKG_COMPLETE"]


def test_running_instance_is_adopted_not_duplicated(home):
    (home / "plan").write_text("done")
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)", "flow", "dkg", "--board",
                                str(home)])
    try:
        sup = spawn(home, "dkg")
        time.sleep(1.5)
        assert calls(home) == []  # nothing started while the earlier instance runs
        assert sup.wait(timeout=20) == 0
        assert len(calls(home)) == 1
        log = (home / ".satoshifi/run/dkg.log").read_text()
        assert "adopted running instance" in log and "adopted instance exited" in log
    finally:
        foreign.kill()


def test_router_role_reads_the_archive_url_from_its_file(home):
    sup = spawn(home, "router")
    try:
        script = str(home / "satfi-sdk/tools/evm_rpc_router.py")
        assert wait_for(lambda: alive(script))
        pid = subprocess.run(["pgrep", "-f", script], capture_output=True, text=True).stdout.split()[0]
        argv = Path("/proc/%s/cmdline" % pid).read_bytes().decode().split("\0")
        assert argv[argv.index("--current") + 1] == "https://ethereum-rpc.publicnode.com"
        assert argv[argv.index("--archive-file") + 1] == str(home / ".satoshifi/evm-rpc.url")
        assert argv[argv.index("--port") + 1] == "18545"
        assert SECRET_RPC not in argv
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)


def test_second_supervisor_exits_and_stopping_leaves_the_child_running(home):
    sup = spawn(home, "shim")
    try:
        assert wait_for(lambda: alive(str(home / "satfi-sdk/tools/btc_rpc_shim.py")))
        second = run(home, "shim")
        assert second.returncode == 0 and "already supervised" in second.stdout
        sup.send_signal(signal.SIGTERM)
        assert sup.wait(timeout=10) == 0
        assert alive(str(home / "satfi-sdk/tools/btc_rpc_shim.py"))
        assert not (home / ".satoshifi/run/shim.lock").exists()
        # A new supervisor adopts the surviving process.
        again = spawn(home, "shim")
        assert wait_for(lambda: "adopted running instance" in
                        (home / ".satoshifi/run/shim.log").read_text())
        again.send_signal(signal.SIGTERM)
        again.wait(timeout=10)
    finally:
        sup.kill()


def test_stale_lock_from_a_dead_supervisor_is_taken_over(home):
    lock = home / ".satoshifi/run/dkg.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text("999999")
    (home / "plan").write_text("done")
    assert run(home, "dkg").returncode == 0


def test_missing_invitation_asks_a_human(home):
    (home / ".satoshifi/invitation.json").unlink()
    sup = spawn(home, "dkg")
    try:
        assert wait_for(lambda: any(e["verdict"] == "NEEDS_HUMAN" for e in events(home)))
        assert calls(home) == []
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)


def unit(home, role, os_name):
    return subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), "unit", role, os_name],
                          env=env(home), capture_output=True, text=True)


@pytest.mark.parametrize("role", ["router", "shim", "report", "dkg", "sign"])
def test_launchd_definition(home, role):
    out = unit(home, role, "Darwin")
    assert out.returncode == 0
    plist = plistlib.loads(out.stdout.encode())
    assert plist["Label"] == "online.btcyield.satoshifi." + role
    assert plist["ProgramArguments"] == ["/bin/bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), role]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["AbandonProcessGroup"] is True  # a reload never kills the ceremony process


@pytest.mark.parametrize("role", ["router", "shim", "report", "dkg", "sign"])
def test_systemd_definition(home, role):
    out = unit(home, role, "Linux")
    assert out.returncode == 0
    text = out.stdout
    assert "ExecStart=/bin/bash %s %s" % (home / "satfi-sdk/tools/satoshifi-run.sh", role) in text
    assert "Restart=on-failure" in text and "KillMode=process" in text
    assert "SECRET" not in text


def test_unknown_role_and_os_are_rejected(home):
    assert unit(home, "miner", "Linux").returncode == 2
    assert unit(home, "dkg", "Windows").returncode == 2
    assert run(home, "bogus").returncode == 2


@pytest.mark.skipif(subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0
                    if shutil.which("systemctl") else False, reason="host has a user service manager")
@pytest.mark.skipif(sys.platform == "darwin", reason="launchd path")
def test_install_without_service_manager_stops_manual_loop_and_supervises(home):
    loop = subprocess.Popen(["bash", "-c", "F=flow; while true; do sleep 1; done; : %s" % home])
    (home / "plan").write_text("sleep 30\ndone")
    out = subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), "install"],
                         env=env(home), capture_output=True, text=True, timeout=30)
    try:
        assert out.returncode == 0, out.stdout + out.stderr
        assert "Ручной цикл перезапуска остановлен" in out.stdout
        assert loop.wait(timeout=5) is not None
        assert "WSL без systemd" in out.stdout
        for role in ("router", "shim", "report", "dkg", "sign"):
            assert wait_for(lambda r=role: alive("%s %s" % (home / "satfi-sdk/tools/satoshifi-run.sh", r)))
        again = subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), "install"],
                               env=env(home), capture_output=True, text=True, timeout=30)
        assert again.stdout.count("надзор уже работает") == 5
        # A newer supervisor script replaces the running supervisors (their children are adopted).
        run_sh = home / "satfi-sdk/tools/satoshifi-run.sh"
        run_sh.write_text(run_sh.read_text() + "\n# upgrade\n")
        third = subprocess.run(["bash", str(run_sh), "install"], env=env(home), capture_output=True, text=True, timeout=60)
        assert third.stdout.count("надзор запущен") == 5, third.stdout
    finally:
        loop.kill()  # the fixture stops every process started under this home


def retire(home):
    return subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), "retire"],
                          env=env(home), capture_output=True, text=True, timeout=60)


def test_retire_is_a_no_op_for_the_same_board(home):
    (home / ".satoshifi/participant").mkdir()
    (home / ".satoshifi/start.done").write_text("bound\nfunded\njoined\n")
    out = retire(home)
    assert out.returncode == 0 and out.stdout == ""
    assert (home / ".satoshifi/invitation.json").exists()
    assert "joined" in (home / ".satoshifi/start.done").read_text()


def test_retire_stops_the_old_enrollment_and_leaves_its_journals_in_place(home):
    h = home / ".satoshifi"
    (h / "invitation.json").write_text(json.dumps(dict(board="0x1111111111111111111111111111111111111111")))
    (h / "participant").mkdir()
    (h / "participant/conf_ceremony.enc").write_text("old")
    (h / "run").mkdir()
    (h / "run/sign-progress.json").write_text("{}")
    (h / "run/dkg.complete").write_text("1")
    (h / "start.done").write_text("identity\nbound\nfunded\njoined\n")
    (h / "identity.json").write_text("key")
    old_dkg = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "flow", "dkg", "--board",
                                "0x1111", str(home)])
    old_sign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "satoshifi_autosign.py",
                                 "--board", "0x1111", str(home)])
    out = retire(home)
    assert out.returncode == 0, out.stdout + out.stderr
    assert old_dkg.wait(timeout=15) is not None and old_sign.wait(timeout=15) is not None
    # The work key's transaction journal points at these journals by absolute path: never moved.
    assert (h / "participant/conf_ceremony.enc").read_text() == "old"
    assert not [p for p in h.iterdir() if p.name.startswith("participant-")]
    assert not (h / "invitation.json").exists()
    assert any(p.name.startswith("invitation-") for p in h.iterdir())
    assert not (h / "run/sign-progress.json").exists() and not (h / "run/dkg.complete").exists()
    assert (h / "start.done").read_text() == "identity\nbound\nfunded\n"
    assert (h / "identity.json").read_text() == "key"  # the work key is never touched
    assert retire(home).stdout == ""  # idempotent: nothing left to retire


def test_stop_rejects_unknown_role(home):
    out = subprocess.run(["bash", str(home / "satfi-sdk/tools/satoshifi-run.sh"), "stop", "miner"],
                         env=env(home), capture_output=True, text=True)
    assert out.returncode == 2


def _argv_of(script):
    pid = subprocess.run(["pgrep", "-f", script], capture_output=True, text=True).stdout.split()[0]
    return Path("/proc/%s/cmdline" % pid).read_bytes().decode().split("\0")


PAYMENTS = dict(escrow="0xD86505597015b858bbC760bA10Ba1cFDCd0721d7", signing_board="0x4843E466b95E73425919458b378A98ADB053Eb6D",
                from_block=26620000, logs_chunk=1000, retry_seconds=120)


def test_sign_role_adds_bitcoin_payment_signing_to_the_autosigner(home):
    (home / "satfi-sdk/tools/satoshifi_autosign.py").write_text("import time\ntime.sleep(3600)\n")
    (home / ".satoshifi/btc-payments.json").write_text(json.dumps(PAYMENTS))
    (home / ".satoshifi/withdrawals.json").write_text(json.dumps(dict(from_id=0)))  # ignored without minter.json
    sup = spawn(home, "sign")
    try:
        script = str(home / "satfi-sdk/tools/satoshifi_autosign.py")
        assert wait_for(lambda: alive(script))
        argv = _argv_of(script)
        val = lambda k: argv[argv.index(k) + 1]
        assert val("--btc-escrow") == PAYMENTS["escrow"] and val("--btc-signing-board") == PAYMENTS["signing_board"]
        assert val("--btc-from-block") == "26620000" and val("--btc-logs-chunk") == "1000"
        assert val("--btc-retry-seconds") == "120" and "--withdrawals" not in argv
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)


def test_sign_role_without_payment_file_has_no_bitcoin_signing(home):
    (home / "satfi-sdk/tools/satoshifi_autosign.py").write_text("import time\ntime.sleep(3600)\n")
    sup = spawn(home, "sign")
    try:
        script = str(home / "satfi-sdk/tools/satoshifi_autosign.py")
        assert wait_for(lambda: alive(script))
        argv = _argv_of(script)
        assert not any(x.startswith("--btc-") for x in argv)
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)


def test_mint_operator_minter_carries_withdrawals_and_bitcoin_signing(home):
    (home / "satfi-sdk/tools/satoshifi_minter.py").write_text("import time\ntime.sleep(3600)\n")
    (home / ".satoshifi/minter.json").write_text(json.dumps(dict(
        reserve="0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265", from_block=26611742, logs_chunk=1000,
        signing_board="0x4843E466b95E73425919458b378A98ADB053Eb6D", deadline_seconds=518400, unseen_alert_seconds=21600,
        retry_seconds=600)))
    (home / ".satoshifi/btc-payments.json").write_text(json.dumps(PAYMENTS))
    (home / ".satoshifi/withdrawals.json").write_text(json.dumps(dict(
        from_id=0, factory="0x05975573f38250c4d97771CbDb3cdf85d761E03e", confederation_id="satfi-m1-conf",
        btc_signers=["1", "2"], session_seconds=172800, payment_deadline_seconds=259200, max_fee_rate=20,
        fee_target_blocks=6)))
    sup = spawn(home, "sign")
    try:
        script = str(home / "satfi-sdk/tools/satoshifi_minter.py")
        assert wait_for(lambda: alive(script))
        argv = _argv_of(script)
        val = lambda k: argv[argv.index(k) + 1]
        assert "--withdrawals" in argv and val("--factory") == "0x05975573f38250c4d97771CbDb3cdf85d761E03e"
        assert val("--confederation-id") == "satfi-m1-conf" and val("--dao-state") == str(home / ".satoshifi/withdrawals.sqlite")
        assert argv[argv.index("--btc-signers") + 1:argv.index("--btc-signers") + 3] == ["1", "2"]
        assert val("--session-seconds") == "172800" and val("--payment-deadline-seconds") == "259200"
        assert val("--max-fee-rate") == "20" and val("--fee-target-blocks") == "6" and val("--withdrawals-from-id") == "0"
        assert val("--btc-escrow") == PAYMENTS["escrow"] and "--btc-signing-board" not in argv  # uses --signing-board
        assert SECRET_RPC not in argv
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)
        subprocess.run(["pkill", "-f", str(home / "satfi-sdk/tools/satoshifi_minter.py")])


def test_mint_admission_from_payment_config_reaches_the_signer(home):
    (home / "satfi-sdk/tools/satoshifi_autosign.py").write_text("import time\ntime.sleep(3600)\n")
    (home / ".satoshifi/btc-payments.json").write_text(json.dumps(dict(PAYMENTS, mint_admission="0xb94b139d7C954D803C0E845842F664019609ed0d")))
    sup = spawn(home, "sign")
    try:
        script = str(home / "satfi-sdk/tools/satoshifi_autosign.py")
        assert wait_for(lambda: alive(script))
        argv = _argv_of(script)
        assert argv[argv.index("--mint-admission") + 1] == "0xb94b139d7C954D803C0E845842F664019609ed0d"
    finally:
        sup.send_signal(signal.SIGTERM)
        sup.wait(timeout=10)
