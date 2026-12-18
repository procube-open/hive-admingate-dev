import json
import os
from pathlib import Path
import subprocess

import yaml


ROOT = Path(__file__).parents[1]


def test_optional_team_is_rendered_for_add_and_modify(tmp_path):
    source = ROOT / "roles/prov-tools/files/playbooks/idpUser.yml"
    playbook = yaml.safe_load(source.read_text())
    tasks = playbook[0]["tasks"]
    cases = [
        ({}, "::::"),
        ({"team": None}, "::::"),
        ({"team": []}, "::::"),
        ({"team": ["first", "second"]}, "::first:second::"),
    ]
    checks = []
    for name in ("Create user in Keycloak", "Modify user attributes"):
        task = next(task for task in tasks if task["name"] == name)
        attributes = task["community.general.keycloak_user"]["attributes"]
        expression = next(attr for attr in attributes if attr["name"] == "team")["values"][0]
        for variables, expected in cases:
            checks.append({
                "name": f"{name}: {variables}",
                "vars": {**variables, "actual": expression, "expected": expected},
                "ansible.builtin.assert": {"that": ["actual == expected"]},
            })

    playbook_path = tmp_path / "playbook.json"
    playbook_path.write_text(json.dumps([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": checks,
    }]))
    config_path = tmp_path / "ansible.cfg"
    config_path.write_text("[defaults]\n")
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "ANSIBLE_CONFIG": str(config_path)}
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", str(playbook_path)],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
