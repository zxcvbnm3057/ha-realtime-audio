"""Configure models and MCP tools from the Home Assistant UI."""

import asyncio
from typing import Any
from uuid import uuid4

import httpx2
from mcp import MCPError
import probatio as p
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import Context
from homeassistant.data_entry_flow import Optional, Required
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.selector import SelectSelector, TextSelector

from . import DEFAULT_PROMPT, DOMAIN, OPTIONS_SCHEMA
from .mcp_config import MCP_CONNECTION_SCHEMA, MCP_SERVERS_SCHEMA
from .mcp_tools import ToolListError, iter_remote_tools, remote_session
from .providers import PROVIDERS
from .text_chat import TEXT_ENDPOINTS

PASSWORD = TextSelector({"type": "password"})


class RealtimeVoiceConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a single Realtime Voice instance."""

    VERSION = 1

    def __init__(self) -> None:
        self._mcp_connection: dict[str, Any] = {}
        self._mcp_tools: list[str] = []
        self._selected_tools: list[str] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return self._provider_form("user", {}, user_input)

    async def async_step_import(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title="Realtime Voice", data=OPTIONS_SCHEMA(user_input),
            description_placeholders={"chat_url": "/realtime-voice-chat"},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure", menu_options=["providers", "text_model", "mcp_server", "remove_mcp"],
            description_placeholders={"chat_url": "/realtime-voice-chat"},
        )

    async def async_step_providers(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self._provider_form("providers", dict(self._get_reconfigure_entry().data), user_input)

    def _provider_form(
        self, step: str, saved: dict[str, Any], user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        existing = saved.get("providers", {})
        values = user_input or {}
        errors = {}
        if user_input is not None:
            providers = dict(existing)
            selected = values["active_provider"]
            for name, provider in PROVIDERS.items():
                previous = existing.get(name, {})
                key = values.get(f"{name}_api_key", "").strip() or previous.get("api_key")
                if not key:
                    if name == selected:
                        errors[f"{name}_api_key"] = "missing_api_key"
                    continue
                providers[name] = {
                    "api_key": key,
                    **{field: values.get(f"{name}_{field}", "").strip() or previous.get(field, getattr(provider, field))
                       for field in ("model", "voice")},
                }
            if not errors:
                try:
                    options = OPTIONS_SCHEMA({
                        **saved, "providers": providers, "active_provider": selected,
                        **{key: values[key] for key in ("instructions", "conversation_idle_seconds")},
                    })
                except vol.Invalid:
                    errors["base"] = "invalid_settings"
                else:
                    if step == "user":
                        return self.async_create_entry(
                            title="Realtime Voice", data=options,
                            description_placeholders={"chat_url": "/realtime-voice-chat"},
                        )
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data=options)

        fields: dict[Any, Any] = {
            p.Required("active_provider", default=values.get(
                "active_provider", saved.get("active_provider", next(iter(existing), "openai")),
            )):
                SelectSelector({"options": [
                    {"value": "openai", "label": "OpenAI GPT Realtime"},
                    {"value": "qwen", "label": "Qwen Audio Realtime"},
                ], "mode": "list"}),
        }
        for name, provider in PROVIDERS.items():
            visible = {"field": "active_provider", "value": name}
            fields[Optional(f"{name}_api_key", visible=visible)] = PASSWORD
            for field in ("model", "voice"):
                key = f"{name}_{field}"
                default = values.get(key, existing.get(name, {}).get(field, getattr(provider, field)))
                fields[Optional(key, default=default, visible=visible)] = str
        fields.update({
            p.Required("instructions", default=values.get("instructions", saved.get("instructions", DEFAULT_PROMPT))):
                TextSelector({"multiline": True}),
            p.Required("conversation_idle_seconds", default=values.get(
                "conversation_idle_seconds", saved.get("conversation_idle_seconds", 60),
            )): int,
        })
        return self.async_show_form(step_id=step, data_schema=p.Schema(fields), errors=errors)

    async def async_step_text_model(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        saved = entry.data.get("text_chat", {})
        values = user_input or saved
        errors = {}
        if user_input is not None:
            key = values.get("api_key", "").strip()
            if not key and saved.get("provider") == values["provider"]:
                key = saved.get("api_key", "")
            if not key:
                errors["api_key"] = "missing_api_key"
            elif not values["model"].strip():
                errors["model"] = "invalid_settings"
            else:
                return self.async_update_reload_and_abort(entry, data_updates={"text_chat": {
                    "provider": values["provider"], "model": values["model"].strip(),
                    "api_key": key, "llm_apis": values.get("llm_apis", []),
                }})
        apis = [{"value": api.id, "label": api.name} for api in llm.async_get_apis(self.hass)]
        fields = {
            p.Required("provider", default=values.get("provider", "openai")):
                SelectSelector({"options": list(TEXT_ENDPOINTS), "mode": "list"}),
            p.Required("model", description={"suggested_value": values.get("model", "")}): str,
            p.Optional("api_key"): PASSWORD,
        }
        if apis:
            fields[p.Optional("llm_apis", default=[
                api_id for api_id in values.get("llm_apis", []) if any(api["value"] == api_id for api in apis)
            ])] = SelectSelector({"options": apis, "multiple": True})
        return self.async_show_form(step_id="text_model", errors=errors, data_schema=p.Schema(fields))

    async def async_step_mcp_server(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        values = user_input or {}
        errors = {}
        if user_input is not None:
            if values["auth_type"] == "ha_api":
                server = {"ha_api": values["ha_api"].strip()}
            else:
                auth_type = values["auth_type"]
                auth = {"type": auth_type}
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

        direct = {"field": "auth_type", "operator": "not_eq", "value": "ha_api"}
        schema = p.Schema({
            p.Required("auth_type", default=values.get("auth_type", "none")):
                SelectSelector({"options": ["none", "bearer", "api_key", "basic", "ha_api"], "mode": "list"}),
            Required("endpoint", visible=direct): str,
            Required("transport", default="streamable_http", visible=direct):
                SelectSelector({"options": ["streamable_http", "sse"]}),
            Required("ha_api", visible={"field": "auth_type", "value": "ha_api"}): str,
            Required("token", visible={"field": "auth_type", "value": "bearer"}): PASSWORD,
            Optional("header", visible={"field": "auth_type", "value": "api_key"}): str,
            Required("key", visible={"field": "auth_type", "value": "api_key"}): PASSWORD,
            Required("username", visible={"field": "auth_type", "value": "basic"}): str,
            Required("password", visible={"field": "auth_type", "value": "basic"}): PASSWORD,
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

    async def async_step_mcp_tools(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        selected = user_input["tools"] if user_input is not None else []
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

    async def async_step_mcp_name(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            entry = self._get_reconfigure_entry()
            servers = dict(entry.data.get("mcp_servers", {}))
            name = user_input["name"].strip()
            try:
                servers = MCP_SERVERS_SCHEMA({**servers, name: {
                    **self._mcp_connection, "tools": self._selected_tools, "revision": uuid4().hex,
                }})
            except vol.Invalid:
                errors["name"] = "invalid_mcp_name"
            else:
                return self.async_update_reload_and_abort(entry, data_updates={"mcp_servers": servers})
        return self.async_show_form(step_id="mcp_name", errors=errors, data_schema=p.Schema({
            p.Required("name"): str,
        }))

    async def async_step_remove_mcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        servers = dict(entry.data.get("mcp_servers", {}))
        if not servers:
            return self.async_abort(reason="no_mcp_servers")
        if user_input is not None:
            servers.pop(user_input["alias"], None)
            return self.async_update_reload_and_abort(entry, data_updates={"mcp_servers": servers})
        return self.async_show_form(step_id="remove_mcp", data_schema=p.Schema({
            p.Required("alias"): SelectSelector({"options": sorted(servers)}),
        }))
