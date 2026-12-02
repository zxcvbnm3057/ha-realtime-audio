import importlib
from contextlib import asynccontextmanager
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
import voluptuous as vol

from test_turn import package

mcp_config = importlib.import_module(f"{package.__name__}.mcp_config")
mcp_tools = importlib.import_module(f"{package.__name__}.mcp_tools")


class McpConfigTests(unittest.TestCase):
    def test_connection_can_be_validated_before_tool_filter_and_name(self):
        connection = mcp_config.MCP_CONNECTION_SCHEMA({"url": "https://example.invalid/mcp"})
        self.assertEqual(connection["auth"], {"type": "none"})
        with self.assertRaises(vol.Invalid):
            mcp_config.MCP_SERVERS_SCHEMA({"My Calendar": connection})
        saved = mcp_config.MCP_SERVERS_SCHEMA({"My Calendar": {**connection, "tools": ["lookup"]}})
        self.assertEqual(saved["My Calendar"]["tools"], ["lookup"])

    def test_static_auth_config_builds_expected_headers(self):
        cases = (
            ({"type": "none"}, {}),
            ({"type": "bearer", "token": "example"}, {"Authorization": "Bearer example"}),
            ({"type": "api_key", "key": "example"}, {"X-API-Key": "example"}),
            ({"type": "basic", "username": "user", "password": "pass"},
             {"authorization": "Basic dXNlcjpwYXNz"}),
        )
        for config, expected in cases:
            with self.subTest(auth=config["type"]):
                server = mcp_config.MCP_SERVERS_SCHEMA({"example": {
                    "url": "https://example.invalid/mcp", "auth": config, "tools": ["lookup"],
                }})["example"]
                headers, auth = mcp_tools.request_auth(server)
                if auth is not None:
                    request = httpx2.Request("POST", server["url"])
                    headers = {"authorization": next(auth.auth_flow(request)).headers["authorization"]}
                self.assertEqual(headers, expected)

    def test_rejects_plain_http_credentials_and_non_mcp_api(self):
        for config in (
            {"url": "http://example.invalid/mcp", "auth": {"type": "bearer", "token": "example"}},
            {"ha_api": "homeassistant"},
        ):
            with self.assertRaises(vol.Invalid):
                mcp_config.MCP_SERVERS_SCHEMA({"example": {**config, "tools": ["lookup"]}})


class McpToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_voice_loads_native_assist_tools_without_mcp(self):
        modules = {name: ModuleType(name) for name in (
            "probatio", "homeassistant", "homeassistant.core", "homeassistant.exceptions",
            "homeassistant.helpers", "homeassistant.helpers.json",
        )}
        modules["probatio"].to_openapi = lambda schema, **_: schema
        modules["homeassistant.core"].Context = object
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
        modules["homeassistant.helpers.json"].json_dumps = importlib.import_module("json").dumps
        call = AsyncMock(return_value=SimpleNamespace(data={"ok": True}, error=False))
        api = SimpleNamespace(
            api_prompt="Use exposed devices", custom_serializer=None, async_call_tool=call,
            tools=[SimpleNamespace(name="HassTurnOn", description="Turn on", parameters={"type": "object"})],
        )
        get_api = AsyncMock(return_value=api)
        modules["homeassistant.helpers"].llm = SimpleNamespace(
            LLM_API_ASSIST="assist", LLMContext=SimpleNamespace, ToolInput=SimpleNamespace, async_get_api=get_api,
        )
        with patch.dict(sys.modules, modules):
            tools = importlib.import_module(f"{package.__name__}.tools")
            prompt, schema, dispatch, reports = await tools.prepare_tools(None, object(), "en", None, "Chat", {}, lambda _: False)
            result = await dispatch(tools.ToolCall("call_1", "HassTurnOn", '{"name":"Lamp"}'))
            denied = await dispatch(tools.ToolCall("call_2", "reload_config_entry", "{}"))
        self.assertEqual(get_api.await_args.args[1], "assist")
        self.assertEqual(prompt, "Chat\n\nUse exposed devices")
        self.assertEqual([tool["name"] for tool in schema], ["HassTurnOn"])
        self.assertEqual(reports, {})
        self.assertEqual(call.await_count, 1)
        self.assertEqual(call.await_args.args[0].tool_args, {"name": "Lamp"})
        self.assertEqual(result, {"result": {"ok": True}, "error": False})
        self.assertEqual(denied, {"error": "unknown_tool"})

    async def test_discovery_reports_denied_and_missing_tools_without_leaking_url(self):
        denied = httpx2.Response(401, request=httpx2.Request("POST", "https://example.invalid/mcp?secret=private"))
        error = httpx2.HTTPStatusError("private error body", request=denied.request, response=denied)
        modules = {name: ModuleType(name) for name in (
            "probatio", "homeassistant", "homeassistant.exceptions", "homeassistant.helpers",
        )}
        modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
        modules["homeassistant.helpers"].llm = SimpleNamespace()
        tool = mcp_tools.ExternalTool({"name": "lookup"}, AsyncMock(), "partial")
        with (patch.dict(sys.modules, modules),
              patch.object(mcp_tools, "_remote_tools", side_effect=[ExceptionGroup("private", [error]), [tool]]),
              self.assertLogs(mcp_tools._LOGGER, level="WARNING") as logs):
            loaded, report = await mcp_tools.discover(None, None, {
                "denied": {"tools": ["lookup"]},
                "partial": {"tools": ["lookup", "missing"]},
            })
        self.assertEqual(loaded, [tool])
        self.assertEqual(report, {
            "denied": {"status": "failed", "reason": "HTTP 401"},
            "partial": {"status": "missing_tools", "loaded": 1, "expected": 2},
        })
        self.assertNotIn("private", "\n".join(logs.output))

    async def test_allowlist_matches_paginated_names_and_dispatches_original_name(self):
        calls = []
        schema = {"type": "object"}

        class Server:
            async def list_tools(self, *, params):
                name = "other" if params is None else "events.list"
                return SimpleNamespace(
                    tools=[SimpleNamespace(name=name, description=None, input_schema=schema)],
                    next_cursor="next" if params is None else None,
                )

            async def call_tool(self, name, arguments):
                calls.append((name, arguments))
                return SimpleNamespace(is_error=False, model_dump=lambda **_: {"content": []})

        @asynccontextmanager
        async def connect(_):
            yield Server()

        with patch.object(mcp_tools, "remote_session", connect):
            tools = await mcp_tools._remote_tools("calendar", {"tools": ["events.list"]})
            self.assertEqual(len(tools), 1)
            self.assertRegex(tools[0].schema["name"], r"^[A-Za-z0-9_-]{1,64}$")
            self.assertEqual(await tools[0].invoke({"day": 1}), {"result": {"content": []}, "error": False})
        self.assertEqual(calls, [("events.list", {"day": 1})])
