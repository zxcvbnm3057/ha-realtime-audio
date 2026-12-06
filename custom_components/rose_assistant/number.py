"""Configure the model's voice session timers."""

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN
from .websocket import MAX_VOICE_TIMER_MS, VoiceSettings


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback,
) -> None:
    settings, _, _ = entry.runtime_data
    if settings is not None:
        entities = [VoiceTimerNumber(settings, entry, "playback_idle")]
        if "qwen" in settings.providers:
            entities.append(VoiceTimerNumber(settings, entry, "opening_delay"))
        async_add_entities(entities)


class VoiceTimerNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_VOICE_TIMER_MS
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "ms"

    def __init__(self, settings: VoiceSettings, entry: ConfigEntry, key: str) -> None:
        self.settings = settings
        self.entry = entry
        self.key = f"{key}_ms"
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{entry.entry_id}_voice")})

    @property
    def native_value(self) -> int:
        return getattr(self.settings, self.key)

    def _valid(self, value: float) -> bool:
        return self.native_min_value <= value <= self.native_max_value and value % 1 == 0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.key not in self.entry.data and (data := await self.async_get_last_number_data()) is not None:
            if data.native_value is not None and self._valid(data.native_value):
                setattr(self.settings, self.key, int(data.native_value))

    async def async_set_native_value(self, value: float) -> None:
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)
        if not self._valid(value):
            raise HomeAssistantError(f"Voice timer must be a whole number between 0 and {MAX_VOICE_TIMER_MS} ms")
        setattr(self.settings, self.key, int(value))
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, self.key: int(value)})
        self.async_write_ha_state()
