"""Offline Stage A template validation; no Azure credentials or deployment."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASE = {
    "location": "eastus",
    "tags": {"owner": "fixture"},
    "registryName": "stagesyntheticacr",
    "storageAccountName": "stagesyntheticblob",
    "inputContainerName": "releases",
    "outputContainerName": "review",
    "identityName": "stage-synthetic-runtime",
    "environmentName": "stage-synthetic-env",
}
JOB = BASE | {
    "jobName": "stage-synthetic-job",
    "imageRepository": "stage-a",
    "imageDigest": "sha256:" + "a" * 64,
    "releaseSha256": "b" * 64,
    "releaseVersion": "2026-11-01T01:02:03.1234567Z",
    "replicaTimeoutSeconds": 120,
}
FOUNDATION = BASE | {
    "registrySku": "Basic",
    "storageSku": "Standard_LRS",
    "endpointAccess": "Enabled",
    "outputRetentionDays": 7,
    "releaseRetentionDays": 30,
    "softDeleteDays": 7,
    "workspaceName": "stage-synthetic-workspace",
    "logRetentionDays": 30,
    "actionGroupName": "stage-synthetic-ops",
    "actionGroupLocation": "eastus",
    "actionGroupShortName": "stage-test",
    "operationsEmail": "ops@example.invalid",
    "budgetName": "stage-synthetic-budget",
    "monthlyBudgetAmount": 100,
    "budgetStartDate": "2026-11-01T00:00:00Z",
    "budgetEndDate": "2027-01-01T00:00:00Z",
    "budgetThresholdPercent": 80,
}
FEDERATION = {
    "stageAResourceGroupName": "stage-synthetic-rg",
    "identityName": "stage-synthetic-release",
    "federatedCredentialName": "stage-a-release",
    "location": "eastus",
    "tags": {},
    "githubRepository": "synthetic/example",
    "githubRepositoryOwnerId": 1234,
    "githubRepositoryId": 5678,
    "approvedGitHubSubject": (
        "repository_owner_id:1234:repository_id:5678:"
        "workflow_ref:synthetic/example/.github/workflows/stage-a-release.yml@refs/heads/main:"
        "environment:stage-a-release:event_name:workflow_dispatch"
    ),
}


@pytest.fixture(scope="module")
def bicep():
    configured = os.environ.get("BICEP_BINARY")
    binary = configured or shutil.which("bicep") or str(Path.home() / ".azure/bin/bicep")
    if not Path(binary).is_file():
        if configured or os.environ.get("CI"):
            pytest.fail("Bicep CLI is required in CI; install it or set BICEP_BINARY")
        pytest.skip("Bicep CLI not installed")
    return binary


def literal(value):
    if isinstance(value, dict):
        return "{ " + " ".join(f"{key}: {literal(item)}" for key, item in value.items()) + " }"
    if isinstance(value, str):
        return "'" + value.replace("'", "\\'") + "'"
    return str(value)


def snapshot(bicep, tmp_path, template, params, resource_group):
    template_path = ROOT / "deploy/stage-a" / f"{template}.bicep"
    parameters = tmp_path / f"{template}.bicepparam"
    parameters.write_text(
        f"using '{os.path.relpath(template_path, tmp_path)}'\n"
        + "".join(f"param {key} = {literal(value)}\n" for key, value in params.items())
    )
    return subprocess.run(
        [
            bicep,
            "snapshot",
            str(parameters),
            "--mode",
            "overwrite",
            "--subscription-id",
            "00000000-0000-4000-8000-000000000001",
            "--location",
            "eastus",
            "--resource-group",
            resource_group,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("template", "params", "resource_group"),
    [
        ("foundation", FOUNDATION, "stage-synthetic-rg"),
        ("job", JOB, "stage-synthetic-rg"),
        ("github-federation", FEDERATION, "stage-synthetic-identity-rg"),
    ],
)
def test_valid_inventory_evaluates_offline(bicep, tmp_path, template, params, resource_group):
    result = snapshot(bicep, tmp_path, template, params, resource_group)
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.parametrize(
    ("template", "params", "override", "resource_group", "error"),
    [
        ("foundation", FOUNDATION, {"outputContainerName": "releases"}, "stage-synthetic-rg", "input and output containers must differ"),
        ("github-federation", FEDERATION, {"approvedGitHubSubject": "repo:synthetic/example:environment:stage-a-release"}, "stage-synthetic-identity-rg", "approved subject must match"),
        ("github-federation", FEDERATION, {}, "stage-synthetic-rg", "own approved resource group"),
        ("job", JOB, {"imageRepository": "stage-a:latest"}, "stage-synthetic-rg", "ACR repository path"),
        ("job", JOB, {"imageDigest": "sha256:" + "a" * 63 + "Z"}, "stage-synthetic-rg", "ACR repository path"),
        ("job", JOB, {"releaseSha256": "z" * 64}, "stage-synthetic-rg", "release manifest SHA-256"),
        ("job", JOB, {"releaseVersion": "latest"}, "stage-synthetic-rg", "Azure Blob version ID"),
        ("job", JOB, {"outputContainerName": "releases"}, "stage-synthetic-rg", "input and output containers must differ"),
    ],
)
def test_unsafe_inventory_is_rejected_offline(bicep, tmp_path, template, params, override, resource_group, error):
    result = snapshot(bicep, tmp_path, template, params | override, resource_group)
    assert result.returncode != 0
    assert error in result.stdout + result.stderr


def test_user_operator_has_job_scoped_assignment(bicep, tmp_path):
    params = {
        "jobName": "stage-synthetic-job",
        "approvedOperatorPrincipalId": "00000000-0000-4000-8000-000000000002",
        "approvedOperatorPrincipalType": "User",
    }
    result = snapshot(bicep, tmp_path, "job-operator", params, "stage-synthetic-rg")
    assert result.returncode == 0, result.stderr + result.stdout
    document = json.loads((tmp_path / "job-operator.snapshot.json").read_text())

    resources = document["predictedResources"]
    assignments = [r for r in resources if r["type"] == "Microsoft.Authorization/roleAssignments"]
    roles = [r for r in resources if r["type"] == "Microsoft.Authorization/roleDefinitions"]
    assert len(assignments) == len(roles) == 1
    assignment, role = assignments[0], roles[0]
    expected_scope = (
        "/subscriptions/00000000-0000-4000-8000-000000000001"
        "/resourceGroups/stage-synthetic-rg/providers/Microsoft.App/jobs/stage-synthetic-job"
    )
    assert assignment["id"] == (
        f"{expected_scope}/providers/Microsoft.Authorization/roleAssignments/{assignment['name']}"
    )
    assert assignment["properties"]["principalId"] == params["approvedOperatorPrincipalId"]
    assert assignment["properties"]["principalType"] == "User"
    assert assignment["properties"]["roleDefinitionId"] == role["id"]
    assert role["properties"]["type"] == "CustomRole"
    assert "Microsoft.App/jobs/start/action" in role["properties"]["permissions"][0]["actions"]


def test_unsupported_operator_principal_is_rejected(bicep, tmp_path):
    result = snapshot(
        bicep,
        tmp_path,
        "job-operator",
        {
            "jobName": "stage-synthetic-job",
            "approvedOperatorPrincipalId": "00000000-0000-4000-8000-000000000002",
            "approvedOperatorPrincipalType": "Device",
        },
        "stage-synthetic-rg",
    )
    assert result.returncode != 0
    assert "Device" in result.stderr + result.stdout
