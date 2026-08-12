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
            "Let me try to reproduce the failure now.",
            "I'll attempt to restart the service.",
            "Let me re-read the config file.",
            "Let me reread the setup instructions.",
            "前端源文件列表是空的，让我看看 src 目录下有哪些文件。",
            "依赖已经安装。接下来我验证后端能否正常启动。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_detects_bare_subject_and_colon_pending_action(self):
        samples = [
            "后端在运行。前端没跑，我启动前端 dev server。",
            "npm 和 node 正常。之前是前台阻塞超时被杀。用后台方式启动：",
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

    def test_does_not_detect_completed_or_offered_actions(self):
        samples = [
            "前端已经启动成功，后端也正常。",
            "我已经启动了前端 dev server。",
            "需要我帮你启动服务吗？",
            "要我继续吗？",
            "Service started successfully. All tests pass.",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertFalse(_looks_like_pending_action(sample))

    def test_probe_failure_then_pending_action_is_detected(self):
        samples = [
            "启动失败了。我修复配置。",
            "依赖安装失败了。我重试安装。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_probe_question_past_and_colon_heading_are_not_pending(self):
        samples = [
            "让我检查了吗？",
            "昨天我启动前端 dev server。",
            "我启动了前端 dev server。",
            "启动失败：",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertFalse(_looks_like_pending_action(sample))

    def test_detects_bare_pending_with_future_and_immediate_markers(self):
        samples = [
            "我会启动前端 dev server。",
            "我将运行完整测试。",
            "我准备检查日志。",
            "我决定重试安装。",
            "我现在准备启动 dev server。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_detects_implied_action_from_opener_phrase(self):
        samples = [
            "改用后台方式启动。",
            "使用 start 命令启动 dev server。",
            "尝试重新启动服务。",
            "检查失败。用后台方式启动。",
            "继续检查依赖安装。",
            "先安装依赖再启动。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_detects_pending_action_with_modify_verb(self):
        samples = [
            "我修改 main.py。",
            "让我修改 server.py。",
            "我来修改这个文件。",
            "我准备修改配置。",
            "bilibili.py 已更新。现在修改 main.py（Range 支持、CORS 限制、SSRF 白名单、client 关闭生命周期）。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(_looks_like_pending_action(sample))

    def test_does_not_detect_completed_modify_actions(self):
        samples = [
            "我已经修改了 main.py。",
            "我修改完成了。",
            "修改成功。",
        ]

        for sample in samples:
            with self.subTest(sample=sample):
                self.assertFalse(_looks_like_pending_action(sample))

    def test_does_not_detect_completed_or_asked_pending_cases(self):
        samples = [
            "我已经启动了前端 dev server。",
            "我修复了配置。",
            "刚才我重启了服务。",
            "已使用后台方式启动服务。",
            "启动失败：",
            "检查结果：",
            "让我检查一下吗？",
            "需要我运行测试吗？",
            "All changes are complete.",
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
        contents = [
            "Let me check the source directory now.",
            "后端在运行。前端没跑，我启动前端 dev server。",
            "npm 和 node 正常。之前是前台阻塞超时被杀。用后台方式启动：",
        ]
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

        for content in contents:
            with self.subTest(content=content):
                upstream_chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": content},
                            "finish_reason": "",
                        }
                    ]
                }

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
