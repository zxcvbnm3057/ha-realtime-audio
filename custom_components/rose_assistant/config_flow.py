"""Configure models and MCP tools from the Home Assistant UI."""

import asyncio
from typing import Any
from uuid import uuid4

import httpx2
from mcp import MCPError
import probatio as p
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, ConfigSubentryFlow, SubentryFlowResult
from homeassistant.core import Context
from homeassistant.data_entry_flow import Optional, Required
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.selector import SelectSelector, TextSelector

from . import DEFAULT_PROMPT, DOMAIN, MODEL_SCHEMA, OPTIONS_SCHEMA, legacy_models, model_title
from .mcp_config import MCP_CONNECTION_SCHEMA, MCP_SERVERS_SCHEMA
from .mcp_tools import ToolListError, iter_remote_tools, remote_session
from .providers import PROVIDERS
from .text_protocols import TEXT_PROTOCOLS

PASSWORD = TextSelector({"type": "password"})


class RoseAssistantConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one model service per entry."""

    VERSION = 4

    @classmethod
    def async_get_supported_subentry_types(cls, config_entry):
        return {} if config_entry.data.get("kind") == "text" else {"mcp": McpFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._protocol_form("user", user_input)

    async def async_step_import(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        if "model_data" in user_input:
            await self.async_set_unique_id(user_input["migration_id"])
            self._abort_if_unique_id_configured()
            model = MODEL_SCHEMA(user_input["model_data"])
            return self.async_create_entry(title=model_title(model), data=model)
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        options = OPTIONS_SCHEMA(user_input)
        primary, *additional = legacy_models(options)
        for model in additional:
            self.hass.async_create_task(self.hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "import"}, data={
                    "model_data": model, "migration_id": f"yaml:{model['kind']}:{model['provider']}",
                },
            ))
        return self.async_create_entry(
            title=model_title(primary), data=primary,
            subentries=[{"title": name, "data": config, "subentry_type": "mcp", "unique_id": None}
                        for name, config in options["mcp_servers"].items()],
            description_placeholders={"chat_url": "/rose-assistant-chat"},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._protocol_form("reconfigure", user_input)

    def _saved_model(self) -> dict[str, Any]:
        return dict(self._get_reconfigure_entry().data) if self.source == "reconfigure" else {}

    async def _protocol_form(self, step: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        if user_input is not None:
            self._protocol = user_input["protocol"]
            if self._protocol == "realtime":
                return await self.async_step_vendor()
            return await self.async_step_model_details()
        saved = self._saved_model()
        labels = {"realtime": "Realtime WebSocket (Voice)", "responses": "Responses (Text)",
                  "chat_completions": "Chat Completions (Text)"}
        choices = list(labels)
        if saved:
            choices = ["realtime"] if saved["kind"] == "voice" else list(TEXT_PROTOCOLS)
        default = saved.get("protocol", "realtime")
        return self.async_show_form(step_id=step, last_step=False, data_schema=p.Schema({
            p.Required("protocol", default=default): SelectSelector({"mode": "list", "options": [
                {"value": protocol, "label": labels[protocol]} for protocol in choices
            ]}),
        }))

    async def async_step_vendor(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._provider = user_input["provider"]
            return await self.async_step_model_details()
        providers = PROVIDERS
        labels = {"openai": "OpenAI", "qwen": "Qwen"}
        saved_provider = self._saved_model().get("provider")
        default = saved_provider if saved_provider in providers else next(iter(providers))
        return self.async_show_form(step_id="vendor", last_step=False, data_schema=p.Schema({
            p.Required("provider", default=default): SelectSelector({"mode": "list", "options": [
                {"value": name, "label": labels[name]} for name in providers
            ]}),
        }))

    async def async_step_model_details(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry() if self.source == "reconfigure" else None
        saved = self._saved_model()
        voice = self._protocol == "realtime"
        same_protocol = saved.get("provider") == self._provider if voice else saved.get("protocol") == self._protocol
        previous = saved if same_protocol else {}
        values = user_input if user_input is not None else previous
        errors = {}
        if user_input is not None:
            key = values.get("api_key", "").strip() or saved.get("api_key", "")
            if not key:
                errors["api_key"] = "missing_api_key"
            if not values["model_id"].strip():
                errors["model_id"] = "missing_model_id"
            if not errors:
                data = {"kind": "voice" if voice else "text",
                        "model": values["model_id"].strip(), "api_key": key,
                        "instructions": values["instructions"]}
                data.update({field: value for field in ("endpoint", "model_name", "alias", "voice")
                             if (value := values.get(field, "").strip())})
                if voice:
                    data["provider"] = self._provider
                    data["conversation_idle_seconds"] = values["conversation_idle_seconds"]
                    data.update({key: saved[key] for key in ("opening_delay_ms", "playback_idle_ms") if key in saved})
                    if "turn_mode" in previous:
                        data["turn_mode"] = previous["turn_mode"]
                else:
                    data.update(protocol=self._protocol, llm_apis=values.get("llm_apis", []))
                    if self._protocol == "chat_completions" and values.get("disable_thinking"):
                        data["disable_thinking"] = True
                try:
                    data = MODEL_SCHEMA(data)
                except vol.Invalid as exc:
                    errors["endpoint" if exc.path == ["endpoint"] else "base"] = (
                        "invalid_endpoint" if exc.path == ["endpoint"] else "invalid_settings"
                    )
                else:
                    title = model_title(data)
                    if entry:
                        return self.async_update_and_abort(entry, title=title, data=data)
                    return self.async_create_entry(
                        title=title, data=data, description=None if voice else "text",
                        description_placeholders={"chat_url": "/rose-assistant-chat"} if voice else None,
                    )
        default_model = PROVIDERS[self._provider].model if voice else ""
        endpoint_marker = p.Optional if voice else p.Required
        fields = {
            p.Required("model_id", description={"suggested_value": values.get("model_id", previous.get("model", default_model))}): str,
            p.Optional("model_name", description={"suggested_value": values.get("model_name", "")}): str,
            p.Optional("alias", description={"suggested_value": values.get("alias", "")}): str,
            p.Optional("api_key"): PASSWORD,
            endpoint_marker("endpoint", description={"suggested_value": values.get("endpoint", "")}): str,
            p.Required("instructions", default=values.get("instructions", saved.get("instructions", DEFAULT_PROMPT))):
                TextSelector({"multiline": True}),
        }
        if voice:
            fields[p.Optional("voice", description={"suggested_value": values.get("voice", PROVIDERS[self._provider].voice)})] = str
            fields[p.Required("conversation_idle_seconds", default=values.get("conversation_idle_seconds", 60))] = int
        else:
            if self._protocol == "chat_completions":
                fields[p.Optional("disable_thinking", default=values.get("disable_thinking", False))] = bool
            apis = [{"value": api.id, "label": api.name} for api in llm.async_get_apis(self.hass)]
            if apis:
                fields[p.Optional("llm_apis", default=[
                    api_id for api_id in values.get("llm_apis", saved.get("llm_apis", []))
                    if any(api["value"] == api_id for api in apis)
                ])] = SelectSelector({"options": apis, "multiple": True})
        return self.async_show_form(
            step_id="model_details" if voice else "text_model_details", errors=errors, data_schema=p.Schema(fields),
        )

    async def async_step_text_model_details(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_model_details(user_input)

class McpFlow(ConfigSubentryFlow):
    def __init__(self) -> None:
        self._mcp_connection: dict[str, Any] = {}
        self._mcp_tools: list[str] = []
        self._selected_tools: list[str] = []
        self._saved: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self.async_step_mcp_server(user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        item = self._get_reconfigure_subentry()
        self._saved = dict(item.data)
        self._selected_tools = list(self._saved["tools"])
        return await self.async_step_mcp_server(user_input)

    async def async_step_mcp_server(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        values = user_input or {}
        errors = {}
        if user_input is not None:
            if values["auth_type"] == "ha_api":
                server = {"ha_api": values["ha_api"].strip()}
            else:
                auth_type = values["auth_type"]
                auth = {"type": auth_type}
                previous = self._saved.get("auth", {})
                if previous.get("type") == auth_type and self._saved.get("url") == values["endpoint"].strip():
                    auth.update(previous)
                for field in {"bearer": ("token",), "api_key": ("header", "key"),
                              "basic": ("username", "password")}.get(auth_type, ()):
                    if value := values.get(field):
                        auth[field] = value
                server = {"url": values["endpoint"].strip(), "transport": values["transport"],
                          "auth": auth}
            try:
                connection = MCP_CONNECTION_SCHEMA(server)
            except vol.Invalid:
                errors["base"] = "invalid_mcp"
            else:
                try:
                    async with asyncio.timeout(8):
                        names = await self._list_mcp_tools(connection)
                except (HomeAssistantError, httpx2.HTTPError, MCPError, ToolListError, TimeoutError, ExceptionGroup):
                    errors["base"] = "mcp_connection_failed"
                else:
                    self._mcp_tools = sorted({name for name in names if 0 < len(name) <= 128})
                    if self._mcp_tools:
                        self._mcp_connection = connection
                        return await self.async_step_mcp_tools()
                    errors["base"] = "no_tools_found"

        if user_input is None and self._saved:
            old_auth = self._saved.get("auth", {})
            values = {"endpoint": self._saved.get("url", ""), "ha_api": self._saved.get("ha_api", ""),
                      "transport": self._saved.get("transport", "streamable_http"),
                      "header": old_auth.get("header", ""), "username": old_auth.get("username", ""),
                      "auth_type": "ha_api" if "ha_api" in self._saved else old_auth.get("type", "none")}
        direct = {"field": "auth_type", "operator": "not_eq", "value": "ha_api"}
        schema = p.Schema({
            p.Required("auth_type", default=values.get("auth_type", "none")):
                SelectSelector({"options": ["none", "bearer", "api_key", "basic", "ha_api"], "mode": "list"}),
            Required("endpoint", visible=direct): str,
            Required("transport", default="streamable_http", visible=direct):
                SelectSelector({"options": ["streamable_http", "sse"]}),
            Required("ha_api", visible={"field": "auth_type", "value": "ha_api"}): str,
            Optional("token", visible={"field": "auth_type", "value": "bearer"}): PASSWORD,
            Optional("header", visible={"field": "auth_type", "value": "api_key"}): str,
            Optional("key", visible={"field": "auth_type", "value": "api_key"}): PASSWORD,
            Required("username", visible={"field": "auth_type", "value": "basic"}): str,
            Optional("password", visible={"field": "auth_type", "value": "basic"}): PASSWORD,
        })
        return self.async_show_form(
            step_id="mcp_server", errors=errors, last_step=False,
            data_schema=self.add_suggested_values_to_schema(schema, {
                key: values[key] for key in ("endpoint", "transport", "ha_api", "header", "username")
                if key in values
            }),
        )

    async def _list_mcp_tools(self, connection: dict[str, Any]) -> list[str]:
        if "ha_api" in connection:
            api = await llm.async_get_api(self.hass, connection["ha_api"], llm.LLMContext(
                platform=DOMAIN, context=Context(user_id=self.context.get("user_id")),
                language=self.hass.config.language, assistant="conversation", device_id=None,
            ))
            return [tool.name for tool in api.tools]
        async with remote_session(connection) as session:
            return [tool.name async for tool in iter_remote_tools(session)]

    async def async_step_mcp_tools(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors = {}
        selected = user_input["tools"] if user_input is not None else [
            name for name in self._selected_tools if name in self._mcp_tools
        ]
        if user_input is not None:
            if 1 <= len(selected) <= 64 and len(set(selected)) == len(selected) and set(selected) <= set(self._mcp_tools):
                self._selected_tools = selected
                return await self.async_step_mcp_name()
            errors["tools"] = "invalid_tool_selection"
        return self.async_show_form(step_id="mcp_tools", errors=errors, last_step=False, data_schema=p.Schema({
            p.Required("tools", default=selected): SelectSelector({
                "options": self._mcp_tools, "multiple": True, "mode": "list",
            }),
        }))

    async def async_step_mcp_name(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        errors = {}
        current = self._get_reconfigure_subentry() if self.source == "reconfigure" else None
        if user_input is not None:
            entry = self._get_entry()
            other = [item for item in entry.get_subentries_of_type("mcp") if item != current]
            name = user_input["name"].strip()
            try:
                if len(other) >= 8 or any(item.title == name for item in other):
                    raise vol.Invalid("Duplicate name or too many MCP servers")
                data = MCP_SERVERS_SCHEMA({name: {
                    **self._mcp_connection, "tools": self._selected_tools, "revision": uuid4().hex,
                }})[name]
            except vol.Invalid:
                errors["name"] = "invalid_mcp_name"
            else:
                if current:
                    return self.async_update_and_abort(entry, current, title=name, data=data)
                return self.async_create_entry(title=name, data=data)
        return self.async_show_form(step_id="mcp_name", errors=errors, data_schema=p.Schema({
            p.Required("name", description={"suggested_value": current.title if current else ""}): str,
        }))
