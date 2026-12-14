import csv
import importlib.util
import json
import sys

import pytest


@pytest.fixture
def update_module():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "admingate-swc-update.py"
    spec = importlib.util.spec_from_file_location("admingate_swc_update", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def environment(update_module, tmp_path, monkeypatch):
    module = update_module
    snapshot = tmp_path / "snapshot.csv"
    hosts = {f"id-{n:03}": f"host-{n:03}" for n in range(323)}
    with snapshot.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["id", "status", "idm_hostname", "admingate_hostname"])
        for key, host in hosts.items():
            writer.writerow([key, "both", host, host])

    targets = {
        key: {
            "id": key, "hostname": host,
            "params": {
                "other": "keep-me",
                "socket_warp_client_ids": ["kagome_connector", "other"] if n < 177 else [],
            },
        }
        for n, (key, host) in enumerate(hosts.items())
    }
    calls = []

    def api(method, path="", body=None):
        if not path:
            return json.loads(json.dumps(list(targets.values())))
        key = path.removeprefix("/")
        if method == "GET":
            return json.loads(json.dumps(targets[key]))
        calls.append(key)
        targets[key]["params"] = body["params"]
        return None

    monkeypatch.setattr(module, "api", api)
    mkstemp = module.tempfile.mkstemp
    monkeypatch.setattr(
        module.tempfile, "mkstemp",
        lambda **kwargs: mkstemp(prefix=kwargs["prefix"], suffix=kwargs["suffix"], dir=tmp_path),
    )
    return snapshot, targets, calls


def test_preview_apply_and_verify_preserve_other_settings(update_module, environment, monkeypatch):
    module = update_module
    snapshot, targets, calls = environment
    monkeypatch.setattr(sys, "argv", ["update", str(snapshot)])
    module.main()
    assert not calls

    monkeypatch.setattr(sys, "argv", ["update", str(snapshot), "--apply"])
    module.main()
    assert len(calls) == 146
    assert all(targets[key]["params"]["other"] == "keep-me" for key in targets)
    assert targets["id-000"]["params"]["socket_warp_client_ids"] == ["kagome_connector", "other"]
    assert targets["id-177"]["params"]["socket_warp_client_ids"] == ["kagome_connector"]

    monkeypatch.setattr(sys, "argv", ["update", str(snapshot), "--verify"])
    module.main()
    monkeypatch.setattr(sys, "argv", ["update", str(snapshot), "--apply"])
    with pytest.raises(ValueError, match="expected 177"):
        module.main()


def test_changed_target_is_not_overwritten(update_module, environment):
    module = update_module
    snapshot, targets, calls = environment
    hosts = module.load_ids(snapshot)
    states, params = module.get_snapshot(hosts)
    targets["id-177"]["params"]["other"] = "changed"
    with pytest.raises(ValueError, match="changed since preflight"):
        module.apply(hosts, states, params)
    assert not calls


@pytest.mark.parametrize("change", ["different_connector", "hostname"])
def test_preflight_refuses_unexpected_state(update_module, environment, monkeypatch, change):
    module = update_module
    snapshot, targets, calls = environment
    if change == "different_connector":
        targets["id-177"]["params"]["socket_warp_client_ids"] = ["unexpected"]
    else:
        targets["id-177"]["hostname"] = "changed"
    monkeypatch.setattr(sys, "argv", ["update", str(snapshot), "--apply"])
    with pytest.raises(ValueError):
        module.main()
    assert not calls


def test_uncertain_update_stops_and_records_result(update_module, environment, monkeypatch, tmp_path):
    module = update_module
    snapshot, targets, calls = environment
    hosts = module.load_ids(snapshot)
    states, params = module.get_snapshot(hosts)
    original_api = module.api

    def fail_put(method, path="", body=None):
        if method == "PUT":
            raise TimeoutError()
        return original_api(method, path, body)

    monkeypatch.setattr(module, "api", fail_put)
    with pytest.raises(TimeoutError):
        module.apply(hosts, states, params)
    assert not calls
    journal = next(tmp_path.glob("admingate-swc-update-*.csv")).read_text()
    assert "id-177,request_started" in journal
    assert "id-177,unconfirmed" in journal
    assert "keep-me" not in journal
    assert targets["id-178"]["params"]["socket_warp_client_ids"] == []
