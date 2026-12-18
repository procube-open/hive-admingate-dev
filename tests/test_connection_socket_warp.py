import json
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
PLAYBOOKS = ROOT / "roles/prov-tools/files/playbooks"


@pytest.fixture
def listener():
    state = {"events": [], "routes": [], "offline": [], "open_response": None,
             "close_status": 200, "targets": [], "other_targets": [],
             "target_status": {}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, value):
            content = value.encode() if isinstance(value, str) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def handle_request(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else None
            state["events"].append((self.command, self.path, body))
            if self.path == "/list":
                self.respond(200, state["routes"])
            elif self.path == "/open":
                if not isinstance(body["port"], int) or not isinstance(body["connect_port"], int):
                    self.respond(400, "ports must be integers")
                elif body["uid"] in state["offline"]:
                    self.respond(500, "No QUIC connection exists for the specified UID.")
                elif state["open_response"]:
                    self.respond(200, state["open_response"])
                else:
                    state["routes"] = [body]
                    self.respond(200, "TcpListener created successfully!")
            elif self.path == "/close":
                if not isinstance(body["port"], int):
                    self.respond(400, "port must be an integer")
                elif state["close_status"] != 200:
                    self.respond(state["close_status"], "close failed")
                else:
                    state["routes"] = []
                    self.respond(200, "Task canceled")
            elif self.path == "/admin/targets" and self.command == "GET":
                self.respond(200, state["targets"])
            elif self.path == "/admin/targets" and self.command == "POST":
                self.respond(201, {})
            elif self.path.startswith("/admin/targets/") and self.command == "GET":
                target_id = self.path.removeprefix("/admin/targets/")
                target = next((target for target in state["targets"]
                               if target["id"] == target_id), None)
                if target_id in state["target_status"]:
                    self.respond(state["target_status"][target_id], {})
                elif target:
                    self.respond(200, {**target, "password": "sensitive-test-password"})
                else:
                    self.respond(404, {})
            elif self.path.startswith("/admin/targets/") and self.command in ("PUT", "DELETE"):
                self.respond(200, {})
            else:
                self.respond(404, {})

        do_GET = handle_request
        do_POST = handle_request
        do_PUT = handle_request
        do_DELETE = handle_request

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    thread.join()
    server.server_close()


def run_playbook(tmp_path, listener, *, zones=None, windows_result="ok", count=1,
                 os_type="windows", port=3389, prov_data=None, unreachable_stage="",
                 fail_on_error=None, spec_overrides=None):
    shutil.copytree(PLAYBOOKS / "connection", tmp_path / "connection", dirs_exist_ok=True)
    if unreachable_stage and os_type != "windows":
        os_playbook_path = tmp_path / "connection" / f"{os_type}.yml"
        os_playbook = yaml.safe_load(os_playbook_path.read_text())
        for task in os_playbook:
            if "ansible_connection" in task.get("vars", {}):
                task["vars"]["ansible_connection"] = "local"
            if "ansible_become" in task.get("vars", {}):
                task["vars"]["ansible_become"] = False
                task["vars"].pop("ansible_become_method", None)
            for args in task.values():
                if isinstance(args, dict):
                    for key in ("password", "encrypted_password"):
                        if "password_hash" in str(args.get(key, "")):
                            args[key] = "test-hash"
        os_playbook_path.write_text(yaml.safe_dump(os_playbook, allow_unicode=True))
    playbook = yaml.safe_load((PLAYBOOKS / "connection.yml").read_text())
    playbook[0]["vars"]["core_server_admin_base_url"] = listener["url"]
    playbook[0]["vars"]["ansible_python_interpreter"] = sys.executable
    playbook[0]["vars"]["socket_warp_guard_script"] = str(tmp_path / "guard.py")
    if unreachable_stage:
        playbook[0]["tasks"][-1]["no_log"] = False
    (tmp_path / "guard.py").write_text(
        """\
import os
from pathlib import Path
import sys
import uuid

path = Path(os.environ["GUARD_FILE"])
if sys.argv[1] == "acquire":
    token = str(uuid.uuid4())
    with path.open("x") as output:
        output.write(token)
    print(token)
elif sys.argv[1] == "release" and path.read_text() == sys.argv[2]:
    path.unlink()
else:
    raise SystemExit(1)
"""
    )
    (tmp_path / "connection.yml").write_text(yaml.safe_dump(playbook, allow_unicode=True))
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir(exist_ok=True)
    (plugin_dir / "win_user.py").write_text(
        """\
import json
import os
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        def resolve(name):
            return self._templar.template(task_vars[name], fail_on_undefined=True)
        with open(os.environ["WIN_USER_LOG"], "a") as out:
            out.write(json.dumps({key: resolve(key) for key in ("ansible_host", "ansible_port")}) + "\\n")
        status = os.environ["WIN_USER_RESULT"]
        if status == "unreachable":
            return {"unreachable": True, "msg": "unreachable"}
        if status == "failed":
            return {"failed": True, "msg": "update failed"}
        return {"changed": True}
"""
    )
    network_action = """\
import os
from ansible.plugins.action import ActionBase

class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        name = self._task.get_name()
        stage = {"check user": "lookup", "check for user": "lookup",
                 "create user": "create", "update user": "update",
                 "update password": "update", "config save": "save",
                 "Add Users.": "user", "ssh login.": "login",
                 "remote login linux shell admin-exec": "login"}.get(name)
        if stage:
            with open(os.environ["UNREACHABLE_LOG"], "a") as out:
                out.write(stage + "\\n")
        if stage and stage == os.environ["UNREACHABLE_STAGE"]:
            return {"unreachable": True, "msg": "unreachable"}
        if stage == "lookup":
            update = os.environ["UNREACHABLE_STAGE"] == "update"
            return {"stdout": ["existing username" if update else ""],
                    "stdout_lines": ["existing user"] * 8 if update else [["x"]]}
        return {"changed": True}
"""
    for action in ("ios_command", "ios_user", "iosxr_command", "iosxr_user",
                   "eos_command", "eos_user", "junos_command", "junos_user",
                   "raw", "user", "expect"):
        (plugin_dir / f"{action}.py").write_text(network_action)
    sshpass = tmp_path / "sshpass"
    sshpass.write_text('#!/bin/sh\nif [ "$UNREACHABLE_STAGE" = ssh ]; then '
                       'echo ssh >> "$UNREACHABLE_LOG"; exit 255; fi\nexit 0\n')
    sshpass.chmod(0o755)
    if prov_data is None:
        prov_data = [{
            "id": f"target{index}", "hostname": f"windows{index}.example",
            "connectionSpecification": "spec", "prov_operation": "modify",
            "prov_change_password": True, "swcZone": zones or [],
        } for index in range(count)]
    targets = {target["id"]: target for target in prov_data}
    listener["targets"] = [
        {"id": target["id"], "name": target["id"]}
        for target in prov_data if target["prov_operation"] != "add"
    ] + listener["other_targets"]
    inventory = {
        "all": {
            "hosts": {"spec": {
                "osType": os_type, "protocol": "rdp", "port": port,
                "ansibleID": "admin", "ansiblePassword": "admin-password",
                "username": "user", "password": "password",
                **(spec_overrides or {}),
            }},
            "children": {"connections": {"hosts": targets}},
        }
    }
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps(inventory))
    log_path = tmp_path / "win-user.jsonl"
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
        "ANSIBLE_ACTION_PLUGINS": str(plugin_dir),
        "SOCKET_WARP_LISTENER_API_URL": listener["url"],
        "SOCKET_WARP_CONNECT_HOST": "listener.example",
        "SOCKET_WARP_PROV_PORT": "12101",
        "WIN_USER_LOG": str(log_path),
        "WIN_USER_RESULT": windows_result,
        "GUARD_FILE": str(tmp_path / "guard"),
        "UNREACHABLE_STAGE": unreachable_stage,
        "UNREACHABLE_LOG": str(tmp_path / "unreachable.log"),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }
    env.pop("PROV_TOOLS_PASSWORD_CHANGE_FAIL_ON_ERROR", None)
    if fail_on_error is not None:
        env["PROV_TOOLS_PASSWORD_CHANGE_FAIL_ON_ERROR"] = fail_on_error
    result = subprocess.run(
        [str(Path(sys.executable).parent / "ansible-playbook"), "-i", str(inventory_path),
         str(tmp_path / "connection.yml")],
        capture_output=True, text=True, env=env, timeout=90,
    )
    calls = [json.loads(line) for line in log_path.read_text().splitlines()] if log_path.exists() else []
    return result, calls


