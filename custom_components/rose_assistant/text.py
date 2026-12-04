"""Edit the voice model instructions from its device page."""

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory

from . import DEFAULT_PROMPT, DOMAIN

# Home Assistant limits a text entity state to 255 characters.
MAX_INSTRUCTIONS = 255


async def async_setup_entry(hass, entry: ConfigEntry, async_add_entities) -> None:
    settings, _, _ = entry.runtime_data
    if settings is not None:
        async_add_entities([InstructionsText(entry)])


class InstructionsText(TextEntity):
    """Expose the voice model prompt as an editable text."""

    _attr_has_entity_name = True
    _attr_translation_key = "instructions"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False
    _attr_mode = TextMode.TEXT
    _attr_native_min = 1
    _attr_native_max = MAX_INSTRUCTIONS

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_instructions"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{entry.entry_id}_voice")})

    @property
    def _instructions(self) -> str:
        return self.entry.data.get("instructions", DEFAULT_PROMPT)

    @property
    def native_value(self) -> str:
        instructions = self._instructions
        if len(instructions) <= MAX_INSTRUCTIONS:
            return instructions
        return instructions[: MAX_INSTRUCTIONS - 1] + "…"

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        instructions = self._instructions
        if len(instructions) > MAX_INSTRUCTIONS:
            return {"stored_instructions": instructions}
        return None

    async def async_set_value(self, value: str) -> None:
        value = value.strip()
        if value == self.native_value:
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "instructions": value},
        )
