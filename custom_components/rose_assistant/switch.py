"""Control the voice entry point and its MCP services."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity

from . import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    settings, parent_id, _ = entry.runtime_data
    if settings is None:
        return
    socket = hass.data[DOMAIN]
    async_add_entities([
        VoiceAccessSwitch(socket, settings, entry.entry_id, None),
        TranscriptLoggingSwitch(settings, entry.entry_id),
    ])
    for item in entry.get_subentries_of_type("mcp"):
        async_add_entities([VoiceAccessSwitch(socket, settings, entry.entry_id,
                                             item.subentry_id, item.title, parent_id)],
                           config_subentry_id=item.subentry_id)


class VoiceAccessSwitch(SwitchEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, socket, settings, entry_id, name, title=None, parent_id=None):
        self.socket = socket
        self.settings = settings
        self.server = name
        self.entry_id = entry_id
        if name is None:
            self._attr_name = "Allow voice chat"
            self._attr_unique_id = f"{entry_id}_voice_access"
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{entry_id}_voice")})
        else:
            self._attr_name = "Allow unauthenticated voice calls"
            self._attr_unique_id = f"{entry_id}_mcp_access_{name}"
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{entry_id}_mcp_{name}")}, name=title,
                via_device_id=parent_id, entry_type=DeviceEntryType.SERVICE,
            )

    @property
    def is_on(self) -> bool:
        if self.server is None:
            return self.settings.enabled
        return self.server in self.settings.enabled_mcp

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        if self.server is not None:
            revision = self.settings.mcp_servers[self.server].get("revision")
            if revision:
                return {"config_revision": revision}
        return None

    def _set(self, enabled: bool) -> None:
        if self.server is None:
            self.settings.enabled = enabled
        elif enabled:
            self.settings.enabled_mcp.add(self.server)
        else:
            self.settings.enabled_mcp.discard(self.server)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (
            (previous := await self.async_get_last_state())
            and previous.state in ("on", "off")
            and previous.attributes.get("config_revision") == (self.extra_state_attributes or {}).get("config_revision")
        ):
            self._set(previous.state == "on")

    async def async_turn_on(self, **kwargs) -> None:
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)
        self._set(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)
        self.async_write_ha_state()
        await self.socket.close_connections(self.entry_id)


class TranscriptLoggingSwitch(SwitchEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "log_transcripts"

    def __init__(self, settings, entry_id):
        self.settings = settings
        self._attr_unique_id = f"{entry_id}_log_transcripts"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{entry_id}_voice")})

    @property
    def is_on(self) -> bool:
        return self.settings.log_transcripts

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if previous := await self.async_get_last_state():
            self.settings.log_transcripts = previous.state == "on"

    async def _set(self, enabled: bool) -> None:
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)
        self.settings.log_transcripts = enabled
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)
