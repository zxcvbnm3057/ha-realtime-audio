import importlib
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_turn import package

package.DOMAIN = "rose_assistant"
package.DEFAULT_PROMPT = "Default instructions"

MODULES = {
    name: ModuleType(name) for name in (
        "homeassistant", "homeassistant.components", "homeassistant.components.text",
        "homeassistant.config_entries", "homeassistant.helpers",
        "homeassistant.helpers.device_registry", "homeassistant.helpers.entity",
    )
}
MODULES["homeassistant.components.text"].TextEntity = type("TextEntity", (), {})
MODULES["homeassistant.components.text"].TextMode = SimpleNamespace(TEXT="text")
MODULES["homeassistant.config_entries"].ConfigEntry = object
MODULES["homeassistant.helpers.device_registry"].DeviceInfo = SimpleNamespace
MODULES["homeassistant.helpers.entity"].EntityCategory = SimpleNamespace(CONFIG="config")

with patch.dict(sys.modules, MODULES):
    text = importlib.import_module(f"{package.__name__}.text")


class InstructionsTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_only_adds_the_entity_for_voice_entries(self):
        added = Mock()
        await text.async_setup_entry(None, SimpleNamespace(runtime_data=(None, None, {})), added)
        added.assert_not_called()
        await text.async_setup_entry(
            None, SimpleNamespace(runtime_data=(SimpleNamespace(), None, None),
                                  entry_id="entry", data={}), added,
        )
        self.assertEqual(len(added.call_args.args[0]), 1)

    async def test_long_prompt_is_previewed_with_full_text_in_attributes(self):
        prompt = "x" * 300
        entity = text.InstructionsText(SimpleNamespace(entry_id="entry", data={"instructions": prompt}))
        self.assertEqual(entity.native_value, "x" * (text.MAX_INSTRUCTIONS - 1) + "…")
        self.assertEqual(entity.extra_state_attributes, {"stored_instructions": prompt})

    async def test_short_prompt_is_shown_as_is(self):
        entity = text.InstructionsText(SimpleNamespace(entry_id="entry", data={"instructions": "Chat"}))
        self.assertEqual(entity.native_value, "Chat")
        self.assertIsNone(entity.extra_state_attributes)

    async def test_missing_prompt_falls_back_to_the_default(self):
        entity = text.InstructionsText(SimpleNamespace(entry_id="entry", data={}))
        self.assertEqual(entity.native_value, package.DEFAULT_PROMPT)

    async def test_setting_a_prompt_updates_the_config_entry(self):
        entry = SimpleNamespace(entry_id="entry", data={"instructions": "Old", "model": "model-a"})
        entity = text.InstructionsText(entry)
        entity.hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=Mock()))
        await entity.async_set_value("  New prompt  ")
        entity.hass.config_entries.async_update_entry.assert_called_once_with(
            entry, data={"instructions": "New prompt", "model": "model-a"},
        )

    async def test_unchanged_or_truncated_preview_does_not_rewrite_the_prompt(self):
        entity = text.InstructionsText(SimpleNamespace(entry_id="entry", data={"instructions": "Chat"}))
        entity.hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=Mock()))
        await entity.async_set_value("Chat")
        entity.hass.config_entries.async_update_entry.assert_not_called()

        prompt = "y" * 300
        entity = text.InstructionsText(SimpleNamespace(entry_id="entry", data={"instructions": prompt}))
        entity.hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=Mock()))
        await entity.async_set_value(entity.native_value)
        entity.hass.config_entries.async_update_entry.assert_not_called()
