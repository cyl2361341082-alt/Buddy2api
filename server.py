"""
WorkBuddy → OpenAI-compatible reverse proxy.

Accepts standard OpenAI API requests and forwards them to WorkBuddy's
/v2/chat/completions endpoint with the required authentication headers.

All user-specific values (user_id, enterprise_id, domain) are automatically
extracted from the JWT token — no manual configuration required.

Usage:
    python server.py                                        # auto-extract via CDP
    WB_TOKEN=<jwt> WB_REFRESH_TOKEN=<jwt> python server.py  # manual token
"""

import asyncio
import hmac
import json
import logging
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import httpx
import jwt
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("wb-proxy")

BASE_DIR = Path(__file__).parent

# README / .env.example：本地与 Docker 均通过 .env 配置；已有环境变量优先（不 override）
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env", override=False)
except ImportError:
    pass

TOKEN_FILE = BASE_DIR / "data" / "token.json"

PROXY_PORT = int(os.getenv("PROXY_PORT", "19090"))
PROXY_API_KEY = os.getenv("PROXY_API_KEY", "").strip()
WB_API_BASE = os.getenv("WB_API_BASE", "https://copilot.tencent.com")
CDP_URL = os.getenv("CDP_URL", "http://127.0.0.1:9222")
WB_NORMALIZE_MESSAGES = os.getenv("WB_NORMALIZE_MESSAGES", "1").strip().lower() not in {"0", "false", "no", "off"}
WB_REPAIR_ACTION_NARRATION = os.getenv("WB_REPAIR_ACTION_NARRATION", "1").strip().lower() not in {"0", "false", "no", "off"}
WB_DEBUG_REQUESTS = os.getenv("WB_DEBUG_REQUESTS", "").strip().lower() in {"1", "true", "yes", "on"}
WB_MAX_PROMPT_CHARS = int(os.getenv("WB_MAX_PROMPT_CHARS", "90000"))
WB_MAX_MESSAGES = int(os.getenv("WB_MAX_MESSAGES", "80"))
WB_MAX_SINGLE_MESSAGE_CHARS = int(os.getenv("WB_MAX_SINGLE_MESSAGE_CHARS", "30000"))
WB_KEEP_SYSTEM_CHARS = int(os.getenv("WB_KEEP_SYSTEM_CHARS", "30000"))


def _detect_wb_version() -> str:
    """Auto-detect genieVersion from local WorkBuddy installation."""
    candidates = [
        # macOS
        Path("/Applications/WorkBuddy.app/Contents/Resources/app/product.json"),
        # Windows — common locations
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\WorkBuddy\resources\app\product.json")),
        Path(os.path.expandvars(r"%ProgramFiles%\WorkBuddy\resources\app\product.json")),
        Path(os.path.expandvars(r"%ProgramFiles(x86)%\WorkBuddy\resources\app\product.json")),
        Path(os.path.expandvars(r"%APPDATA%\WorkBuddy\resources\app\product.json")),
        # Linux (snap / deb)
        Path(os.path.expanduser("~/.local/share/WorkBuddy/resources/app/product.json")),
        Path("/opt/WorkBuddy/resources/app/product.json"),
    ]
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            v = data.get("genieVersion", "")
            if v:
                log.info(f"Detected WorkBuddy {v} at {p.parent}")
                return v
        except Exception:
            continue
    return ""


WB_VERSION = os.getenv("WB_VERSION", "") or _detect_wb_version() or "4.8.1"

HEADERS_TEMPLATE = {
    "X-IDE-Type": "CodeBuddyIDE",
    "X-IDE-Name": "CodeBuddyIDE",
    "X-IDE-Version": WB_VERSION,
    "X-Product-Version": WB_VERSION,
    "X-Product": "SaaS",
    "X-Env-ID": "production",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": f"CodeBuddyIDE/{WB_VERSION} coding-copilot/{WB_VERSION}",
}

REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa", "hunyuan-2.0-thinking", "hy3-preview", "kimi-k2.6", "kimi-k2.6-ioa", "kimi-k2.7", "deepseek-v4-pro", "deepseek-v4-flash", "glm-5.2"}
DEFAULT_TIMEOUT = int(os.getenv("WB_TIMEOUT", "120"))

# WorkBuddy prepends "Thought: Xms\n" to each reasoning chunk — strip it
_THOUGHT_RE = re.compile(r"^Thought:\s*\d+ms\s*\n", re.MULTILINE)

