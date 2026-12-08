"""tools/btc_rpc_shim.py: a hung upstream attempt is cut at --upstream-timeout and retried."""
import importlib.util
import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("btc_rpc_shim", ROOT / "tools" / "btc_rpc_shim.py")
shim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shim)


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def upstream(hang_first, hang_s=5):
    calls = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body["method"])
            if len(calls) <= hang_first:
                time.sleep(hang_s)  # never answers within the shim's timeout
            raw = json.dumps({"result": 979310, "error": None, "id": body["id"]}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                pass
    return serve(Upstream), calls


def ask(port):
    request = urllib.request.Request("http://127.0.0.1:%d" % port, json.dumps(
        {"jsonrpc": "1.0", "id": 7, "method": "getblockcount", "params": []}).encode(),
        {"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


@pytest.fixture
def run_shim(monkeypatch):
    servers = []

    def start(upstream_url, timeout):
        monkeypatch.setattr(shim.Handler, "upstream", upstream_url)
        monkeypatch.setattr(shim.Handler, "timeout", timeout)
        monkeypatch.setattr(shim, "log", lambda *parts: None)
        server = serve(shim.Handler)
        servers.append(server)
        return server.server_address[1]
    yield start
    for server in servers:
        server.shutdown()


def test_a_hung_attempt_is_retried_within_the_client_window(run_shim):
    up, calls = upstream(hang_first=1)
    port = run_shim("http://127.0.0.1:%d" % up.server_address[1], 1)
    started = time.monotonic()
    status, body = ask(port)
    assert status == 200 and body["result"] == 979310 and body["jsonrpc"] == "2.0"
    assert len(calls) == 2
    assert time.monotonic() - started < 5
    up.shutdown()


def test_an_upstream_that_never_answers_fails_visibly(run_shim):
    up, calls = upstream(hang_first=99, hang_s=3)
    port = run_shim("http://127.0.0.1:%d" % up.server_address[1], 1)
    status, body = ask(port)
    assert status == 502 and body == {"error": "upstream failed"}
    assert len(calls) == shim.RETRIES
    up.shutdown()


@pytest.mark.parametrize("argv,message", [
    (["--upstream", "https://x.example", "--port", "1"], None),  # timeout is required
    (["--upstream", "https://x.example", "--upstream-timeout", "0", "--port", "1"], "1..30"),
    (["--upstream", "https://x.example", "--upstream-timeout", "31", "--port", "1"], "1..30"),
    (["--upstream", "http://x.example", "--upstream-timeout", "8", "--port", "1"], "https"),
])
def test_invalid_launch_arguments_are_refused(argv, message, capsys):
    with pytest.raises(SystemExit) as stop:
        shim.main(argv)
    if message is None:
        assert "--upstream-timeout" in capsys.readouterr().err
    else:
        assert message in str(stop.value)


def test_launch_scripts_pass_the_configured_timeout():
    config = json.loads((ROOT / "tools" / "satoshifi-start.json").read_text())
    assert config["bitcoin_upstream_timeout_s"] == 8
    for script in ("satoshifi-run.sh", "satoshifi-start.sh"):
        assert '--upstream-timeout "$(cfg bitcoin_upstream_timeout_s)"' in (ROOT / "tools" / script).read_text()