def events(listener, path):
    return [body for method, event_path, body in listener["events"]
            if event_path == path and (method != "GET" or not path.startswith("/admin/targets"))]


def test_only_password_date_updates_connect_to_targets(tmp_path, listener, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "roles/prov-tools/files"))
    if "connexion" not in sys.modules and importlib.util.find_spec("connexion") is None:
        monkeypatch.setitem(sys.modules, "connexion", types.ModuleType("connexion"))
    controller_path = ROOT / "roles/prov-tools/files/task_executer/controllers/task_controller.py"
    spec = importlib.util.spec_from_file_location("connection_test_controller", controller_path)
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    from task_executer.models.task_operation import TaskOperation

    timestamp = "2026-12-14T01:00:00.000Z"
    date_patch = {"propertyName": "changePasswordDate", "diff": json.dumps([timestamp])}
    cases = [
        ("add", [date_patch], timestamp),
        ("modify", [{"propertyName": "remark", "diff": '["new"]'}], timestamp),
        ("modify", [date_patch], timestamp),
        ("modify", [{"propertyName": "changePasswordDate",
                      "diff": json.dumps(["2026-01-01T00:00:00.000Z", timestamp])}], timestamp),
        ("modify", [{"propertyName": "changePasswordDate",
                      "diff": json.dumps([timestamp, 0, 0])}], None),
        ("modify", None, timestamp),
        ("delete", [date_patch], timestamp),
    ]
    operations = []
    for index, (op_code, patches, date) in enumerate(cases):
        data = {
            "id": f"target{index}", "hostname": f"windows{index}.example",
            "connectionSpecification": "spec", "swcZone": ["online"],
            "changePasswordDate": date, "prov_change_password": True,
        }
        operation = {
            "class": "connection", "opCode": op_code,
            "value": json.dumps(data), "beforeValue": json.dumps(data),
        }
        if patches is not None:
            operation["patch"] = patches
        operations.append(TaskOperation.from_dict(operation))

    executer = controller.AnsibleExecuter(None)
    executer.support_class = "connection"
    executer.parse(operations)
    assert [item["prov_change_password"] for item in executer.prov_data] == [
        False, False, True, True, False, False, False,
    ]

    result, calls = run_playbook(tmp_path, listener, prov_data=executer.prov_data)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [{"ansible_host": "listener.example", "ansible_port": "12101"}] * 2
    assert [(entry["uid"], entry["connect_address"]) for entry in events(listener, "/open")] == [
        ("online", "windows2.example"), ("online", "windows3.example"),
    ]
    assert events(listener, "/close") == [{"port": 12101}] * 2
    assert [(method, path) for method, path, _ in listener["events"]
            if path.startswith("/admin/targets") and method != "GET"] == [
        ("POST", "/admin/targets"),
        ("PUT", "/admin/targets/target1"),
        ("PUT", "/admin/targets/target2"),
        ("PUT", "/admin/targets/target3"),
        ("PUT", "/admin/targets/target4"),
        ("PUT", "/admin/targets/target5"),
        ("DELETE", "/admin/targets/target6"),
    ]
    assert events(listener, "/admin/targets")[0]["params"]["socket_warp_client_ids"] == ["online"]