_PENDING_ACTION_EN_RE = re.compile(
    r"\b(?:now\s+)?(?:let\s+me(?!\s+know\b)|i(?:'ll|\s+will|'m\s+going\s+to|\s+am\s+going\s+to))"
    r"\s+(?:now\s+|also\s+|first\s+|next\s+)*"
    r"(?:check|inspect|read|re-?read|look|verify|test|run|install|create|fix|edit|update|search|fetch|open|start|"
    r"build|review|explore|examine|find|list|continue|proceed|rewrite|try|attempt)\b",
    re.IGNORECASE,
)
_PENDING_ACTION_ZH_RE = re.compile(
    r"(?:让我|我来|我先|我再|接下来(?:我)?|现在(?:我)?)"
    r"(?:先|再|也|同时|继续|马上|立即)?"
    r"(?:查看|看看|检查|读取|读|运行|执行|安装|创建|修复|修改|编辑|更新|搜索|获取|打开|启动|构建|"
    r"验证|测试|确认|处理|继续)"
)
# Immediate-action narration without the explicit "let me" formula, e.g.
# "前端没跑，我启动前端 dev server。" (bare subject + verb) or a colon
# terminated statement such as "用后台方式启动：". Scoped to the final
# sentence(s) by _looks_like_pending_action, never matched mid-report.
_ZH_ACTION_VERBS = (
    r"查看|看看|检查|读取|读|运行|执行|安装|创建|修复|修改|编辑|更新|搜索|获取|"
    r"打开|启动|构建|验证|测试|确认|处理|继续|编译|部署|重启|停止|删除|移动|"
    r"复制|配置|设置|初始化|登录|注册|发送|请求|拉取|推送|提交|合并|回滚|备份|恢复|重试"
)
# Immediate/future markers that still announce a pending action after the bare
# subject, including combinations like "我现在准备" or "我马上要".
_ZH_IMMEDIATE_MARKERS = (
    r"现在|马上|立即|这就|先|再|也|同时|继续|"
    r"会|将|要|准备|打算|计划|决定"
)
_PENDING_ACTION_ZH_BARE_RE = re.compile(
    r"(?:我|我们)"
    r"(?:" + _ZH_IMMEDIATE_MARKERS + r"){0,2}?"
    r"(?:去)?"
    r"(?:查看|看看|检查|读取|读|运行|执行|安装|创建|修复|修改|编辑|更新|搜索|获取|"
    r"打开|启动|构建|验证|测试|确认|处理|继续|编译|部署|重启|停止|删除|移动|"
    r"复制|配置|设置|初始化|登录|注册|发送|请求|拉取|推送|提交|合并|回滚|备份|恢复|重试)"
)
# Completion markers detected *locally* (within the final sentence/clause).
# A bare 了 is NOT a global completion signal: "依赖安装失败了。我重试安装。" keeps
# its final pending action. Completion is only implied when the final clause has a
# completion prefix (已/已经) or an action verb immediately followed by a
# completion suffix (了/完成/成功/好了/完毕).
_ZH_COMPLETION_PREFIX_RE = re.compile(
    r"(?:已经|已)(?:经)?"
    r"(?:查看|看看|检查|读取|读|运行|执行|安装|创建|修复|修改|编辑|更新|搜索|获取|"
    r"打开|启动|构建|验证|测试|确认|处理|继续|编译|部署|重启|停止|删除|移动|"
    r"复制|配置|设置|初始化|登录|注册|发送|请求|拉取|推送|提交|合并|回滚|备份|恢复|重试)"
)
_ZH_ACTION_VERB_WITH_SUFFIX_RE = re.compile(
    r"(?:查看|看看|检查|读取|读|运行|执行|安装|创建|修复|修改|编辑|更新|搜索|获取|"
    r"打开|启动|构建|验证|测试|确认|处理|继续|编译|部署|重启|停止|删除|移动|"
    r"复制|配置|设置|初始化|登录|注册|发送|请求|拉取|推送|提交|合并|回滚|备份|恢复|重试)"
    r"(?:[\w\u4e00-\u9fff]{0,6})?"
    r"(?:了|完成|成功|好了|完毕)"
)
# Past/completion adverbs that anchor the final clause to a completed (not
# pending) event. Only the final sentence is checked, so a 已/已经 in an earlier
# sentence never blocks a later pending action.
_ZH_PAST_TIME_RE = re.compile(r"(?:昨天|今早|刚才|刚刚|之前|先前|已经|已)")
_QUESTION_OR_OFFER_RE = re.compile(
    r"(?:[?？]|吗\b|呢\b|需要我|要我|要不要|是否要|可以帮)",
    re.IGNORECASE,
)
# A colon-terminated statement announces the following content (a heading like
# "启动失败：" or a list) unless it is an immediate action phrase such as
# "用后台方式启动：". Colon matching requires an action verb as the last verb
# before the colon, with no failure/heading verb already anchored at the end.
_ZH_COLON_HEADING_RE = re.compile(
    r"(?:失败|出错|错误|原因|如下|结果|状态|情况|说明|详情|简介|总结)"
    r"\s*[：:]\s*$"
)
_PENDING_ACTION_ZH_COLON_RE = re.compile(
    r"(?:"
    + _ZH_ACTION_VERBS
    + r")(?:(?:dev\s+server)|[\w\u4e00-\u9fff]{0,24})?\s*[：:]\s*$"
)
# Implied-action narration that begins with an action lead-in ("改用后台方式启动。",
# "使用 start 命令启动 dev server。", "尝试重新启动服务。") and contains an action
# verb followed by at most 24 trailing characters. Bounded to a single final
# sentence: openers must be at the start, and trailing non-punctuation text is
# capped so full multi-clause reports do not match.
_PENDING_ACTION_ZH_IMPLIED_RE = re.compile(
    r"^(?:改用|使用|用|通过|尝试|开始|先|再|继续)"
    r"[^\n。！？.!?]{0,48}"
    r"(?:"
    + _ZH_ACTION_VERBS
    + r")[^\n。！？.!?]{0,24}[。！？.!?]?$"
)
_CONDITIONAL_ACTION_RE = re.compile(
    r"\b(?:if|when)\s+you\s+(?:want|would\s+like|approve|confirm)\b",
    re.IGNORECASE,
)


def _clean_reasoning(text: str) -> str:
    return _THOUGHT_RE.sub("", text)


def _is_text_part(part: object) -> bool:
    if isinstance(part, str):
        return True
    if not isinstance(part, dict):
        return True
    part_type = part.get("type")
    if part_type in {None, "text", "input_text"}:
        return "text" in part or "content" in part or "value" in part
    return False


def _part_to_text(part: object) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return str(part)
    for key in ("text", "content", "value"):
        val = part.get(key)
        if isinstance(val, str):
            return val
        if isinstance(val, list) and all(_is_text_part(p) for p in val):
            return "\n".join(_part_to_text(p) for p in val if _part_to_text(p))
    return json.dumps(part, ensure_ascii=False, separators=(",", ":"))


def _normalize_content(content: object) -> object:
    """Flatten OpenAI multipart text content into plain strings for WorkBuddy.

    OpenCode/AI SDK commonly sends content as [{type: "text", text: "..."}].
    Some WorkBuddy routes accept the request but ignore multipart content, which
    makes the model appear to have no project/context. Keep multimodal payloads
    unchanged so vision models can still receive image parts.
    """
    if isinstance(content, list) and all(_is_text_part(part) for part in content):
        return "\n".join(text for text in (_part_to_text(part) for part in content) if text)
    return content


def _default_tool_choice(body: object) -> None:
    """Enable OpenAI-compatible automatic tool selection when tools are supplied."""
    if not isinstance(body, dict):
        return
    if body.get("tools") and "tool_choice" not in body:
        body["tool_choice"] = "auto"


def _final_sentences(text: str, max_sentences: int = 2) -> list:
    """Split text into sentences/clauses and return the final ``max_sentences``.

    Chinese sentence punctuation (。！？) ends a clause even with no following
    whitespace, but ASCII ``.!?`` only ends a sentence when followed by
    whitespace so tokens like ``package.json`` stay intact.
    """
    parts = re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+|\n+", text.strip())
    sentences = [part.strip() for part in parts if part.strip()]
    return sentences[-max_sentences:]


