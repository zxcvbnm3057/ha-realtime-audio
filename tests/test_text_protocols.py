from contextlib import contextmanager
import importlib
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from test_turn import package, providers

protocols = importlib.import_module(f"{package.__name__}.text_protocols")


class TextTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_failure_reports_status_without_reading_error_body(self):
        response = SimpleNamespace(status=401, json=AsyncMock())
        await self.assert_transport_error(response, "text_provider_http_error status=401")
        response.json.assert_not_awaited()

    async def test_malformed_success_reply_reports_safe_reason(self):
        response = SimpleNamespace(status=200, json=AsyncMock(side_effect=ValueError("private body")))
        await self.assert_transport_error(response, "text_provider_invalid_json")

    async def test_responses_posts_complete_history_with_previous_response_id(self):
        history = [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Is the lamp on?"},
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "test-ciphertext"},
            {"type": "function_call", "call_id": "call_1", "name": "get_state", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": '{"on":true}'},
            {"role": "assistant", "content": "Yes."},
            {"role": "user", "content": "Which lamp?"},
        ]
        output = [{"type": "message", "content": [{"type": "output_text", "text": "The desk lamp."}]}]
        response = SimpleNamespace(status=200, json=AsyncMock(return_value={
            "status": "completed", "id": "resp_next", "output": output,
        }))
        with self.mock_transport(response) as (transport, post):
            result = await transport.respond(None, {
                "protocol": "responses", "endpoint": "https://proxy.example/responses",
                "model": "example", "api_key": "test-key",
            }, history, [], previous_response_id="resp_previous")
        self.assertEqual(result, (output, "resp_next"))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["input"], history)
        self.assertNotIn("store", payload)
        self.assertEqual(payload["previous_response_id"], "resp_previous")
        self.assertNotIn("conversation", payload)

    @contextmanager
    def mock_transport(self, response):
        request = MagicMock()
        request.__aenter__.return_value = response
        post = MagicMock(return_value=request)
        modules = {name: ModuleType(name) for name in (
            "aiohttp", "homeassistant", "homeassistant.core", "homeassistant.helpers",
            "homeassistant.helpers.aiohttp_client",
        )}
        modules["aiohttp"].ClientError = type("ClientError", (Exception,), {})
        modules["aiohttp"].ContentTypeError = type("ContentTypeError", (Exception,), {})
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = (
            lambda _: SimpleNamespace(post=post)
        )
        name = f"{package.__name__}.text_chat"
        with patch.dict(sys.modules, modules):
            yield importlib.import_module(name), post

    async def assert_transport_error(self, response, reason):
        with self.mock_transport(response) as (transport, post):
            with self.assertRaises(providers.ProviderError) as caught:
                await transport.respond(None, {
                    "protocol": "chat_completions", "endpoint": "https://proxy.example/custom?region=local",
                    "model": "example", "api_key": "private-key",
                }, [{"role": "user", "content": "private prompt"}], [])
        self.assertEqual(str(caught.exception), reason)
        self.assertEqual(post.call_args.args, ("https://proxy.example/custom?region=local",))
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer private-key"})
        self.assertNotIn("thinking", post.call_args.kwargs["json"])


class TextProtocolTests(unittest.TestCase):
    def test_chat_calls_after_an_assistant_message_get_a_new_assistant_turn(self):
        payload = protocols.ChatCompletionsProtocol().request("deepseek-flash", [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second"},
            {"type": "function_call", "call_id": "call_2", "name": "get_state", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_2", "output": "{}"},
        ], [])
        self.assertEqual(payload["messages"], [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_2", "type": "function",
                "function": {"name": "get_state", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call_2", "content": "{}"},
        ])

    def test_migrates_deepseek_defaults_and_root_url_to_full_endpoint(self):
        full = "https://api.deepseek.com/chat/completions"
        for url_config in ({}, {"endpoint": "https://api.deepseek.com/"}, {"api_base": "https://api.deepseek.com"}):
            with self.subTest(url_config=url_config):
                self.assertEqual(protocols.migrate_text_settings({"provider": "deepseek", **url_config}), {
                    "protocol": "chat_completions", "endpoint": full, "disable_thinking": True,
                })
        self.assertEqual(
            protocols.migrate_text_settings({"provider": "qwen", "api_base": "https://proxy.example/team/v1/"})["endpoint"],
            "https://proxy.example/team/v1/responses",
        )

    def test_preserves_existing_full_endpoint_without_guessing(self):
        proxy = "https://proxy.example/custom?region=local"
        self.assertEqual(protocols.migrate_text_settings({"provider": "deepseek", "endpoint": proxy})["endpoint"], proxy)

    def test_chat_completions_tool_reply_round_trip(self):
        adapter = protocols.ChatCompletionsProtocol()
        output = adapter.output({"choices": [{
            "finish_reason": "tool_calls",
            "message": {"content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_state", "arguments": "{}"},
            }]},
        }]})
        payload = adapter.request("deepseek-flash", [
            {"role": "user", "content": "Is the lamp on?"},
            {"role": "assistant", "content": "Let me check."},
            *output,
            {"type": "function_call_output", "call_id": "call_1", "output": '{"on":true}'},
        ], [{"type": "function", "name": "get_state", "parameters": {"type": "object"}}])
        self.assertEqual(payload["messages"], [
            {"role": "user", "content": "Is the lamp on?"},
            {"role": "assistant", "content": "Let me check.", "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_state", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": '{"on":true}'},
        ])
        self.assertEqual(payload["tools"], [{"type": "function", "function": {
            "name": "get_state", "parameters": {"type": "object"},
        }}])
        self.assertEqual(adapter.output({"choices": [{
            "finish_reason": "stop", "message": {"content": "It is on."},
        }]}), [{"type": "message", "content": [{"type": "output_text", "text": "It is on."}]}])

    def test_chat_completions_does_not_return_truncated_tool_calls(self):
        with self.assertRaisesRegex(providers.ProviderError, "text_provider_incomplete"):
            protocols.ChatCompletionsProtocol().output({"choices": [{"finish_reason": "length"}]})

    def test_responses_retains_existing_wire_format(self):
        adapter = protocols.ResponsesProtocol()
        messages = [{"role": "user", "content": "Hello"}]
        tools = [{"type": "function", "name": "get_state"}]
        payload = adapter.request("example", messages, tools)
        self.assertEqual(payload, {"model": "example", "input": messages, "tools": tools,
                                   "max_output_tokens": 2048})
        output = [{"type": "message", "content": [{"type": "output_text", "text": "Hi"}]}]
        self.assertEqual(adapter.output({"status": "completed", "output": output}), output)