def test_direct_windows_connection_is_unchanged(tmp_path, listener):
    result, calls = run_playbook(tmp_path, listener)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [{"ansible_host": "windows0.example", "ansible_port": "5985"}]
    assert not events(listener, "/open")
    assert events(listener, "/admin/targets/target0")[-1]["hostname"] == "windows0.example"


def test_multiple_updates_only_read_their_own_targets(tmp_path, listener):
    listener["other_targets"] = [{"id": f"other{index}", "name": f"other{index}"}
                                 for index in range(300)]
    prov_data = [{
        "id": f"target{index}", "hostname": f"host{index}.example",
        "connectionSpecification": "spec", "prov_operation": "modify",
    } for index in range(3)]
    result, _ = run_playbook(tmp_path, listener, prov_data=prov_data)
    assert result.returncode == 0, result.stdout + result.stderr
    target_events = [(method, path, body) for method, path, body in listener["events"]
                     if path.startswith("/admin/targets")]
    assert [(method, path) for method, path, _ in target_events] == [
        (method, f"/admin/targets/target{index}")
        for index in range(3) for method in ("GET", "PUT")
    ]
    assert [body["hostname"] for method, _, body in target_events if method == "PUT"] == [
        f"host{index}.example" for index in range(3)
    ]
    assert result.stdout.count("TASK [Find existing target.]") == 3
    assert "sensitive-test-password" not in result.stdout + result.stderr


