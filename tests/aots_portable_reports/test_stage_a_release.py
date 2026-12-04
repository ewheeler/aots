"""Exercise the temporary synthetic release guard without GitHub credentials."""

import json
import os
import subprocess
from pathlib import Path

import pytest

CHECK = Path(__file__).resolve().parents[2] / ".github/stage-a/check-release.sh"
COMMIT = "a" * 40


@pytest.fixture
def release_environment(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'case "${@: -1}" in\n'
        '  */environments/stage-a-release) printf "%s\\n" "$ENVIRONMENT_JSON" ;;\n'
        '  */environments/stage-a-release/deployment-branch-policies) '
        'printf "%s\\n" "$POLICIES_JSON" ;;\n'
        '  */branches/main) printf "%s\\n" "$BRANCH_JSON" ;;\n'
        '  *) exit 1 ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_ACTOR_ID": "15692",
        "GITHUB_SHA": COMMIT,
        "EXPECTED_COMMIT": COMMIT,
        "CONFIG_VERSION": "stage-a-pilot",
        "GITHUB_REPOSITORY": "example/project",
        "ENVIRONMENT_JSON": json.dumps(
            {
                "id": 987,
                "name": "stage-a-release",
                "can_admins_bypass": False,
                "protection_rules": [],
                "deployment_branch_policy": {
                    "custom_branch_policies": True,
                    "protected_branches": False,
                },
            }
        ),
        "POLICIES_JSON": json.dumps(
            {"total_count": 1, "branch_policies": [{"name": "main", "type": "branch"}]}
        ),
        "BRANCH_JSON": json.dumps(
            {"name": "main", "protected": True, "commit": {"sha": COMMIT}}
        ),
    }


def run_check(env, mode="preflight"):
    return subprocess.run(["bash", str(CHECK), mode], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("mode", ["preflight", "approved"])
def test_pilot_owner_can_release_without_second_reviewer(release_environment, mode):
    assert run_check(release_environment, mode).returncode == 0


@pytest.mark.parametrize(
    ("override", "value"),
    [
        ("GITHUB_ACTOR_ID", "111788725"),
        ("GITHUB_REF", "refs/heads/other"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("EXPECTED_COMMIT", "b" * 40),
        (
            "ENVIRONMENT_JSON",
            json.dumps(
                {
                    "name": "stage-a-release",
                    "can_admins_bypass": True,
                    "deployment_branch_policy": {
                        "custom_branch_policies": True,
                        "protected_branches": False,
                    },
                }
            ),
        ),
        (
            "POLICIES_JSON",
            json.dumps(
                {"total_count": 1, "branch_policies": [{"name": "*", "type": "branch"}]}
            ),
        ),
        (
            "BRANCH_JSON",
            json.dumps({"name": "main", "protected": False, "commit": {"sha": COMMIT}}),
        ),
        (
            "BRANCH_JSON",
            json.dumps({"name": "main", "protected": True, "commit": {"sha": "b" * 40}}),
        ),
    ],
)
def test_rejects_untrusted_release_conditions(release_environment, override, value):
    release_environment[override] = value
    assert run_check(release_environment, "approved").returncode != 0

