import sys
import types
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

try:
    import jwt  # noqa: F401
except ImportError:
    sys.modules['jwt'] = types.ModuleType('jwt')

from server import _default_tool_choice, _normalize_messages


class OpenCodeMessageNormalizationTests(unittest.TestCase):
    def test_tools_default_to_auto_choice(self):
        body = {"tools": [{"type": "function"}]}

        _default_tool_choice(body)

        self.assertEqual(body["tool_choice"], "auto")

    def test_explicit_tool_choice_is_preserved(self):
        body = {"tools": [{"type": "function"}], "tool_choice": "none"}

        _default_tool_choice(body)

        self.assertEqual(body["tool_choice"], "none")


    def test_empty_assistant_tool_calls_are_omitted(self):
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read",
                            "arguments": '{"filePath":"README.md"}',
                        },
                    }
                ],
            }
        ]

        normalized = _normalize_messages(messages)

        self.assertEqual(normalized, [])

    def test_tool_result_remains_after_empty_assistant_tool_call_is_omitted(self):
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_task_1",
                        "type": "function",
                        "function": {"name": "task", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_task_1", "content": "exploration result"},
        ]

        normalized = _normalize_messages(messages)

        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["role"], "user")
        self.assertEqual(normalized[0]["content"], "Tool result (call_task_1):\nexploration result")

    def test_legacy_function_call_and_tool_result_are_normalized(self):
        messages = [
            {
                "role": "assistant",
                "content": "I will inspect the file.",
                "function_call": {"name": "read", "arguments": '{"filePath":"README.md"}'},
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "# README"},
        ]

        normalized = _normalize_messages(messages)

        self.assertNotIn("function_call", normalized[0])
        self.assertIn("I will inspect the file.", normalized[0]["content"])
        self.assertEqual(normalized[0]["content"], "I will inspect the file.")
        self.assertEqual(normalized[1]["role"], "user")
        self.assertNotIn("tool_call_id", normalized[1])
        self.assertEqual(normalized[1]["content"], "Tool result (call_1):\n# README")


if __name__ == "__main__":
    unittest.main()
