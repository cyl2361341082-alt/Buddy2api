import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

try:
    import jwt  # noqa: F401
except ImportError:
    sys.modules['jwt'] = types.ModuleType('jwt')

from server import (
    _default_tool_choice,
    _looks_like_pending_action,
    _normalize_messages,
    _stream_response,
    _synthetic_finish_reason,
)

class _FakeUpstreamResponse:
    status_code = 200

    def __init__(self, lines):
        self.lines = lines

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def aclose(self):
        return None


def _collect_stream(lines, body):
    async def collect():
        response = _FakeUpstreamResponse(lines)
        with (
            patch("server.token_mgr.get_token", new=AsyncMock(return_value="test-token")),
            patch("server._upstream_stream", new=AsyncMock(return_value=response)),
        ):
            return [item async for item in _stream_response("https://upstream.invalid", body, "test-model", 5)]

    return asyncio.run(collect())


def _finish_reasons(output):
    chunks = [json.loads(item.removeprefix("data: ")) for item in output if item.startswith("data: {")]
    return [choice["finish_reason"] for chunk in chunks for choice in chunk.get("choices", []) if choice.get("finish_reason")]



class OpenCodeMessageNormalizationTests(unittest.TestCase):
    def test_tools_default_to_auto_choice(self):
        body = {"tools": [{"type": "function"}]}

        _default_tool_choice(body)

        self.assertEqual(body["tool_choice"], "auto")

    def test_explicit_tool_choice_is_preserved(self):
        body = {"tools": [{"type": "function"}], "tool_choice": "none"}

        _default_tool_choice(body)

        self.assertEqual(body["tool_choice"], "none")

    def test_detects_pending_action_narration(self):
        samples = [
            "Frontend deps installed. Now let me install backend deps and create the missing files:",
            "Let me also check the other source files — package.json was corrupted.",
            "Looks expected. Let me check for yt-dlp availability and the rest of the frontend.",
            "前端源文件列表是空的，让我看看 src 目录下有哪些文件。",
            "依赖已经安装。接下来我验证后端能否正常启动。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_does_not_detect_final_or_optional_follow_up_text(self):
        samples = [
            "All checks passed. The project is ready.",
            "Let me know if you want me to run the full suite.",
            "I can install the optional dependency if you want.",
            "When you approve, I will update the production service.",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertFalse(_looks_like_pending_action(sample))

    def test_missing_finish_reason_is_normalized_for_real_tool_calls(self):
        reason = _synthetic_finish_reason(
            {"tools": [{"type": "function"}], "tool_choice": "auto"},
            "",
            saw_tool_calls=True,
            upstream_finish_reason=None,
        )

        self.assertEqual(reason, "tool_calls")

    def test_pending_action_repairs_agent_continuation(self):
        reason = _synthetic_finish_reason(
            {"tools": [{"type": "function"}], "tool_choice": "auto"},
            "Let me check the source directory now.",
            saw_tool_calls=False,
            upstream_finish_reason="",
        )

        self.assertEqual(reason, "tool_calls")

    def test_normal_text_without_finish_reason_stops(self):
        reason = _synthetic_finish_reason(
            {"tools": [{"type": "function"}], "tool_choice": "auto"},
            "All requested changes are complete.",
            saw_tool_calls=False,
            upstream_finish_reason=None,
        )

        self.assertEqual(reason, "stop")

    def test_stop_finish_reason_is_repaired_for_pending_action(self):
        reason = _synthetic_finish_reason(
            {"tools": [{"type": "function"}], "tool_choice": "auto"},
            "Let me check the source directory now.",
            saw_tool_calls=False,
            upstream_finish_reason="stop",
        )

        self.assertEqual(reason, "tool_calls")

    def test_non_repairable_finish_reason_is_preserved(self):
        reason = _synthetic_finish_reason(
            {"tools": [{"type": "function"}], "tool_choice": "auto"},
            "Let me check the source directory now.",
            saw_tool_calls=False,
            upstream_finish_reason="length",
        )

        self.assertIsNone(reason)


    def test_stream_repairs_pending_action_before_done(self):
        upstream_chunk = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "Let me check the source directory now."},
                    "finish_reason": "",
                }
            ]
        }
        terminal_chunk = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": ""},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        body = {"messages": [{"role": "user", "content": "Inspect it"}], "tools": [{"type": "function"}]}

        output = _collect_stream(
            [
                f"data: {json.dumps(upstream_chunk)}",
                f"data: {json.dumps(terminal_chunk)}",
                "data: [DONE]",
            ],
            body,
        )

        self.assertEqual(_finish_reasons(output), ["tool_calls"])
        self.assertEqual(output[-1], "data: [DONE]\n\n")

    def test_stream_normalizes_regular_text_finish_to_stop(self):
        upstream_chunk = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "All requested changes are complete."},
                    "finish_reason": "",
                }
            ]
        }
        terminal_chunk = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": ""},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        body = {"messages": [{"role": "user", "content": "Finish it"}], "tools": [{"type": "function"}]}

        output = _collect_stream(
            [
                f"data: {json.dumps(upstream_chunk)}",
                f"data: {json.dumps(terminal_chunk)}",
                "data: [DONE]",
            ],
            body,
        )

        self.assertEqual(_finish_reasons(output), ["stop"])
        self.assertEqual(output[-1], "data: [DONE]\n\n")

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
