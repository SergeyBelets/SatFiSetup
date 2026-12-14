"""tools/satoshifi_api.py report --local-status: one short line from local logs, never URLs or keys."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("satoshifi_api", ROOT / "tools" / "satoshifi_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


def test_status_line_from_local_logs(tmp_path):
    home, sdk = tmp_path / "h", tmp_path / "sdk"
    (sdk / ".git" / "refs" / "heads").mkdir(parents=True)
    home.mkdir()
    (sdk / ".git" / "HEAD").write_text("ref: refs/heads/zk-relay-adopt\n")
    (sdk / ".git" / "refs" / "heads" / "zk-relay-adopt").write_text("dca343fecf366537682cdb7b64f5ebef121b0191\n")
    (home / "sign.log").write_text("\n".join([
        json.dumps(dict(at="2026-12-14T04:00:00+0400", deposit="5c:0", step="btc-mint-execute",
                        status="AWAITING_PARTICIPANTS", session="77")),
        json.dumps(dict(at="2026-12-14T04:01:00+0400", step="loop", status="OK")), "noise"]) + "\n")
    (home / "evm_rpc_router.log").write_text(json.dumps(dict(status="ARCHIVE_USAGE", credits=1122000, budget=5000000,
                                                             refused=0, calls={"eth_call": 9})) + "\n")
    (home / "apply.log").write_text("2026-12-14T04:05:00+0400 v=dca343f APPLIED\n")
    line = api.local_status(str(home), str(sdk))
    assert line.startswith("v=dca343f | sign=")
    assert "status:AWAITING_PARTICIPANTS" in line and "deposit:5c:0" in line and '"loop"' not in line
    assert "infura=1122000/5000000 refused=0" in line and line.endswith("v=dca343f APPLIED")
    assert len(line) <= 500


def test_status_line_with_nothing_local(tmp_path):
    assert api.local_status(str(tmp_path), str(tmp_path)) == "v=?"


def test_status_line_is_capped(tmp_path):
    (tmp_path / "apply.log").write_text("x" * 5000 + "\n")
    (tmp_path / "sign.log").write_text(json.dumps(dict(step="s" * 300, status="t" * 300, code="u" * 300)) + "\n")
    assert len(api.local_status(str(tmp_path), str(tmp_path))) <= 500


def test_status_line_shows_rpc_errors(tmp_path):
    (tmp_path / "evm_rpc_router.log").write_text(json.dumps(dict(
        status="ARCHIVE_USAGE", credits=10, budget=5000000, refused=0, calls={},
        errors={"archive:HTTP429:eth_call": 3, "current:HTTP403:eth_getCode": 2},
        last_error=dict(key="current:HTTP403:eth_getCode"))) + "\n")
    line = api.local_status(str(tmp_path), str(tmp_path))
    assert "rpc_errors=5 last=current:HTTP403:eth_getCode" in line