@pytest.mark.parametrize("status", [404, 500])
def test_missing_or_unavailable_target_does_not_update_another(tmp_path, listener, status):
    listener["target_status"]["target1"] = status
    prov_data = [{
        "id": f"target{index}", "hostname": f"host{index}.example",
        "connectionSpecification": "spec", "prov_operation": "modify",
    } for index in range(2)]
    result, _ = run_playbook(tmp_path, listener, prov_data=prov_data)
    assert result.returncode != 0, result.stdout + result.stderr
    assert [(method, path) for method, path, _ in listener["events"]
            if path.startswith("/admin/targets")] == [
        ("GET", "/admin/targets/target0"), ("PUT", "/admin/targets/target0"),
        ("GET", "/admin/targets/target1"),
    ]
    if status == 404:
        assert "target target1 was not found in Core Server" in result.stdout


@pytest.mark.parametrize("operation,spec_overrides,expected_domain", [
    ("add", {"domain": "TEST"}, "TEST"),
    ("modify", {"domain": "TEST"}, "TEST"),
    ("add", {}, None),
    ("modify", {"domain": None}, None),
    ("modify", {"domain": ""}, None),
    ("modify", {"domain": "   "}, None),
])
def test_connection_specification_domain_is_provisioned(
        tmp_path, listener, operation, spec_overrides, expected_domain):
    prov_data = [{
        "id": "target0", "hostname": "windows0.example",
        "connectionSpecification": "spec", "prov_operation": operation,
    }]
    result, _ = run_playbook(tmp_path, listener, prov_data=prov_data,
                             spec_overrides=spec_overrides)
    assert result.returncode == 0, result.stdout + result.stderr
    path = "/admin/targets" if operation == "add" else "/admin/targets/target0"
    body = events(listener, path)[-1]
    assert body["params"]["osType"] == "windows"
    if expected_domain is None:
        assert "domain" not in body["params"]
    else:
        assert body["params"]["domain"] == expected_domain


@pytest.mark.parametrize("operation,spec_overrides,expected_security", [
    ("add", {"security": "nla"}, "nla"),
    ("modify", {"security": "tls"}, "tls"),
    ("add", {}, None),
    ("modify", {"security": None}, None),
    ("modify", {"security": ""}, None),
    ("modify", {"security": "   "}, None),
])
def test_connection_specification_security_is_provisioned(
        tmp_path, listener, operation, spec_overrides, expected_security):
    prov_data = [{
        "id": "target0", "hostname": "windows0.example",
        "connectionSpecification": "spec", "prov_operation": operation,
    }]
    result, _ = run_playbook(tmp_path, listener, prov_data=prov_data,
                             spec_overrides={"domain": "TEST", **spec_overrides})
    assert result.returncode == 0, result.stdout + result.stderr
    path = "/admin/targets" if operation == "add" else "/admin/targets/target0"
    body = events(listener, path)[-1]
    assert body["params"]["domain"] == "TEST"
    if expected_security is None:
        assert "security" not in body["params"]
    else:
        assert body["params"]["security"] == expected_security


def test_direct_connection_with_missing_port_fails(tmp_path, listener):
    result, _ = run_playbook(tmp_path, listener, os_type="linux", port=None, fail_on_error="true")
    assert result.returncode != 0, result.stdout + result.stderr
    assert not events(listener, "/open")
    assert not events(listener, "/admin/targets/target0")


def test_socket_warp_requires_valid_target_port(tmp_path, listener):
    result, _ = run_playbook(tmp_path, listener, zones=["online"], os_type="linux", port=None)
    assert result.returncode != 0, result.stdout + result.stderr
    assert not events(listener, "/open")


def test_windows_connections_use_and_close_reserved_route_sequentially(tmp_path, listener):
    listener["offline"] = ["offline"]
    result, calls = run_playbook(tmp_path, listener, zones=["offline", "online"], count=2)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == [{"ansible_host": "listener.example", "ansible_port": "12101"}] * 2
    opens = events(listener, "/open")
    assert [(entry["uid"], entry["connect_address"], entry["connect_port"], entry["port"])
            for entry in opens] == [
        ("offline", "windows0.example", 5985, 12101),
        ("online", "windows0.example", 5985, 12101),
        ("offline", "windows1.example", 5985, 12101),
        ("online", "windows1.example", 5985, 12101),
    ]
    assert events(listener, "/close") == [{"port": 12101}, {"port": 12101}]
    operations = [path for method, path, _ in listener["events"] if method != "GET"]
    assert operations == [
        "/open", "/open", "/close", "/admin/targets/target0",
        "/open", "/open", "/close", "/admin/targets/target1",
    ]
    created = [body for method, path, body in listener["events"]
               if method == "PUT" and path.startswith("/admin/targets/")]
    assert [(item["hostname"], item["port"]) for item in created] == [
        ("windows0.example", 3389), ("windows1.example", 3389)]
    assert created[0]["params"]["socket_warp_client_ids"] == ["offline", "online"]


