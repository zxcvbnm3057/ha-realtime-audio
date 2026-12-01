"""Home Assistant Assist tool discovery and dispatch."""

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging

import probatio
import voluptuous as vol

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.json import json_dumps

from .bridge import ClientError, json_object
from .mcp_tools import discover
from .providers import Json, ToolCall

_LOGGER = logging.getLogger(__name__)


async def prepare_tools(
    hass: HomeAssistant, context: Context, language: str, device_id: str | None,
    instructions: str, device_control: bool, mcp_servers: dict[str, Json],
    mcp_allowed: Callable[[str], bool],
) -> tuple[str, list[Json], Callable[[ToolCall], Awaitable[Json]]]:
    tools: list[Json] = []
    api = None
    llm_context = llm.LLMContext(
        platform="realtime_voice", context=context, language=language,
        assistant="conversation", device_id=device_id,
    )
    if device_control:
        api = await llm.async_get_api(hass, llm.LLM_API_ASSIST, llm_context)
        instructions = "\n\n".join(filter(None, (instructions, api.api_prompt)))
        tools = [{
            "name": tool.name,
            "description": tool.description or tool.name,
            "parameters": probatio.to_openapi(
                tool.parameters, custom_serializer=api.custom_serializer, openapi_version="3.1.0",
            ),
        } for tool in api.tools]
    allowed = {tool["name"] for tool in tools}
    external = {}
    for tool in await discover(hass, llm_context, mcp_servers):
        name = tool.schema["name"]
        if name in allowed or name in external:
            _LOGGER.warning("Duplicate tool name %s, skipping MCP tool", name)
            continue
        external[name] = tool
        tools.append(tool.schema)

    async def call_tool(call: ToolCall) -> Json:
        remote = external.get(call.name)
        if remote is None and (api is None or call.name not in allowed):
            return {"error": "unknown_tool"}
        try:
            arguments = json_object(call.arguments)
            async with asyncio.timeout(15):
                if remote is not None:
                    if not mcp_allowed(remote.server):
                        return {"error": "mcp_access_disabled"}
                    payload = json_dumps(await remote.invoke(arguments))
                    if len(payload.encode()) > 64 * 1024:
                        return {"error": "mcp_result_too_large"}
                    return json.loads(payload)
                assert api is not None
                result = await api.async_call_tool(llm.ToolInput(
                    tool_name=call.name, tool_args=arguments,
                ))
        except ClientError:
            return {"error": "invalid_arguments"}
        except (HomeAssistantError, vol.Invalid, TimeoutError) as exc:
            _LOGGER.warning("Realtime voice Assist tool %s: %s", call.name, type(exc).__name__)
            return {"error": "tool_failed"}
        return {"result": json.loads(json_dumps(result.data)), "error": result.error}

    return instructions, tools, call_tool
