"""Check MCP connectivity and allowlisted tool availability."""

import asyncio
from datetime import timedelta
import logging

import httpx2
from mcp import MCPError

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from . import DOMAIN
from .mcp_tools import ToolListError, iter_remote_tools, remote_session

SCAN_INTERVAL = timedelta(minutes=5)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    settings, parent_id, _ = entry.runtime_data
    if settings is None:
        return
    for item in entry.get_subentries_of_type("mcp"):
        async_add_entities([McpHealth(entry.entry_id, parent_id, item.subentry_id, item.title,
                                     settings.mcp_servers[item.subentry_id])],
                           update_before_add=True, config_subentry_id=item.subentry_id)


class McpHealth(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry_id, parent_id, name, title, config):
        self.config = config
        self._attr_unique_id = f"{entry_id}_mcp_health_{name}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_mcp_{name}")}, name=title,
            via_device_id=parent_id, entry_type=DeviceEntryType.SERVICE,
        )

    async def async_update(self) -> None:
        try:
            async with asyncio.timeout(8):
                if "ha_api" in self.config:
                    api = await llm.async_get_api(self.hass, self.config["ha_api"], llm.LLMContext(
                        platform=DOMAIN, context=None, language=self.hass.config.language,
                        assistant="conversation", device_id=None,
                    ))
                    names = {tool.name for tool in api.tools}
                else:
                    async with remote_session(self.config) as session:
                        names = {tool.name async for tool in iter_remote_tools(session)}
            self._attr_is_on = set(self.config["tools"]) <= names
        except (HomeAssistantError, MCPError, ToolListError, httpx2.HTTPError, TimeoutError, ExceptionGroup) as exc:
            self._attr_is_on = False
            _LOGGER.debug("MCP health check failed: %s", type(exc).__name__)
