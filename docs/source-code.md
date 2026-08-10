# 源代码说明

## 项目来源

GitHub: [rocky99261/workbuddy-proxy](https://github.com/rocky99261/workbuddy-proxy)

这是一个 Python/FastAPI 项目，将 WorkBuddy（腾讯 CodeBuddy/Copilot）的 API 转换为 OpenAI 兼容格式。

## 文件结构

```
/opt/workbuddy-proxy/
├── server.py              # 主服务（763 行），FastAPI 应用
├── extract_token.py       # CDP 方式提取 Token（旧版 WorkBuddy）
├── extract_token_remote.py # 远程 CDP 提取 Token
├── get_token.py           # 一键提取工具（macOS 为主）
├── requirements.txt       # Python 依赖
├── .env                   # 配置文件
├── .env.example           # 配置模板
├── Dockerfile             # Docker 构建文件
├── docker-compose.yml     # Docker Compose 配置
├── ecosystem.config.cjs   # PM2 配置
├── start.sh / start.bat   # 启动脚本
├── MODEL_ANALYSIS.md      # 模型测试报告
├── data/
│   └── token.json         # Token 文件
└── venv/                  # Python 虚拟环境
```

## 核心文件: server.py

### 架构

```
客户端 (Claude Code / Cherry Studio / Cursor / etc.)
    ↓ OpenAI 兼容请求 (stream: true/false)
server.py (FastAPI, 端口 19090)
    ↓ 校验 API Key → 映射模型名 → 注入 auth headers
    ↓ reasoning_effort 原样透传；REASONING_MODELS 模型缺省时注入默认 reasoning
copilot.tencent.com/v2/chat/completions
    ↓ 流式: SSE 事件逐行转发
    ↓ 非流式: 累积所有 chunk 后返回完整 JSON
server.py → 转换为 OpenAI 格式 → 客户端
```

### 关键组件

#### 1. TokenManager (行 130-300)

管理 WorkBuddy 的 access_token 和 refresh_token。

- 从 `data/token.json` 或环境变量 `WB_TOKEN` 加载
- 从 JWT 解析 `user_id`、`enterprise_id`、`domain`
- 自动续期：access_token 到期前 5 分钟用 refresh_token 续期
- 判断是否过期：比较 JWT 的 `exp` 字段

#### 2. 模型映射 (行 320-380)

WorkBuddy 的模型名和上游 API 的模型名不完全一致，proxy 做了映射：

```python
MODEL_MAP = {
    "claude-4.6-opus-high": "claude-opus-4.6",
    "claude-4.6-opus-high-thinking": "claude-opus-4.6",
    # ... 更多映射
}
```

#### 3. 推理模型识别 (行 109)

```python
REASONING_MODELS = {"deepseek-r1", "deepseek-r1-0528-lkeap", "hunyuan-2.0-thinking-ioa",
    "hunyuan-2.0-thinking", "hy3-preview", "kimi-k2.6", "kimi-k2.6-ioa",
    "kimi-k2.7", "deepseek-v4-pro", "deepseek-v4-flash", "glm-5.2"}
```

推理模型使用更长的超时（300s vs 120s）。客户端传的 `reasoning_effort`
（OpenAI 格式）原样透传给上游——WorkBuddy 原生支持并返回 `reasoning_content` 思考流。
仅当客户端未传该参数时，才为 `REASONING_MODELS` 中的模型注入默认 `reasoning.effort: medium`。

#### 4. 请求转发 (行 1030-1054)

```python
@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = resolve_model(raw_model)  # 映射模型名
    wb_body = {k: v for k, v in body.items() if k != "stream"}
    wb_body["stream"] = True  # 上游始终用流式
    wb_body["model"] = model
    # reasoning_effort 原样透传；仅缺省时为推理模型注入默认
    if "reasoning_effort" not in wb_body and model in REASONING_MODELS:
        wb_body.setdefault("reasoning", {"effort": "medium"})
```

#### 5. 流式响应 (行 566-640)

- 从上游读取 SSE 事件，逐行转发给客户端
- 自动重试（最多 3 次）
- 空响应检测和重试
- 超时处理（普通模型 120s，推理模型 300s）

#### 6. 非流式响应 (行 644-760)

- 从上游流式读取，累积所有 chunk 后一次性返回
- 拼接所有 `choices[0].delta.content` 为完整响应

### 依赖

```
fastapi>=0.115.0      # Web 框架
uvicorn>=0.34.0       # ASGI 服务器
httpx>=0.28.0         # HTTP 客户端（支持流式）
pyjwt>=2.10.0         # JWT 解析
websockets>=14.0      # WebSocket（CDP 提取用）
python-dotenv>=1.0.0  # .env 配置
```

### 支持的 API 端点

| 端点 | 方法 | 说明 |
|------|------|------|
| `/v1/chat/completions` | POST | 聊天补全（流式/非流式） |
| `/v1/models` | GET | 模型列表 |
| `/v1/models/{id}` | GET | 模型详情 |
| `/health` | GET | 健康检查 |

### 上游 API 认证

请求到达 `copilot.tencent.com` 时，proxy 注入以下 headers：

```python
headers = {
    "Authorization": f"Bearer {access_token}",       # JWT token
    "X-Refresh-Token": refresh_token,                 # 续期 token
    "X-User-Id": user_id,                             # 从 JWT 解析
    "X-Enterprise-Id": enterprise_id,                 # 从 JWT 解析
    "X-Domain": domain,                               # 从 JWT 解析
    "X-IDE-Type": "CodeBuddyIDE",
    "X-IDE-Name": "CodeBuddyIDE",
    "X-IDE-Version": "5.1.4",
    "X-Product-Version": "5.1.4",
    "X-Product": "SaaS",
    "X-Env-ID": "production",
    "User-Agent": "CodeBuddyIDE/5.1.4 coding-copilot/5.1.4",
}
```
