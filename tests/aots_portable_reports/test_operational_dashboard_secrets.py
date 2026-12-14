"""Offline security-contract checks for operational dashboard secrets."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy/operational-dashboard/secrets.bicep"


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


def test_vault_denies_non_dashboard_networks_and_uses_rbac(template):
    vault = next(item for item in template["resources"] if item["type"] == "Microsoft.KeyVault/vaults")
    properties = vault["properties"]
    assert properties["enableRbacAuthorization"] is True
    assert properties["enableSoftDelete"] is True
    assert properties["accessPolicies"] == []
    assert properties["enabledForTemplateDeployment"] is False
    network = properties["networkAcls"]
    assert network["defaultAction"] == "Deny"
    assert network["bypass"] == "None"
    assert network["virtualNetworkRules"] == []
    assert len(network["ipRules"]) == 1
    assert "outboundPublicIpAddress" in network["ipRules"][0]["value"]


def test_vault_grants_only_secret_access_to_named_principals(template):
    roles = [
        item for item in template["resources"]
        if item["type"] == "Microsoft.Authorization/roleAssignments"
    ]
    assert len(roles) == 2
    definitions = {item["properties"]["principalType"]: item for item in roles}
    assert "4633458b-17de-408a-b874-0445c86b69e6" in definitions["ServicePrincipal"]["properties"]["roleDefinitionId"]
    assert "b86a8fe4-44ce-4948-aee5-eccb2c155cd7" in definitions["User"]["properties"]["roleDefinitionId"]
    assert all("Microsoft.KeyVault/vaults" in role["scope"] for role in roles)
