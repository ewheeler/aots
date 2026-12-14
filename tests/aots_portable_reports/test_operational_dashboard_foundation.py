"""Exercise the operational dashboard foundation using offline Bicep snapshots."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy/operational-dashboard/foundation.bicep"
SUBSCRIPTION = "00000000-0000-4000-8000-000000000001"
GROUP = "dashboard-fixture-rg"
LOCATION = "westeurope"
SCOPE = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{GROUP}/providers"


@pytest.fixture(scope="module")
def bicep():
    configured = os.environ.get("BICEP_BINARY")
    binary = configured or shutil.which("bicep") or str(Path.home() / ".azure/bin/bicep")
    if not Path(binary).is_file():
        if configured or os.environ.get("CI"):
            pytest.fail("Bicep CLI is required in CI; install it or set BICEP_BINARY")
        pytest.skip("Bicep CLI not installed")
    return binary


def snapshot(bicep, tmp_path, storage_endpoint, subnet_prefix="10.42.16.0/26"):
    parameters = tmp_path / "foundation.bicepparam"
    parameters.write_text(
        f"""using '{os.path.relpath(TEMPLATE, tmp_path)}'
param location = '{LOCATION}'
param planName = 'dashboard-plan'
param virtualNetworkName = 'dashboard-network'
param integrationSubnetName = 'app-integration'
param natGatewayName = 'dashboard-nat'
param publicIpName = 'dashboard-ip'
param tags = {{ owner: 'fixture' }}
param virtualNetworkAddressPrefix = '10.42.16.0/24'
param integrationSubnetAddressPrefix = '{subnet_prefix}'
param storageServiceEndpoint = '{storage_endpoint}'
""",
        encoding="utf-8",
    )
    return subprocess.run(
        [
            bicep,
            "snapshot",
            str(parameters),
            "--mode",
            "overwrite",
            "--subscription-id",
            SUBSCRIPTION,
            "--resource-group",
            GROUP,
            "--location",
            LOCATION,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


@pytest.mark.parametrize("storage_endpoint", ["Microsoft.Storage", "Microsoft.Storage.Global"])
def test_foundation_only_creates_same_group_plan_and_network(bicep, tmp_path, storage_endpoint):
    result = snapshot(bicep, tmp_path, storage_endpoint)
    assert result.returncode == 0, result.stderr + result.stdout
    document = json.loads((tmp_path / "foundation.snapshot.json").read_text(encoding="utf-8"))
    resources = {r["id"]: r for r in document["predictedResources"]}

    plan_id = f"{SCOPE}/Microsoft.Web/serverfarms/dashboard-plan"
    vnet_id = f"{SCOPE}/Microsoft.Network/virtualNetworks/dashboard-network"
    subnet_id = f"{vnet_id}/subnets/app-integration"
    nat_id = f"{SCOPE}/Microsoft.Network/natGateways/dashboard-nat"
    ip_id = f"{SCOPE}/Microsoft.Network/publicIPAddresses/dashboard-ip"
    assert set(resources) == {plan_id, vnet_id, subnet_id, nat_id, ip_id}
    for resource_id in (plan_id, vnet_id, nat_id, ip_id):
        assert resources[resource_id]["location"] == LOCATION
        assert resources[resource_id]["tags"] == {"owner": "fixture", "workload": "operational-dashboard"}

    plan = resources[plan_id]
    assert plan["properties"]["reserved"] is True
    assert plan["sku"] == {"name": "P2mv3", "tier": "PremiumV3", "capacity": 1}
    public_ip = resources[ip_id]
    assert public_ip["sku"]["name"] == "Standard"
    assert public_ip["properties"]["publicIPAddressVersion"] == "IPv4"
    assert public_ip["properties"]["publicIPAllocationMethod"] == "Static"
    nat = resources[nat_id]
    assert nat["sku"]["name"] == "Standard"
    assert nat["properties"]["publicIpAddresses"] == [{"id": ip_id}]
    assert resources[vnet_id]["properties"]["addressSpace"]["addressPrefixes"] == ["10.42.16.0/24"]
    subnet = resources[subnet_id]["properties"]
    assert subnet["addressPrefix"] == "10.42.16.0/26"
    assert subnet["natGateway"]["id"] == nat_id
    assert [d["properties"]["serviceName"].lower() for d in subnet["delegations"]] == [
        "microsoft.web/serverfarms"
    ]
    assert subnet["serviceEndpoints"] == [{"service": storage_endpoint}]


@pytest.mark.parametrize("subnet_prefix", ["10.42.16.0/29", "fd00::/24"])
def test_subnet_unsuitable_for_regional_app_service_integration_is_rejected(
    bicep, tmp_path, subnet_prefix
):
    result = snapshot(bicep, tmp_path, "Microsoft.Storage", subnet_prefix)
    assert result.returncode != 0
    assert "App Service integration requires an IPv4 subnet of /28 or larger." in (
        result.stderr + result.stdout
    )