def _looks_like_pending_action(text: str) -> bool:
    """Detect a short final segment that promises an immediate tool action.

    Some OpenAI-compatible coding models occasionally narrate the next action
    ("Let me check ..." / "让我看看 ...") without emitting a tool call. OpenCode
    treats that text-only step as a final answer and exits its agent loop.

    Only the final sentence is analysed: earlier failure narration ("启动失败了。")
    never blocks a genuine pending action in the last clause ("我修复配置。"), and
    a prior question followed by "Let me check ..." still continues. Question /
    offer / let-me-know / conditional markers are rejected before the explicit
    formulas, so "让我检查了吗？" stops instead of continuing.
    """
    if not isinstance(text, str) or not text.strip():
        return False

    paragraph = re.split(r"\n\s*\n", text.strip())[-1].strip()
    if not paragraph or len(paragraph) > 800:
        return False

    tail = paragraph[-500:]
    last_sentences = _final_sentences(tail, 1)
    if not last_sentences:
        return False
    last_sentence = last_sentences[-1]
    if len(last_sentence) > 400:
        return False

    if re.search(r"\blet\s+me\s+know\b", last_sentence, re.IGNORECASE):
        return False
    if _CONDITIONAL_ACTION_RE.search(last_sentence):
        return False
    if _QUESTION_OR_OFFER_RE.search(last_sentence):
        return False

    if _PENDING_ACTION_EN_RE.search(last_sentence) or _PENDING_ACTION_ZH_RE.search(
        last_sentence
    ):
        return True

    if _ZH_PAST_TIME_RE.search(last_sentence):
        return False
    if _ZH_COMPLETION_PREFIX_RE.search(last_sentence):
        return False
    if _ZH_ACTION_VERB_WITH_SUFFIX_RE.search(last_sentence):
        return False
    if _ZH_COLON_HEADING_RE.search(last_sentence):
        return False
    return bool(
        _PENDING_ACTION_ZH_BARE_RE.search(last_sentence)
        or _PENDING_ACTION_ZH_COLON_RE.search(last_sentence)
        or _PENDING_ACTION_ZH_IMPLIED_RE.search(last_sentence)
    )


def _synthetic_finish_reason(
    body: dict,
    content: str,
    *,
    saw_tool_calls: bool,
    upstream_finish_reason: str | None,
) -> str | None:
    """Return a standards-compatible terminal reason when upstream omitted it.

    WorkBuddy currently streams an empty ``finish_reason`` and then ``[DONE]``.
    AI SDK maps that to ``unknown``. Real tool calls should end as ``tool_calls``;
    normal prose should end as ``stop``. A narrowly detected pending-action
    narration is marked ``tool_calls`` to make OpenCode request the promised next
    step, even though this particular step did not contain a structured call.
    """
    if upstream_finish_reason == "tool_calls":
        return None
    if upstream_finish_reason and upstream_finish_reason not in {"stop", "unknown"}:
        return None
    if saw_tool_calls:
        return "tool_calls"

    tools_enabled = bool(body.get("tools")) and body.get("tool_choice") != "none"
    if WB_REPAIR_ACTION_NARRATION and tools_enabled and _looks_like_pending_action(content):
        return "tool_calls"
    if upstream_finish_reason:
        return None
    return "stop"


def _stream_finish_chunk(stream_id: str, created: int, model: str, reason: str) -> str:
    chunk = {
        "id": stream_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


def _normalize_messages(messages: object) -> object:
    if not isinstance(messages, list):
        return messages

    normalized = []
    changed = False
    for msg in messages:
        if not isinstance(msg, dict):
            normalized.append(msg)
            continue

        new_msg = dict(msg)
        role = new_msg.get("role")
        drop_empty_assistant_tool_history = False
        if role == "developer":
            new_msg["role"] = "system"
            changed = True
        elif role == "tool":
            tool_name = new_msg.get("name") or new_msg.get("tool_call_id") or "tool"
            new_msg["role"] = "user"
            new_msg["content"] = f"Tool result ({tool_name}):\n{_normalize_content(new_msg.get('content', ''))}"
            new_msg.pop("tool_call_id", None)
            changed = True
        elif role == "assistant":
            tool_calls = new_msg.pop("tool_calls", None)
            function_call = new_msg.pop("function_call", None)
            if tool_calls is not None or function_call is not None:
                # WorkBuddy rejects historical OpenAI tool-call protocol fields.
                # Empty assistant tool messages add no useful prose, so omit them;
                # the following normalized tool result remains available as context.
                drop_empty_assistant_tool_history = True
                changed = True

        if "content" in new_msg:
            old_content = new_msg["content"]
            new_content = _normalize_content(old_content)
            if new_content is not old_content:
                changed = True
            new_msg["content"] = new_content

        if drop_empty_assistant_tool_history and new_msg.get("content") in (None, ""):
            continue

        normalized.append(new_msg)

    if changed:
        log.info("Normalized OpenAI/OpenCode message format for WorkBuddy compatibility")
    return normalized


def _content_chars(content: object) -> int:
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False))


def _message_chars(msg: object) -> int:
    if not isinstance(msg, dict):
        return len(str(msg))
    return len(str(msg.get("role", ""))) + _content_chars(msg.get("content", ""))


def _shorten_text(text: str, limit: int, label: str = "message") -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    marker = f"\n\n[Buddy2api truncated {len(text) - limit} chars from this {label} to fit WorkBuddy upstream limits.]\n\n"
    if limit <= len(marker) + 20:
        return text[:limit]
    head_len = max(1, int((limit - len(marker)) * 0.6))
    tail_len = max(1, limit - len(marker) - head_len)
    return text[:head_len] + marker + text[-tail_len:]


def _shorten_message(msg: dict, limit: int) -> dict:
    new_msg = dict(msg)
    content = new_msg.get("content", "")
    if isinstance(content, str):
        new_msg["content"] = _shorten_text(content, limit, "message")
    else:
        serialized = json.dumps(content, ensure_ascii=False)
        new_msg["content"] = _shorten_text(serialized, limit, "non-text message")
    return new_msg


