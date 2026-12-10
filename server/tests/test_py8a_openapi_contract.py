"""Static OpenAPI contracts introduced by Py8a."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import yaml


def _schemas() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "docs" / "API.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    return cast(dict[str, Any], document["components"]["schemas"])


def test_device_mcp_response_is_a_strict_transport_tagged_union() -> None:
    schemas = _schemas()
    response = schemas["DeviceMcpServerConfigView"]

    assert response["oneOf"] == [
        {"$ref": "#/components/schemas/DeviceStdioMcpServerConfigView"},
        {"$ref": "#/components/schemas/DeviceRemoteMcpServerConfigView"},
    ]
    assert response["discriminator"] == {
        "propertyName": "transport",
        "mapping": {
            "stdio": "#/components/schemas/DeviceStdioMcpServerConfigView",
            "streamable_http": "#/components/schemas/DeviceRemoteMcpServerConfigView",
            "sse": "#/components/schemas/DeviceRemoteMcpServerConfigView",
        },
    }

    stdio = schemas["DeviceStdioMcpServerConfigView"]
    remote = schemas["DeviceRemoteMcpServerConfigView"]
    assert stdio["additionalProperties"] is False
    assert set(stdio["required"]) == {
        "name",
        "transport",
        "command",
        "args",
        "cwd",
        "env",
        "enabled_capabilities",
        "effective_status",
        "shadowed_by",
    }
    assert set(stdio["properties"]) == set(stdio["required"])
    assert stdio["properties"]["transport"]["enum"] == ["stdio"]

    assert remote["additionalProperties"] is False
    assert set(remote["required"]) == {
        "name",
        "transport",
        "url",
        "headers",
        "enabled_capabilities",
        "effective_status",
        "shadowed_by",
    }
    assert set(remote["properties"]) == set(remote["required"])
    assert remote["properties"]["transport"]["enum"] == [
        "streamable_http",
        "sse",
    ]


def test_connection_response_separates_definition_from_private_grant_state() -> None:
    schemas = _schemas()
    response = schemas["ConnectionView"]
    assert response["additionalProperties"] is False
    properties = response["properties"]
    assert {
        "authorization",
        "availability",
        "clear_pending",
        "provider_revocation",
        "catalog",
        "can_authorize",
        "can_manage",
        "revision",
    } <= set(properties)
    assert {"encrypted", "client_secret", "access_token", "refresh_token"}.isdisjoint(properties)
    assert properties["config"]["$ref"] == "#/components/schemas/ServerMcpServerConfig"
    assert set(schemas["ServerMcpServerConfig"]["discriminator"]["mapping"]) == {
        "stdio",
        "streamable_http",
        "sse",
    }
    assert schemas["SecretChange"]["properties"]["action"]["enum"] == ["keep", "replace", "clear"]
    assert (
        schemas["SecretChange"]["properties"]["values"]["additionalProperties"]["writeOnly"] is True
    )
    assert "ServerMcpResponse" not in schemas
