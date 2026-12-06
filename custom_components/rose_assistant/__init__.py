"""Home Assistant integration for realtime speech-to-speech providers."""

from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import probatio
import voluptuous as vol

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry, ConfigSubentry
from homeassistant.components import frontend, panel_custom
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .mcp_config import MCP_SERVERS_SCHEMA
from .providers import PROVIDERS, Settings
from .text_protocols import TEXT_BASES, TEXT_PROTOCOLS, migrate_text_settings
from .websocket import (
    MAX_VOICE_TIMER_MS, VOICE_TIMERS, VoiceInstructionsView, VoiceSettings, VoiceSocketView, VoiceStatusView, VoiceWebView,
)

DOMAIN = "rose_assistant"
PANEL_PATH = "rose-assistant-chat"
DEFAULT_PROMPT = (
    "You are Home Assistant's voice assistant. Reply briefly in the user's language. "
    "Use Home Assistant tools to check or change devices. Never claim an action succeeded "
    "unless its tool result confirms success."
)
PLATFORMS = ["conversation", "binary_sensor", "switch", "number"]
def _validate_model_endpoint(data: dict[str, Any]) -> dict[str, Any]:
    if data["kind"] == "voice":
        if data.get("provider") not in PROVIDERS or "protocol" in data:
            raise vol.Invalid("Invalid realtime provider", path=["provider"])
        if data.get("turn_mode") == "smart_turn_v2" and data["provider"] != "qwen":
            raise vol.Invalid("Smart Turn requires Qwen", path=["turn_mode"])
    else:
        if "protocol" not in data or "provider" in data:
            raise vol.Invalid("Text models require a protocol", path=["protocol"])
        if "endpoint" not in data:
            raise vol.Invalid("Text models require a full endpoint", path=["endpoint"])
    if "endpoint" not in data:
        return data
    try:
        endpoint = data["endpoint"]
        url = urlsplit(endpoint)
        _ = url.port
        if (url.scheme == ("wss" if data["kind"] == "voice" else "https") and url.hostname
                and url.username is None and not url.fragment and "\\" not in endpoint
                and not any(char.isspace() or ord(char) < 32 for char in endpoint)):
            return data
    except ValueError:
        pass
    raise vol.Invalid("Invalid model URL", path=["endpoint"])


MODEL_SCHEMA = vol.All(vol.Schema({
    vol.Required("kind"): vol.In(("voice", "text")),
    vol.Optional("provider"): str,
    vol.Required("model"): vol.All(str, vol.Length(min=1)),
    vol.Optional("model_name"): vol.All(str, vol.Length(min=1)),
    vol.Optional("alias"): vol.All(str, vol.Length(min=1)),
    vol.Optional("protocol"): vol.In(TEXT_PROTOCOLS),
    vol.Required("api_key"): vol.All(str, vol.Length(min=1)),
    vol.Optional("endpoint"): str,
    vol.Optional("disable_thinking"): bool,
    vol.Optional("voice"): vol.All(str, vol.Length(min=1)),
    vol.Optional("instructions", default=DEFAULT_PROMPT): str,
    vol.Optional("llm_apis", default=list): [str],
    vol.Optional("conversation_idle_seconds", default=60): vol.All(int, vol.Range(min=5, max=600)),
    vol.Optional("turn_mode"): vol.In(("auto", "vad", "smart_turn_v2")),
    **{vol.Optional(key): vol.All(int, vol.Range(min=0, max=MAX_VOICE_TIMER_MS)) for key in VOICE_TIMERS},
}), _validate_model_endpoint)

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
    vol.Optional("text_chat"): vol.Schema({
        vol.Required("provider"): vol.In({provider for endpoints in TEXT_BASES.values() for provider in endpoints}),
        vol.Required("model"): vol.All(str, vol.Length(min=1)),
        vol.Required("api_key"): vol.All(str, vol.Length(min=1)),
        vol.Optional("llm_apis", default=list): [str],
    }),
    vol.Optional("instructions", default=DEFAULT_PROMPT): str,
    vol.Optional("device_control", default=True): bool,
    vol.Optional("mcp_servers", default=dict): MCP_SERVERS_SCHEMA,
    vol.Optional("conversation_idle_seconds", default=60): vol.All(int, vol.Range(min=5, max=600)),
}), _validate_active_provider)


def _validate_legacy_yaml(value: Any) -> dict[str, Any]:
    try:
        return OPTIONS_SCHEMA(value)
    except vol.Invalid as exc:
        raise probatio.Invalid("Invalid Rose Assistant YAML configuration", path=exc.path) from exc


