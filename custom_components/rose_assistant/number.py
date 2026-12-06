"""Configure when Qwen greets an idle voice session."""

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN
from .websocket import VoiceSettings


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    settings, _, _ = entry.runtime_data
    if settings is not None and "qwen" in settings.providers:
        async_add_entities([OpeningDelayNumber(settings, entry.entry_id)])


class OpeningDelayNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "opening_delay"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = 60000
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "ms"

    def __init__(self, settings: VoiceSettings, entry_id: str) -> None:
        self.settings = settings
        self._attr_unique_id = f"{entry_id}_opening_delay"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{entry_id}_voice")})

    @property
    def native_value(self) -> int:
        return self.settings.opening_delay_ms

    def _valid(self, value: float) -> bool:
        return self.native_min_value <= value <= self.native_max_value and value % 1 == 0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (data := await self.async_get_last_number_data()) is not None:
            if data.native_value is not None and self._valid(data.native_value):
                self.settings.opening_delay_ms = int(data.native_value)

    async def async_set_native_value(self, value: float) -> None:
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)
        if not self._valid(value):
            raise HomeAssistantError("Opening greeting delay must be a whole number between 0 and 60000 ms")
        self.settings.opening_delay_ms = int(value)
        self.async_write_ha_state()