@pytest.mark.parametrize("failure", ["failed", "unreachable"])
def test_update_failure_closes_route_and_prevents_registration(tmp_path, listener, failure):
    result, _ = run_playbook(tmp_path, listener, zones=["online"], windows_result=failure,
                             fail_on_error="true")
    assert result.returncode != 0, result.stdout + result.stderr
    assert events(listener, "/close") == [{"port": 12101}]
    assert not (tmp_path / "guard").exists()
    assert not [event for event in listener["events"]
                if event[0] == "PUT" and event[1].startswith("/admin/targets/")]


@pytest.mark.parametrize("failure", ["failed", "unreachable"])
def test_direct_windows_update_failure_prevents_registration(tmp_path, listener, failure):
    result, calls = run_playbook(tmp_path, listener, windows_result=failure, fail_on_error="true")
    assert result.returncode != 0, result.stdout + result.stderr
    assert calls
    assert not events(listener, "/admin/targets/target0")


@pytest.mark.parametrize("os_type,stage,zones", [
    ("linux", "ssh", []),
    ("linux", "user", []),
    ("linux", "user", ["online"]),
    ("ios", "lookup", []),
    ("iosxr", "lookup", []),
    ("eos", "lookup", []),
    ("junos", "lookup", []),
    ("fortios", "lookup", []),
    ("ios", "create", []),
    ("iosxr", "update", []),
    ("eos", "save", []),
    ("ios", "lookup", ["online"]),
    ("linux", "login", []),
    ("ios", "login", ["online"]),
])
def test_unreachable_connection_fails_and_closes_route(tmp_path, listener, os_type, stage, zones):
    result, _ = run_playbook(tmp_path, listener, os_type=os_type,
                             unreachable_stage=stage, zones=zones, fail_on_error="true")
    assert result.returncode != 0, result.stdout + result.stderr
    log = tmp_path / "unreachable.log"
    assert log.exists() and stage in log.read_text().splitlines(), result.stdout + result.stderr
    assert not events(listener, "/admin/targets/target0")
    assert events(listener, "/close") == ([{"port": 12101}] if zones else [])
    assert not (tmp_path / "guard").exists()


@pytest.mark.parametrize("os_type,zones", [
    ("linux", []), ("ios", []), ("iosxr", []), ("eos", []),
    ("junos", []), ("fortios", []), ("ios", ["online"]),
])
def test_reachable_connection_still_updates_target(tmp_path, listener, os_type, zones):
    result, _ = run_playbook(tmp_path, listener, os_type=os_type,
                             unreachable_stage="none", zones=zones)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events(listener, "/admin/targets/target0")
    assert events(listener, "/close") == ([{"port": 12101}] if zones else [])


