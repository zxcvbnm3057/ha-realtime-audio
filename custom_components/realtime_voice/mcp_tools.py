"""Discover and invoke explicitly configured MCP tools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import logging
import re
from typing import TYPE_CHECKING

import httpx2
from mcp import MCPError
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams, Tool

from .providers import Json

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExternalTool:
    schema: Json
    invoke: Callable[[Json], Awaitable[Json]]
    server: str


def model_name(server: str, tool: str) -> str:
    label = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{server}_{tool}")[:40]
    suffix = sha256(f"{server}\0{tool}".encode()).hexdigest()[:16]
    return f"mcp_{label}_{suffix}"


def request_auth(config: Json) -> tuple[dict[str, str], httpx2.Auth | None]:
    auth = config["auth"]
    match auth["type"]:
        case "bearer":
            return {"Authorization": f"Bearer {auth['token']}"}, None
        case "api_key":
            return {auth["header"]: auth["key"]}, None
        case "basic":
            return {}, httpx2.BasicAuth(auth["username"], auth["password"])
        case "none":
            return {}, None
        case _:
            raise ValueError("Unsupported MCP authentication type")


@asynccontextmanager
async def remote_session(config: Json) -> AsyncIterator[ClientSession]:
    headers, auth = request_auth(config)

    def client_factory(**kwargs) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(follow_redirects=False, **kwargs)

    if config["transport"] == "sse":
        async with sse_client(
            config["url"], headers=headers, auth=auth, httpx_client_factory=client_factory,
        ) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session
        return
    async with (
        client_factory(headers=headers, auth=auth) as client,
        streamable_http_client(config["url"], http_client=client) as streams,
        ClientSession(*streams) as session,
    ):
        await session.initialize()
        yield session


async def iter_remote_tools(session: ClientSession) -> AsyncIterator[Tool]:
    params = None
    for _ in range(20):
        page = await session.list_tools(params=params)
        for tool in page.tools:
            yield tool
        if not page.next_cursor:
            return
        params = PaginatedRequestParams(cursor=page.next_cursor)
    raise ToolListError("MCP tool list exceeded the pagination limit")


class ToolListError(Exception):
    """The MCP tool list could not be loaded completely."""


async def _remote_tools(alias: str, config: Json) -> list[ExternalTool]:
    def build(name: str, description: str, parameters: Json) -> ExternalTool:
        async def invoke(arguments: Json) -> Json:
            try:
                async with remote_session(config) as session:
                    result = await session.call_tool(name, arguments)
            except (httpx2.HTTPError, MCPError, ExceptionGroup) as exc:
                _LOGGER.warning("MCP server %s tool call failed: %s", alias, type(exc).__name__)
                return {"error": "mcp_call_failed"}
            return {"result": result.model_dump(mode="json", by_alias=True, exclude_none=True),
                    "error": bool(result.is_error)}

        return ExternalTool({"name": model_name(alias, name), "description": description,
                             "parameters": parameters}, invoke, alias)

    allowed = set(config["tools"])
    found = {}
    async with remote_session(config) as session:
        async for tool in iter_remote_tools(session):
            if tool.name in allowed:
                found[tool.name] = build(tool.name, tool.description or tool.name, tool.input_schema)
            if found.keys() == allowed:
                break
    _warn_missing(alias, allowed - found.keys())
    return [found[name] for name in sorted(found)]


def _warn_missing(alias: str, missing: set[str]) -> None:
    if missing:
        _LOGGER.warning("Configured MCP tools unavailable on %s: %s", alias, ", ".join(sorted(missing)))


async def discover(
    hass: HomeAssistant, llm_context: llm.LLMContext, servers: dict[str, Json],
) -> tuple[list[ExternalTool], dict[str, Json]]:
    # Use HA's serializer for schemas from its registered MCP API instances.
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    async def load(alias: str, config: Json) -> list[ExternalTool] | str:
        try:
            async with asyncio.timeout(8):
                if "ha_api" not in config:
                    return await _remote_tools(alias, config)

                api_id = config["ha_api"]
                api = await llm.async_get_api(hass, api_id, llm_context)
                allowed = set(config["tools"])
                tools = {tool.name: tool for tool in api.tools if tool.name in allowed}
                _warn_missing(alias, allowed - tools.keys())

                def build(name: str) -> ExternalTool:
                    tool = tools[name]

                    async def invoke(arguments: Json) -> Json:
                        current = await llm.async_get_api(hass, api_id, llm_context)
                        result = await current.async_call_tool(llm.ToolInput(
                            tool_name=name, tool_args=arguments, external=True,
                        ))
                        return {"result": result.data, "error": result.error}

                    parameters = probatio.to_openapi(
                        tool.parameters, custom_serializer=api.custom_serializer or llm.selector_serializer,
                        openapi_version="3.1.0",
                    )
                    return ExternalTool({"name": model_name(alias, name),
                                         "description": tool.description or name,
                                         "parameters": parameters}, invoke, alias)

                return [build(name) for name in sorted(tools)]
        except (HomeAssistantError, httpx2.HTTPError, MCPError, ToolListError, TimeoutError, ExceptionGroup) as exc:
            reason = _discovery_failure(exc)
            _LOGGER.warning("MCP server %s discovery failed: %s", alias, reason)
            return reason

    aliases = sorted(servers)
    results = await asyncio.gather(*(load(alias, servers[alias]) for alias in aliases))
    tools = []
    reports = {}
    for alias, result in zip(aliases, results, strict=True):
        if isinstance(result, str):
            reports[alias] = {"status": "failed", "reason": result}
        else:
            tools.extend(result)
            expected = len(servers[alias]["tools"])
            status = "ready" if len(result) == expected else "missing_tools"
            reports[alias] = {"status": status, "loaded": len(result), "expected": expected}
    return tools, reports


def _discovery_failure(exc: Exception) -> str:
    if isinstance(exc, ExceptionGroup):
        return ", ".join(dict.fromkeys(_discovery_failure(child) for child in exc.exceptions))
    if isinstance(exc, httpx2.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__