CONFIG_SCHEMA = probatio.Schema({
    probatio.Optional(DOMAIN): _validate_legacy_yaml,
}, extra=probatio.ALLOW_EXTRA)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    socket = VoiceSocketView(hass)
    hass.data[DOMAIN] = socket
    hass.http.register_view(socket)
    hass.http.register_view(VoiceStatusView(socket))
    hass.http.register_view(VoiceInstructionsView(socket))
    hass.http.register_view(VoiceWebView(Path(__file__).parent / "web"))
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_IMPORT}, data=config[DOMAIN],
        ))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.data.get("kind") == "text":
        entry.runtime_data = None, None, MODEL_SCHEMA(dict(entry.data))
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_reload_entry))
        return True
    options = MODEL_SCHEMA(dict(entry.data))
    name = options["provider"]
    provider_type = PROVIDERS[name]
    provider = provider_type(Settings(
        options["api_key"], options["model"], options.get("voice", provider_type.voice), options.get("endpoint"),
    ))
    if not frontend.async_panel_exists(hass, PANEL_PATH):
        await panel_custom.async_register_panel(
            hass, PANEL_PATH, "rose-assistant-chat-panel",
            sidebar_title="Rose Assistant", sidebar_icon="mdi:message-processing-outline",
            module_url="/rose_assistant/panel.js",
        )
    parent = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{entry.entry_id}_voice")},
        name=entry.title, model=options.get("model_name", options["model"]),
        model_id=options["model"], entry_type=dr.DeviceEntryType.SERVICE,
    )
    mcp_entries = entry.get_subentries_of_type("mcp")
    servers = {item.subentry_id: dict(item.data) for item in mcp_entries}
    settings = VoiceSettings(
        {name: provider}, options["instructions"],
        servers, options["conversation_idle_seconds"], title=entry.title,
        mcp_titles={item.subentry_id: item.title for item in mcp_entries},
        device_id=parent.id,
        turn_mode=options.get("turn_mode", "auto"),
        **{key: options.get(key, default) for key, default in VOICE_TIMERS.items()},
    )
    entry.runtime_data = settings, parent.id, None
    registry = er.async_get(hass)
    if entity_id := registry.async_get_entity_id("text", DOMAIN, f"{entry.entry_id}_instructions"):
        registry.async_remove(entity_id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hass.data[DOMAIN].models[entry.entry_id] = settings
    entry.async_on_unload(entry.add_update_listener(_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    socket = hass.data[DOMAIN]
    if socket.models.pop(entry.entry_id, None) is not None:
        await socket.close_connections(entry.entry_id)
        if not socket.models:
            frontend.async_remove_panel(hass, PANEL_PATH, warn_if_unknown=False)
    return True


async def _reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device: dr.AnyDeviceEntry,
) -> bool:
    for subentry in entry.get_subentries_of_type("mcp"):
        if (DOMAIN, f"{entry.entry_id}_mcp_{subentry.subentry_id}") in device.identifiers:
            hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
            return True
    return False


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.version == 4:
        return True
    if entry.version not in (1, 2, 3):
        return False
    data = dict(entry.data)
    if "kind" not in data:
        legacy = OPTIONS_SCHEMA(data)
        models = legacy_models(legacy)
        data, *additional = models
        for name, config in legacy["mcp_servers"].items():
            if any(item.title == name for item in entry.get_subentries_of_type("mcp")):
                continue
            hass.config_entries.async_add_subentry(entry, ConfigSubentry(
                subentry_type="mcp", title=name, unique_id=None, data=MappingProxyType(dict(config)),
            ))
        for model in additional:
            hass.async_create_task(hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data={
                    "model_data": model,
                    "migration_id": f"{entry.entry_id}:{model['kind']}:{model['provider']}",
                },
            ))
    if data.get("kind") == "text":
        data = migrate_text_settings(data)
    hass.config_entries.async_update_entry(entry, data=data, version=4)
    return True


def model_title(data: dict[str, Any]) -> str:
    return data.get("alias") or f"{data.get('model_name', data['model'])} ({data['kind'].title()})"


def legacy_models(options: dict[str, Any]) -> list[dict[str, Any]]:
    saved = options["providers"]
    active = options.get("active_provider", next(iter(saved)))
    models = []
    for name in (active, *(name for name in saved if name != active)):
        models.append(MODEL_SCHEMA({
            "kind": "voice", "provider": name, "model": PROVIDERS[name].model,
            **saved[name], "instructions": options["instructions"],
            "conversation_idle_seconds": options["conversation_idle_seconds"],
        }))
    if text := options.get("text_chat"):
        models.append(MODEL_SCHEMA({"kind": "text", **migrate_text_settings(text), "instructions": options["instructions"]}))
    return models
