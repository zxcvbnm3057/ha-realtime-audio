"""Configuration for remote MCP tools."""

import re
from urllib.parse import urlsplit

import voluptuous as vol


def _secret(value: str) -> str:
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise vol.Invalid("Expected a nonempty value without control characters")
    return value


def _header(value: str) -> str:
    if value.lower() in {"host", "content-length", "transfer-encoding", "connection",
                         "accept", "content-type", "mcp-session-id", "mcp-protocol-version"}:
        raise vol.Invalid("Reserved MCP request header")
    return value


_VALUE = vol.All(str, _secret)
AUTH_SCHEMA = vol.Any(
    {vol.Required("type"): "none"},
    {vol.Required("type"): "bearer", vol.Required("token"): _VALUE},
    {vol.Required("type"): "api_key",
     vol.Optional("header", default="X-API-Key"): vol.All(
         vol.Match(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z"), _header,
     ),
     vol.Required("key"): _VALUE},
    {vol.Required("type"): "basic", vol.Required("username"): _VALUE,
     vol.Required("password"): _VALUE},
)
_TOOLS = vol.All([vol.All(str, vol.Length(min=1, max=128))], vol.Length(min=1, max=64), vol.Unique())


def _validate_endpoint(config: dict) -> dict:
    try:
        url = urlsplit(config["url"])
        _ = url.port
    except ValueError as exc:
        raise vol.Invalid("Invalid MCP endpoint URL") from exc
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.fragment or re.search(r"[\s\\]", config["url"])):
        raise vol.Invalid("Expected an HTTP(S) MCP URL without user information or fragments")
    if config["auth"]["type"] != "none" and url.scheme != "https":
        raise vol.Invalid("MCP endpoints with credentials require HTTPS")
    return config


MCP_CONNECTION_SCHEMA = vol.Any(
    vol.Schema({
        vol.Required("ha_api"): vol.Match(r"^mcp-[a-zA-Z0-9_-]+\Z"),
    }),
    vol.All(vol.Schema({
        vol.Required("url"): str,
        vol.Optional("transport", default="streamable_http"): vol.In(("streamable_http", "sse")),
        vol.Optional("auth", default=lambda: {"type": "none"}): AUTH_SCHEMA,
    }), _validate_endpoint),
)


def _validate_server(config: dict) -> dict:
    values = dict(config)
    tools = _TOOLS(values.pop("tools", None))
    revision = values.pop("revision", None)
    result = {**MCP_CONNECTION_SCHEMA(values), "tools": tools}
    if revision is not None:
        result["revision"] = vol.Match(r"^[0-9a-f]{32}\Z")(revision)
    return result


MCP_SERVERS_SCHEMA = vol.All({
    vol.All(str, _secret, vol.Length(max=40)): _validate_server,
}, vol.Length(max=8))