def test_existing_route_is_not_overwritten_or_closed(tmp_path, listener):
    listener["routes"] = [{"port": 12101, "uid": "other"}]
    result, calls = run_playbook(tmp_path, listener, zones=["online"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert not calls
    assert not events(listener, "/open")
    assert not events(listener, "/close")


def test_unexpected_existing_route_response_is_not_closed(tmp_path, listener):
    listener["open_response"] = "Route updated on existing TcpListener"
    result, calls = run_playbook(tmp_path, listener, zones=["online"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert not calls
    assert not events(listener, "/close")
    assert (tmp_path / "guard").exists()
    before = len(events(listener, "/open"))
    result, _ = run_playbook(tmp_path, listener, zones=["online"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert len(events(listener, "/open")) == before


def test_close_failure_keeps_guard_and_prevents_registration(tmp_path, listener):
    listener["close_status"] = 500
    result, _ = run_playbook(tmp_path, listener, zones=["online"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert (tmp_path / "guard").exists()
    assert listener["routes"]
    assert not [event for event in listener["events"]
                if event[0] == "PUT" and event[1].startswith("/admin/targets/")]


def test_offline_connectors_do_not_register_or_close(tmp_path, listener):
    listener["offline"] = ["offline"]
    result, calls = run_playbook(tmp_path, listener, zones=["offline"], fail_on_error="true")
    assert result.returncode != 0, result.stdout + result.stderr
    assert not calls
    assert not events(listener, "/close")
    assert not (tmp_path / "guard").exists()
    assert not [event for event in listener["events"]
                if event[0] == "PUT" and event[1].startswith("/admin/targets/")]


@pytest.mark.parametrize("failure,zones,setting", [
    ("failed", [], None),
    ("unreachable", [], "false"),
    ("failed", ["online"], "false"),
    ("unreachable", ["online"], None),
])
def test_update_failure_continues_by_default(tmp_path, listener, failure, zones, setting):
    result, calls = run_playbook(tmp_path, listener, zones=zones, windows_result=failure,
                                 count=2, fail_on_error=setting)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    assert events(listener, "/admin/targets/target0")
    assert events(listener, "/admin/targets/target1")
    assert events(listener, "/close") == ([{"port": 12101}] * 2 if zones else [])
    assert not (tmp_path / "guard").exists()
    assert "Password update failed" in result.stdout


@pytest.mark.parametrize("os_type,stage,zones", [
    ("linux", "ssh", []),
    ("linux", "user", ["online"]),
    ("ios", "lookup", []),
    ("ios", "login", ["online"]),
])
def test_unreachable_connection_continues_by_default(tmp_path, listener, os_type, stage, zones):
    result, _ = run_playbook(tmp_path, listener, os_type=os_type,
                             unreachable_stage=stage, zones=zones)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stage in (tmp_path / "unreachable.log").read_text().splitlines()
    assert events(listener, "/admin/targets/target0")
    assert events(listener, "/close") == ([{"port": 12101}] if zones else [])
    assert not (tmp_path / "guard").exists()
    assert "Password update failed" in result.stdout


def test_offline_connectors_continue_by_default(tmp_path, listener):
    listener["offline"] = ["offline"]
    result, calls = run_playbook(tmp_path, listener, zones=["offline"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert not calls
    assert not events(listener, "/close")
    assert not (tmp_path / "guard").exists()
    assert events(listener, "/admin/targets/target0")
    assert "Password update was skipped" in result.stdout


def test_postgres_lock_is_held_until_playbook_finishes(monkeypatch):
    module_path = ROOT / "roles/prov-tools/files/task_executer/socket_warp_lock.py"
    spec = importlib.util.spec_from_file_location("socket_warp_lock_test", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_lock = threading.Lock()
    first_entered, release_first, second_attempted, second_entered = (
        threading.Event() for _ in range(4)
    )
    executions = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            db_lock.release()

        def execute(self, query, args):
            executions.append((query, args))
            if len(executions) == 2:
                second_attempted.set()
            db_lock.acquire()

        def fileno(self):
            return 42

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda **_: Connection()))
    monkeypatch.setenv("SOCKET_WARP_PROV_PORT", "12101")

    def first():
        with module.provisioning_lock() as fd:
            assert fd == 42
            first_entered.set()
            assert release_first.wait(5)

    def second():
        with module.provisioning_lock():
            second_entered.set()

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    assert first_entered.wait(5)
    t2.start()
    assert second_attempted.wait(5)
    try:
        assert not second_entered.is_set()
    finally:
        release_first.set()
        t1.join(5)
        t2.join(5)
    assert second_entered.is_set()
    assert executions == [
        ("SELECT pg_advisory_lock(hashtext(%s), %s)", ("idm3-socket-warp", 12101))
    ] * 2


def test_persistent_guard_requires_ownership_to_release(monkeypatch):
    module_path = ROOT / "roles/prov-tools/files/task_executer/socket_warp_lock.py"
    spec = importlib.util.spec_from_file_location("socket_warp_guard_test", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    markers = {}

    class Result:
        def __init__(self, value):
            self.value = value

        def fetchone(self):
            return self.value

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, args=None):
            if "INSERT INTO" in query:
                port, token = args
                if port in markers:
                    return Result(None)
                markers[port] = token
                return Result((port,))
            if "DELETE FROM" in query:
                port, token = args
                if markers.get(port) != token:
                    return Result(None)
                del markers[port]
                return Result((port,))
            return Result(None)

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda **_: Connection()))
    monkeypatch.setenv("SOCKET_WARP_PROV_PORT", "12101")
    token = module.acquire_guard()
    with pytest.raises(RuntimeError, match="requires inspection"):
        module.acquire_guard()
    with pytest.raises(RuntimeError, match="no longer owned"):
        module.release_guard("other")
    assert markers == {12101: token}
    module.release_guard(token)
    assert not markers
