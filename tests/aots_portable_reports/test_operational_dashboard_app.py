"""Offline deployment-contract checks for the operational dashboard."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy/operational-dashboard/app.bicep"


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


def test_dashboard_is_private_by_default_and_uses_managed_identity(template):
    assert template["parameters"]["publicAccessEnabled"]["defaultValue"] is False
    resources = template["resources"]
    assert all(item["type"] != "Microsoft.ManagedIdentity/userAssignedIdentities" for item in resources)
    app = next(item for item in resources if item["type"] == "Microsoft.Web/sites")
    assert app["identity"]["type"] == "UserAssigned"
    assert app["properties"]["httpsOnly"] is True
    assert app["properties"]["siteConfig"]["ftpsState"] == "Disabled"
    assert app["properties"]["siteConfig"]["healthCheckPath"] == "/health"
    assert app["properties"]["outboundVnetRouting"]["allTraffic"] is True
    settings = {
        setting["name"]: setting["value"]
        for setting in app["properties"]["siteConfig"]["appSettings"]
    }
    for key in ("AOTS_DASHBOARD_HTPASSWD", "SNOWFLAKE_PASSWORD", "ADLS_SAS_TOKEN"):
        assert "@Microsoft.KeyVault(SecretUri=" in settings[key]


def test_only_gateway_gets_public_port_and_password_record(template):
    containers = [
        item["properties"]
        for item in template["resources"]
        if item["type"] == "Microsoft.Web/sites/sitecontainers"
    ]
    gateway = next(container for container in containers if container["isMain"])
    dashboard = next(container for container in containers if not container["isMain"])
    assert gateway["targetPort"] == "8080"
    assert dashboard["targetPort"] == "8000"
    assert gateway["authType"] == dashboard["authType"] == "UserAssigned"
    assert gateway["inheritAppSettingsAndConnectionStrings"] is False
    assert dashboard["inheritAppSettingsAndConnectionStrings"] is False
    assert gateway["environmentVariables"] == [
        {"name": "AOTS_DASHBOARD_HTPASSWD", "value": "AOTS_DASHBOARD_HTPASSWD"}
    ]
