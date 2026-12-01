"""Translate between HA's text conversation items and provider wire formats."""

from abc import ABC, abstractmethod

from .providers import Json, ProviderError


class TextProtocol(ABC):
    @abstractmethod
    def request(self, model: str, messages: list[Json], tools: list[Json]) -> Json:
        """Build the provider payload."""

    @abstractmethod
    def output(self, result: Json) -> list[Json]:
        """Normalize the reply into message and function-call items."""


class ResponsesProtocol(TextProtocol):
    def request(self, model: str, messages: list[Json], tools: list[Json]) -> Json:
        return {"model": model, "input": messages, "tools": tools,
                "store": False, "max_output_tokens": 2048}

    def output(self, result: Json) -> list[Json]:
        if result.get("status") != "completed" or not isinstance(result.get("output"), list):
            raise ProviderError("text_provider_incomplete")
        return result["output"]


class ChatCompletionsProtocol(TextProtocol):
    def request(self, model: str, messages: list[Json], tools: list[Json]) -> Json:
        history: list[Json] = []
        for item in messages:
            match item.get("type"):
                case "function_call":
                    if not history or history[-1]["role"] != "assistant":
                        history.append({"role": "assistant", "content": None})
                    history[-1].setdefault("tool_calls", []).append({
                        "id": item["call_id"], "type": "function",
                        "function": {"name": item["name"], "arguments": item["arguments"]},
                    })
                case "function_call_output":
                    history.append({"role": "tool", "tool_call_id": item["call_id"], "content": item["output"]})
                case _:
                    history.append(dict(item))
        payload = {"model": model, "messages": history, "max_tokens": 2048}
        if tools:
            payload["tools"] = [{"type": "function", "function": {k: v for k, v in tool.items() if k != "type"}}
                                for tool in tools]
        return payload

    def output(self, result: Json) -> list[Json]:
        try:
            choice = result["choices"][0]
            if choice["finish_reason"] not in ("stop", "tool_calls"):
                raise ProviderError("text_provider_incomplete")
            message = choice["message"]
            items = []
            if text := message.get("content"):
                if not isinstance(text, str):
                    raise ValueError("Expected text content")
                items.append({"type": "message", "content": [{"type": "output_text", "text": text}]})
            for call in message.get("tool_calls") or []:
                if call["type"] != "function":
                    raise ValueError("Expected a function call")
                items.append({"type": "function_call", "call_id": call["id"],
                              "name": call["function"]["name"], "arguments": call["function"]["arguments"]})
            if not items or (choice["finish_reason"] == "tool_calls" and not message.get("tool_calls")):
                raise ProviderError("text_provider_incomplete")
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise ProviderError("invalid_text_provider_reply") from exc
        return items


TEXT_PROTOCOLS = {"responses": ResponsesProtocol(), "chat_completions": ChatCompletionsProtocol()}
TEXT_PATHS = {"responses": "/responses", "chat_completions": "/chat/completions"}
TEXT_BASES = {
    "responses": {
        "openai": "https://api.openai.com/v1",
        "qwen": "https://maas.qianwenaiapi.com/compatible-mode/v1",
    },
    "chat_completions": {"deepseek": "https://api.deepseek.com"},
}


def default_text_protocol(provider: str) -> str:
    return "chat_completions" if provider == "deepseek" else "responses"


def migrate_text_settings(settings: Json) -> Json:
    data = dict(settings)
    provider = data.pop("provider")
    protocol = data.setdefault("protocol", default_text_protocol(provider))
    base = data.pop("api_base", None)
    endpoint = data.get("endpoint")
    if provider == "deepseek" and endpoint in ("https://api.deepseek.com", "https://api.deepseek.com/"):
        endpoint = None
    data["endpoint"] = endpoint or (base or TEXT_BASES[protocol][provider]).rstrip("/") + TEXT_PATHS[protocol]
    if provider == "deepseek":
        data["disable_thinking"] = True
    return data
