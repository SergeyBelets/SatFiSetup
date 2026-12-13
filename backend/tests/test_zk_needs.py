"""tools/satoshifi_zk_needs.py: deposits and bound withdrawal payments are handed to the local ZK worker once."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("satoshifi_zk_needs", ROOT / "tools" / "satoshifi_zk_needs.py")
zk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zk)

RESERVE = "0x8C277b3E253e70ddd295Fa18AC83a15b3c8Ea265"
ESCROW = "0xD86505597015b858bbC760bA10Ba1cFDCd0721d7"
DEPOSIT = ("deposit:%s:0" % ("5c" * 32), dict(consumer=RESERVE, kind="deposit", txid="5c" * 32, vout="0"))
PAYMENT = ("withdrawal:%s" % ("aa" * 32), dict(consumer=ESCROW, kind="withdrawal", txid="ee" * 32, batch="aa" * 32))


class FakeChain:
    def __init__(self):
        self.block, self.found, self.starts = 1000, [DEPOSIT, PAYMENT], []

    def needs(self, start):
        self.starts.append(start)
        return self.block, [n for n in self.found] if start <= 1000 else []


class FakeSDK:
    def __init__(self, answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, argv):
        assert argv[1:3] == ["zk-worker", "request"]
        self.requests.append(json.loads(Path(argv[argv.index("--request") + 1]).read_text()))
        answer = self.answers.pop(0)
        return (1 if answer.get("status") == "ERROR" else 0), answer


class Clock:
    def __init__(self):
        self.t = 1_800_000_000

    def __call__(self):
        return self.t


def make(tmp_path, answers):
    config = tmp_path / "zk-worker.json"
    config.write_text(json.dumps(dict(evm_rpc="https://rpc/SECRET", evm_confirmations="12")))
    work = tmp_path / "work"
    work.mkdir()
    a = zk.parse(["--config", str(config), "--frost-signer", "frost-signer", "--reserve", RESERVE, "--escrow", ESCROW,
                  "--from-block", "900", "--logs-chunk", "1000", "--progress", str(tmp_path / "progress.json"),
                  "--work-dir", str(work), "--lock", str(tmp_path / "lock"), "--interval", "300", "--retry-seconds", "600"])
    chain, sdk, clock = FakeChain(), FakeSDK(answers), Clock()
    return zk.Watcher(a, chain=chain, cli=sdk, now=clock), chain, sdk, clock, work


def test_each_need_is_requested_until_accepted(tmp_path):
    w, chain, sdk, clock, work = make(tmp_path, [
        dict(status="NEEDS_STATE", service_job_id="j1"),
        dict(status="ERROR", code="BitcoinRPCError"),            # payment not yet known to Core
        dict(status="WAITING_BITCOIN", service_job_id="j2")])
    w.tick()
    assert sdk.requests == [DEPOSIT[1], PAYMENT[1]]
    assert w.data[DEPOSIT[0]]["phase"] == "accepted" and w.data[PAYMENT[0]]["phase"] == "new"
    w.tick()                                       # retry is spaced
    assert len(sdk.requests) == 2
    clock.t += 600
    w.tick()
    assert sdk.requests[-1] == PAYMENT[1] and w.data[PAYMENT[0]]["service_job_id"] == "j2"
    clock.t += 6000
    w.tick()
    assert len(sdk.requests) == 3                  # accepted needs are left to the worker
    assert list(work.iterdir()) == []              # request files are removed
    assert chain.starts == [900, 1001, 1001, 1001]


def test_progress_survives_restart(tmp_path):
    w, chain, sdk, clock, work = make(tmp_path, [dict(status="COMPLETED"), dict(status="NEEDS_STATE")])
    w.tick()
    again = zk.Watcher(w.a, chain=chain, cli=sdk, now=clock)
    again.tick()
    assert len(sdk.requests) == 2 and chain.starts[-1] == 1001


def test_pass_error_is_logged_not_raised(tmp_path, capsys):
    w, chain, sdk, clock, work = make(tmp_path, [])
    chain.needs = lambda start: (_ for _ in ()).throw(ConnectionError("down"))
    w.tick()
    assert '"status": "ERROR"' in capsys.readouterr().out


@pytest.mark.parametrize("flag,value", [("--interval", "1"), ("--retry-seconds", "5"), ("--logs-chunk", "0")])
def test_argument_bounds(tmp_path, flag, value):
    argv = ["--config", "c", "--frost-signer", "f", "--reserve", RESERVE, "--escrow", ESCROW, "--from-block", "1",
            "--logs-chunk", "10", "--progress", "p", "--work-dir", "w", "--lock", "l", "--interval", "300",
            "--retry-seconds", "600"]
    argv[argv.index(flag) + 1] = value
    with pytest.raises(SystemExit):
        zk.parse(argv)


def test_errors_never_print_provider_urls(tmp_path, capsys):
    w, chain, sdk, clock, work = make(tmp_path, [])
    chain.needs = lambda start: (_ for _ in ()).throw(
        RuntimeError("400 Client Error: Bad Request for url: https://eth-mainnet.example/v2/SECRET-KEY"))
    w.tick()
    out = capsys.readouterr().out
    assert "SECRET-KEY" not in out and "<url>" in out


def test_log_rpc_can_differ_from_the_worker_rpc(tmp_path):
    w, chain, sdk, clock, work = make(tmp_path, [])
    assert w.a.evm_rpc is None
    a = zk.parse(["--config", "c", "--frost-signer", "f", "--evm-rpc", "https://public.example", "--reserve", RESERVE,
                  "--escrow", ESCROW, "--from-block", "1", "--logs-chunk", "10", "--progress", "p", "--work-dir", "w",
                  "--lock", "l", "--interval", "300", "--retry-seconds", "600"])
    assert a.evm_rpc == "https://public.example"
