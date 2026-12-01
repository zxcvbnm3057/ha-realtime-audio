"""Configure models and MCP tools from the Home Assistant UI."""

from typing import Any

import probatio as p
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.selector import SelectSelector, TextSelector

from . import DEFAULT_PROMPT, DOMAIN, OPTIONS_SCHEMA
from .mcp_config import MCP_SERVERS_SCHEMA
from .providers import PROVIDERS

PASSWORD = TextSelector({"type": "password"})


class RealtimeVoiceConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a single Realtime Voice instance."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return self._provider_form("user", {}, user_input)

    async def async_step_import(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(title="Realtime Voice", data=OPTIONS_SCHEMA(user_input))

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure", menu_options=["providers", "mcp_server", "remove_mcp"],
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
            providers = {}
            for name in values["enabled_providers"]:
                previous = existing.get(name, {})
                key = values.get(f"{name}_api_key", "").strip() or previous.get("api_key")
                if not key:
                    errors[f"{name}_api_key"] = "missing_api_key"
                    continue
                providers[name] = {
                    "api_key": key,
                    **{field: values.get(f"{name}_{field}", "").strip() or getattr(PROVIDERS[name], field)
                       for field in ("model", "voice")},
                }
            if not values["enabled_providers"]:
                errors["enabled_providers"] = "no_provider"
            if not errors:
                try:
                    options = OPTIONS_SCHEMA({
                        **saved, "providers": providers,
                        **{key: values[key] for key in ("instructions", "device_control", "conversation_idle_seconds")},
                    })
                except vol.Invalid:
                    errors["base"] = "invalid_settings"
                else:
                    if step == "user":
                        return self.async_create_entry(title="Realtime Voice", data=options)
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data=options)

        fields: dict[Any, Any] = {
            p.Required("enabled_providers", default=values.get("enabled_providers", list(existing) or ["openai"])):
                SelectSelector({"options": [
                    {"value": "openai", "label": "OpenAI GPT Realtime"},
                    {"value": "qwen", "label": "Qwen Audio Realtime"},
                ], "multiple": True}),
        }
        for name, provider in PROVIDERS.items():
            fields[p.Optional(f"{name}_api_key")] = PASSWORD
            for field in ("model", "voice"):
                key = f"{name}_{field}"
                fields[p.Optional(key, default=values.get(key, existing.get(name, {}).get(field, getattr(provider, field))))] = str
        fields.update({
            p.Required("instructions", default=values.get("instructions", saved.get("instructions", DEFAULT_PROMPT))):
                TextSelector({"multiline": True}),
            p.Required("device_control", default=values.get("device_control", saved.get("device_control", True))): bool,
            p.Required("conversation_idle_seconds", default=values.get(
                "conversation_idle_seconds", saved.get("conversation_idle_seconds", 60),
            )): int,
        })
        return self.async_show_form(step_id=step, data_schema=p.Schema(fields), errors=errors)

    async def async_step_mcp_server(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        servers = dict(entry.data.get("mcp_servers", {}))
        values = user_input or {}
        errors = {}
        if user_input is not None:
            alias = values["alias"].strip()
            tools = [tool.strip() for tool in values["tools"].split(",") if tool.strip()]
            if values["auth_type"] == "ha_api":
                server = {"ha_api": values["endpoint"].strip(), "tools": tools}
            else:
                auth_type = values["auth_type"]
                auth = {"type": auth_type}
                for field in {"bearer": ("token",), "api_key": ("header", "key"),
                              "basic": ("username", "password")}.get(auth_type, ()):
                    if value := values.get(field):
                        auth[field] = value
                server = {"url": values["endpoint"].strip(), "transport": values["transport"],
                          "auth": auth, "tools": tools}
            try:
                servers = MCP_SERVERS_SCHEMA({**servers, alias: server})
            except vol.Invalid:
                errors["base"] = "invalid_mcp"
            else:
                return self.async_update_reload_and_abort(entry, data_updates={"mcp_servers": servers})

        return self.async_show_form(step_id="mcp_server", errors=errors, data_schema=p.Schema({
            p.Required("alias", description={"suggested_value": values.get("alias", "")}): str,
            p.Required("endpoint", description={"suggested_value": values.get("endpoint", "")}): str,
            p.Required("tools", description={"suggested_value": values.get("tools", "")}): str,
            p.Required("transport", default=values.get("transport", "streamable_http")):
                SelectSelector({"options": ["streamable_http", "sse"]}),
            p.Required("auth_type", default=values.get("auth_type", "none")):
                SelectSelector({"options": ["none", "bearer", "api_key", "basic", "ha_api"]}),
            p.Optional("token"): PASSWORD,
            p.Optional("header"): str,
            p.Optional("key"): PASSWORD,
            p.Optional("username"): str,
            p.Optional("password"): PASSWORD,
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
