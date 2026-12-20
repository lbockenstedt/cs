"""Workspace OAuth requests accept both input formats and use compact wire IDs."""
import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from aruba import ArubaClient


@pytest.fixture(params=["spoke", "local"])
def client_class(request):
    """Exercise both deployed copies without importing conflicting app packages."""
    if request.param == "spoke":
        return ArubaClient
    path = Path(__file__).resolve().parents[2] / "webui-local/app/aruba.py"
    spec = importlib.util.spec_from_file_location("_workspace_oauth_local", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.ArubaClient


@pytest.mark.parametrize("form", ["compact", "hyphenated", "uppercase"])
def test_workspace_oauth_uses_compact_id_and_preserves_client_credentials(form, client_class):
    """A documented token endpoint must receive compact hexadecimal workspace IDs."""
    workspace = uuid.uuid4()
    identifier = str(workspace) if form == "hyphenated" else workspace.hex
    if form == "uppercase":
        identifier = identifier.upper()
    requests = []

    def transport(request):
        """Reject a malformed workspace path before issuing any fake token."""
        requests.append(request)
        expected = f"https://global.api.greenlake.hpe.com/authorization/v2/oauth2/{workspace.hex}/token"
        if str(request.url) != expected:
            return httpx.Response(401)
        assert parse_qs(request.content.decode()) == {
            "grant_type": ["client_credentials"], "client_id": ["test-client"],
            "client_secret": ["test-secret"],
        }
        return httpx.Response(200, json={"access_token": "test-token", "expires_in": 900})

    async def exchange():
        """Exercise the real token exchange against a counting fake HTTP transport."""
        client = client_class({"api_version": "new_central", "workspace_id": identifier,
                              "client_id": "test-client", "client_secret": "test-secret"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            return await client._ensure_token(http)

    assert asyncio.run(exchange()) == "test-token"
    assert [request.method for request in requests] == ["POST"]
