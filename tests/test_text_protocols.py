import importlib
import unittest

from test_turn import package, providers

protocols = importlib.import_module(f"{package.__name__}.text_protocols")


class TextProtocolTests(unittest.TestCase):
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
                                   "store": False, "max_output_tokens": 2048})
        output = [{"type": "message", "content": [{"type": "output_text", "text": "Hi"}]}]
        self.assertEqual(adapter.output({"status": "completed", "output": output}), output)