def _trim_messages_for_upstream(messages: object) -> object:
    if not isinstance(messages, list) or WB_MAX_PROMPT_CHARS <= 0:
        return messages

    original_count = len(messages)
    original_chars = _estimate_message_chars(messages)
    if original_count <= WB_MAX_MESSAGES and original_chars <= WB_MAX_PROMPT_CHARS:
        return messages

    max_messages = max(1, WB_MAX_MESSAGES)
    system_budget = max(0, min(WB_KEEP_SYSTEM_CHARS, WB_MAX_PROMPT_CHARS // 2))
    total_budget = max(1, WB_MAX_PROMPT_CHARS)
    single_limit = max(1000, min(WB_MAX_SINGLE_MESSAGE_CHARS, total_budget))

    system_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
    non_system_msgs = [m for m in messages if not (isinstance(m, dict) and m.get("role") == "system")]

    kept_system = []
    used = 0
    for msg in system_msgs:
        if len(kept_system) >= max_messages - 1 or used >= system_budget:
            break
        remain = max(0, system_budget - used)
        limit = min(single_limit, remain)
        if limit <= 0:
            break
        candidate = _shorten_message(msg, limit) if _message_chars(msg) > limit else dict(msg)
        kept_system.append(candidate)
        used += _message_chars(candidate)

    remaining_budget = max(1, total_budget - used)
    remaining_slots = max(1, max_messages - len(kept_system))
    kept_recent_reversed = []
    recent_used = 0

    for msg in reversed(non_system_msgs):
        if len(kept_recent_reversed) >= remaining_slots:
            break
        if not isinstance(msg, dict):
            continue
        msg_limit = min(single_limit, remaining_budget)
        candidate = _shorten_message(msg, msg_limit) if _message_chars(msg) > msg_limit else dict(msg)
        candidate_chars = _message_chars(candidate)
        if recent_used + candidate_chars > remaining_budget:
            if not kept_recent_reversed:
                last_limit = max(1000, remaining_budget)
                candidate = _shorten_message(msg, last_limit)
                kept_recent_reversed.append(candidate)
            continue
        kept_recent_reversed.append(candidate)
        recent_used += candidate_chars

    kept_recent = list(reversed(kept_recent_reversed))
    result = kept_system + kept_recent
    trimmed_count = original_count - len(result)
    result_chars = _estimate_message_chars(result)

    notice = {
        "role": "system",
        "content": (
            f"Buddy2api trimmed the upstream request from {original_count} messages / "
            f"{original_chars} chars to {len(result)} messages / {result_chars} chars. "
            f"Old middle conversation turns were omitted to avoid WorkBuddy HTTP 400."
        ),
    }
    if trimmed_count > 0 or result_chars < original_chars:
        insert_at = len(kept_system)
        result.insert(insert_at, notice)

    while _estimate_message_chars(result) > total_budget and len(result) > 1:
        drop_idx = len(kept_system) + 1 if len(result) > len(kept_system) + 2 else 0
        result.pop(drop_idx)

    log.warning(
        "Trimmed upstream messages: count %s -> %s, chars %s -> %s",
        original_count,
        len(result),
        original_chars,
        _estimate_message_chars(result),
    )
    return result


def _estimate_message_chars(messages: object) -> int:
    if not isinstance(messages, list):
        return 0
    total = 0
    for msg in messages:
        if isinstance(msg, dict):
            content = msg.get("content", "")
            if isinstance(content, str):
                total += len(content)
            else:
                total += len(json.dumps(content, ensure_ascii=False))
    return total


def _estimate_tokens(chars: int) -> int:
    return 0 if chars <= 0 else max(1, (chars + 3) // 4)


def _estimate_prompt_tokens(body: dict) -> int:
    message_chars = _estimate_message_chars(body.get("messages", []))
    tools_chars = len(json.dumps(body.get("tools", []), ensure_ascii=False)) if body.get("tools") else 0
    return _estimate_tokens(message_chars + tools_chars)


def _log_request_summary(body: dict, model: str):
    if not WB_DEBUG_REQUESTS:
        return
    messages = body.get("messages", [])
    roles = [m.get("role", "?") for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
    log.info(
        "Request summary: model=%s stream=%s messages=%s roles=%s chars=%s tools=%s",
        model,
        body.get("stream", False),
        len(messages) if isinstance(messages, list) else "?",
        roles,
        _estimate_message_chars(messages),
        len(body.get("tools", []) or []),
    )


REASONING_TIMEOUT = int(os.getenv("WB_REASONING_TIMEOUT", "300"))


def _parse_jwt_claims(token: str) -> dict:
    """Extract user_id, enterprise_id and domain from JWT without verification."""
    try:
        payload = jwt.decode(token, options={"verify_signature": False})
        user_id = payload.get("sub", "")

        iss = payload.get("iss", "")
        # iss format: https://<domain>/auth/realms/sso-<enterprise_id>
        enterprise_id = ""
        m = re.search(r"/sso-([^/]+)$", iss)
        if m:
            enterprise_id = m.group(1)

        domain = ""
        m2 = re.match(r"https?://([^/]+)", iss)
        if m2:
            domain = m2.group(1)

        return {"user_id": user_id, "enterprise_id": enterprise_id, "domain": domain}
    except Exception:
        return {"user_id": "", "enterprise_id": "", "domain": ""}


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------
class TokenManager:
    def __init__(self):
        self.access_token: str = ""
        self.refresh_token: str = ""
        self.user_id: str = ""
        self.enterprise_id: str = ""
        self.domain: str = ""
        self.department_info: str = ""
        self._lock = asyncio.Lock()

    async def init(self):
        self.access_token = os.getenv("WB_TOKEN", "")
        self.refresh_token = os.getenv("WB_REFRESH_TOKEN", "")

        if not self.access_token:
            self._load_from_file()

        if not self.access_token:
            await self._extract_from_cdp()

        if self.access_token:
            self._apply_claims()
            self._log_token_info()
            self._save_to_file()

    def _apply_claims(self):
        claims = _parse_jwt_claims(self.access_token)
        self.user_id = os.getenv("WB_USER_ID", "") or claims["user_id"]
        self.enterprise_id = os.getenv("WB_ENTERPRISE_ID", "") or claims["enterprise_id"]
        self.domain = os.getenv("WB_DOMAIN", "") or claims["domain"]
        log.info(f"User: {self.user_id[:8]}..., Enterprise: {self.enterprise_id}, Domain: {self.domain}")

    def _load_from_file(self):
        if TOKEN_FILE.exists():
            try:
                data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
                self.access_token = data.get("access_token", "")
                self.refresh_token = data.get("refresh_token", "")
                if self.access_token:
                    log.info("Token loaded from file")
            except Exception:
                pass

    def _save_to_file(self):
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, indent=2), encoding="utf-8")

    async def get_token(self) -> str:
        if self._is_expired():
            await self.refresh()
        return self.access_token

    def _is_expired(self) -> bool:
        if not self.access_token:
            return True
        try:
            payload = jwt.decode(self.access_token, options={"verify_signature": False})
            return time.time() > (payload.get("exp", 0) - 300)
        except Exception as e:
            log.warning(f"Failed to decode token, treating as expired: {e}")
            return True

    def _log_token_info(self):
        try:
            payload = jwt.decode(self.access_token, options={"verify_signature": False})
            hours = (payload.get("exp", 0) - time.time()) / 3600
            log.info(f"Token valid, expires in {hours:.1f}h")
        except Exception:
            log.warning("Could not decode token")

    async def refresh(
        self, *, force: bool = False, rejected_token: str | None = None
    ):
        async with self._lock:
            # A concurrent request may already have replaced the token that
            # received a 401. Reuse that newer token instead of refreshing it
            # again after waiting for the lock.
            if rejected_token is not None and self.access_token != rejected_token:
                return

            # A 401 is authoritative: upstream can revoke a token before the
            # embedded exp claim, so callers must be able to force a refresh.
            if not force and not self._is_expired():
                return
            if self.refresh_token:
                await self._refresh_via_api()
            else:
                await self._extract_from_cdp()

    async def _refresh_via_api(self):
        log.info("Refreshing token via API...")
        headers = {
            **HEADERS_TEMPLATE,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.access_token}",
            "X-Refresh-Token": self.refresh_token,
            "X-Auth-Refresh-Source": "plugin",
            "X-Domain": self.domain,
            "X-User-Id": self.user_id,
            "X-Enterprise-Id": self.enterprise_id,
            "X-Tenant-Id": self.enterprise_id,
            "X-Request-ID": uuid.uuid4().hex,
            "X-Request-Trace-Id": str(uuid.uuid4()),
        }
        if self.department_info:
            headers["X-Department-Info"] = self.department_info
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{WB_API_BASE}/v2/plugin/auth/token/refresh",
                headers=headers,
                json={},
                timeout=15,
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data", {}).get("accessToken"):
                self.access_token = data["data"]["accessToken"]
                if data["data"].get("refreshToken"):
                    self.refresh_token = data["data"]["refreshToken"]
                self._apply_claims()
                log.info("Token refreshed successfully via API")
                self._log_token_info()
                self._save_to_file()
            else:
                log.error(f"Token refresh failed: {data}")
                await self._extract_from_cdp()

    async def _extract_from_cdp(self):
        """Extract token via CDP (deprecated: WorkBuddy 5.1.4+ no longer exposes ipcRenderer)."""
        log.info(f"Extracting token from WorkBuddy via CDP ({CDP_URL})...")
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(f"{CDP_URL}/json", timeout=5)
                targets = resp.json()

            ws_url = None
            for t in targets:
                if t.get("type") == "page" and "workbench" in t.get("url", ""):
                    ws_url = t.get("webSocketDebuggerUrl")
                    break
            if not ws_url:
                for t in targets:
                    if t.get("type") == "page":
                        ws_url = t.get("webSocketDebuggerUrl")
                        break
            if not ws_url:
                log.error("No CDP target found")
                return

            import websockets

            async with websockets.connect(ws_url) as ws:
                cmd = {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": """
                            (async () => {
                                try {
                                    const s = await window.vscode.ipcRenderer.invoke(
                                        'vscode:genie:auth:getSession'
                                    );
                                    return JSON.stringify(s);
                                } catch(e) {
                                    return JSON.stringify({error: e.message});
                                }
                            })()
                        """,
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                }
                await ws.send(json.dumps(cmd))
                result = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))

                value = result.get("result", {}).get("result", {}).get("value", "")
                if value:
                    session = json.loads(value)
                    auth = session.get("auth", session)
                    if auth.get("accessToken"):
                        self.access_token = auth["accessToken"]
                        self.refresh_token = auth.get("refreshToken", "")
                        account = session.get("account", {})
                        if isinstance(account, dict):
                            self.department_info = account.get("departmentFullName", "")
                        self._apply_claims()
                        log.info("Token extracted from CDP successfully")
                        self._log_token_info()
                        self._save_to_file()
                    elif session.get("error"):
                        log.error(f"CDP extraction error: {session['error']}")

        except ImportError:
            log.warning("websockets not installed — run: pip install websockets")
        except Exception as e:
            log.error(f"CDP extraction failed: {e}")


token_mgr = TokenManager()


# ---------------------------------------------------------------------------
# Cursor model name mapping
# Cursor validates model names server-side; only its built-in names pass.
# This map translates Cursor names → WorkBuddy model IDs.
# ---------------------------------------------------------------------------
CURSOR_TO_WB_MAP: dict[str, str] = {
    # Claude
    "claude-4.6-opus-high": "claude-opus-4.6",
    "claude-4.6-opus-max": "claude-opus-4.6-1m",
    "claude-4.6-opus-high-thinking": "claude-opus-4.6",
    "claude-4.6-opus-high-thinking-fast": "claude-opus-4.6",
    "claude-4.6-opus-max-thinking": "claude-opus-4.6-1m",
    "claude-4.6-opus-max-thinking-fast": "claude-opus-4.6-1m",
    "claude-4.6-sonnet-medium": "claude-sonnet-4.6",
    "claude-4.6-sonnet-medium-thinking": "claude-sonnet-4.6-1m",
    "claude-4.5-opus-high": "claude-opus-4.5",
    "claude-4.5-opus-high-thinking": "claude-opus-4.5",
    "claude-4.5-sonnet": "claude-4.5",
    "claude-4.5-sonnet-thinking": "claude-4.5",
    "claude-4.5-haiku": "claude-haiku-4.5",
    "claude-4.5-haiku-thinking": "claude-haiku-4.5",
    "claude-opus-4.6": "claude-opus-4.6",
    # Gemini
    "gemini-3.1-pro": "gemini-3.0-pro",
    "gemini-3-flash": "gemini-3.1-flash-lite",
    # Kimi
    "kimi-k2.5": "kimi-k2.5-ioa",
}

# Reverse map: WB model ID → preferred Cursor alias (for /v1/models)
WB_TO_CURSOR_MAP: dict[str, str] = {
    "claude-opus-4.6": "claude-4.6-opus-high",
    "claude-opus-4.6-1m": "claude-4.6-opus-max",
    "claude-sonnet-4.6": "claude-4.6-sonnet-medium",
    "claude-sonnet-4.6-1m": "claude-4.6-sonnet-medium-thinking",
    "claude-opus-4.5": "claude-4.5-opus-high",
    "claude-4.5": "claude-4.5-sonnet",
    "claude-haiku-4.5": "claude-4.5-haiku",
    "gemini-3.0-pro": "gemini-3.1-pro",
    "gemini-3.1-flash-lite": "gemini-3-flash",
    "kimi-k2.5-ioa": "kimi-k2.5",
}


def resolve_model(model: str) -> str:
    """Resolve Cursor model name to WorkBuddy model ID. Pass through if no mapping."""
    return CURSOR_TO_WB_MAP.get(model, model)


# ---------------------------------------------------------------------------
# Available models
# ---------------------------------------------------------------------------
MODELS = [
    # DeepSeek
    {"id": "deepseek-r1", "name": "DeepSeek-R1"},
    {"id": "deepseek-r1-0528-lkeap", "name": "DeepSeek-R1-LKEAP"},
    {"id": "deepseek-v3", "name": "DeepSeek-V3"},
    {"id": "deepseek-v3.2", "name": "DeepSeek-V3.2"},
    {"id": "deepseek-v3-1", "name": "DeepSeek-V3.1"},
    {"id": "deepseek-v3-0324", "name": "DeepSeek-V3-0324"},
    {"id": "deepseek-v3-0324-lkeap", "name": "DeepSeek-V3-0324-LKEAP"},
    {"id": "deepseek-v3-1-volc", "name": "DeepSeek-V3.1-Volc"},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro"},
    {"id": "deepseek-v4-flash", "name": "DeepSeek-V4-Flash"},
    # Claude (haiku only — opus/sonnet require enterprise auth)
    {"id": "claude-haiku-4.5", "name": "Claude-Haiku-4.5"},
    {"id": "claude-4.5-haiku", "name": "Claude-4.5-Haiku"},
    {"id": "claude-4.5-haiku-thinking", "name": "Claude-4.5-Haiku-Thinking"},
    # GLM
    {"id": "glm-4.6", "name": "GLM-4.6"},
    {"id": "glm-4.7", "name": "GLM-4.7"},
    {"id": "glm-5.0", "name": "GLM-5.0"},
    {"id": "glm-5.1", "name": "GLM-5.1"},
    {"id": "glm-5.2", "name": "GLM-5.2"},
    {"id": "glm-5v-turbo", "name": "GLM-5v-Turbo"},
    {"id": "glm-5v-turbo-ioa", "name": "GLM-5v-Turbo-IOA"},
    # Hunyuan
    {"id": "hunyuan-2.0-instruct", "name": "Hunyuan-2.0"},
    {"id": "hunyuan-2.0-thinking", "name": "Hunyuan-2.0-Thinking"},
    {"id": "hunyuan-2.0-thinking-ioa", "name": "Hunyuan-2.0-Thinking-IOA"},
    {"id": "hy3-preview", "name": "Hunyuan-3-Preview"},
    # Kimi
    {"id": "kimi-k2.6", "name": "Kimi-K2.6"},
    {"id": "kimi-k2.6-ioa", "name": "Kimi-K2.6-IOA"},
    {"id": "kimi-k2.7", "name": "Kimi-K2.7"},
    # MiniMax
    {"id": "minimax-m3", "name": "MiniMax-M3"},
    {"id": "minimax-m3-ioa", "name": "MiniMax-M3-IOA"},
    # Default
    {"id": "codewise-default-model-v2", "name": "Default (Codewise)"},
]


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
http_pool: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_pool
    http_pool = httpx.AsyncClient(
        timeout=httpx.Timeout(DEFAULT_TIMEOUT, connect=10),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
    )
    await token_mgr.init()
    yield
    await http_pool.aclose()
    http_pool = None


app = FastAPI(title="WorkBuddy Proxy", lifespan=lifespan)

# CORS: allow all origins since this is a public-facing API proxy.
# Auth is enforced via API key, not origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,  # 与 allow_origins=["*"] 不能同时为 True
    allow_methods=["*"],
    allow_headers=["*"],
)


def _verify_api_key(request: Request):
    auth = request.headers.get("Authorization") or ""
    key = auth.replace("Bearer ", "").strip()
    if not key:
        key = (request.headers.get("X-API-Key") or "").strip()
    if not hmac.compare_digest(key, PROXY_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid API key")


def _build_headers(access_token: str) -> dict:
    headers = {
        **HEADERS_TEMPLATE,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {access_token}",
        "X-User-Id": token_mgr.user_id,
        "X-Enterprise-Id": token_mgr.enterprise_id,
        "X-Tenant-Id": token_mgr.enterprise_id,
        "X-Domain": token_mgr.domain,
        "X-Request-ID": uuid.uuid4().hex,
        "X-Request-Trace-Id": str(uuid.uuid4()),
    }
    if token_mgr.department_info:
        headers["X-Department-Info"] = token_mgr.department_info
    return headers


@app.get("/v1/models")
async def list_models(request: Request):
    _verify_api_key(request)

    # Build model list: original WB models + Cursor-compatible aliases
    seen_ids: set[str] = set()
    data = []

    # First: add Cursor-compatible aliases for mapped models
    for cursor_name, wb_id in CURSOR_TO_WB_MAP.items():
        if cursor_name not in seen_ids:
            seen_ids.add(cursor_name)
            # Find display name from MODELS list
            wb_model = next((m for m in MODELS if m["id"] == wb_id), None)
            display_name = wb_model["name"] if wb_model else cursor_name
            data.append({
                "id": cursor_name,
                "object": "model",
                "created": 1700000000,
                "owned_by": "workbuddy",
                "name": f"{display_name} (Cursor)",
                "context_length": 128000,
                "max_context_length": 128000,
            })

    # Then: add original WB models (for non-Cursor clients like OpenClaw)
    for m in MODELS:
        if m["id"] not in seen_ids:
            seen_ids.add(m["id"])
            data.append({
                "id": m["id"],
                "object": "model",
                "created": 1700000000,
                "owned_by": "workbuddy",
                "name": m["name"],
                "context_length": 128000,
                "max_context_length": 128000,
            })

    return {"object": "list", "data": data}


def _timeout_for(model: str) -> float:
    return REASONING_TIMEOUT if model in REASONING_MODELS else DEFAULT_TIMEOUT


def _stream_sse_error(message: str, error_type: str = "upstream_error", code: str = "") -> str:
    """Build an OpenAI-compatible SSE error + [DONE] pair."""
    err = json.dumps({"error": {"message": message, "type": error_type, "code": code or error_type}})
    return f"data: {err}\n\ndata: [DONE]\n\n"


def _openai_error_response(status_code: int, message: str, error_type: str = "upstream_error", code: str = "") -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code or error_type}},
    )


async def _upstream_stream(url: str, headers: dict, body: dict, timeout: float):
    """Open a streaming connection to upstream; returns resp or None on failure."""
    try:
        req = http_pool.build_request("POST", url, headers=headers, json=body, timeout=timeout)
        resp = await http_pool.send(req, stream=True)
        return resp
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, httpx.RemoteProtocolError):
        return None


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    _verify_api_key(request)

    body = await request.json()
    raw_model = body.get("model", "deepseek-v3")
    model = resolve_model(raw_model)  # Cursor name → WB model ID
    stream = body.get("stream", False)

    if raw_model != model:
        log.info(f"[Model] Mapped: {raw_model} → {model}")

    wb_body = {k: v for k, v in body.items() if k != "stream"}
    _default_tool_choice(wb_body)
    if WB_NORMALIZE_MESSAGES and "messages" in wb_body:
        wb_body["messages"] = _normalize_messages(wb_body["messages"])
    if "messages" in wb_body:
        wb_body["messages"] = _trim_messages_for_upstream(wb_body["messages"])
    wb_body["stream"] = True
    wb_body["model"] = model

    # reasoning_effort is passed through untouched: WorkBuddy upstream honors
    # the OpenAI-style field directly and returns reasoning_content streams.
    # Only inject a default reasoning block for known thinking models when the
    # client sent nothing.
    if "reasoning_effort" not in wb_body and model in REASONING_MODELS:
        wb_body.setdefault("reasoning", {"effort": "medium"})

    _log_request_summary(wb_body, model)

    access_token = await token_mgr.get_token()
    if not access_token:
        raise HTTPException(status_code=503, detail="No valid WorkBuddy token")

    url = f"{WB_API_BASE}/v2/chat/completions"
    timeout = _timeout_for(model)
    t_start = time.monotonic()

    if stream:
        return StreamingResponse(
            _stream_response(url, wb_body, model, timeout),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return await _non_stream_response(url, wb_body, model, timeout, t_start)


# ---------------------------------------------------------------------------
# Streaming path
# ---------------------------------------------------------------------------
async def _stream_response(
    url: str, body: dict, model: str, timeout: float
) -> AsyncGenerator[str, None]:
    max_attempts = 2
    prompt_count_est = _estimate_prompt_tokens(body)
    for attempt in range(1, max_attempts + 1):
        access_token = await token_mgr.get_token()
        headers = _build_headers(access_token)
        t_start = time.monotonic()
        stream_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        has_content = False
        usage_seen = False
        out_chars = 0
        think_chars = 0
        content_tail = ""
        saw_tool_calls = False
        upstream_finish_reason = None

        resp = await _upstream_stream(url, headers, body, timeout)
        if resp is None:
            log.error(f"[{model}] Upstream timeout (attempt {attempt})")
            if attempt < max_attempts:
                continue
            yield _stream_sse_error("upstream timeout", error_type="server_error", code="timeout")
            return

        try:
            if resp.status_code == 401:
                log.warning(f"[{model}] Got 401, refreshing token...")
                await token_mgr.refresh(
                    force=True, rejected_token=access_token
                )
                if attempt < max_attempts:
                    continue
                yield _stream_sse_error("authentication failed", error_type="invalid_request_error", code="401")
                return

            if resp.status_code != 200:
                error_body = await resp.aread()
                error_text = error_body.decode("utf-8", errors="replace")
                log.error(f"[{model}] Upstream {resp.status_code}: {error_text[:200]}")
                yield _stream_sse_error(f"upstream returned {resp.status_code}", error_type="upstream_error", code=str(resp.status_code))
                return

            done_sent = False
            reasoning_buf = ""
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    if line.strip():
                        has_content = True
                    yield line + "\n\n"
                    continue
                if line == "data: [DONE]":
                    done_sent = True
                    if reasoning_buf:
                        think_chars += len(reasoning_buf)
                        buf_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"reasoning_content": reasoning_buf}}]}
                        yield f"data: {json.dumps(buf_chunk)}\n\n"
                    finish_reason = _synthetic_finish_reason(
                        body,
                        content_tail,
                        saw_tool_calls=saw_tool_calls,
                        upstream_finish_reason=upstream_finish_reason,
                    )
                    if finish_reason:
                        if finish_reason == "tool_calls" and not saw_tool_calls:
                            log.info(f"[{model}] Repaired pending-action narration for agent continuation")
                        yield _stream_finish_chunk(stream_id, created, model, finish_reason)
                    if not usage_seen:
                        completion_count = _estimate_tokens(out_chars + think_chars)
                        usage_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [], "usage": {"prompt_tokens": prompt_count_est, "completion_tokens": completion_count, "total_tokens": prompt_count_est + completion_count}}
                        yield f"data: {json.dumps(usage_chunk)}\n\n"
                    yield line + "\n\n"
                    continue

                has_content = True
                try:
                    chunk = json.loads(line.removeprefix("data: "))
                    chunk.setdefault("id", stream_id)
                    chunk.setdefault("object", "chat.completion.chunk")
                    chunk.setdefault("created", created)
                    chunk.setdefault("model", model)
                    if chunk.get("usage"):
                        usage_seen = True
                    choices = chunk.get("choices") or []
                    if not choices:
                        yield f"data: {json.dumps(chunk)}\n\n"
                        continue
                    choice = choices[0]
                    delta = choice.get("delta", {})
                    content_piece = delta.get("content") or ""
                    out_chars += len(content_piece)
                    content_tail = (content_tail + content_piece)[-4096:]
                    if delta.get("tool_calls"):
                        saw_tool_calls = True
                    raw_finish_reason = choice.get("finish_reason")
                    if raw_finish_reason:
                        corrected_finish_reason = _synthetic_finish_reason(
                            body,
                            content_tail,
                            saw_tool_calls=saw_tool_calls,
                            upstream_finish_reason=raw_finish_reason,
                        )
                        if corrected_finish_reason:
                            if corrected_finish_reason == "tool_calls" and not saw_tool_calls:
                                log.info(f"[{model}] Repaired pending-action narration for agent continuation")
                            choice["finish_reason"] = corrected_finish_reason
                        upstream_finish_reason = choice["finish_reason"]
                    rc = delta.get("reasoning_content")
                    has_content_field = bool(content_piece or delta.get("tool_calls"))
                    has_terminal_metadata = bool(choice.get("finish_reason") or chunk.get("usage"))

                    if rc is not None:
                        cleaned = _clean_reasoning(rc)
                        if has_content_field and reasoning_buf:
                            think_chars += len(reasoning_buf)
                            buf_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"reasoning_content": reasoning_buf}}]}
                            yield f"data: {json.dumps(buf_chunk)}\n\n"
                            reasoning_buf = ""
                        reasoning_buf += cleaned
                        if not has_content_field and not has_terminal_metadata:
                            continue
                        delta.pop("reasoning_content", None)

                    if reasoning_buf:
                        think_chars += len(reasoning_buf)
                        buf_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"reasoning_content": reasoning_buf}}]}
                        yield f"data: {json.dumps(buf_chunk)}\n\n"
                        reasoning_buf = ""

                    yield f"data: {json.dumps(chunk)}\n\n"
                except (json.JSONDecodeError, KeyError):
                    yield line + "\n\n"

            elapsed = time.monotonic() - t_start

            if not has_content and not reasoning_buf and attempt < max_attempts:
                log.warning(f"[{model}] Empty response, retrying... ({elapsed:.1f}s)")
                await asyncio.sleep(1)
                continue

            if not done_sent:
                if reasoning_buf:
                    think_chars += len(reasoning_buf)
                    buf_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {"reasoning_content": reasoning_buf}}]}
                    yield f"data: {json.dumps(buf_chunk)}\n\n"
                finish_reason = _synthetic_finish_reason(
                    body,
                    content_tail,
                    saw_tool_calls=saw_tool_calls,
                    upstream_finish_reason=upstream_finish_reason,
                )
                if finish_reason:
                    if finish_reason == "tool_calls" and not saw_tool_calls:
                        log.info(f"[{model}] Repaired pending-action narration for agent continuation")
                    yield _stream_finish_chunk(stream_id, created, model, finish_reason)
                if not usage_seen:
                    completion_count = _estimate_tokens(out_chars + think_chars)
                    usage_chunk = {"id": stream_id, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [], "usage": {"prompt_tokens": prompt_count_est, "completion_tokens": completion_count, "total_tokens": prompt_count_est + completion_count}}
                    yield f"data: {json.dumps(usage_chunk)}\n\n"
                yield "data: [DONE]\n\n"

            log.info(f"[{model}] stream {elapsed:.1f}s")
            return

        except httpx.ReadTimeout:
            log.error(f"[{model}] Read timeout during stream (attempt {attempt})")
            if attempt < max_attempts:
                continue
            yield _stream_sse_error("upstream read timeout", error_type="server_error", code="timeout")
            return
        finally:
            await resp.aclose()


# ---------------------------------------------------------------------------
# Non-streaming path
# ---------------------------------------------------------------------------
async def _non_stream_response(
    url: str, body: dict, model: str, timeout: float, t_start: float
) -> JSONResponse:
    max_attempts = 2

    for attempt in range(1, max_attempts + 1):
        access_token = await token_mgr.get_token()
        headers = _build_headers(access_token)

        collected_content = ""
        collected_reasoning = ""
        choices_state: dict[int, dict] = {}
        resp_model = model
        usage = {}

        resp = await _upstream_stream(url, headers, body, timeout)
        if resp is None:
            log.error(f"[{model}] Upstream timeout (attempt {attempt})")
            if attempt < max_attempts:
                continue
            return _openai_error_response(504, "upstream timeout", "server_error", "timeout")

        try:
            if resp.status_code == 401:
                log.warning(f"[{model}] Got 401, refreshing token...")
                await token_mgr.refresh(
                    force=True, rejected_token=access_token
                )
                if attempt < max_attempts:
                    continue
                return _openai_error_response(502, "authentication failed", "invalid_request_error", "401")

            if resp.status_code != 200:
                error_body = await resp.aread()
                error_text = error_body.decode("utf-8", errors="replace")
                log.error(f"[{model}] Upstream {resp.status_code}: {error_text[:200]}")
                return _openai_error_response(
                    502, f"upstream returned {resp.status_code}", "upstream_error", str(resp.status_code))

            async for line in resp.aiter_lines():
                text = line.removeprefix("data: ").strip()
                if not text or text == "[DONE]":
                    continue
                try:
                    chunk = json.loads(text)
                    for choice in chunk.get("choices", []):
                        idx = choice.get("index", 0)
                        delta = choice.get("delta", {})
                        if idx not in choices_state:
                            choices_state[idx] = {
                                "content": "",
                                "reasoning": "",
                                "tool_calls": {},
                                "finish_reason": "stop",
                            }
                        st = choices_state[idx]

                        content_part = delta.get("content") or ""
                        st["content"] += content_part
                        collected_content += content_part

                        rc = delta.get("reasoning_content")
                        if rc:
                            cleaned = _clean_reasoning(rc)
                            st["reasoning"] += cleaned
                            collected_reasoning += cleaned

                        for tc in delta.get("tool_calls") or []:
                            ti = tc.get("index", 0)
                            if ti not in st["tool_calls"]:
                                st["tool_calls"][ti] = {
                                    "id": tc.get("id", ""),
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                }
                            entry = st["tool_calls"][ti]
                            if tc.get("id"):
                                entry["id"] = tc["id"]
                            fn = tc.get("function", {})
                            if fn.get("name"):
                                entry["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                entry["function"]["arguments"] += fn["arguments"]

                        fr = choice.get("finish_reason")
                        if fr:
                            st["finish_reason"] = fr

                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    resp_model = chunk.get("model", resp_model)
                except (json.JSONDecodeError, IndexError, KeyError):
                    pass

        except httpx.ReadTimeout:
            log.error(f"[{model}] Read timeout during non-stream (attempt {attempt})")
            if attempt < max_attempts:
                continue
            return _openai_error_response(504, "upstream read timeout", "server_error", "timeout")
        finally:
            await resp.aclose()

        any_tool_calls = any(st["tool_calls"] for st in choices_state.values())
        if not collected_content and not collected_reasoning and not any_tool_calls:
            if attempt < max_attempts:
                log.warning(f"[{model}] Empty response, retrying...")
                await asyncio.sleep(1)
                continue
            return _openai_error_response(502, "upstream returned empty response", "server_error", "empty_response")

        elapsed = time.monotonic() - t_start
        prompt_t = usage.get("prompt_tokens", "?")
        compl_t = usage.get("completion_tokens", "?")
        log.info(f"[{model}] non-stream {elapsed:.1f}s  prompt={prompt_t} completion={compl_t}")

        if len(choices_state) <= 1 and 0 in choices_state:
            st = choices_state[0]
            message: dict = {"role": "assistant", "content": st["content"] or None}
            if st["reasoning"]:
                message["reasoning_content"] = st["reasoning"]
            if st["tool_calls"]:
                message["tool_calls"] = [st["tool_calls"][i] for i in sorted(st["tool_calls"])]
            choices_array = [{
                "index": 0,
                "message": message,
                "finish_reason": st["finish_reason"],
            }]
        else:
            choices_array = []
            for idx in sorted(choices_state):
                st = choices_state[idx]
                msg: dict = {"role": "assistant", "content": st["content"] or None}
                if st["reasoning"]:
                    msg["reasoning_content"] = st["reasoning"]
                if st["tool_calls"]:
                    msg["tool_calls"] = [st["tool_calls"][i] for i in sorted(st["tool_calls"])]
                choices_array.append({
                    "index": idx,
                    "message": msg,
                    "finish_reason": st["finish_reason"],
                })

        return JSONResponse({
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": resp_model,
            "choices": choices_array,
            "usage": usage,
        })


@app.get("/health")
async def health():
    has_token = bool(token_mgr.access_token)
    expired = token_mgr._is_expired()
    return {"status": "ok" if has_token and not expired else "degraded",
            "has_token": has_token, "expired": expired}


if __name__ == "__main__":
    if not PROXY_API_KEY:
        log.error("PROXY_API_KEY is not set. Set it via env var or .env file.")
        log.error("Example: PROXY_API_KEY=$(openssl rand -hex 32) python server.py")
        sys.exit(1)
    if len(PROXY_API_KEY) < 16:
        log.warning("PROXY_API_KEY is shorter than 16 chars — consider using a stronger key")
    log.info(f"Starting WorkBuddy proxy on port {PROXY_PORT}")
    log.info(f"WB version: {WB_VERSION}")
    log.info(f"API key: {PROXY_API_KEY[:4]}***{PROXY_API_KEY[-4:] if len(PROXY_API_KEY) > 8 else ''}")
    log.info(f"Upstream: {WB_API_BASE}")
    uvicorn.run(app, host="0.0.0.0", port=PROXY_PORT, log_level="info")
