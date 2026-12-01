"""Home Assistant integration for realtime speech-to-speech providers."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import probatio
import voluptuous as vol

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .mcp_config import MCP_SERVERS_SCHEMA
from .providers import PROVIDERS, Settings
from .websocket import WS_URL, VoiceSettings, VoiceSocketView, VoiceTicketView, VoiceWebView

DOMAIN = "realtime_voice"
DEFAULT_PROMPT = (
    "You are Home Assistant's voice assistant. Reply briefly in the user's language. "
    "Use Home Assistant tools to check or change devices. Never claim an action succeeded "
    "unless its tool result confirms success."
)

PROVIDER_SCHEMA = vol.Schema({
    vol.Required("api_key"): vol.All(str, vol.Length(min=1)),
    vol.Optional("model"): vol.All(str, vol.Length(min=1)),
    vol.Optional("voice"): vol.All(str, vol.Length(min=1)),
})

def _validate_active_provider(options: dict[str, Any]) -> dict[str, Any]:
    if "active_provider" in options and options["active_provider"] not in options["providers"]:
        raise vol.Invalid("Active provider needs saved credentials", path=["active_provider"])
    return options


OPTIONS_SCHEMA = vol.All(vol.Schema({
    vol.Required("providers"): vol.All(
        {vol.In(PROVIDERS): PROVIDER_SCHEMA}, vol.Length(min=1)
    ),
    vol.Optional("active_provider"): vol.In(PROVIDERS),
    vol.Optional("instructions", default=DEFAULT_PROMPT): str,
    vol.Optional("device_control", default=True): bool,
    vol.Optional("mcp_servers", default=dict): MCP_SERVERS_SCHEMA,
    vol.Optional("conversation_idle_seconds", default=60): vol.All(int, vol.Range(min=5, max=600)),
}), _validate_active_provider)


def _validate_legacy_yaml(value: Any) -> dict[str, Any]:
    try:
        return OPTIONS_SCHEMA(value)
    except vol.Invalid as exc:
        raise probatio.Invalid("Invalid Realtime Voice YAML configuration", path=exc.path) from exc


CONFIG_SCHEMA = probatio.Schema({
    probatio.Optional(DOMAIN): _validate_legacy_yaml,
}, extra=probatio.ALLOW_EXTRA)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    socket = VoiceSocketView(hass)
    hass.data[DOMAIN] = socket
    hass.http.register_view(socket)
    hass.http.register_view(VoiceTicketView(
        lambda refresh_id: async_sign_path(
            hass, WS_URL, timedelta(seconds=20), refresh_token_id=refresh_id,
        ),
        lambda: list(socket.settings.providers) if socket.settings else [],
    ))
    hass.http.register_view(VoiceWebView(Path(__file__).parent / "web"))
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data=config[DOMAIN],
        ))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    options = OPTIONS_SCHEMA(dict(entry.data))
    saved = options["providers"]
    name = options.get("active_provider", next(iter(saved)))
    provider_options = saved[name]
    provider_type = PROVIDERS[name]
    provider = provider_type(Settings(
        provider_options["api_key"], provider_options.get("model", provider_type.model),
        provider_options.get("voice", provider_type.voice),
    ))
    hass.data[DOMAIN].settings = VoiceSettings(
        {name: provider}, options["instructions"], options["device_control"],
        options["mcp_servers"], options["conversation_idle_seconds"],
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    socket = hass.data[DOMAIN]
    socket.settings = None
    await socket.close_connections()
    return True
