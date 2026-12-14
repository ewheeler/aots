"""Security-contract checks for the operational dashboard release registry."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy/operational-dashboard/release-registry.bicep"


@pytest.fixture(scope="module")
def template():
    configured = os.environ.get("BICEP_BINARY")
    binary = configured or shutil.which("bicep") or str(Path.home() / ".azure/bin/bicep")
    if not Path(binary).is_file():
        if configured or os.environ.get("CI"):
            pytest.fail("Bicep CLI is required in CI; install it or set BICEP_BINARY")
        pytest.skip("Bicep CLI not installed")
    result = subprocess.run(
        [binary, "build", str(TEMPLATE), "--stdout"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout)


def test_registry_requires_identity_and_does_not_share_push_permission(template):
    registry = next(item for item in template["resources"] if item["type"] == "Microsoft.ContainerRegistry/registries")
    assert registry["properties"]["adminUserEnabled"] is False
    assert registry["properties"]["anonymousPullEnabled"] is False
    assert registry["properties"]["roleAssignmentMode"] == "LegacyRegistryPermissions"
    assignments = [item for item in template["resources"] if item["type"] == "Microsoft.Authorization/roleAssignments"]
    assert len(assignments) == 1
    assert "Microsoft.ContainerRegistry/registries" in assignments[0]["scope"]
    assert "8311e382-0749-4cb8-b61a-304f252e45ec" in assignments[0]["properties"]["roleDefinitionId"]
    assert assignments[0]["properties"]["principalType"] == "ServicePrincipal"


def test_federation_trusts_only_operational_workflow_and_environment(template):
    federation = next(item for item in template["resources"] if item["type"].endswith("/federatedIdentityCredentials"))
    properties = federation["properties"]
    assert properties["issuer"] == "https://token.actions.githubusercontent.com"
    assert properties["audiences"] == ["api://AzureADTokenExchange"]
    assert template["variables"]["subject"] == (
        "repository_owner_id:15692:repository_id:1260292823:"
        "workflow_ref:ewheeler/aots/.github/workflows/operational-dashboard-release.yml@refs/heads/main:"
        "environment:operational-dashboard-release:event_name:workflow_dispatch"
    )
    assert properties["subject"] == "[variables('subject')]"
