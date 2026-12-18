import importlib.util
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "roles/prov-tools/files"))
    if "connexion" not in sys.modules and importlib.util.find_spec("connexion") is None:
        monkeypatch.setitem(sys.modules, "connexion", types.ModuleType("connexion"))
    path = ROOT / "roles/prov-tools/files/task_executer/controllers/task_controller.py"
    spec = importlib.util.spec_from_file_location("prov_logging_controller", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("playbook_fails", [False, True])
def test_task_logs_reuse_connection_in_order_and_close(controller, monkeypatch, playbook_fails):
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.client_address[1], body))
            self.send_response(500 if body["code"] == "8217" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    original_logger = controller.IDMLogger
    original_close = requests.Session.close
    closed = []

    def make_logger(*args):
        return original_logger(*args, baseurl=f"http://127.0.0.1:{server.server_port}/log")

    def close(session):
        closed.append(session)
        original_close(session)

    def run_playbook(executer, _):
        if playbook_fails:
            raise RuntimeError("playbook failed")
        executer.idm_logger.send_result({
            "plays": [{
                "play": {"name": "connection"},
                "tasks": [{
                    "task": {"name": "Update target"},
                    "hosts": {"target0": {}, "target1": {}},
                }],
            }],
        })

    monkeypatch.setattr(controller, "IDMLogger", make_logger)
    monkeypatch.setattr(controller.AnsibleExecuter, "run_playbook", run_playbook)
    monkeypatch.setattr(requests.Session, "close", close)
    req = SimpleNamespace(
        task_operation=SimpleNamespace(id="task", operations=[]),
        prov_setting=SimpleNamespace(name="createConnection"),
        class_definition={"connection": {}},
    )
    try:
        result, _ = controller.AnsibleExecuter(req).execute()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert result == ("failed" if playbook_fails else "completed")
    assert len(closed) == 1
    assert len({port for port, _ in received}) == 1
    codes = [body["code"] for _, body in received]
    assert codes == (["8201", "8202"] if playbook_fails else
                     ["8201", "8206", "8208", "8217", "8217",
                      "8209", "8207", "8205", "8203"])
