"""Expose the text model as an Assist conversation agent."""

from dataclasses import dataclass, field
import json
import logging
from typing import Literal

import probatio

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.json import json_dumps

from . import DOMAIN
from .providers import Json, ProviderError
from .text_chat import respond

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResponsesHistory:
    source: tuple[str, str, str] = field(repr=False)
    response_id: str | None
    items: list[Json] = field(repr=False)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    _, _, settings = entry.runtime_data
    if settings:
        title = entry.title if entry.data.get("kind") == "text" else "Rose Assistant Text"
        async_add_entities([TextAgent(entry.entry_id, title, settings, entry.data.get("instructions"))])


class TextAgent(conversation.ConversationEntity):
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry_id: str, title: str, settings: Json, prompt: str | None) -> None:
        self.settings = settings
        self.prompt = prompt
        self._attr_unique_id = f"{entry_id}_text"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)}, name=title,
            model=settings.get("model_name", settings["model"]), model_id=settings["model"],
            entry_type=DeviceEntryType.SERVICE,
        )
        if settings["llm_apis"]:
            self._attr_supported_features = conversation.ConversationEntityFeature.CONTROL

    @property
    def supported_languages(self) -> Literal["*"]:
        return "*"

    async def _async_handle_message(self, user_input: conversation.ConversationInput,
                                    chat_log: conversation.ChatLog) -> conversation.ConversationResult:
        response = intent.IntentResponse(language=user_input.language)
        try:
            await chat_log.async_provide_llm_data(
                user_input.as_llm_context(DOMAIN), self.settings["llm_apis"], self.prompt,
                user_input.extra_system_prompt,
            )
            text = await self._generate(chat_log)
            response.async_set_speech(text)
        except (ProviderError, HomeAssistantError) as exc:
            _LOGGER.warning(
                "Assist text chat failed: protocol=%s reason=%s",
                self.settings["protocol"],
                str(exc) if isinstance(exc, ProviderError) else type(exc).__name__,
            )
            response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, "Text model request failed")
        return conversation.ConversationResult(response, chat_log.conversation_id)

    async def _generate(self, chat_log: conversation.ChatLog) -> str:
        messages: list[Json] = []
        tools: list[Json] = []
        api = chat_log.llm_api
        if api:
            tools = [{"type": "function", "name": tool.name, "description": tool.description or tool.name,
                      "parameters": probatio.to_openapi(tool.parameters,
                          custom_serializer=api.custom_serializer, openapi_version="3.1.0")}
                     for tool in api.tools]
        allowed_tools = {tool["name"] for tool in tools}
        responses = self.settings["protocol"] == "responses"
        source = (self.entity_id, self.settings["endpoint"], self.settings["model"])
        previous_response_id = None
        for item in chat_log.content:
            if isinstance(item, conversation.ToolResultContent):
                messages.append({"type": "function_call_output", "call_id": item.tool_call_id,
                                 "output": json_dumps(item.result.data)})
                continue
            if responses and isinstance(item, conversation.AssistantContent):
                native = item.native
                if isinstance(native, ResponsesHistory) and native.source == source:
                    previous_response_id = native.response_id
                    if native.items:
                        messages.extend(native.items)
                        continue
                else:
                    previous_response_id = None
            if item.content:
                messages.append({"role": item.role, "content": item.content})
            if isinstance(item, conversation.AssistantContent) and item.tool_calls:
                messages.extend({"type": "function_call", "call_id": call.id, "name": call.tool_name,
                                 "arguments": json_dumps(call.tool_args)} for call in item.tool_calls)
        for _ in range(5):
            output, previous_response_id = await respond(
                self.hass, self.settings, messages, tools, previous_response_id=previous_response_id,
            )
            calls = []
            call_items = []
            parts = []
            for item in output:
                if item.get("type") == "message":
                    parts.extend(part["text"] for part in item.get("content", []) if part.get("type") == "output_text")
                elif item.get("type") == "function_call":
                    try:
                        arguments = json.loads(item["arguments"])
                        if not isinstance(arguments, dict):
                            raise ValueError("Tool arguments must be an object")
                        if item["name"] not in allowed_tools:
                            raise ValueError("Tool was not offered to the model")
                        calls.append(llm.ToolInput(id=item["call_id"], tool_name=item["name"], tool_args=arguments))
                    except (KeyError, ValueError, TypeError) as exc:
                        raise ProviderError("invalid_text_tool_call") from exc
                    call_items.append({key: item[key] for key in ("type", "call_id", "name", "arguments")})
            text = "\n".join(parts)
            native = None
            if responses:
                items = [
                    item for item in output if item.get("type") in ("reasoning", "message", "function_call")
                ] if any(item.get("type") == "reasoning" for item in output) else []
                native = ResponsesHistory(source, previous_response_id, items)
            if not calls:
                if not text:
                    raise ProviderError("empty_text_reply")
                chat_log.async_add_assistant_content_without_tools(conversation.AssistantContent(
                    agent_id=self.entity_id, content=text, native=native,
                ))
                return text
            if not api:
                raise ProviderError("unexpected_text_tool_call")
            if native is not None and native.items:
                messages.extend(native.items)
            else:
                if text:
                    messages.append({"role": "assistant", "content": text})
                messages.extend(call_items)
            async for result in chat_log.async_add_assistant_content(
                conversation.AssistantContent(agent_id=self.entity_id, content=text or None, tool_calls=calls, native=native),
            ):
                messages.append({"type": "function_call_output", "call_id": result.tool_call_id,
                                 "output": json_dumps(result.result.data)})
        raise ProviderError("text_tool_limit")
